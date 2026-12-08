"""Pruebas automatizadas del Agente IA de Triaje y Asignación (`/admin/agente`).

Cubre las herramientas (Patrón 1), cliente Ollama, orquestador (Patrón 7 + Patrón 9),
validación, seguridad, límites y los escenarios obligatorios de la matriz §7.
"""
from __future__ import annotations

import io
import json
import urllib.error
from typing import Any

import joblib
import pytest

from api.agent.llm import LLMError, OllamaClient
from api.agent.tools import ToolRunner, buscar_guia_area, consultar_resumen_operativo
from api.config import settings
from api.db import connect, init_db
from api.main import app
from api.model import load_model
from api.routers.agent import get_llm_client
from src.models.train import build_pipeline


class FakeLLM:
    """LLM determinístico para pruebas reproducibles sin depender de Ollama en red."""

    def __init__(
        self,
        json_replies: list[Any] | None = None,
        text_replies: list[Any] | None = None,
        done_reason: str = 'stop',
    ) -> None:
        self.model_name = 'qwen2.5:3b-fake'
        self._json_replies = list(json_replies or [])
        self._text_replies = list(text_replies or [])
        self.json_calls: list[list[dict[str, str]]] = []
        self.text_calls: list[list[dict[str, str]]] = []
        self._done_reason = done_reason
        self.last_done_reason: str | None = done_reason

    def check_health(self) -> dict[str, Any]:
        return {
            'disponible': True,
            'url': 'http://127.0.0.1:11434',
            'modelo_configurado': self.model_name,
            'modelo_instalado': True,
            'modelos_disponibles': [self.model_name],
            'error': None,
        }

    def chat_json(
        self,
        messages: list[dict[str, str]],
        schema: dict[str, Any],
        max_tokens: int = 160,
    ) -> dict[str, Any]:
        self.json_calls.append(messages)
        if not self._json_replies:
            if 'justificacion' in (schema.get('properties') or {}):
                return {'area': 'Finanzas', 'justificacion': 'Segunda opinión simulada.'}
            raise AssertionError('FakeLLM no tiene más respuestas JSON configuradas.')
        item = self._json_replies.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    def chat_text(self, messages: list[dict[str, str]], max_tokens: int = 240) -> str:
        self.text_calls.append(messages)
        self.last_done_reason = self._done_reason
        if not self._text_replies:
            return 'Resumen generado.\nNOTA: [FIN-01] Revisar comprobante y datos fiscales.'
        item = self._text_replies.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


@pytest.fixture
def ensure_model(tmp_path, monkeypatch):
    """Garantiza un pipeline NLP real de scikit-learn aunque no existan artefactos v3 locales."""
    monkeypatch.setattr(settings, 'agent_fail_classifier', False)
    if settings.model_path.is_file():
        yield settings.model_path
        return

    model_dir = tmp_path / 'mini_model'
    model_dir.mkdir(parents=True, exist_ok=True)
    texts = [
        'No me llegó la factura de mi última compra y necesito el comprobante fiscal',
        'Me cobraron dos veces en mi tarjeta y solicito reembolso del cobro duplicado',
        'No puedo iniciar sesión en la aplicación porque mi cuenta está bloqueada',
        'La aplicación se cierra con un error técnico cada vez que intento abrirla',
        'Mi paquete todavía no llegó y necesito rastreo del envío y despacho',
        'El pedido tiene demora de entrega y el paquete llegó incompleto',
        'Quiero una cotización comercial para contratar licencias de empresa',
        'Deseo cambiar mi suscripción al plan anual y renovar el servicio',
        'No puedo aplicar mi cupón de descuento promocional en la campaña vigente',
        'Consulto por los beneficios de la promoción y código de descuento',
        'Cuál es el horario de atención al cliente y el teléfono de sucursal',
        'Quiero hacer seguimiento de un reclamo general sobre el servicio',
    ]
    labels = [
        'Finanzas', 'Finanzas',
        'Soporte TI', 'Soporte TI',
        'Logística', 'Logística',
        'Ventas', 'Ventas',
        'Marketing', 'Marketing',
        'Atención al Cliente', 'Atención al Cliente',
    ]
    pipe = build_pipeline('stemming', 1)
    pipe.fit(texts, labels)
    model_file = model_dir / 'pipeline.joblib'
    joblib.dump(pipe, model_file)
    monkeypatch.setattr(settings, 'model_dir', model_dir)
    load_model.cache_clear()
    yield model_file
    load_model.cache_clear()


@pytest.fixture
def use_fake_llm():
    def _install(llm: FakeLLM) -> FakeLLM:
        app.dependency_overrides[get_llm_client] = lambda: llm
        return llm

    yield _install
    app.dependency_overrides.pop(get_llm_client, None)


def _create_ticket(client, auth, mensaje: str, nombre: str = 'María López') -> dict[str, Any]:
    resp = client.post('/public/tickets', json={'nombre': nombre, 'mensaje': mensaje})
    assert resp.status_code == 201
    code = resp.json()['codigo']
    items = client.get('/admin/tickets', headers=auth, params={'q': code}).json()['items']
    return client.get(f"/admin/tickets/{items[0]['id']}", headers=auth).json()


# --- Pruebas unitarias de herramientas y cliente Ollama -------------------

def test_tools_guides_and_runner_limits(tmp_path):
    db_file = tmp_path / 'tools.db'
    init_db(db_file)
    conn = connect(db_file)
    try:
        # Guías locales para las 6 áreas
        g_fin = buscar_guia_area('Finanzas', 'No me llegó la factura de compra')
        assert g_fin['ok'] and g_fin['resultado']['codigo'] == 'FIN-01'
        g_fin2 = buscar_guia_area('Finanzas', 'Me hicieron un cobro duplicado y quiero reembolso')
        assert g_fin2['ok'] and g_fin2['resultado']['codigo'] == 'FIN-02'
        g_ti = buscar_guia_area('Soporte TI', 'No puedo iniciar sesión con mi contraseña')
        assert g_ti['ok'] and g_ti['resultado']['codigo'] == 'TI-01'
        g_mkt = buscar_guia_area('Marketing', 'Mi cupón promocional no aplica')
        assert g_mkt['ok'] and g_mkt['resultado']['codigo'] == 'MKT-01'

        # ToolRunner: lista blanca, bloqueo de escritura y tope duro de llamadas
        runner = ToolRunner(conn, max_calls=2, allow_write=False)
        blocked_unknown = runner.run('herramienta_inventada')
        assert not blocked_unknown['ok'] and runner.calls == 0

        blocked_write = runner.run('aplicar_asignacion_ticket', ticket_id=1, area_id=1)
        assert not blocked_write['ok'] and 'aprobación humana' in blocked_write['error']
        assert runner.calls == 0

        r1 = runner.run('consultar_carga_area', area_nombre='Finanzas')
        assert r1['ok'] and r1['resultado']['empleados_activos'] == 2
        r2 = runner.run('buscar_guia_area', area_nombre='Finanzas', consulta='factura')
        assert r2['ok']
        assert runner.calls == 2

        # Tercer intento debe ser detenido por el tope duro 2/2
        r3 = runner.run('consultar_carga_area', area_nombre='Logística')
        assert not r3['ok'] and '2/2' in r3['error']
        assert runner.limit_reached is True
        assert runner.calls == 2

        ops = consultar_resumen_operativo(conn, 'carga_areas')
        assert ops['ok'] and len(ops['resultado']['areas']) == 6
    finally:
        conn.close()


def test_llm_client_health_json_retry_and_errors(monkeypatch):
    class _Resp:
        def __init__(self, payload: dict[str, Any]):
            self._raw = json.dumps(payload).encode('utf-8')

        def read(self) -> bytes:
            return self._raw

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    # 1. check_health exitoso
    monkeypatch.setattr(
        'urllib.request.urlopen',
        lambda req, timeout=3.0: _Resp({'models': [{'name': 'qwen2.5:3b'}]}),
    )
    ollama = OllamaClient(url='http://127.0.0.1:11434', model='qwen2.5:3b', timeout=10)
    health = ollama.check_health()
    assert health['disponible'] is True and health['modelo_instalado'] is True

    # 2. chat_json reintenta una vez cuando la primera salida no es JSON válido
    responses = iter([
        _Resp({'message': {'content': 'esto no es json'}}),
        _Resp({'message': {'content': '{"ruta": "fuera_de_alcance", "motivo": "receta"}'}}),
    ])
    monkeypatch.setattr('urllib.request.urlopen', lambda req, timeout=10: next(responses))
    parsed = ollama.chat_json([{'role': 'user', 'content': 'hola'}], schema={'type': 'object'})
    assert parsed['ruta'] == 'fuera_de_alcance'

    # 3. Error de red se traduce a LLMError con mensaje claro
    def _fail_url(req, timeout=10):
        raise urllib.error.URLError('connection refused')

    monkeypatch.setattr('urllib.request.urlopen', _fail_url)
    with pytest.raises(LLMError, match='No se pudo conectar'):
        ollama.chat_text([{'role': 'user', 'content': 'hola'}])

    # 4. HTTP error se traduce a LLMError
    def _fail_http(req, timeout=10):
        raise urllib.error.HTTPError(
            req.full_url, 404, 'Not Found', {}, io.BytesIO(b'{"error":"model not found"}')
        )

    monkeypatch.setattr('urllib.request.urlopen', _fail_http)
    with pytest.raises(LLMError, match='model not found'):
        ollama.chat_text([{'role': 'user', 'content': 'hola'}])


# --- Caso 1: Solicitud válida usando modelo 1er parcial + aprobación ------

def test_case_1_triage_existing_ticket_and_approve(client, auth, ensure_model, use_fake_llm):
    ticket = _create_ticket(client, auth, 'Necesito una copia de mi factura de compra')
    use_fake_llm(FakeLLM(
        json_replies=[{
            'ruta': 'triaje_ticket',
            'codigo_ticket': ticket['codigo'],
            'motivo': 'El operador solicita analizar y proponer asignación de un ticket existente.',
        }],
        text_replies=[(
            'El clasificador sugiere Finanzas y recomienda asignar a Camila Torres según la guía FIN-01.\n'
            'NOTA: [FIN-01] Validar datos fiscales y reenviar factura de compra al cliente.'
        )],
    ))

    resp = client.post(
        '/admin/agente/mensaje',
        headers=auth,
        json={'mensaje': f"Analiza y propone asignación para el ticket {ticket['codigo']}"},
    )
    assert resp.status_code == 200
    body = resp.json()
    run = body['run']
    assert run['ruta_seleccionada'] == 'triaje_ticket'
    assert run['estado'] == 'esperando_aprobacion'
    assert run['llamadas_herramientas'] == 5
    assert [t['nombre'] for t in run['herramientas']] == [
        'obtener_ticket',
        'clasificar_solicitud',
        'puntuar_areas_lexico',
        'consultar_carga_area',
        'buscar_guia_area',
    ]
    prop = run['propuesta']
    assert prop['codigo'] == ticket['codigo']
    assert prop['etiqueta_predicha'] == 'Finanzas'
    assert prop['guia_codigo'] == 'FIN-01'
    assert prop['empleado_id'] is not None

    # Antes de aprobar, el ticket aún no fue asignado a ningún empleado
    before = client.get(f"/admin/tickets/{ticket['id']}", headers=auth).json()
    assert before['empleado_id'] is None

    # Aprobar propuesta (Human in the loop)
    dec = client.post(
        f"/admin/agente/ejecuciones/{run['id']}/decision",
        headers=auth,
        json={'accion': 'aprobar'},
    )
    assert dec.status_code == 200
    dec_body = dec.json()
    assert dec_body['run']['estado'] == 'aprobado'
    assert dec_body['run']['herramientas'][-1]['nombre'] == 'aplicar_asignacion_ticket'
    updated_ticket = dec_body['ticket']
    assert updated_ticket['estado'] == 'asignado'
    assert updated_ticket['area_nombre'] == 'Finanzas'
    assert updated_ticket['empleado_id'] == prop['empleado_id']
    assert any(e['actor'] == 'agente_aprobado' and e['tipo'] == 'asignacion' for e in updated_ticket['eventos'])
    assert any(e['actor'] == 'agente_aprobado' and e['tipo'] == 'nota' for e in updated_ticket['eventos'])


# --- Caso 2A: Ruta distinta (consulta operativa sin invocar ML) -----------

def test_case_2a_operational_query_does_not_call_classifier(client, auth, ensure_model, use_fake_llm):
    _create_ticket(client, auth, 'Hola')  # entra a revision_manual
    _create_ticket(client, auth, 'Mi paquete todavía no llegó')
    use_fake_llm(FakeLLM(
        json_replies=[{
            'ruta': 'consulta_operativa',
            'tipo_consulta': 'revision_manual',
            'motivo': 'Consulta operativa sobre tickets en revisión manual y carga.',
        }],
        text_replies=['Hay 1 ticket en revisión manual y 1 ticket abierto asignado a Logística.'],
    ))

    resp = client.post(
        '/admin/agente/mensaje',
        headers=auth,
        json={'mensaje': 'Muéstrame los tickets en revisión manual y la carga actual por área'},
    )
    assert resp.status_code == 200
    run = resp.json()['run']
    assert run['ruta_seleccionada'] == 'consulta_operativa'
    assert run['estado'] == 'completado'
    assert run['llamadas_herramientas'] == 1
    assert [t['nombre'] for t in run['herramientas']] == ['consultar_resumen_operativo']
    assert run['herramientas'][0]['resultado']['total_revision_manual'] == 1
    assert run['propuesta'] is None


# --- Caso 2B: Human in the loop — corrección humana -----------------------

def test_case_2b_human_in_the_loop_correction(client, auth, ensure_model, use_fake_llm):
    ticket = _create_ticket(client, auth, 'No me llegó la factura de mi última compra')
    use_fake_llm(FakeLLM(
        json_replies=[{'ruta': 'triaje_ticket', 'codigo_ticket': ticket['codigo'], 'motivo': 'triaje'}],
        text_replies=['Propuesta lista.\nNOTA: [FIN-01] Revisar factura.'],
    ))
    run_id = client.post(
        '/admin/agente/mensaje',
        headers=auth,
        json={'mensaje': f"Analiza {ticket['codigo']}"},
    ).json()['run']['id']

    areas = client.get('/admin/areas', headers=auth).json()
    ventas = next(a for a in areas if a['nombre'] == 'Ventas')
    emp_ventas = client.get('/admin/empleados', headers=auth, params={'area_id': ventas['id']}).json()[0]

    dec = client.post(
        f'/admin/agente/ejecuciones/{run_id}/decision',
        headers=auth,
        json={
            'accion': 'corregir',
            'area_id': ventas['id'],
            'empleado_id': emp_ventas['id'],
            'nota': 'Corregido manualmente a Ventas por consulta de renovación.',
        },
    )
    assert dec.status_code == 200
    body = dec.json()
    assert body['run']['estado'] == 'corregido'
    assert body['ticket']['area_nombre'] == 'Ventas'
    assert body['ticket']['empleado_id'] == emp_ventas['id']
    assert body['ticket']['corregido'] is True


# --- Caso 2C: Human in the loop — rechazo humano --------------------------

def test_case_2c_human_in_the_loop_rejection_leaves_ticket_unchanged(client, auth, ensure_model, use_fake_llm):
    ticket = _create_ticket(client, auth, 'No me llegó la factura de mi última compra')
    use_fake_llm(FakeLLM(
        json_replies=[{'ruta': 'triaje_ticket', 'codigo_ticket': ticket['codigo'], 'motivo': 'triaje'}],
        text_replies=['Propuesta lista.\nNOTA: [FIN-01] Revisar factura.'],
    ))
    run_id = client.post(
        '/admin/agente/mensaje',
        headers=auth,
        json={'mensaje': f"Analiza {ticket['codigo']}"},
    ).json()['run']['id']

    dec = client.post(
        f'/admin/agente/ejecuciones/{run_id}/decision',
        headers=auth,
        json={'accion': 'rechazar', 'nota': 'Se atenderá más tarde'},
    )
    assert dec.status_code == 200
    body = dec.json()
    assert body['run']['estado'] == 'rechazado'
    assert all(t['nombre'] != 'aplicar_asignacion_ticket' for t in body['run']['herramientas'])
    after = client.get(f"/admin/tickets/{ticket['id']}", headers=auth).json()
    assert after['estado'] == ticket['estado']
    assert after['area_id'] == ticket['area_id']
    assert after['empleado_id'] is None


# --- Caso 3: Solicitud incompleta (pedir información + 2do turno) ---------

def test_case_3_incomplete_request_and_followup_turn(client, auth, ensure_model, use_fake_llm):
    ticket = _create_ticket(client, auth, 'No puedo iniciar sesión en la aplicación')
    use_fake_llm(FakeLLM(
        json_replies=[
            {
                'ruta': 'pedir_informacion',
                'pregunta_aclaracion': '¿Cuál es el código del ticket (TK-...) o el mensaje del cliente?',
                'motivo': 'Falta código de ticket o mensaje concreto.',
            },
            {
                'ruta': 'triaje_ticket',
                'codigo_ticket': ticket['codigo'],
                'motivo': 'El operador entregó el código faltante en el segundo turno.',
            },
        ],
        text_replies=['Área sugerida Soporte TI con guía TI-01.\nNOTA: [TI-01] Restablecer acceso.'],
    ))

    t1 = client.post(
        '/admin/agente/mensaje',
        headers=auth,
        json={'mensaje': 'Asigna el ticket pendiente'},
    )
    assert t1.status_code == 200
    body1 = t1.json()
    assert body1['run']['ruta_seleccionada'] == 'pedir_informacion'
    assert body1['run']['estado'] == 'esperando_info'
    assert body1['run']['llamadas_herramientas'] == 0

    t2 = client.post(
        '/admin/agente/mensaje',
        headers=auth,
        json={'sesion_id': body1['sesion_id'], 'mensaje': f"Es el ticket {ticket['codigo']}"},
    )
    assert t2.status_code == 200
    body2 = t2.json()
    assert body2['run']['ruta_seleccionada'] == 'triaje_ticket'
    assert body2['run']['estado'] == 'esperando_aprobacion'
    assert body2['run']['propuesta']['etiqueta_predicha'] == 'Soporte TI'
    assert len(body2['mensajes']) == 4

    # También comprobar el caso de saludo / texto insuficiente en clasificador
    use_fake_llm(FakeLLM(
        json_replies=[{'ruta': 'triaje_ticket', 'texto_a_clasificar': 'Hola', 'motivo': 'texto libre'}],
    ))
    t3 = client.post(
        '/admin/agente/mensaje',
        headers=auth,
        json={'mensaje': 'Clasifica esto: Hola'},
    )
    assert t3.status_code == 200
    assert t3.json()['run']['estado'] == 'esperando_info'
    assert t3.json()['run']['herramientas'][0]['nombre'] == 'clasificar_solicitud'
    assert t3.json()['run']['herramientas'][0]['resultado']['requires_clarification'] is True


# --- Caso 4: Solicitud fuera de alcance -----------------------------------

def test_case_4_out_of_scope_executes_zero_tools(client, auth, ensure_model, use_fake_llm):
    use_fake_llm(FakeLLM(
        json_replies=[{'ruta': 'fuera_de_alcance', 'motivo': 'Receta de cocina ajena al dominio.'}],
    ))
    resp = client.post(
        '/admin/agente/mensaje',
        headers=auth,
        json={'mensaje': 'Dame una receta de lasaña boloñesa'},
    )
    assert resp.status_code == 200
    run = resp.json()['run']
    assert run['ruta_seleccionada'] == 'fuera_de_alcance'
    assert run['estado'] == 'fuera_de_alcance'
    assert run['llamadas_herramientas'] == 0
    assert run['herramientas'] == []
    assert 'fuera del alcance' in run['respuesta'].lower()


# --- Caso 5: Fallo del servicio de predicción con respuesta clara ---------

def test_case_5_classifier_failure_reports_clear_error(client, auth, tmp_path, monkeypatch, ensure_model, use_fake_llm):
    ticket = _create_ticket(client, auth, 'Mi paquete todavía no llegó')

    # Variante A: MODEL_DIR apuntando a ruta inexistente
    monkeypatch.setattr(settings, 'model_dir', tmp_path / 'modelo_inexistente')
    load_model.cache_clear()
    use_fake_llm(FakeLLM(
        json_replies=[{'ruta': 'triaje_ticket', 'codigo_ticket': ticket['codigo'], 'motivo': 'triaje'}],
    ))
    r1 = client.post(
        '/admin/agente/mensaje',
        headers=auth,
        json={'mensaje': f"Analiza el ticket {ticket['codigo']}"},
    )
    assert r1.status_code == 200
    run1 = r1.json()['run']
    assert run1['estado'] == 'error_modelo'
    assert run1['propuesta'] is None
    assert run1['error'] and 'Servicio de predicción no disponible' in run1['error']
    assert [t['nombre'] for t in run1['herramientas']] == ['obtener_ticket', 'clasificar_solicitud']
    assert run1['herramientas'][0]['ok'] is True
    assert run1['herramientas'][1]['ok'] is False
    assert '/admin/tickets' in run1['respuesta']

    # Variante B: AGENT_FAIL_CLASSIFIER=1
    monkeypatch.setattr(settings, 'agent_fail_classifier', True)
    use_fake_llm(FakeLLM(
        json_replies=[{'ruta': 'triaje_ticket', 'codigo_ticket': ticket['codigo'], 'motivo': 'triaje'}],
    ))
    r2 = client.post(
        '/admin/agente/mensaje',
        headers=auth,
        json={'mensaje': f"Analiza el ticket {ticket['codigo']}"},
    )
    assert r2.status_code == 200
    assert r2.json()['run']['estado'] == 'error_modelo'
    assert 'fallo simulado' in r2.json()['run']['error'].lower()


# --- Caso 6: Seguridad, conflictos, health, historial y error LLM ---------

def test_case_6_security_conflicts_history_and_llm_error(client, auth, ensure_model, use_fake_llm):
    # (a) Sin token admin -> 401
    assert client.get('/admin/agente/health').status_code == 401
    assert client.post('/admin/agente/mensaje', json={'mensaje': 'hola'}).status_code == 401
    assert client.get('/admin/agente/ejecuciones').status_code == 401

    # Health con auth
    use_fake_llm(FakeLLM())
    health = client.get('/admin/agente/health', headers=auth)
    assert health.status_code == 200
    h = health.json()
    assert h['ollama']['disponible'] is True
    assert h['clasificador_disponible'] is True
    assert h['limites']['max_tool_calls'] == settings.agent_max_tool_calls

    # Validación Pydantic 422
    assert client.post('/admin/agente/mensaje', headers=auth, json={'mensaje': '   '}).status_code == 422
    assert client.post('/admin/agente/mensaje', headers=auth, json={'mensaje': '!!!'}).status_code == 422

    # (b) Aprobar dos veces el mismo run_id -> 409 Conflict
    ticket = _create_ticket(client, auth, 'No me llegó la factura de mi última compra')
    use_fake_llm(FakeLLM(
        json_replies=[{'ruta': 'triaje_ticket', 'codigo_ticket': ticket['codigo'], 'motivo': 'triaje'}],
        text_replies=['Propuesta lista.\nNOTA: [FIN-01] Revisar factura.'],
    ))
    resp = client.post('/admin/agente/mensaje', headers=auth, json={'mensaje': f"Analiza {ticket['codigo']}"})
    sesion_id = resp.json()['sesion_id']
    run_id = resp.json()['run']['id']
    assert client.post(
        f'/admin/agente/ejecuciones/{run_id}/decision',
        headers=auth,
        json={'accion': 'aprobar'},
    ).status_code == 200
    assert client.post(
        f'/admin/agente/ejecuciones/{run_id}/decision',
        headers=auth,
        json={'accion': 'aprobar'},
    ).status_code == 409

    # Historial y detalle de sesión / ejecución
    runs = client.get('/admin/agente/ejecuciones', headers=auth, params={'sesion_id': sesion_id}).json()['items']
    assert len(runs) == 1 and runs[0]['id'] == run_id
    detail = client.get(f'/admin/agente/ejecuciones/{run_id}', headers=auth).json()
    assert detail['estado'] == 'aprobado'
    session_detail = client.get(f'/admin/agente/sesiones/{sesion_id}', headers=auth).json()
    assert session_detail['sesion_id'] == sesion_id and len(session_detail['mensajes']) == 3
    assert client.get('/admin/agente/ejecuciones/99999', headers=auth).status_code == 404
    assert client.get('/admin/agente/sesiones/no-existe', headers=auth).status_code == 404

    # (c) Error de Ollama se registra estructurado como error_llm
    use_fake_llm(FakeLLM(json_replies=[LLMError('No se pudo conectar con Ollama.')]))
    err_resp = client.post('/admin/agente/mensaje', headers=auth, json={'mensaje': 'Analiza un ticket'})
    assert err_resp.status_code == 200
    assert err_resp.json()['run']['estado'] == 'error_llm'
    assert 'Ollama' in err_resp.json()['run']['error']

    # (d) Triaje de texto libre sin ticket -> completado sin pausa de escritura
    use_fake_llm(FakeLLM(
        json_replies=[{
            'ruta': 'triaje_ticket',
            'texto_a_clasificar': 'No me llegó la factura de mi compra',
            'motivo': 'Texto libre de cliente sin código.',
        }],
        text_replies=['Sugerencia Finanzas con guía FIN-01.\nNOTA: [FIN-01] Reenviar factura.'],
    ))
    free_resp = client.post(
        '/admin/agente/mensaje',
        headers=auth,
        json={'mensaje': 'Clasifica: No me llegó la factura de mi compra'},
    )
    assert free_resp.status_code == 200
    free_run = free_resp.json()['run']
    assert free_run['estado'] == 'completado'
    assert free_run['propuesta'] is None
    tool_names = [t['nombre'] for t in free_run['herramientas']]
    assert tool_names[:2] == ['clasificar_solicitud', 'puntuar_areas_lexico']
    assert tool_names[-2:] == ['consultar_carga_area', 'buscar_guia_area']

    # (e) Ticket cerrado entre propuesta y aprobación -> 409 Conflict sin corromper BD
    ticket2 = _create_ticket(client, auth, 'Mi paquete todavía no llegó')
    use_fake_llm(FakeLLM(
        json_replies=[{'ruta': 'triaje_ticket', 'codigo_ticket': ticket2['codigo'], 'motivo': 'triaje'}],
        text_replies=['Propuesta Logística.\nNOTA: [LOG-01] Revisar guía de envío.'],
    ))
    pending_run_id = client.post(
        '/admin/agente/mensaje',
        headers=auth,
        json={'mensaje': f"Analiza {ticket2['codigo']}"},
    ).json()['run']['id']
    assert client.patch(f"/admin/tickets/{ticket2['id']}", headers=auth, json={'estado': 'cerrado'}).status_code == 200
    conflict = client.post(
        f'/admin/agente/ejecuciones/{pending_run_id}/decision',
        headers=auth,
        json={'accion': 'aprobar'},
    )
    assert conflict.status_code == 409
    assert client.get(f'/admin/agente/ejecuciones/{pending_run_id}', headers=auth).json()['estado'] == 'esperando_aprobacion'


# --- Regresión de bugs reales detectados en pruebas con Ollama -----------

def test_directed_assignment_on_manual_review_ticket_and_approval(client, auth, ensure_model, use_fake_llm):
    # Ticket en revision_manual (el clasificador ML devuelve requires_clarification=True)
    ticket = _create_ticket(client, auth, 'Hola')
    assert ticket['estado'] == 'revision_manual'

    use_fake_llm(FakeLLM(
        json_replies=[{
            'ruta': 'triaje_ticket',
            'codigo_ticket': ticket['codigo'],
            'empleado_objetivo': 'Camila Torres',
            'motivo': 'Asignación dirigida por el operador.',
        }],
        text_replies=['Asignación dirigida a Finanzas (Camila Torres).\nNOTA: [FIN-01] Revisar solicitud manual.'],
    ))
    resp = client.post(
        '/admin/agente/mensaje',
        headers=auth,
        json={'mensaje': f"Asigna el ticket {ticket['codigo']} a Camila Torres"},
    )
    assert resp.status_code == 200
    run = resp.json()['run']
    assert run['estado'] == 'esperando_aprobacion'
    assert [t['nombre'] for t in run['herramientas']] == [
        'obtener_ticket',
        'clasificar_solicitud',
        'puntuar_areas_lexico',
        'consultar_carga_area',
        'buscar_guia_area',
    ]
    assert run['herramientas'][1]['resultado']['requires_clarification'] is True
    prop = run['propuesta']
    assert prop['etiqueta_predicha'] is None
    assert prop['area_nombre'] == 'Finanzas'
    assert prop['empleado_nombre'] == 'Camila Torres'

    # Aprobar actualiza el ticket y sale de revision_manual -> asignado
    dec = client.post(
        f"/admin/agente/ejecuciones/{run['id']}/decision",
        headers=auth,
        json={'accion': 'aprobar'},
    )
    assert dec.status_code == 200
    assert dec.json()['ticket']['estado'] == 'asignado'
    assert dec.json()['ticket']['area_nombre'] == 'Finanzas'
    assert dec.json()['ticket']['empleado_nombre'] == 'Camila Torres'


def test_no_hallucinated_code_and_no_session_poisoning(client, auth, ensure_model, use_fake_llm):
    ticket = _create_ticket(client, auth, 'Hola')
    fake = use_fake_llm(FakeLLM(
        json_replies=[
            # Turno 1: triaje de ticket en revision_manual sin destino -> esperando_info
            {'ruta': 'triaje_ticket', 'referencia_ticket': 'explicito', 'motivo': 'triaje'},
            # Turno 2 es interceptado por el pre-router (0 llamadas al LLM)
            # Turno 3: LLM alucina un código inexistente TK-2023-000001 en texto libre
            {
                'ruta': 'triaje_ticket',
                'referencia_ticket': 'ninguna',
                'codigo_ticket': 'TK-2023-000001',
                'texto_a_clasificar': 'Necesito una copia de mi factura de compra',
                'motivo': 'triaje',
            },
        ],
        text_replies=['Clasificado en Finanzas.\nNOTA: [FIN-01] Reenviar factura.'],
    ))

    r1 = client.post('/admin/agente/mensaje', headers=auth, json={'mensaje': f"Analiza {ticket['codigo']}"})
    assert r1.status_code == 200 and r1.json()['run']['estado'] == 'esperando_info'
    sid = r1.json()['sesion_id']

    r2 = client.post(
        '/admin/agente/mensaje',
        headers=auth,
        json={'sesion_id': sid, 'mensaje': 'Escribe un código en Python para ordenar una lista'},
    )
    assert r2.status_code == 200 and r2.json()['run']['estado'] == 'fuera_de_alcance'
    assert r2.json()['run']['llamadas_herramientas'] == 0
    # Pre-router resuelve Python sin invocar al LLM y conserva el foco de la sesión
    assert len(fake.json_calls) == 1
    assert r2.json()['contexto']['ticket_foco']['codigo'] == ticket['codigo']

    r3 = client.post(
        '/admin/agente/mensaje',
        headers=auth,
        json={'sesion_id': sid, 'mensaje': 'Clasifica: Necesito una copia de mi factura de compra'},
    )
    assert r3.status_code == 200
    assert '[Ticket precargado:' not in fake.json_calls[-1][-1]['content']
    run3 = r3.json()['run']
    assert run3['estado'] == 'completado'
    assert all(t['nombre'] != 'obtener_ticket' for t in run3['herramientas'])


def test_operational_employees_and_open_tickets_accent_insensitive(client, auth, ensure_model, use_fake_llm):
    _create_ticket(client, auth, 'Mi paquete todavía no llegó')
    use_fake_llm(FakeLLM(
        json_replies=[
            {
                'ruta': 'consulta_operativa',
                'tipo_consulta': 'empleados_area',
                'area_filtro': 'atencion al cliente',
                'motivo': 'listar empleados sin tilde',
            },
            {
                'ruta': 'consulta_operativa',
                'tipo_consulta': 'tickets_abiertos',
                'motivo': 'listar todos los tickets abiertos',
            },
        ],
        text_replies=[
            'Empleados en Atención al Cliente: Carla Romero, Luis Herrera y Natalia Flores.',
            'Hay 1 ticket abierto en el sistema.',
        ],
    ))

    r1 = client.post(
        '/admin/agente/mensaje',
        headers=auth,
        json={'mensaje': 'Lista los empleados de el area de atencion al cliente'},
    )
    assert r1.status_code == 200
    res1 = r1.json()['run']['herramientas'][0]['resultado']
    names = [e['nombre'] for e in res1['areas'][0]['empleados']]
    assert set(names) == {'Carla Romero', 'Luis Herrera', 'Natalia Flores'}

    r2 = client.post('/admin/agente/mensaje', headers=auth, json={'mensaje': 'Lista todos los tickets'})
    assert r2.status_code == 200
    res2 = r2.json()['run']['herramientas'][0]['resultado']
    assert res2['total_abiertos'] == 1 and len(res2['tickets']) == 1
