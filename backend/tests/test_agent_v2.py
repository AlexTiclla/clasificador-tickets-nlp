"""Pruebas unitarias e integración del Agente v2 (memoria, referencias, grounding, render, triaje v2, chat HITL y lote)."""
from __future__ import annotations

import sqlite3

from api.agent.context import SessionContext, load_context, tick
from api.agent.llm import LLMError
from api.agent.references import resolve_ticket_reference
from api.agent.render import clean_triage_llm_reply
from api.config import settings
from api.db import connect, init_db
from tests.test_agent import FakeLLM, _create_ticket, ensure_model, use_fake_llm  # noqa: F401


def test_db_migration_is_idempotent_on_legacy_schema(tmp_path):
    db_file = tmp_path / 'legacy.db'
    conn = sqlite3.connect(db_file)
    conn.executescript(
        """
        CREATE TABLE agente_sesiones (
            id TEXT PRIMARY KEY,
            creada_en TEXT NOT NULL,
            actualizada_en TEXT NOT NULL
        );
        CREATE TABLE agente_ejecuciones (
            id INTEGER PRIMARY KEY,
            sesion_id TEXT NOT NULL,
            entrada TEXT NOT NULL,
            ruta_seleccionada TEXT NOT NULL,
            estado TEXT NOT NULL,
            modelo_llm TEXT NOT NULL,
            herramientas TEXT NOT NULL DEFAULT '[]',
            llamadas_herramientas INTEGER NOT NULL DEFAULT 0,
            max_llamadas INTEGER NOT NULL DEFAULT 4,
            propuesta TEXT,
            decision_humana TEXT,
            respuesta TEXT NOT NULL DEFAULT '',
            error TEXT,
            latencia_ms INTEGER NOT NULL DEFAULT 0,
            creado_en TEXT NOT NULL,
            actualizado_en TEXT NOT NULL
        );
        """
    )
    conn.commit()
    conn.close()

    init_db(db_file)
    init_db(db_file)  # segunda ejecución idempotente

    conn = connect(db_file)
    try:
        ses_cols = {r['name'] for r in conn.execute('PRAGMA table_info(agente_sesiones)').fetchall()}
        run_cols = {r['name'] for r in conn.execute('PRAGMA table_info(agente_ejecuciones)').fetchall()}
        assert 'contexto' in ses_cols
        assert {'subruta', 'decision_router', 'contexto_entrada', 'version_prompt', 'sugerencias'} <= run_cols
    finally:
        conn.close()


def test_short_ticket_other_year_asks_confirmation(tmp_path):
    db_file = tmp_path / 'years.db'
    init_db(db_file)
    conn = connect(db_file)
    try:
        conn.execute(
            "INSERT INTO tickets (id, codigo, cliente_nombre, mensaje, estado, creado_en, actualizado_en) "
            "VALUES (12, 'TK-2025-000012', 'Cliente Viejo', 'Consulta antigua', 'nuevo', '2025-01-01', '2025-01-01')"
        )
        conn.commit()
        ref = resolve_ticket_reference(conn, 'Analiza el ticket 12', SessionContext(), current_year=2026)
        assert ref.tipo == 'ambigua'
        assert ref.candidatos == ['TK-2025-000012']
        assert ref.sugerencias and 'TK-2025-000012' in ref.sugerencias[0]['label']
    finally:
        conn.close()


def test_focus_ttl_and_delete_focus_endpoint(client, auth, ensure_model, use_fake_llm):
    # TTL unit test
    ctx = SessionContext(ticket_foco={'codigo': 'TK-2026-000001', 'id': 1, 'desde_run': 1, 'turnos_sin_referencia': 0})
    tick(ctx, referenced=False, ttl=2)
    assert ctx.ticket_foco is not None and ctx.ticket_foco['turnos_sin_referencia'] == 1
    tick(ctx, referenced=True, ttl=2)
    assert ctx.ticket_foco['turnos_sin_referencia'] == 0
    tick(ctx, referenced=False, ttl=2)
    tick(ctx, referenced=False, ttl=2)
    assert ctx.ticket_foco is None

    # Caso 19: DELETE /sesiones/{id}/foco limpia foco y "asígnalo a Carla Romero" pide qué ticket
    ticket = _create_ticket(client, auth, 'Necesito una copia de mi factura de compra')
    use_fake_llm(FakeLLM(
        json_replies=[
            {'ruta': 'triaje_ticket', 'referencia_ticket': 'explicito', 'motivo': 'triaje'},
            {'ruta': 'ajustar_propuesta', 'referencia_ticket': 'foco', 'empleado_objetivo': 'Carla Romero', 'motivo': 'asignar'},
        ],
        text_replies=['Propuesta Finanzas.\nNOTA: [FIN-01] Reenviar factura.'],
    ))
    r1 = client.post('/admin/agente/mensaje', headers=auth, json={'mensaje': f"Analiza {ticket['codigo']}"})
    assert r1.status_code == 200
    sid = r1.json()['sesion_id']
    assert r1.json()['contexto']['ticket_foco']['codigo'] == ticket['codigo']

    del_resp = client.delete(f'/admin/agente/sesiones/{sid}/foco', headers=auth)
    assert del_resp.status_code == 200
    assert del_resp.json()['contexto']['ticket_foco'] is None
    assert client.delete('/admin/agente/sesiones/inexistente/foco', headers=auth).status_code == 404

    r2 = client.post('/admin/agente/mensaje', headers=auth, json={'sesion_id': sid, 'mensaje': 'asígnalo a Carla Romero'})
    assert r2.status_code == 200
    assert r2.json()['run']['estado'] == 'esperando_info'
    assert r2.json()['run']['llamadas_herramientas'] == 0


def test_chat_approval_and_rejection_with_canal_chat(client, auth, ensure_model, use_fake_llm):
    ticket = _create_ticket(client, auth, 'Necesito una copia de mi factura de compra')
    use_fake_llm(FakeLLM(
        json_replies=[{'ruta': 'triaje_ticket', 'referencia_ticket': 'explicito', 'motivo': 'triaje'}],
        text_replies=['Factura de compra corresponde a Finanzas.\nNOTA: [FIN-01] Reenviar factura.'],
    ))
    r1 = client.post('/admin/agente/mensaje', headers=auth, json={'mensaje': f"Analiza {ticket['codigo']}"})
    sid = r1.json()['sesion_id']
    assert r1.json()['run']['estado'] == 'esperando_aprobacion'

    # Aprobar por chat (Decisión abierta #2)
    r2 = client.post('/admin/agente/mensaje', headers=auth, json={'sesion_id': sid, 'mensaje': 'sí, apruébalo'})
    assert r2.status_code == 200
    body2 = r2.json()
    assert body2['run']['estado'] == 'aprobado'
    assert body2['run']['decision_humana']['canal'] == 'chat'
    assert body2['ticket']['estado'] == 'asignado'
    assert body2['contexto']['propuesta_pendiente_run'] is None

    # Rechazar por chat conserva ticket sin cambios y registra canal='chat'
    ticket2 = _create_ticket(client, auth, 'Necesito una copia de mi factura de compra')
    use_fake_llm(FakeLLM(
        json_replies=[{'ruta': 'triaje_ticket', 'referencia_ticket': 'explicito', 'motivo': 'triaje'}],
        text_replies=['Factura.\nNOTA: [FIN-01] Reenviar factura.'],
    ))
    r3 = client.post('/admin/agente/mensaje', headers=auth, json={'mensaje': f"Analiza {ticket2['codigo']}"})
    sid2 = r3.json()['sesion_id']
    r4 = client.post('/admin/agente/mensaje', headers=auth, json={'sesion_id': sid2, 'mensaje': 'recházalo'})
    assert r4.status_code == 200
    assert r4.json()['run']['estado'] == 'rechazado'
    assert r4.json()['run']['decision_humana']['canal'] == 'chat'
    assert len(r4.json()['sugerencias']) >= 2


def test_case_6_no_more_employees_and_case_21_approval_after_adjustment(client, auth, ensure_model, use_fake_llm):
    # Dejar solo 1 empleado activo en Ventas para probar Caso 6
    areas = client.get('/admin/areas', headers=auth).json()
    ventas = next(a for a in areas if a['nombre'] == 'Ventas')
    emps_ventas = client.get('/admin/empleados', headers=auth, params={'area_id': ventas['id']}).json()
    for e in emps_ventas[1:]:
        client.patch(f"/admin/empleados/{e['id']}", headers=auth, json={'activo': False})

    ticket = _create_ticket(client, auth, 'Quiero una cotización comercial para licencias de empresa')
    use_fake_llm(FakeLLM(
        json_replies=[
            {'ruta': 'triaje_ticket', 'referencia_ticket': 'explicito', 'area_objetivo': 'Ventas', 'motivo': 'dirigido'},
        ],
        text_replies=['Propuesta Ventas.\nNOTA: [VEN-01] Cotización comercial.'],
    ))
    r1 = client.post('/admin/agente/mensaje', headers=auth, json={'mensaje': f"Asigna {ticket['codigo']} a Ventas"})
    sid = r1.json()['sesion_id']
    assert r1.json()['run']['estado'] == 'esperando_aprobacion'

    # Caso 6: pedir otro empleado cuando solo queda 1 activo
    r2 = client.post('/admin/agente/mensaje', headers=auth, json={'sesion_id': sid, 'mensaje': 'otro empleado'})
    assert r2.status_code == 200
    assert r2.json()['run']['estado'] == 'esperando_info'
    assert 'No hay otro empleado activo' in r2.json()['run']['respuesta']
    assert any('otra área' in s['label'].lower() for s in r2.json()['sugerencias'])

    # Caso 21: ajuste en Soporte TI (3 empleados) -> aprobar -> actualiza ticket y resetea descartados
    ticket_ti = _create_ticket(client, auth, 'La aplicacion ha dejado de funcionar. muestra una pantalla oscura.')
    use_fake_llm(FakeLLM(
        json_replies=[
            {'ruta': 'triaje_ticket', 'referencia_ticket': 'explicito', 'motivo': 'triaje'},
            {'area': 'Soporte TI', 'justificacion': 'Fallo de aplicación.'},
        ],
        text_replies=['Fallo en la app corresponde a Soporte TI.\nNOTA: [TI-02] Revisar logs.'],
    ))
    t1 = client.post('/admin/agente/mensaje', headers=auth, json={'mensaje': f"Analiza {ticket_ti['codigo']}"})
    sid_ti = t1.json()['sesion_id']
    emp1_id = t1.json()['run']['propuesta']['empleado_id']

    t2 = client.post('/admin/agente/mensaje', headers=auth, json={'sesion_id': sid_ti, 'mensaje': 'propón otro empleado'})
    assert t2.status_code == 200
    run2 = t2.json()['run']
    assert run2['subruta'] == 'ajustar_propuesta'
    assert run2['estado'] == 'esperando_aprobacion'
    emp2_id = run2['propuesta']['empleado_id']
    assert emp2_id != emp1_id

    # El run 1 pasó a rechazado con accion='reemplazada'
    prev = client.get(f"/admin/agente/ejecuciones/{t1.json()['run']['id']}", headers=auth).json()
    assert prev['estado'] == 'rechazado'
    assert prev['decision_humana']['accion'] == 'reemplazada'
    assert prev['decision_humana']['por_run'] == run2['id']

    dec = client.post(f"/admin/agente/ejecuciones/{run2['id']}/decision", headers=auth, json={'accion': 'aprobar'})
    assert dec.status_code == 200
    assert dec.json()['ticket']['empleado_id'] == emp2_id
    assert any(e['actor'] == 'agente_aprobado' for e in dec.json()['ticket']['eventos'])
    conn = connect()
    try:
        assert load_context(conn, sid_ti).empleados_descartados == []
    finally:
        conn.close()


def test_case_12_inline_nota_and_case_17_truncation_and_case_18_area_correction_note(
    client, auth, ensure_model, use_fake_llm
):
    # Caso 12: NOTA en una sola línea
    body, nota = clean_triage_llm_reply(
        'Resumen: Corresponde a Soporte TI según guía. NOTA: [TI-02] Revisar logs de la app',
        area_nombre='Soporte TI',
        empleado_nombre='Diego Rojas',
        guia_codigo='TI-02',
        guia_titulo='Errores técnicos',
    )
    assert nota == '[TI-02] Revisar logs de la app'
    assert 'NOTA:' not in body and not body.startswith('Resumen:')

    # Caso 17: done_reason='length' cierra en última frase completa y marca truncado=True
    ticket = _create_ticket(client, auth, 'Necesito una copia de mi factura de compra')
    use_fake_llm(FakeLLM(
        json_replies=[{'ruta': 'triaje_ticket', 'referencia_ticket': 'explicito', 'motivo': 'triaje'}],
        text_replies=['La solicitud trata de facturación. Se recomienda revisar el comprobante y cortad'],
        done_reason='length',
    ))
    r_trunc = client.post('/admin/agente/mensaje', headers=auth, json={'mensaje': f"Analiza {ticket['codigo']}"})
    assert r_trunc.status_code == 200
    run_t = r_trunc.json()['run']
    assert run_t['contexto_entrada'].get('truncado') is True
    assert 'cortad' not in run_t['respuesta']

    # Caso 18 (H15): corregir Marketing -> Logística sin editar nota regenera nota con guía LOG-0x
    tk_log = _create_ticket(client, auth, 'No me llego mi producto, figura en camino, pero nunca avanza.')
    use_fake_llm(FakeLLM(
        json_replies=[
            {'ruta': 'triaje_ticket', 'referencia_ticket': 'explicito', 'area_objetivo': 'Marketing', 'motivo': 'test'},
        ],
        text_replies=['Propuesta Marketing.\nNOTA: [MKT-01] Revisar cupón.'],
    ))
    r_mkt = client.post('/admin/agente/mensaje', headers=auth, json={'mensaje': f"Asigna {tk_log['codigo']} a Marketing"})
    run_mkt_id = r_mkt.json()['run']['id']
    areas = client.get('/admin/areas', headers=auth).json()
    log_area = next(a for a in areas if a['nombre'] == 'Logística')
    emp_log = client.get('/admin/empleados', headers=auth, params={'area_id': log_area['id']}).json()[0]

    dec = client.post(
        f'/admin/agente/ejecuciones/{run_mkt_id}/decision',
        headers=auth,
        json={'accion': 'corregir', 'area_id': log_area['id'], 'empleado_id': emp_log['id']},
    )
    assert dec.status_code == 200
    new_note = dec.json()['run']['decision_humana']['nota']
    assert 'LOG-' in new_note and 'MKT-01' not in new_note


def test_case_13_14_second_opinion_and_disable_flag(client, auth, ensure_model, use_fake_llm, monkeypatch):
    # Verifica que v4 ya clasifica correctamente "No puedo registrarme en la aplicacion" como Soporte TI
    pred_v4 = client.post('/predict', headers=auth, json={'text': 'No puedo registrarme en la aplicacion'}).json()
    assert pred_v4['requires_clarification'] is False
    assert pred_v4['label'] == 'Soporte TI'

    # Caso 14 con AGENT_SECOND_OPINION=1: ML sin términos conocidos (OOV) -> LLM propone Atención al Cliente
    tk = _create_ticket(client, auth, 'zzzfoo123 qqqbar456')
    use_fake_llm(FakeLLM(
        json_replies=[
            {'ruta': 'triaje_ticket', 'referencia_ticket': 'explicito', 'motivo': 'triaje'},
            {'area': 'Atención al Cliente', 'justificacion': 'El cliente solicita atención personalizada.'},
        ],
        text_replies=['Se deriva a Atención al Cliente.\nNOTA: [ATC-01] Atender consulta.'],
    ))
    r1 = client.post('/admin/agente/mensaje', headers=auth, json={'mensaje': f"Analiza {tk['codigo']}"})
    assert r1.status_code == 200
    prop = r1.json()['run']['propuesta']
    assert prop['area_nombre'] == 'Atención al Cliente'
    assert prop['origen_area'] == 'llm'
    assert prop['alertas']

    # Con AGENT_SECOND_OPINION=0: vuelve a aclaración (comportamiento v1)
    monkeypatch.setattr(settings, 'agent_second_opinion', False)
    use_fake_llm(FakeLLM(
        json_replies=[{'ruta': 'triaje_ticket', 'referencia_ticket': 'explicito', 'motivo': 'triaje'}],
    ))
    r2 = client.post('/admin/agente/mensaje', headers=auth, json={'mensaje': f"Analiza {tk['codigo']}"})
    assert r2.status_code == 200
    assert r2.json()['run']['estado'] == 'esperando_info'
    assert r2.json()['run']['propuesta'] is None


def test_case_16_ollama_down_prerouter_and_operational_templates_still_work(client, auth, ensure_model, use_fake_llm):
    # Ollama completamente caído: pre-router igual resuelve saludos y fuera de alcance
    use_fake_llm(FakeLLM(json_replies=[LLMError('No se pudo conectar con Ollama.')]))
    r_oos = client.post('/admin/agente/mensaje', headers=auth, json={'mensaje': 'Escribe código en Python'})
    assert r_oos.status_code == 200 and r_oos.json()['run']['estado'] == 'fuera_de_alcance'

    r_hi = client.post('/admin/agente/mensaje', headers=auth, json={'mensaje': 'Hola'})
    assert r_hi.status_code == 200 and r_hi.json()['run']['estado'] == 'completado'

    # Si Ollama falla en la frase de interpretación operativa, la tabla determinista igual se devuelve
    use_fake_llm(FakeLLM(
        json_replies=[{'ruta': 'consulta_operativa', 'tipo_consulta': 'carga_areas', 'motivo': 'carga'}],
        text_replies=[LLMError('Timeout en Ollama.')],
    ))
    r_ops = client.post('/admin/agente/mensaje', headers=auth, json={'mensaje': 'Muéstrame la carga por área'})
    assert r_ops.status_code == 200
    assert r_ops.json()['run']['estado'] == 'completado'
    assert '| Área |' in r_ops.json()['run']['respuesta']


def test_grounding_employee_area_mismatch_and_multiple_manual_review_chips(client, auth, ensure_model, use_fake_llm):
    # Mismatch: Camila Torres (Finanzas) + Logística -> aclaración con 2 sugerencias
    tk = _create_ticket(client, auth, 'Necesito una copia de mi factura de compra')
    use_fake_llm(FakeLLM(
        json_replies=[{
            'ruta': 'triaje_ticket',
            'referencia_ticket': 'explicito',
            'area_objetivo': 'Logística',
            'empleado_objetivo': 'Camila Torres',
            'motivo': 'mismatch',
        }],
    ))
    r = client.post(
        '/admin/agente/mensaje',
        headers=auth,
        json={'mensaje': f"Asigna {tk['codigo']} a Logística con Camila Torres"},
    )
    assert r.status_code == 200
    assert r.json()['run']['estado'] == 'esperando_info'
    assert len(r.json()['sugerencias']) == 2

    # Caso 8 con 2 tickets en revisión manual -> aclaración con chips
    _create_ticket(client, auth, 'Hola')
    _create_ticket(client, auth, 'Ayuda')
    r_rev = client.post(
        '/admin/agente/mensaje',
        headers=auth,
        json={'mensaje': 'Puedes asignar el ticket en revision manual.'},
    )
    assert r_rev.status_code == 200
    assert r_rev.json()['run']['estado'] == 'esperando_info'
    assert len(r_rev.json()['sugerencias']) == 2


def test_phase_7_batch_triage_creates_independent_proposals(client, auth, ensure_model, use_fake_llm):
    _create_ticket(client, auth, 'Necesito una copia de mi factura de compra')
    _create_ticket(client, auth, 'La aplicacion ha dejado de funcionar. muestra una pantalla oscura.')
    _create_ticket(client, auth, 'Mi paquete todavía no llegó')

    use_fake_llm(FakeLLM())  # 0 llamadas LLM en lote
    resp = client.post(
        '/admin/agente/mensaje',
        headers=auth,
        json={'mensaje': 'Propón asignaciones para los tickets nuevos'},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body['run']['subruta'] == 'triaje_lote'
    lote_runs = body['lote_runs']
    assert len(lote_runs) == 3
    assert all(r['estado'] == 'esperando_aprobacion' for r in lote_runs)

    # Aprobar uno no altera los otros dos
    r0, r1, r2 = lote_runs[0]['id'], lote_runs[1]['id'], lote_runs[2]['id']
    dec = client.post(f'/admin/agente/ejecuciones/{r0}/decision', headers=auth, json={'accion': 'aprobar'})
    assert dec.status_code == 200 and dec.json()['run']['estado'] == 'aprobado'
    assert client.get(f'/admin/agente/ejecuciones/{r1}', headers=auth).json()['estado'] == 'esperando_aprobacion'
    assert client.get(f'/admin/agente/ejecuciones/{r2}', headers=auth).json()['estado'] == 'esperando_aprobacion'
