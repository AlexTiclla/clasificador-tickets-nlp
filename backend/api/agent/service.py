"""Orquestador v2 del Agente IA de Triaje y Asignación.

Combina 5 patrones agénticos:
- Patrón 7: Pre-router determinista + Router LLM v2 con contexto estructurado y grounding.
- Patrón 1: Tool use en lista blanca (`ToolRunner`, hasta 6 llamadas).
- Patrón 4: Prompt chaining (router → herramientas → segunda opinión LLM si ML duda → redacción breve).
- Patrón 9: Human in the loop (propuesta pausada, ajuste conversacional y aprobación por botón o chat).
- Patrones 5 + 8: Plan-and-Execute + Paralelización (`triaje_lote`).
"""
from __future__ import annotations

import json
import re
import sqlite3
import time
import uuid
from typing import Any

from fastapi import HTTPException
from pydantic import ValidationError

from api.agent.batch import execute_batch_triage
from api.agent.context import (
    SessionContext,
    clear_focus,
    compact_summary,
    load_context,
    public_context,
    save_context,
    set_focus,
    tick,
)
from api.agent.grounding import GroundedEntities, ground
from api.agent.llm import LLMClient, LLMError
from api.agent.prerouter import preroute
from api.agent.references import TicketReference, fold_text, resolve_ticket_reference
from api.agent.render import (
    AGENT_RESPONSE_FORMAT,
    build_default_note,
    clean_triage_llm_reply,
    render_operational,
    render_triage_markdown,
    trim_truncated_text,
)
from api.agent.schemas import AgentDecisionInput, AgentMessageInput, AgentProposal, RouterDecision
from api.agent.tools import VALID_AREAS, ToolRunner, buscar_guia_area
from api.config import settings
from api.db import now
from api.routers.admin import ticket_detail
from api.services.routing import RoutingError
from src.nlp.preprocessing import normalize

PROMPT_VERSION = 'router-v2.0'

OUT_OF_SCOPE_MESSAGE = (
    'Esta solicitud está fuera del alcance del agente. Solo puedo asistir en el **triaje**, '
    '**clasificación**, **consulta operativa** y **propuesta de asignación** de tickets de soporte '
    'para las seis áreas de la empresa: Soporte TI, Finanzas, Ventas, Marketing, '
    'Atención al Cliente y Logística.'
)

ROUTER_JSON_SCHEMA: dict[str, Any] = {
    'type': 'object',
    'properties': {
        'ruta': {
            'type': 'string',
            'enum': [
                'triaje_ticket',
                'ajustar_propuesta',
                'consulta_operativa',
                'pedir_informacion',
                'fuera_de_alcance',
            ],
        },
        'referencia_ticket': {
            'type': 'string',
            'enum': ['explicito', 'foco', 'ninguna'],
        },
        'accion': {
            'type': ['string', 'null'],
            'enum': ['proponer', 'otro_empleado', 'otra_area', 'cambiar_area', 'cambiar_empleado', None],
        },
        'texto_a_clasificar': {'type': ['string', 'null']},
        'area_objetivo': {'type': ['string', 'null']},
        'empleado_objetivo': {'type': ['string', 'null']},
        'tipo_consulta': {
            'type': ['string', 'null'],
            'enum': ['revision_manual', 'carga_areas', 'empleados_area', 'tickets_abiertos', 'estado_ticket', None],
        },
        'area_filtro': {'type': ['string', 'null']},
        'pregunta_aclaracion': {'type': ['string', 'null']},
        'motivo': {'type': 'string'},
    },
    'required': ['ruta', 'referencia_ticket', 'motivo'],
}

ROUTER_SYSTEM_PROMPT = (
    'Eres el enrutador v2 del Agente Copiloto de Triaje y Asignación de tickets de soporte al cliente.\n'
    'Clasifica el ÚLTIMO mensaje del operador en exactamente UNA ruta y devuelve un objeto JSON válido.\n'
    f'Áreas válidas de la empresa: {", ".join(VALID_AREAS)}.\n\n'
    'Rutas disponibles:\n'
    '1. "triaje_ticket": analizar, clasificar o proponer asignación para un ticket (explícito, número corto, '
    'en revisión manual, del último listado o del foco) o para un texto libre de cliente ("Clasifica: ...").\n'
    '2. "ajustar_propuesta": modificar una propuesta pendiente o re-proponer sobre el ticket en foco '
    '(pedir otro empleado, cambiar área o asignar a un empleado concreto).\n'
    '3. "consulta_operativa": consultar datos en SQLite SIN proponer asignación ni clasificar con ML.\n'
    '   Usa tipo_consulta en:\n'
    '   - "revision_manual": listar tickets en revisión manual y carga por área.\n'
    '   - "carga_areas": carga de tickets abiertos por área.\n'
    '   - "empleados_area": listar empleados de un área (pon el área en area_filtro) o de todas.\n'
    '   - "tickets_abiertos": listar tickets abiertos (opcional area_filtro).\n'
    '   - "estado_ticket": consultar estado actual de un ticket específico o del ticket en foco.\n'
    '4. "pedir_informacion": petición de soporte/triaje incompleta donde falta identificar el ticket o el texto del cliente.\n'
    '5. "fuera_de_alcance": cualquier tema ajeno a tickets, soporte, áreas o empleados '
    '(programación, recetas, clima, chistes, cultura general).\n\n'
    'Reglas críticas:\n'
    '- Deja `empleado_objetivo` en null SALVO que el operador escriba un nombre propio en el ÚLTIMO mensaje. '
    'NUNCA uses marcadores de posición ("Nombre del Empleado Asignado", "<empleado>") ni nombres de ejemplo ("Juan Pérez") ni genéricos ("un empleado").\n'
    '- Deja `area_objetivo` y `area_filtro` en null salvo que el operador mencione un área en el ÚLTIMO mensaje.\n'
    '- "asigna", "propón", "reasigna", "clasifica" = ACTUAR (`triaje_ticket` o `ajustar_propuesta`), NO `consulta_operativa`.\n'
    '- Usa `referencia_ticket: "foco"` cuando el operador se refiera al ticket en foco ("el ticket", "asígnalo", "su estado", "otro empleado"); '
    '"explicito" si indica un código, número corto, ordinal o "el ticket en revisión manual"; "ninguna" en otro caso.\n\n'
    'Ejemplos:\n'
    '- "Propone asignaciones para el ticket TK-2026-000012" -> '
    '{"ruta":"triaje_ticket","referencia_ticket":"explicito","accion":"proponer","empleado_objetivo":null,"area_objetivo":null,"motivo":"propuesta automática sin empleado específico"}\n'
    '- [Foco: TK-2026-000012] "asigna el ticket a Camila Torres" -> '
    '{"ruta":"ajustar_propuesta","referencia_ticket":"foco","accion":"cambiar_empleado","empleado_objetivo":"Camila Torres","motivo":"asignar foco a Camila Torres"}\n'
    '- [Foco: TK-2026-000012] "asigna el ticket a un empleado" -> '
    '{"ruta":"triaje_ticket","referencia_ticket":"foco","accion":"proponer","empleado_objetivo":null,"motivo":"proponer empleado de menor carga para el foco"}\n'
    '- [Foco: TK-2026-000019] "Propón asignación para otro empleado del área de soporte ti para el ticket" -> '
    '{"ruta":"ajustar_propuesta","referencia_ticket":"foco","accion":"otro_empleado","area_objetivo":"Soporte TI","empleado_objetivo":null,"motivo":"otro empleado en Soporte TI"}\n'
    '- "Puedes asignar el ticket en revision manual." -> '
    '{"ruta":"triaje_ticket","referencia_ticket":"explicito","accion":"proponer","motivo":"actuar sobre ticket en revisión manual"}\n'
    '- [Último listado: TK-2026-000023, TK-2026-000022] "analiza el primero" -> '
    '{"ruta":"triaje_ticket","referencia_ticket":"explicito","accion":"proponer","motivo":"analizar primer ticket del listado"}\n'
    '- "Lista los empleados de el area de atencion al cliente." -> '
    '{"ruta":"consulta_operativa","referencia_ticket":"ninguna","tipo_consulta":"empleados_area","area_filtro":"Atención al Cliente","motivo":"listar empleados del área"}\n'
    '- [Foco: TK-2026-000012] "¿y su estado?" -> '
    '{"ruta":"consulta_operativa","referencia_ticket":"foco","tipo_consulta":"estado_ticket","motivo":"consultar estado del ticket en foco"}\n'
    '- "Asigna el ticket pendiente" (sin foco) -> '
    '{"ruta":"pedir_informacion","referencia_ticket":"ninguna","pregunta_aclaracion":"Indícame el código TK-... del ticket que deseas asignar.","motivo":"falta código"}'
)


def _clean_free_text(message: str) -> str:
    cleaned = re.sub(
        r'^(?:clasifica(?:r)?|analiza(?:r)?|triaje(?:\s+de)?|asigna(?:r)?)\s*'
        r'(?:esto|este\s+mensaje|el\s+mensaje)?\s*[:\-]?\s*',
        '',
        message.strip(),
        flags=re.IGNORECASE,
    )
    return cleaned.strip()


def _parse_json_field(raw: Any, default: Any = None) -> Any:
    if raw is None:
        return default
    if isinstance(raw, (dict, list)):
        return raw
    try:
        return json.loads(raw)
    except (ValueError, TypeError):
        return default


def _serialize_run(row: sqlite3.Row) -> dict[str, Any]:
    data = dict(row)
    data['herramientas'] = _parse_json_field(data.get('herramientas'), [])
    data['propuesta'] = _parse_json_field(data.get('propuesta'), None)
    data['decision_humana'] = _parse_json_field(data.get('decision_humana'), None)
    data['decision_router'] = _parse_json_field(data.get('decision_router'), None)
    data['contexto_entrada'] = _parse_json_field(data.get('contexto_entrada'), None)
    data['sugerencias'] = _parse_json_field(data.get('sugerencias'), [])
    return data


def _session_messages(conn: sqlite3.Connection, sesion_id: str) -> list[dict[str, Any]]:
    rows = conn.execute(
        'SELECT id, sesion_id, rol, contenido, run_id, creado_en '
        'FROM agente_mensajes WHERE sesion_id = ? ORDER BY id ASC',
        (sesion_id,),
    ).fetchall()
    return [dict(r) for r in rows]


def _ensure_session(conn: sqlite3.Connection, sesion_id: str | None) -> str:
    stamp = now()
    if sesion_id:
        found = conn.execute('SELECT id FROM agente_sesiones WHERE id = ?', (sesion_id,)).fetchone()
        if found:
            conn.execute('UPDATE agente_sesiones SET actualizada_en = ? WHERE id = ?', (stamp, sesion_id))
            return sesion_id
        conn.execute(
            "INSERT INTO agente_sesiones (id, creada_en, actualizada_en, contexto) VALUES (?, ?, ?, '{}')",
            (sesion_id, stamp, stamp),
        )
        return sesion_id
    new_id = str(uuid.uuid4())
    conn.execute(
        "INSERT INTO agente_sesiones (id, creada_en, actualizada_en, contexto) VALUES (?, ?, ?, '{}')",
        (new_id, stamp, stamp),
    )
    return new_id


def _recent_user_history(conn: sqlite3.Connection, sesion_id: str, limit: int) -> list[dict[str, Any]]:
    """Solo mensajes del operador (sin turnos del agente) para evitar que el router copie nombres (H5)."""
    rows = conn.execute(
        "SELECT rol, contenido, run_id FROM agente_mensajes "
        "WHERE sesion_id = ? AND rol = 'usuario' ORDER BY id DESC LIMIT ?",
        (sesion_id, limit),
    ).fetchall()
    return [dict(r) for r in reversed(rows)]


def _persist_turn(
    conn: sqlite3.Connection,
    *,
    sesion_id: str,
    ctx: SessionContext,
    entrada: str,
    ruta: str,
    subruta: str | None = None,
    estado: str,
    modelo_llm: str,
    traces: list[dict[str, Any]],
    calls: int,
    max_calls: int,
    propuesta: dict[str, Any] | None,
    respuesta: str,
    error: str | None,
    started: float,
    decision_router: dict[str, Any] | None = None,
    contexto_entrada: dict[str, Any] | None = None,
    version_prompt: str = PROMPT_VERSION,
    sugerencias: list[dict[str, str]] | None = None,
    reemplazar_run_id: int | None = None,
    focus_ticket: dict[str, Any] | None = None,
    extra_fields: dict[str, Any] | None = None,
) -> dict[str, Any]:
    stamp = now()
    latencia_ms = max(0, int((time.perf_counter() - started) * 1000))
    sug_list = list(sugerencias or [])

    run_id = conn.execute(
        'INSERT INTO agente_ejecuciones ('
        'sesion_id, entrada, ruta_seleccionada, subruta, estado, modelo_llm, herramientas, '
        'llamadas_herramientas, max_llamadas, propuesta, decision_humana, respuesta, '
        'error, latencia_ms, creado_en, actualizado_en, decision_router, contexto_entrada, '
        'version_prompt, sugerencias'
        ') VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
        (
            sesion_id,
            entrada,
            ruta,
            subruta,
            estado,
            modelo_llm,
            json.dumps(traces, ensure_ascii=False),
            calls,
            max_calls,
            json.dumps(propuesta, ensure_ascii=False) if propuesta is not None else None,
            respuesta,
            error,
            latencia_ms,
            stamp,
            stamp,
            json.dumps(decision_router, ensure_ascii=False) if decision_router is not None else None,
            json.dumps(contexto_entrada, ensure_ascii=False) if contexto_entrada is not None else None,
            version_prompt,
            json.dumps(sug_list, ensure_ascii=False) if sug_list else None,
        ),
    ).lastrowid

    # Garantiza una sola propuesta viva por sesión al re-proponer
    if reemplazar_run_id is not None and reemplazar_run_id != run_id:
        replaced_decision = {
            'accion': 'reemplazada',
            'por_run': run_id,
            'resuelto_en': stamp,
        }
        conn.execute(
            "UPDATE agente_ejecuciones SET estado = 'rechazado', decision_humana = ?, actualizado_en = ? "
            "WHERE id = ? AND estado = 'esperando_aprobacion'",
            (json.dumps(replaced_decision, ensure_ascii=False), stamp, reemplazar_run_id),
        )

    if focus_ticket is not None:
        set_focus(ctx, focus_ticket, run_id=run_id)
    if estado == 'esperando_aprobacion' and propuesta is not None:
        ctx.propuesta_pendiente_run = run_id

    save_context(conn, sesion_id, ctx)

    conn.execute(
        'INSERT INTO agente_mensajes (sesion_id, rol, contenido, run_id, creado_en) VALUES (?, ?, ?, ?, ?)',
        (sesion_id, 'usuario', entrada, run_id, stamp),
    )
    conn.execute(
        'INSERT INTO agente_mensajes (sesion_id, rol, contenido, run_id, creado_en) VALUES (?, ?, ?, ?, ?)',
        (sesion_id, 'agente', respuesta, run_id, stamp),
    )
    conn.execute('UPDATE agente_sesiones SET actualizada_en = ? WHERE id = ?', (stamp, sesion_id))
    conn.commit()

    run = _serialize_run(conn.execute('SELECT * FROM agente_ejecuciones WHERE id = ?', (run_id,)).fetchone())
    out: dict[str, Any] = {
        'sesion_id': sesion_id,
        'run': run,
        'mensajes': _session_messages(conn, sesion_id),
        'contexto': public_context(ctx),
        'sugerencias': sug_list,
    }
    if extra_fields:
        out.update(extra_fields)
    return out


def _decide_route(
    llm: LLMClient,
    message: str,
    user_history: list[dict[str, Any]],
    context_block: str,
    preloaded_code: str | None,
) -> tuple[RouterDecision, dict[str, Any]]:
    messages: list[dict[str, str]] = [
        {'role': 'system', 'content': f'{ROUTER_SYSTEM_PROMPT}\n\n{context_block}'},
    ]
    for item in user_history:
        messages.append({'role': 'user', 'content': item['contenido']})
    user_content = message if not preloaded_code else f'[Ticket precargado: {preloaded_code}] {message}'
    messages.append({'role': 'user', 'content': user_content})

    raw = llm.chat_json(messages, schema=ROUTER_JSON_SCHEMA, max_tokens=200)
    try:
        return RouterDecision.model_validate(raw), raw
    except ValidationError as exc:
        raise LLMError(f'La decisión de enrutamiento del modelo no cumple el esquema esperado: {exc}') from exc


def _infer_operational_query_type(message: str, safe_code: str | None, llm_type: str | None) -> str:
    folded = fold_text(message)
    tokens = set(re.findall(r'[a-z0-9]+', folded))
    if llm_type:
        if llm_type == 'revision_manual' and 'revision' not in tokens and 'manual' not in tokens:
            if tokens & {'empleado', 'empleados', 'trabajador', 'trabajadores', 'personal', 'equipo'}:
                return 'empleados_area'
        if llm_type == 'carga_areas' and tokens & {'empleado', 'empleados', 'trabajador', 'trabajadores'}:
            if 'carga' not in tokens:
                return 'empleados_area'
        return llm_type
    if safe_code and ('estado' in tokens or 'como' in tokens or 'ticket' in tokens):
        return 'estado_ticket'
    if tokens & {'empleado', 'empleados', 'trabajador', 'trabajadores', 'personal', 'equipo'}:
        return 'empleados_area'
    if 'revision' in tokens or 'manual' in tokens:
        return 'revision_manual'
    if 'carga' in tokens:
        return 'carga_areas'
    if 'ticket' in tokens or 'tickets' in tokens:
        return 'tickets_abiertos'
    return 'revision_manual'


def _draft_operational_insight(llm: LLMClient, data: dict[str, Any]) -> tuple[str | None, bool]:
    """Solicita 1 frase breve de interpretación operativa (si Ollama falla, se omite sin romper la tabla)."""
    compact: dict[str, Any] = {'tipo': data.get('tipo')}
    if data.get('tipo') == 'revision_manual':
        compact['total_revision_manual'] = data.get('total_revision_manual', 0)
        compact['areas'] = [
            {'area': a['area_nombre'], 'abiertos': a['tickets_abiertos']}
            for a in (data.get('carga_por_area') or [])
        ]
    elif data.get('tipo') == 'carga_areas':
        compact['areas'] = [
            {'area': a['area_nombre'], 'abiertos': a['tickets_abiertos']}
            for a in (data.get('areas') or [])
        ]
    else:
        return None, False

    prompt = [
        {
            'role': 'system',
            'content': (
                f'Formato: {AGENT_RESPONSE_FORMAT} (negritas con **). '
                'Escribe EXACTAMENTE UNA frase breve en español (máximo 25 palabras) resumiendo el dato más '
                'relevante del JSON (por ejemplo, qué área concentra más tickets abiertos). '
                'No enumeres tablas ni inventes números.'
            ),
        },
        {'role': 'user', 'content': json.dumps(compact, ensure_ascii=False)},
    ]
    try:
        raw = llm.chat_text(prompt, max_tokens=80)
    except LLMError:
        return None, False
    truncated = getattr(llm, 'last_done_reason', None) == 'length'
    text = ' '.join((raw or '').splitlines()).strip()
    if truncated:
        text = trim_truncated_text(text)
    return (text or None), truncated


def _draft_triage_justification(
    llm: LLMClient,
    *,
    ticket: dict[str, Any] | None,
    clasificacion: dict[str, Any],
    area_nombre: str,
    origen_area: str,
    empleado: dict[str, Any] | None,
    guia: dict[str, Any] | None,
    alertas: list[str],
    llm_second_opinion: dict[str, Any] | None,
    asignacion_dirigida: bool,
) -> tuple[str, str, bool]:
    """Redacta 1-2 frases de interpretación + `NOTA:` con prompts separados (`dirigido` vs `automatico`)."""
    guia_codigo = guia['codigo'] if guia else 'SIN-GUIA'
    guia_titulo = guia['titulo'] if guia else 'Procedimiento estándar'
    guia_coinc = guia.get('coincidencia', 'alta') if guia else 'baja'
    empleado_nombre = empleado['nombre'] if empleado else None

    context = {
        'ticket': {'codigo': ticket['codigo'], 'cliente': ticket['cliente_nombre']} if ticket else None,
        'area_propuesta': area_nombre,
        'origen_area': origen_area,
        'empleado_sugerido': empleado_nombre,
        'clasificacion_ml': {
            'etiqueta': clasificacion.get('etiqueta'),
            'confianza_pct': round(clasificacion['confianza'] * 100, 1) if clasificacion.get('confianza') is not None else None,
            'requires_clarification': bool(clasificacion.get('requires_clarification')),
        },
        'segunda_opinion_llm': llm_second_opinion,
        'guia': {'codigo': guia_codigo, 'titulo': guia_titulo, 'coincidencia': guia_coinc} if guia else None,
        'alertas': alertas,
    }

    if asignacion_dirigida:
        sys_prompt = (
            f'Eres un copiloto administrativo de soporte. Formato: {AGENT_RESPONSE_FORMAT} (negritas con **).\n'
            'El operador indicó explícitamente el destino de asignación. Redacta en español usando ÚNICAMENTE el JSON:\n'
            '- Escribe 1 o 2 frases breves confirmando la propuesta dirigida sin usar el prefijo "Resumen:".\n'
            '- En una nueva línea al final escribe exactamente: '
            'NOTA: <nota interna <= 200 caracteres>.'
        )
    else:
        sys_prompt = (
            f'Eres un copiloto administrativo de soporte. Formato: {AGENT_RESPONSE_FORMAT} (negritas con **).\n'
            'Esta propuesta fue generada automáticamente a partir del clasificador ML y las señales del sistema '
            '(NUNCA digas que fue indicada por el operador). Redacta en español usando ÚNICAMENTE el JSON:\n'
            '- Escribe 1 o 2 frases breves justificando el área y empleado propuestos, sin usar el prefijo "Resumen:".\n'
            '- Si `guia.coincidencia == "baja"`, no cites la guía como causa específica del problema.\n'
            '- En una nueva línea al final escribe exactamente: '
            'NOTA: <nota interna <= 200 caracteres>.'
        )

    prompt = [
        {'role': 'system', 'content': sys_prompt},
        {'role': 'user', 'content': json.dumps(context, ensure_ascii=False)},
    ]
    raw = llm.chat_text(prompt, max_tokens=settings.agent_draft_max_tokens)
    truncated = getattr(llm, 'last_done_reason', None) == 'length'
    body, nota = clean_triage_llm_reply(
        raw,
        area_nombre=area_nombre,
        empleado_nombre=empleado_nombre,
        guia_codigo=guia_codigo,
        guia_titulo=guia_titulo,
        guia_coincidencia=guia_coinc,
        truncated=truncated,
    )
    return body, nota, truncated


def _find_latest_proposal_for_ticket(
    conn: sqlite3.Connection,
    sesion_id: str,
    codigo: str,
    pending_run_id: int | None,
) -> dict[str, Any] | None:
    if pending_run_id is not None:
        row = conn.execute('SELECT * FROM agente_ejecuciones WHERE id = ?', (pending_run_id,)).fetchone()
        if row is not None:
            run = _serialize_run(row)
            if run.get('propuesta') and run['propuesta'].get('codigo') == codigo:
                return run
    rows = conn.execute(
        'SELECT * FROM agente_ejecuciones WHERE sesion_id = ? AND propuesta IS NOT NULL ORDER BY id DESC LIMIT 10',
        (sesion_id,),
    ).fetchall()
    for row in rows:
        run = _serialize_run(row)
        if run.get('propuesta') and run['propuesta'].get('codigo') == codigo:
            return run
    return None


def _pick_next_area(
    conn: sqlite3.Connection,
    prev_prop: dict[str, Any],
    excluded_area_ids: list[int],
) -> dict[str, Any] | None:
    active_rows = conn.execute('SELECT id, nombre, etiqueta_modelo FROM areas WHERE activa = 1 ORDER BY nombre').fetchall()
    by_name = {r['nombre']: dict(r) for r in active_rows}
    excluded = set(excluded_area_ids)
    # 1. Segundo lugar de probabilidades ML
    probs = prev_prop.get('probabilidades') or {}
    for label, _ in sorted(probs.items(), key=lambda kv: -kv[1]):
        area = by_name.get(label)
        if area and area['id'] not in excluded:
            return area
    # 2. Señal léxica
    lex_scores = ((prev_prop.get('senales') or {}).get('lexico') or {}).get('scores') or {}
    for label, score in sorted(lex_scores.items(), key=lambda kv: (-kv[1], kv[0])):
        if score > 0 and label in by_name and by_name[label]['id'] not in excluded:
            return by_name[label]
    # 3. Cualquier otra área activa
    for r in active_rows:
        if r['id'] not in excluded:
            return dict(r)
    return None


def _handle_chat_decision(
    conn: sqlite3.Connection,
    *,
    sesion_id: str,
    ctx: SessionContext,
    entrada: str,
    accion: str,
    llm_model: str,
    started: float,
) -> dict[str, Any]:
    pending_id = ctx.propuesta_pendiente_run
    stamp = now()
    if pending_id is None:
        return _persist_turn(
            conn,
            sesion_id=sesion_id,
            ctx=ctx,
            entrada=entrada,
            ruta='pedir_informacion',
            subruta='decision_chat',
            estado='esperando_info',
            modelo_llm=llm_model,
            traces=[],
            calls=0,
            max_calls=settings.agent_max_tool_calls,
            propuesta=None,
            respuesta='No hay ninguna propuesta pendiente de aprobación en esta sesión.',
            error=None,
            started=started,
            version_prompt='prerouter-v2.0',
        )

    # Registra el mensaje del operador en el hilo antes de aplicar la decisión
    conn.execute(
        'INSERT INTO agente_mensajes (sesion_id, rol, contenido, run_id, creado_en) VALUES (?, ?, ?, ?, ?)',
        (sesion_id, 'usuario', entrada, pending_id, stamp),
    )
    conn.commit()
    try:
        dec_res = resolve_decision(
            conn,
            pending_id,
            AgentDecisionInput(accion=accion),
            canal='chat',
        )
    except HTTPException as exc:
        # Por ejemplo: ticket cerrado entre propuesta y aprobación por chat
        ctx = load_context(conn, sesion_id)
        ctx.propuesta_pendiente_run = None
        save_context(conn, sesion_id, ctx)
        conn.execute(
            'INSERT INTO agente_mensajes (sesion_id, rol, contenido, run_id, creado_en) VALUES (?, ?, ?, ?, ?)',
            (sesion_id, 'agente', f'No se pudo aplicar la decisión por chat: {exc.detail}', pending_id, now()),
        )
        conn.commit()
        run = _serialize_run(conn.execute('SELECT * FROM agente_ejecuciones WHERE id = ?', (pending_id,)).fetchone())
        return {
            'sesion_id': sesion_id,
            'run': run,
            'mensajes': _session_messages(conn, sesion_id),
            'contexto': public_context(ctx),
            'sugerencias': [{'label': 'Listar tickets abiertos', 'mensaje': 'Lista los tickets abiertos'}],
        }

    return {
        'sesion_id': sesion_id,
        'run': dec_res['run'],
        'ticket': dec_res['ticket'],
        'mensajes': dec_res['mensajes'],
        'contexto': dec_res['contexto'],
        'sugerencias': dec_res['sugerencias'],
    }


def _handle_adjust_proposal(
    conn: sqlite3.Connection,
    *,
    sesion_id: str,
    ctx: SessionContext,
    payload: AgentMessageInput,
    llm: LLMClient,
    decision: RouterDecision,
    raw_decision: dict[str, Any] | None,
    grounded: GroundedEntities,
    safe_code: str,
    ref: TicketReference,
    started: float,
    version_prompt: str,
) -> dict[str, Any]:
    runner = ToolRunner(conn, max_calls=settings.agent_max_tool_calls, allow_write=False, llm=llm)
    prev_run = _find_latest_proposal_for_ticket(conn, sesion_id, safe_code, ctx.propuesta_pendiente_run)
    prev_prop = prev_run['propuesta'] if prev_run else None
    replace_id = prev_run['id'] if (prev_run and prev_run['estado'] == 'esperando_aprobacion') else None

    if prev_prop is None:
        # No había propuesta previa en la sesión para este ticket: delegar a triaje completo
        return _handle_triage_v2(
            conn,
            sesion_id=sesion_id,
            ctx=ctx,
            payload=payload,
            llm=llm,
            decision=decision,
            raw_decision=raw_decision,
            grounded=grounded,
            safe_code=safe_code,
            ref=ref,
            started=started,
            version_prompt=version_prompt,
            subruta_override='ajustar_propuesta',
        )

    tk_res = runner.run('obtener_ticket', codigo=safe_code)
    if not tk_res['ok']:
        return _persist_turn(
            conn,
            sesion_id=sesion_id,
            ctx=ctx,
            entrada=payload.mensaje,
            ruta='triaje_ticket',
            subruta='ajustar_propuesta',
            estado='esperando_info',
            modelo_llm=llm.model_name,
            traces=runner.traces,
            calls=runner.calls,
            max_calls=runner.max_calls,
            propuesta=None,
            respuesta=f"No encontré el ticket `{safe_code}`.",
            error=None,
            started=started,
            decision_router=raw_decision,
            contexto_entrada={'referencia': ref.to_audit_dict(), 'grounding': grounded.to_audit_dict()},
            version_prompt=version_prompt,
        )
    ticket = tk_res['resultado']
    if ticket['estado'] == 'cerrado':
        return _persist_turn(
            conn,
            sesion_id=sesion_id,
            ctx=ctx,
            entrada=payload.mensaje,
            ruta='triaje_ticket',
            subruta='ajustar_propuesta',
            estado='completado',
            modelo_llm=llm.model_name,
            traces=runner.traces,
            calls=runner.calls,
            max_calls=runner.max_calls,
            propuesta=None,
            respuesta=f"El ticket `{ticket['codigo']}` está cerrado y no admite ajustes.",
            error=None,
            started=started,
            decision_router=raw_decision,
            contexto_entrada={'referencia': ref.to_audit_dict(), 'grounding': grounded.to_audit_dict()},
            version_prompt=version_prompt,
            focus_ticket=ticket,
        )

    accion = decision.accion
    if accion is None:
        if grounded.empleado is not None:
            accion = 'cambiar_empleado'
        elif grounded.area is not None:
            accion = 'cambiar_area'
        else:
            accion = 'otro_empleado'

    exclude_emps: list[int] = list(ctx.empleados_descartados)
    target_area: str | None = grounded.area['nombre'] if grounded.area else prev_prop['area_nombre']
    target_emp: str | None = grounded.empleado['nombre'] if grounded.empleado else None
    origen_area = prev_prop.get('origen_area', 'ml')

    if accion == 'otro_empleado':
        prev_emp_id = prev_prop.get('empleado_id')
        if prev_emp_id is not None and prev_emp_id not in exclude_emps:
            exclude_emps.append(int(prev_emp_id))
            ctx.empleados_descartados = list(exclude_emps)
        if grounded.area is not None and grounded.area['nombre'] != prev_prop['area_nombre']:
            origen_area = 'operador'
        target_emp = None
    elif accion == 'otra_area':
        prev_area_id = prev_prop.get('area_id')
        if prev_area_id is not None and prev_area_id not in ctx.areas_descartadas:
            ctx.areas_descartadas.append(int(prev_area_id))
        next_area = grounded.area or _pick_next_area(conn, prev_prop, ctx.areas_descartadas)
        if next_area is None:
            return _persist_turn(
                conn,
                sesion_id=sesion_id,
                ctx=ctx,
                entrada=payload.mensaje,
                ruta='triaje_ticket',
                subruta='ajustar_propuesta',
                estado='esperando_info',
                modelo_llm=llm.model_name,
                traces=runner.traces,
                calls=runner.calls,
                max_calls=runner.max_calls,
                propuesta=None,
                respuesta=(
                    'Ya se descartaron todas las áreas activas para este ticket. '
                    'Indícame explícitamente el área que deseas usar.'
                ),
                error=None,
                started=started,
                decision_router=raw_decision,
                contexto_entrada={'referencia': ref.to_audit_dict(), 'grounding': grounded.to_audit_dict()},
                version_prompt=version_prompt,
                focus_ticket=ticket,
                sugerencias=[{'label': a, 'mensaje': f'Asigna el ticket al área de {a}'} for a in VALID_AREAS[:4]],
            )
        target_area = next_area['nombre']
        target_emp = None
        exclude_emps = []
        ctx.empleados_descartados = []
        origen_area = 'operador'
    else:
        # cambiar_empleado o cambiar_area
        origen_area = 'operador'
        if target_emp is not None:
            target_area = grounded.area['nombre'] if grounded.area else None
            exclude_emps = []
        elif grounded.area is not None:
            target_area = grounded.area['nombre']
            exclude_emps = []

    carga_res = runner.run(
        'consultar_carga_area',
        area_nombre=target_area,
        empleado_nombre=target_emp,
        exclude_employee_ids=exclude_emps or None,
    )
    if not carga_res['ok']:
        return _persist_turn(
            conn,
            sesion_id=sesion_id,
            ctx=ctx,
            entrada=payload.mensaje,
            ruta='triaje_ticket',
            subruta='ajustar_propuesta',
            estado='esperando_info',
            modelo_llm=llm.model_name,
            traces=runner.traces,
            calls=runner.calls,
            max_calls=runner.max_calls,
            propuesta=None,
            respuesta=f"No se pudo ajustar la propuesta: {carga_res['error']}",
            error=None,
            started=started,
            decision_router=raw_decision,
            contexto_entrada={'referencia': ref.to_audit_dict(), 'grounding': grounded.to_audit_dict()},
            version_prompt=version_prompt,
            focus_ticket=ticket,
        )

    carga_data = carga_res['resultado']
    if accion == 'otro_empleado' and (carga_data.get('sin_mas_empleados') or carga_data.get('empleado_sugerido') is None):
        return _persist_turn(
            conn,
            sesion_id=sesion_id,
            ctx=ctx,
            entrada=payload.mensaje,
            ruta='triaje_ticket',
            subruta='ajustar_propuesta',
            estado='esperando_info',
            modelo_llm=llm.model_name,
            traces=runner.traces,
            calls=runner.calls,
            max_calls=runner.max_calls,
            propuesta=None,
            respuesta=(
                f"No hay otro empleado activo disponible en **{carga_data['area_nombre']}** "
                f"(los empleados previos ya fueron descartados). ¿Propongo otra área?"
            ),
            error=None,
            started=started,
            decision_router=raw_decision,
            contexto_entrada={'referencia': ref.to_audit_dict(), 'grounding': grounded.to_audit_dict()},
            version_prompt=version_prompt,
            focus_ticket=ticket,
            sugerencias=[
                {'label': 'Proponer otra área', 'mensaje': 'Propón otra área'},
                {'label': 'Ver estado del ticket', 'mensaje': '¿Cuál es su estado?'},
            ],
        )

    guia_res = runner.run('buscar_guia_area', area_nombre=carga_data['area_nombre'], consulta=ticket['mensaje'])
    guia_data = guia_res['resultado'] if guia_res['ok'] else None
    suggested_emp = carga_data.get('empleado_sugerido')

    prev_senales = prev_prop.get('senales') or {}
    cls_stub = prev_senales.get('ml') or {
        'etiqueta': prev_prop.get('etiqueta_predicha'),
        'confianza': prev_prop.get('confianza'),
        'probabilidades': prev_prop.get('probabilidades') or {},
        'requires_clarification': prev_prop.get('etiqueta_predicha') is None,
    }
    alertas = list(prev_prop.get('alertas') or [])
    if (
        cls_stub.get('etiqueta')
        and cls_stub['etiqueta'] != carga_data['area_nombre']
        and not any('clasificador sugería' in a.lower() for a in alertas)
    ):
        pct = f" ({cls_stub['confianza'] * 100:.0f} %)" if cls_stub.get('confianza') is not None else ''
        alertas.append(f"El clasificador sugería {cls_stub['etiqueta']}{pct}.")

    guia_codigo = guia_data['codigo'] if guia_data else 'SIN-GUIA'
    guia_titulo = guia_data['titulo'] if guia_data else 'Procedimiento estándar'
    guia_coinc = guia_data.get('coincidencia', 'baja') if guia_data else 'baja'

    nota_sugerida = build_default_note(
        area_nombre=carga_data['area_nombre'],
        empleado_nombre=suggested_emp['nombre'] if suggested_emp else None,
        guia_codigo=guia_codigo,
        guia_titulo=guia_titulo,
        guia_coincidencia=guia_coinc,
    )
    just = (
        f"Propuesta ajustada para `{ticket['codigo']}` sin volver a ejecutar el clasificador ML: "
        f"se propone **{carga_data['area_nombre']}**"
        + (f" con **{suggested_emp['nombre']}**." if suggested_emp else '.')
    )
    reply = render_triage_markdown(
        ticket=ticket,
        area_nombre=carga_data['area_nombre'],
        origen_area=origen_area,
        empleado=suggested_emp,
        clasificacion=cls_stub,
        guia=guia_data,
        alertas=alertas,
        justification=just,
        reemplaza_run=replace_id,
    )

    proposal = AgentProposal(
        ticket_id=ticket['id'],
        codigo=ticket['codigo'],
        cliente_nombre=ticket['cliente_nombre'],
        mensaje_ticket=ticket['mensaje'],
        etiqueta_predicha=cls_stub.get('etiqueta'),
        confianza=cls_stub.get('confianza'),
        probabilidades=cls_stub.get('probabilidades') or {},
        area_id=carga_data['area_id'],
        area_nombre=carga_data['area_nombre'],
        empleado_id=suggested_emp['id'] if suggested_emp else None,
        empleado_nombre=suggested_emp['nombre'] if suggested_emp else None,
        candidatos_empleados=carga_data['candidatos'],
        guia_codigo=guia_codigo,
        guia_titulo=guia_titulo,
        guia_coincidencia=guia_coinc,
        nota_sugerida=nota_sugerida,
        senales=prev_senales,
        origen_area=origen_area,
        alertas=alertas,
        reemplaza_run=replace_id,
    )

    return _persist_turn(
        conn,
        sesion_id=sesion_id,
        ctx=ctx,
        entrada=payload.mensaje,
        ruta='triaje_ticket',
        subruta='ajustar_propuesta',
        estado='esperando_aprobacion',
        modelo_llm=llm.model_name,
        traces=runner.traces,
        calls=runner.calls,
        max_calls=runner.max_calls,
        propuesta=proposal.model_dump(),
        respuesta=reply,
        error=None,
        started=started,
        decision_router=raw_decision,
        contexto_entrada={
            'referencia': ref.to_audit_dict(),
            'grounding': grounded.to_audit_dict(),
            'accion': accion,
            'empleados_descartados': list(ctx.empleados_descartados),
            'reemplaza_run': replace_id,
        },
        version_prompt=version_prompt,
        sugerencias=[
            {'label': 'Aprobar propuesta', 'mensaje': 'Sí, apruébalo'},
            {'label': 'Proponer otro empleado', 'mensaje': 'Propón otro empleado'},
            {'label': 'Proponer otra área', 'mensaje': 'Propón otra área'},
        ],
        reemplazar_run_id=replace_id,
        focus_ticket=ticket,
    )


def _handle_triage_v2(
    conn: sqlite3.Connection,
    *,
    sesion_id: str,
    ctx: SessionContext,
    payload: AgentMessageInput,
    llm: LLMClient,
    decision: RouterDecision,
    raw_decision: dict[str, Any] | None,
    grounded: GroundedEntities,
    safe_code: str | None,
    ref: TicketReference,
    started: float,
    version_prompt: str,
    subruta_override: str | None = None,
) -> dict[str, Any]:
    runner = ToolRunner(conn, max_calls=settings.agent_max_tool_calls, allow_write=False, llm=llm)
    area_objetivo = grounded.area['nombre'] if grounded.area else None
    empleado_objetivo = grounded.empleado['nombre'] if grounded.empleado else None
    ctx_audit: dict[str, Any] = {
        'referencia': ref.to_audit_dict(),
        'grounding': grounded.to_audit_dict(),
    }

    ticket: dict[str, Any] | None = None
    if safe_code:
        tk_res = runner.run('obtener_ticket', codigo=safe_code)
        if not tk_res['ok']:
            tick(ctx, referenced=False)
            return _persist_turn(
                conn,
                sesion_id=sesion_id,
                ctx=ctx,
                entrada=payload.mensaje,
                ruta='triaje_ticket',
                subruta=subruta_override,
                estado='esperando_info',
                modelo_llm=llm.model_name,
                traces=runner.traces,
                calls=runner.calls,
                max_calls=runner.max_calls,
                propuesta=None,
                respuesta=(
                    f"No encontré el ticket `{safe_code}`. Verifica el código en `/admin/tickets` "
                    'e indícame nuevamente cuál deseas analizar.'
                ),
                error=None,
                started=started,
                decision_router=raw_decision,
                contexto_entrada=ctx_audit,
                version_prompt=version_prompt,
                sugerencias=[{'label': 'Listar tickets abiertos', 'mensaje': 'Lista los tickets abiertos'}],
            )
        ticket = tk_res['resultado']
        if ticket['estado'] == 'cerrado':
            return _persist_turn(
                conn,
                sesion_id=sesion_id,
                ctx=ctx,
                entrada=payload.mensaje,
                ruta='triaje_ticket',
                subruta=subruta_override,
                estado='completado',
                modelo_llm=llm.model_name,
                traces=runner.traces,
                calls=runner.calls,
                max_calls=runner.max_calls,
                propuesta=None,
                respuesta=(
                    f"El ticket `{ticket['codigo']}` ya se encuentra en estado **cerrado** y no admite "
                    'reasignaciones ni nuevos cambios.'
                ),
                error=None,
                started=started,
                decision_router=raw_decision,
                contexto_entrada=ctx_audit,
                version_prompt=version_prompt,
                focus_ticket=ticket,
            )
        texto_clasificar = ticket['mensaje']
    else:
        explicit_text = decision.texto_a_clasificar
        candidate = explicit_text if explicit_text else _clean_free_text(payload.mensaje)
        tokens = normalize(candidate).split()
        # Si no hay texto real de cliente (o es una orden de asignación sin ticket), pide código sin llamar ML
        if not candidate or (not explicit_text and len(tokens) < 2) or (area_objetivo or empleado_objetivo):
            tick(ctx, referenced=False)
            return _persist_turn(
                conn,
                sesion_id=sesion_id,
                ctx=ctx,
                entrada=payload.mensaje,
                ruta='triaje_ticket',
                subruta=subruta_override,
                estado='esperando_info',
                modelo_llm=llm.model_name,
                traces=runner.traces,
                calls=runner.calls,
                max_calls=runner.max_calls,
                propuesta=None,
                respuesta=(
                    'Para realizar el triaje o la asignación necesito el código del ticket '
                    '(por ejemplo, `TK-2026-000012` o `ticket 12`) o el mensaje completo del cliente.'
                ),
                error=None,
                started=started,
                decision_router=raw_decision,
                contexto_entrada=ctx_audit,
                version_prompt=version_prompt,
                sugerencias=[{'label': 'Listar tickets abiertos', 'mensaje': 'Lista los tickets abiertos'}],
            )
        texto_clasificar = candidate

    # 1. Clasificador del primer parcial (SIEMPRE se invoca y se muestra)
    cls_res = runner.run('clasificar_solicitud', texto=texto_clasificar)
    if not cls_res['ok']:
        return _persist_turn(
            conn,
            sesion_id=sesion_id,
            ctx=ctx,
            entrada=payload.mensaje,
            ruta='triaje_ticket',
            subruta=subruta_override,
            estado='error_modelo',
            modelo_llm=llm.model_name,
            traces=runner.traces,
            calls=runner.calls,
            max_calls=runner.max_calls,
            propuesta=None,
            respuesta=(
                'El servicio de clasificación del primer parcial no está disponible en este momento, '
                'por lo que no puedo proponer un área automáticamente. '
                'Revisa el estado del artefacto del modelo o clasifica el ticket manualmente en `/admin/tickets`.'
            ),
            error=cls_res['error'],
            started=started,
            decision_router=raw_decision,
            contexto_entrada=ctx_audit,
            version_prompt=version_prompt,
            focus_ticket=ticket,
        )

    cls_data = cls_res['resultado']
    directed_assignment = bool(ticket is not None and (area_objetivo or empleado_objetivo))

    # 2. Señal léxica sobre guías internas (~1 ms)
    lex_res = runner.run('puntuar_areas_lexico', texto=texto_clasificar)
    lex_data = lex_res['resultado'] if lex_res['ok'] else {'scores': {}, 'terminos_por_area': {}, 'area_top': None, 'score_top': 0}

    # 3. Segunda opinión LLM (Patrón 4 · Prompt chaining) solo si el ML duda o discrepa del léxico
    llm_op: dict[str, Any] | None = None
    lex_top = lex_data.get('area_top')
    lex_score = int(lex_data.get('score_top') or 0)
    ml_label = cls_data.get('etiqueta')
    ml_conf = cls_data.get('confianza')
    ml_margin = cls_data.get('margen')
    is_greeting = bool(cls_data.get('es_saludo'))
    msg_words = normalize(texto_clasificar).split()

    needs_second_opinion = (
        settings.agent_second_opinion
        and not directed_assignment
        and not is_greeting
        and len(msg_words) >= 2
        and (
            bool(cls_data.get('requires_clarification'))
            or (ml_conf is not None and ml_conf < settings.agent_ml_min_confidence)
            or (ml_margin is not None and ml_margin < settings.agent_ml_min_margin)
            or (lex_top is not None and lex_score >= 2 and lex_top != ml_label)
        )
    )
    if needs_second_opinion:
        so_res = runner.run(
            'segunda_opinion_area',
            texto=texto_clasificar,
            ml_etiqueta=ml_label,
            ml_confianza=ml_conf,
            lexico_top=lex_top,
        )
        if so_res['ok']:
            llm_op = so_res['resultado']

    # 4. Política de decisión de área y alertas (§5.7-b)
    alertas: list[str] = []
    origen_area: str = 'ml'
    proposed_area: str | None = None

    if directed_assignment:
        proposed_area = area_objetivo or (grounded.empleado['area_nombre'] if grounded.empleado else None)
        origen_area = 'operador'
        if ml_label and proposed_area and ml_label != proposed_area:
            pct = f' ({ml_conf * 100:.0f} %)' if ml_conf is not None else ''
            alertas.append(f'El clasificador ML sugería **{ml_label}**{pct}.')
    elif cls_data['requires_clarification']:
        if llm_op is not None:
            proposed_area = llm_op['area']
            origen_area = 'llm'
            alertas.append('Propuesta basada en el LLM: el clasificador ML no reconoció términos suficientes.')
        else:
            hint = (
                f" Si deseas asignarlo manualmente desde aquí, indícame el área o el empleado destino "
                f"(por ejemplo: «asigna `{ticket['codigo']}` a Atención al Cliente»)."
                if ticket is not None
                else ' Proporciona más detalles del problema del cliente o verifica el ticket.'
            )
            return _persist_turn(
                conn,
                sesion_id=sesion_id,
                ctx=ctx,
                entrada=payload.mensaje,
                ruta='triaje_ticket',
                subruta=subruta_override,
                estado='esperando_info',
                modelo_llm=llm.model_name,
                traces=runner.traces,
                calls=runner.calls,
                max_calls=runner.max_calls,
                propuesta=None,
                respuesta=f"El clasificador solicita más contexto: {cls_data['reason']}{hint}",
                error=None,
                started=started,
                decision_router=raw_decision,
                contexto_entrada=ctx_audit,
                version_prompt=version_prompt,
                focus_ticket=ticket,
                sugerencias=(
                    [{'label': f'Asignar a {a}', 'mensaje': f"Asigna {ticket['codigo']} a {a}"} for a in VALID_AREAS[:3]]
                    if ticket is not None else []
                ),
            )
    else:
        proposed_area = ml_label
        origen_area = 'ml'
        if llm_op is not None:
            llm_area = llm_op['area']
            if lex_top is not None and lex_score >= 2 and llm_area == lex_top and llm_area != ml_label:
                proposed_area = llm_area
                origen_area = 'consenso'
                pct = f' ({ml_conf * 100:.0f} %)' if ml_conf is not None else ''
                alertas.append(f'Discrepancia con el clasificador ML ({ml_label}{pct}): consenso léxico + LLM sugiere {llm_area}.')
            elif lex_top is not None and lex_score >= 2 and llm_area != ml_label and lex_top != ml_label and llm_area != lex_top:
                proposed_area = ml_label
                origen_area = 'ml'
                alertas.append(
                    f'Señales contradictorias (ML: {ml_label}, léxico: {lex_top}, LLM: {llm_area}): revisa el área.'
                )
            elif llm_area != ml_label:
                proposed_area = ml_label
                origen_area = 'ml'
                alertas.append(f'La segunda opinión LLM sugiere {llm_area}; revisa el área antes de aprobar.')

    # 5. Consultar carga de área y empleado sugerido
    same_focus = bool(ticket and ctx.ticket_foco and ctx.ticket_foco.get('codigo') == ticket['codigo'])
    exclude_emps = list(ctx.empleados_descartados) if (same_focus and not empleado_objetivo) else None
    if directed_assignment:
        carga_res = runner.run(
            'consultar_carga_area',
            area_nombre=area_objetivo,
            empleado_nombre=empleado_objetivo,
        )
        if not carga_res['ok']:
            return _persist_turn(
                conn,
                sesion_id=sesion_id,
                ctx=ctx,
                entrada=payload.mensaje,
                ruta='triaje_ticket',
                subruta=subruta_override,
                estado='esperando_info',
                modelo_llm=llm.model_name,
                traces=runner.traces,
                calls=runner.calls,
                max_calls=runner.max_calls,
                propuesta=None,
                respuesta=f"No se pudo preparar la asignación solicitada: {carga_res['error']} Verifica el área o empleado.",
                error=None,
                started=started,
                decision_router=raw_decision,
                contexto_entrada=ctx_audit,
                version_prompt=version_prompt,
                focus_ticket=ticket,
            )
    else:
        carga_res = runner.run(
            'consultar_carga_area',
            area_nombre=proposed_area,
            exclude_employee_ids=exclude_emps or None,
        )

    carga_data = carga_res['resultado'] if carga_res['ok'] else None
    guide_area = carga_data['area_nombre'] if carga_data else (proposed_area or '')
    guia_res = runner.run('buscar_guia_area', area_nombre=guide_area, consulta=texto_clasificar)
    guia_data = guia_res['resultado'] if guia_res['ok'] else None

    suggested_emp = carga_data.get('empleado_sugerido') if carga_data else None
    area_final = carga_data['area_nombre'] if carga_data else (proposed_area or 'Revisión manual')

    try:
        just_body, nota_sugerida, truncated = _draft_triage_justification(
            llm,
            ticket=ticket,
            clasificacion=cls_data,
            area_nombre=area_final,
            origen_area=origen_area,
            empleado=suggested_emp,
            guia=guia_data,
            alertas=alertas,
            llm_second_opinion=llm_op,
            asignacion_dirigida=directed_assignment,
        )
    except LLMError as exc:
        return _persist_turn(
            conn,
            sesion_id=sesion_id,
            ctx=ctx,
            entrada=payload.mensaje,
            ruta='triaje_ticket',
            subruta=subruta_override,
            estado='error_llm',
            modelo_llm=llm.model_name,
            traces=runner.traces,
            calls=runner.calls,
            max_calls=runner.max_calls,
            propuesta=None,
            respuesta='El clasificador respondió, pero falló la redacción final con Ollama.',
            error=str(exc),
            started=started,
            decision_router=raw_decision,
            contexto_entrada=ctx_audit,
            version_prompt=version_prompt,
            focus_ticket=ticket,
        )

    if truncated:
        ctx_audit['truncado'] = True

    reply = render_triage_markdown(
        ticket=ticket,
        area_nombre=area_final,
        origen_area=origen_area,
        empleado=suggested_emp,
        clasificacion=cls_data,
        guia=guia_data,
        alertas=alertas,
        justification=just_body,
    )

    if ticket is not None and carga_data is not None:
        replace_id = ctx.propuesta_pendiente_run
        guia_codigo = guia_data['codigo'] if guia_data else 'SIN-GUIA'
        guia_titulo = guia_data['titulo'] if guia_data else 'Procedimiento estándar'
        guia_coinc = guia_data.get('coincidencia', 'baja') if guia_data else 'baja'

        proposal = AgentProposal(
            ticket_id=ticket['id'],
            codigo=ticket['codigo'],
            cliente_nombre=ticket['cliente_nombre'],
            mensaje_ticket=ticket['mensaje'],
            etiqueta_predicha=ml_label,
            confianza=ml_conf,
            probabilidades=cls_data['probabilidades'],
            area_id=carga_data['area_id'],
            area_nombre=carga_data['area_nombre'],
            empleado_id=suggested_emp['id'] if suggested_emp else None,
            empleado_nombre=suggested_emp['nombre'] if suggested_emp else None,
            candidatos_empleados=carga_data['candidatos'],
            guia_codigo=guia_codigo,
            guia_titulo=guia_titulo,
            guia_coincidencia=guia_coinc,
            nota_sugerida=nota_sugerida,
            senales={
                'ml': {
                    'etiqueta': ml_label,
                    'confianza': ml_conf,
                    'margen': ml_margin,
                    'requires_clarification': cls_data['requires_clarification'],
                },
                'lexico': {
                    'area_top': lex_top,
                    'score_top': lex_score,
                    'terminos': lex_data.get('terminos_por_area', {}),
                    'scores': lex_data.get('scores', {}),
                },
                'llm': llm_op,
            },
            origen_area=origen_area,
            alertas=alertas,
            reemplaza_run=replace_id,
        )
        return _persist_turn(
            conn,
            sesion_id=sesion_id,
            ctx=ctx,
            entrada=payload.mensaje,
            ruta='triaje_ticket',
            subruta=subruta_override or ('referencia_foco' if ref.usa_foco else None),
            estado='esperando_aprobacion',
            modelo_llm=llm.model_name,
            traces=runner.traces,
            calls=runner.calls,
            max_calls=runner.max_calls,
            propuesta=proposal.model_dump(),
            respuesta=reply,
            error=None,
            started=started,
            decision_router=raw_decision,
            contexto_entrada=ctx_audit,
            version_prompt=version_prompt,
            sugerencias=[
                {'label': 'Aprobar propuesta', 'mensaje': 'Sí, apruébalo'},
                {'label': 'Proponer otro empleado', 'mensaje': 'Propón otro empleado'},
                {'label': 'Proponer otra área', 'mensaje': 'Propón otra área'},
            ],
            reemplazar_run_id=replace_id,
            focus_ticket=ticket,
        )

    # Texto libre sin ticket o área inactiva: sin pausa de escritura
    if ticket is not None and carga_data is None:
        reply = (
            f"{reply}\n\n> **Nota operativa:** {carga_res.get('error', 'El área sugerida está inactiva.')} "
            'No se generó asignación automática; revisa las áreas activas en `/admin/areas`.'
        )
    if ticket is None:
        tick(ctx, referenced=False)
    return _persist_turn(
        conn,
        sesion_id=sesion_id,
        ctx=ctx,
        entrada=payload.mensaje,
        ruta='triaje_ticket',
        subruta=subruta_override,
        estado='completado',
        modelo_llm=llm.model_name,
        traces=runner.traces,
        calls=runner.calls,
        max_calls=runner.max_calls,
        propuesta=None,
        respuesta=reply,
        error=None,
        started=started,
        decision_router=raw_decision,
        contexto_entrada=ctx_audit,
        version_prompt=version_prompt,
        focus_ticket=ticket,
    )


def handle_message(
    conn: sqlite3.Connection,
    payload: AgentMessageInput,
    llm: LLMClient,
) -> dict[str, Any]:
    started = time.perf_counter()
    sesion_id = _ensure_session(conn, payload.sesion_id)
    ctx = load_context(conn, sesion_id)
    ref = resolve_ticket_reference(conn, payload.mensaje, ctx, preloaded=payload.codigo_ticket)
    pre = preroute(payload.mensaje, ctx, ref)

    # --- 1. Pre-router determinista ---
    if pre is not None:
        if pre.kind in ('aprobar_chat', 'rechazar_chat'):
            return _handle_chat_decision(
                conn,
                sesion_id=sesion_id,
                ctx=ctx,
                entrada=payload.mensaje,
                accion=pre.accion or 'aprobar',
                llm_model=llm.model_name,
                started=started,
            )

        if pre.kind == 'saludo':
            tick(ctx, referenced=False)
            return _persist_turn(
                conn,
                sesion_id=sesion_id,
                ctx=ctx,
                entrada=payload.mensaje,
                ruta='pedir_informacion',
                subruta='saludo',
                estado='completado',
                modelo_llm=llm.model_name,
                traces=[],
                calls=0,
                max_calls=settings.agent_max_tool_calls,
                propuesta=None,
                respuesta=pre.respuesta or 'Hola, ¿en qué puedo ayudarte con los tickets?',
                error=None,
                started=started,
                decision_router={'ruta': 'pedir_informacion', 'motivo': pre.motivo, 'origen': 'prerouter'},
                contexto_entrada={'referencia': ref.to_audit_dict(), 'prerouter': pre.kind},
                version_prompt='prerouter-v2.0',
                sugerencias=pre.sugerencias,
            )

        if pre.kind == 'fuera_de_alcance':
            # El foco se conserva pero NO se usa en este turno (§4.4 / Caso 7)
            return _persist_turn(
                conn,
                sesion_id=sesion_id,
                ctx=ctx,
                entrada=payload.mensaje,
                ruta='fuera_de_alcance',
                subruta='prerouter',
                estado='fuera_de_alcance',
                modelo_llm=llm.model_name,
                traces=[],
                calls=0,
                max_calls=settings.agent_max_tool_calls,
                propuesta=None,
                respuesta=OUT_OF_SCOPE_MESSAGE,
                error=None,
                started=started,
                decision_router={'ruta': 'fuera_de_alcance', 'motivo': pre.motivo, 'origen': 'prerouter'},
                contexto_entrada={'referencia': ref.to_audit_dict(), 'prerouter': pre.kind},
                version_prompt='prerouter-v2.0',
            )

        if pre.kind == 'triaje_lote':
            batch = execute_batch_triage(
                conn,
                sesion_id=sesion_id,
                entrada=payload.mensaje,
                modelo_llm=llm.model_name,
                version_prompt='batch-v2.0',
            )
            if batch['listed_codes']:
                ctx.ultimo_listado = batch['listed_codes']
            sugs = [
                {'label': f"Revisar {r['codigo']}", 'mensaje': f"Consulta el estado de {r['codigo']}"}
                for r in batch['runs'][:3]
            ]
            return _persist_turn(
                conn,
                sesion_id=sesion_id,
                ctx=ctx,
                entrada=payload.mensaje,
                ruta='triaje_ticket',
                subruta='triaje_lote',
                estado='completado',
                modelo_llm=llm.model_name,
                traces=[],
                calls=0,
                max_calls=settings.agent_max_tool_calls,
                propuesta=None,
                respuesta=batch['markdown'],
                error=None,
                started=started,
                decision_router={'ruta': 'triaje_ticket', 'subruta': 'triaje_lote', 'motivo': pre.motivo, 'origen': 'prerouter'},
                contexto_entrada={'lote_plan': batch['plan'], 'lote_runs': batch['runs']},
                version_prompt='batch-v2.0',
                sugerencias=sugs,
                extra_fields={'lote_runs': batch['runs'], 'lote_plan': batch['plan']},
            )

    # --- 2. Referencia ambigua o número corto inexistente → pedir confirmación ---
    if ref.tipo in ('ambigua', 'no_encontrada'):
        tick(ctx, referenced=False)
        return _persist_turn(
            conn,
            sesion_id=sesion_id,
            ctx=ctx,
            entrada=payload.mensaje,
            ruta='pedir_informacion',
            subruta='referencia_confirmacion',
            estado='esperando_info',
            modelo_llm=llm.model_name,
            traces=[],
            calls=0,
            max_calls=settings.agent_max_tool_calls,
            propuesta=None,
            respuesta=ref.mensaje_aclaracion or '¿Puedes confirmar el código exacto del ticket (`TK-AAAA-NNNNNN`)?',
            error=None,
            started=started,
            decision_router={'ruta': 'pedir_informacion', 'motivo': f'referencia_{ref.tipo}'},
            contexto_entrada={'referencia': ref.to_audit_dict()},
            version_prompt='references-v2.0',
            sugerencias=ref.sugerencias,
        )

    # --- 3. Router LLM v2 (o decisión sintética si pre-router detectó ajuste) ---
    raw_decision: dict[str, Any] | None = None
    version_used = PROMPT_VERSION
    if pre is not None and pre.kind == 'ajustar_propuesta':
        decision = RouterDecision(
            ruta='ajustar_propuesta',
            referencia_ticket='explicito' if ref.tipo in ('explicito', 'numero_corto') else 'foco',
            accion=pre.accion,
            motivo=pre.motivo,
        )
        raw_decision = {'ruta': 'ajustar_propuesta', 'accion': pre.accion, 'motivo': pre.motivo, 'origen': 'prerouter'}
        version_used = 'prerouter-v2.0'
    else:
        user_history = _recent_user_history(conn, sesion_id, settings.agent_router_history_user_turns)
        context_block = compact_summary(ctx, conn)
        preloaded_code = ref.codigo if payload.codigo_ticket and ref.tipo == 'explicito' else None
        try:
            decision, raw_decision = _decide_route(llm, payload.mensaje, user_history, context_block, preloaded_code)
        except LLMError as exc:
            return _persist_turn(
                conn,
                sesion_id=sesion_id,
                ctx=ctx,
                entrada=payload.mensaje,
                ruta='error',
                estado='error_llm',
                modelo_llm=llm.model_name,
                traces=[],
                calls=0,
                max_calls=settings.agent_max_tool_calls,
                propuesta=None,
                respuesta=(
                    'No se pudo obtener una decisión del modelo de lenguaje local (Ollama). '
                    'Comprueba que Ollama esté iniciado y que el modelo configurado esté descargado.'
                ),
                error=str(exc),
                started=started,
                contexto_entrada={'referencia': ref.to_audit_dict()},
                version_prompt=PROMPT_VERSION,
            )

    # --- 4. Ruta: fuera_de_alcance ---
    if decision.ruta == 'fuera_de_alcance':
        return _persist_turn(
            conn,
            sesion_id=sesion_id,
            ctx=ctx,
            entrada=payload.mensaje,
            ruta='fuera_de_alcance',
            estado='fuera_de_alcance',
            modelo_llm=llm.model_name,
            traces=[],
            calls=0,
            max_calls=settings.agent_max_tool_calls,
            propuesta=None,
            respuesta=OUT_OF_SCOPE_MESSAGE,
            error=None,
            started=started,
            decision_router=raw_decision,
            contexto_entrada={'referencia': ref.to_audit_dict()},
            version_prompt=version_used,
        )

    # --- 5. Ruta: pedir_informacion ---
    if decision.ruta == 'pedir_informacion':
        tick(ctx, referenced=False)
        question = decision.pregunta_aclaracion or (
            'Necesito más datos para continuar. Indícame el código del ticket (por ejemplo, `TK-2026-000012` '
            'o `ticket 12`) o pega el mensaje del cliente que deseas clasificar.'
        )
        return _persist_turn(
            conn,
            sesion_id=sesion_id,
            ctx=ctx,
            entrada=payload.mensaje,
            ruta='pedir_informacion',
            estado='esperando_info',
            modelo_llm=llm.model_name,
            traces=[],
            calls=0,
            max_calls=settings.agent_max_tool_calls,
            propuesta=None,
            respuesta=question,
            error=None,
            started=started,
            decision_router=raw_decision,
            contexto_entrada={'referencia': ref.to_audit_dict()},
            version_prompt=version_used,
            sugerencias=[{'label': 'Listar tickets abiertos', 'mensaje': 'Lista los tickets abiertos'}],
        )

    # --- 6. Validador de grounding (antes de cualquier herramienta) ---
    grounded = ground(conn, decision, payload.mensaje, ctx)
    if grounded.necesita_aclaracion:
        return _persist_turn(
            conn,
            sesion_id=sesion_id,
            ctx=ctx,
            entrada=payload.mensaje,
            ruta='pedir_informacion',
            subruta='grounding_aclaracion',
            estado='esperando_info',
            modelo_llm=llm.model_name,
            traces=[],
            calls=0,
            max_calls=settings.agent_max_tool_calls,
            propuesta=None,
            respuesta=grounded.mensaje_aclaracion or 'No pude validar la entidad indicada. ¿Puedes confirmarla?',
            error=None,
            started=started,
            decision_router=raw_decision,
            contexto_entrada={'referencia': ref.to_audit_dict(), 'grounding': grounded.to_audit_dict()},
            version_prompt=version_used,
            sugerencias=grounded.sugerencias,
        )

    # --- 7. Resolver código seguro según precedencia + seguridad de foco ---
    safe_code: str | None = None
    if ref.tipo in ('explicito', 'numero_corto', 'ordinal', 'estado'):
        safe_code = ref.codigo
    elif ref.tipo == 'foco':
        if decision.ruta in ('triaje_ticket', 'ajustar_propuesta', 'consulta_operativa'):
            safe_code = ref.codigo
    elif decision.referencia_ticket == 'foco' and ctx.ticket_foco and ctx.ticket_foco.get('codigo'):
        if decision.ruta in ('triaje_ticket', 'ajustar_propuesta', 'consulta_operativa'):
            safe_code = ctx.ticket_foco['codigo']

    # Guardia determinista (H7 / ordinales): si hay un ticket resuelto y verbo explícito de acción, actuar en vez de consultar
    if decision.ruta == 'consulta_operativa' and safe_code:
        folded_action = fold_text(payload.mensaje)
        if (
            re.search(r'\b(?:analiza|analizar|asigna|asignar|asignalo|asignala|reasigna|reasignar|clasifica|clasificar|propon|propone|proponer|triaje)\b', folded_action)
            and not re.search(r'\b(?:estado|como\s+esta)\b', folded_action)
        ):
            decision = decision.model_copy(update={'ruta': 'triaje_ticket', 'accion': decision.accion or 'proponer'})

    # --- 8. Ruta: consulta_operativa ---
    if decision.ruta == 'consulta_operativa':
        tipo = _infer_operational_query_type(payload.mensaje, safe_code, decision.tipo_consulta)
        area_filtro = grounded.area_filtro['nombre'] if grounded.area_filtro else None
        if tipo != 'estado_ticket':
            safe_code = None
        if tipo == 'estado_ticket' and not safe_code:
            tick(ctx, referenced=False)
            return _persist_turn(
                conn,
                sesion_id=sesion_id,
                ctx=ctx,
                entrada=payload.mensaje,
                ruta='consulta_operativa',
                estado='esperando_info',
                modelo_llm=llm.model_name,
                traces=[],
                calls=0,
                max_calls=settings.agent_max_tool_calls,
                propuesta=None,
                respuesta='Indícame el código del ticket (por ejemplo, `TK-2026-000012` o `ticket 12`) para consultar su estado.',
                error=None,
                started=started,
                decision_router=raw_decision,
                contexto_entrada={'referencia': ref.to_audit_dict(), 'grounding': grounded.to_audit_dict()},
                version_prompt=version_used,
                sugerencias=[{'label': 'Listar tickets abiertos', 'mensaje': 'Lista los tickets abiertos'}],
            )

        runner = ToolRunner(conn, max_calls=settings.agent_max_tool_calls, allow_write=False, llm=llm)
        ops_res = runner.run(
            'consultar_resumen_operativo',
            tipo=tipo,
            area_nombre=area_filtro,
            codigo_ticket=safe_code if tipo == 'estado_ticket' else None,
        )
        if not ops_res['ok']:
            tick(ctx, referenced=False)
            return _persist_turn(
                conn,
                sesion_id=sesion_id,
                ctx=ctx,
                entrada=payload.mensaje,
                ruta='consulta_operativa',
                estado='esperando_info',
                modelo_llm=llm.model_name,
                traces=runner.traces,
                calls=runner.calls,
                max_calls=runner.max_calls,
                propuesta=None,
                respuesta=f"{ops_res['error']} Verifica los datos e inténtalo de nuevo.",
                error=None,
                started=started,
                decision_router=raw_decision,
                contexto_entrada={'referencia': ref.to_audit_dict(), 'grounding': grounded.to_audit_dict()},
                version_prompt=version_used,
            )

        ops_data = ops_res['resultado']
        insight: str | None = None
        truncated = False
        if tipo in ('carga_areas', 'revision_manual'):
            insight, truncated = _draft_operational_insight(llm, ops_data)

        reply, listed_codes = render_operational(ops_data, insight=insight)
        if listed_codes and tipo != 'estado_ticket':
            ctx.ultimo_listado = listed_codes
        if area_filtro:
            ctx.ultima_area = area_filtro

        focus_tk = ops_data.get('ticket') if tipo == 'estado_ticket' else None
        if focus_tk is None:
            tick(ctx, referenced=False)

        sugs: list[dict[str, str]] = []
        if tipo in ('tickets_abiertos', 'revision_manual') and listed_codes:
            sugs.append({'label': f'Analizar {listed_codes[0]}', 'mensaje': 'Analiza el primero'})
        if tipo == 'estado_ticket' and focus_tk:
            sugs.append({'label': 'Proponer asignación', 'mensaje': f"Analiza el ticket {focus_tk['codigo']}"})

        ctx_audit: dict[str, Any] = {
            'referencia': ref.to_audit_dict(),
            'grounding': grounded.to_audit_dict(),
            'tipo_consulta': tipo,
        }
        if truncated:
            ctx_audit['truncado'] = True

        return _persist_turn(
            conn,
            sesion_id=sesion_id,
            ctx=ctx,
            entrada=payload.mensaje,
            ruta='consulta_operativa',
            subruta=tipo,
            estado='completado',
            modelo_llm=llm.model_name,
            traces=runner.traces,
            calls=runner.calls,
            max_calls=runner.max_calls,
            propuesta=None,
            respuesta=reply,
            error=None,
            started=started,
            decision_router=raw_decision,
            contexto_entrada=ctx_audit,
            version_prompt=version_used,
            sugerencias=sugs,
            focus_ticket=focus_tk,
        )

    # --- 9. Anáfora sin foco o ajuste sin ticket → pedir aclaración (0 herramientas) ---
    if (ref.anafora_sin_foco or decision.ruta == 'ajustar_propuesta') and not safe_code:
        tick(ctx, referenced=False)
        return _persist_turn(
            conn,
            sesion_id=sesion_id,
            ctx=ctx,
            entrada=payload.mensaje,
            ruta='pedir_informacion',
            subruta='sin_foco',
            estado='esperando_info',
            modelo_llm=llm.model_name,
            traces=[],
            calls=0,
            max_calls=settings.agent_max_tool_calls,
            propuesta=None,
            respuesta=(
                '¿A qué ticket te refieres? No hay ningún ticket en foco en esta sesión. '
                'Indícame el código (`TK-AAAA-NNNNNN` o `ticket N`) o lista los tickets abiertos.'
            ),
            error=None,
            started=started,
            decision_router=raw_decision,
            contexto_entrada={'referencia': ref.to_audit_dict(), 'grounding': grounded.to_audit_dict()},
            version_prompt=version_used,
            sugerencias=[{'label': 'Listar tickets abiertos', 'mensaje': 'Lista los tickets abiertos'}],
        )

    # --- 10. Ruta: ajustar_propuesta (o re-asignación sobre ticket con propuesta previa) ---
    if decision.ruta == 'ajustar_propuesta' and safe_code:
        return _handle_adjust_proposal(
            conn,
            sesion_id=sesion_id,
            ctx=ctx,
            payload=payload,
            llm=llm,
            decision=decision,
            raw_decision=raw_decision,
            grounded=grounded,
            safe_code=safe_code,
            ref=ref,
            started=started,
            version_prompt=version_used,
        )

    # --- 11. Ruta: triaje_ticket ---
    return _handle_triage_v2(
        conn,
        sesion_id=sesion_id,
        ctx=ctx,
        payload=payload,
        llm=llm,
        decision=decision,
        raw_decision=raw_decision,
        grounded=grounded,
        safe_code=safe_code,
        ref=ref,
        started=started,
        version_prompt=version_used,
    )


def resolve_decision(
    conn: sqlite3.Connection,
    run_id: int,
    payload: AgentDecisionInput,
    *,
    canal: str = 'ui',
) -> dict[str, Any]:
    row = conn.execute('SELECT * FROM agente_ejecuciones WHERE id = ?', (run_id,)).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail='Ejecución del agente no encontrada.')
    run = _serialize_run(row)
    if run['estado'] != 'esperando_aprobacion' or not run['propuesta']:
        raise HTTPException(
            status_code=409,
            detail='Esta ejecución ya fue resuelta o no requiere aprobación humana.',
        )

    proposal = run['propuesta']
    ticket_id = proposal['ticket_id']
    sesion_id = run['sesion_id']
    ctx = load_context(conn, sesion_id)
    stamp = now()

    if payload.accion == 'rechazar':
        decision_record = {
            'accion': 'rechazar',
            'canal': canal,
            'nota': payload.nota,
            'resuelto_en': stamp,
        }
        confirmation = f"Propuesta rechazada por el operador. El ticket `{proposal['codigo']}` se conservó sin cambios."
        if ctx.propuesta_pendiente_run == run_id:
            ctx.propuesta_pendiente_run = None
        if proposal.get('empleado_id') is not None and proposal['empleado_id'] not in ctx.empleados_descartados:
            ctx.empleados_descartados.append(int(proposal['empleado_id']))
        save_context(conn, sesion_id, ctx)

        sugerencias = [
            {'label': 'Proponer otro empleado', 'mensaje': 'Propón otro empleado'},
            {'label': 'Proponer otra área', 'mensaje': 'Propón otra área'},
            {'label': 'Ver estado del ticket', 'mensaje': f"¿Cuál es el estado de {proposal['codigo']}?"},
        ]
        conn.execute(
            'UPDATE agente_ejecuciones SET estado = ?, decision_humana = ?, sugerencias = ?, actualizado_en = ? WHERE id = ?',
            (
                'rechazado',
                json.dumps(decision_record, ensure_ascii=False),
                json.dumps(sugerencias, ensure_ascii=False),
                stamp,
                run_id,
            ),
        )
        conn.execute(
            'INSERT INTO agente_mensajes (sesion_id, rol, contenido, run_id, creado_en) VALUES (?, ?, ?, ?, ?)',
            (sesion_id, 'agente', confirmation, run_id, stamp),
        )
        conn.execute('UPDATE agente_sesiones SET actualizada_en = ? WHERE id = ?', (stamp, sesion_id))
        conn.commit()
        updated_run = _serialize_run(conn.execute('SELECT * FROM agente_ejecuciones WHERE id = ?', (run_id,)).fetchone())
        return {
            'run': updated_run,
            'ticket': ticket_detail(conn, ticket_id),
            'mensajes': _session_messages(conn, sesion_id),
            'contexto': public_context(ctx),
            'sugerencias': sugerencias,
        }

    if payload.accion == 'aprobar':
        area_id = proposal['area_id']
        empleado_id = proposal.get('empleado_id')
        nota = payload.nota if payload.nota is not None else proposal.get('nota_sugerida')
        new_state = 'aprobado'
    else:
        area_id = payload.area_id
        empleado_id = payload.empleado_id
        orig_note = (proposal.get('nota_sugerida') or '').strip()
        user_note = (payload.nota or '').strip()
        # §5.7-f / H15: si el área cambió y el operador no editó la nota, regenera con la guía del área nueva
        if area_id != proposal.get('area_id') and (payload.nota is None or user_note == orig_note):
            new_area_row = conn.execute('SELECT nombre FROM areas WHERE id = ?', (area_id,)).fetchone()
            new_emp_row = (
                conn.execute('SELECT nombre FROM empleados WHERE id = ?', (empleado_id,)).fetchone()
                if empleado_id is not None else None
            )
            if new_area_row is not None:
                g_res = buscar_guia_area(new_area_row['nombre'], proposal.get('mensaje_ticket', ''))
                g_data = g_res['resultado'] if g_res.get('ok') else None
                nota = build_default_note(
                    area_nombre=new_area_row['nombre'],
                    empleado_nombre=new_emp_row['nombre'] if new_emp_row else None,
                    guia_codigo=g_data['codigo'] if g_data else 'SIN-GUIA',
                    guia_titulo=g_data['titulo'] if g_data else 'Procedimiento estándar',
                    guia_coincidencia=g_data.get('coincidencia', 'baja') if g_data else 'baja',
                )
            else:
                nota = payload.nota if payload.nota is not None else proposal.get('nota_sugerida')
        else:
            nota = payload.nota if payload.nota is not None else proposal.get('nota_sugerida')
        new_state = 'corregido'

    write_runner = ToolRunner(conn, max_calls=1, allow_write=True)
    try:
        write_runner.run(
            'aplicar_asignacion_ticket',
            ticket_id=ticket_id,
            area_id=area_id,
            empleado_id=empleado_id,
            nota=nota,
        )
    except RoutingError as exc:
        conn.rollback()
        raise HTTPException(status_code=exc.status, detail=exc.detail) from exc

    traces = [*run['herramientas'], *write_runner.traces]
    ticket = ticket_detail(conn, ticket_id)
    decision_record = {
        'accion': payload.accion,
        'canal': canal,
        'area_id': ticket['area_id'],
        'area_nombre': ticket['area_nombre'],
        'empleado_id': ticket['empleado_id'],
        'empleado_nombre': ticket['empleado_nombre'],
        'nota': nota,
        'resuelto_en': stamp,
    }
    action_label = 'Propuesta aprobada' if payload.accion == 'aprobar' else 'Propuesta aplicada con corrección'
    via_text = ' por chat' if canal == 'chat' else ''
    emp_text = f" y asignado a **{ticket['empleado_nombre']}**" if ticket['empleado_nombre'] else ''
    confirmation = (
        f"{action_label}{via_text}. El ticket `{ticket['codigo']}` quedó en área **{ticket['area_nombre']}**"
        f"{emp_text} (estado: `{ticket['estado']}`)."
    )

    if ctx.propuesta_pendiente_run == run_id:
        ctx.propuesta_pendiente_run = None
    ctx.empleados_descartados = []
    ctx.areas_descartadas = []
    save_context(conn, sesion_id, ctx)

    sugerencias = [
        {'label': 'Ver estado del ticket', 'mensaje': f"Consulta el estado de {ticket['codigo']}"},
        {'label': 'Listar tickets abiertos', 'mensaje': 'Lista los tickets abiertos'},
    ]
    conn.execute(
        'UPDATE agente_ejecuciones SET estado = ?, herramientas = ?, decision_humana = ?, sugerencias = ?, '
        'actualizado_en = ? WHERE id = ?',
        (
            new_state,
            json.dumps(traces, ensure_ascii=False),
            json.dumps(decision_record, ensure_ascii=False),
            json.dumps(sugerencias, ensure_ascii=False),
            stamp,
            run_id,
        ),
    )
    conn.execute(
        'INSERT INTO agente_mensajes (sesion_id, rol, contenido, run_id, creado_en) VALUES (?, ?, ?, ?, ?)',
        (sesion_id, 'agente', confirmation, run_id, stamp),
    )
    conn.execute('UPDATE agente_sesiones SET actualizada_en = ? WHERE id = ?', (stamp, sesion_id))
    conn.commit()
    updated_run = _serialize_run(conn.execute('SELECT * FROM agente_ejecuciones WHERE id = ?', (run_id,)).fetchone())
    return {
        'run': updated_run,
        'ticket': ticket,
        'mensajes': _session_messages(conn, sesion_id),
        'contexto': public_context(ctx),
        'sugerencias': sugerencias,
    }


def clear_session_focus(conn: sqlite3.Connection, sesion_id: str) -> dict[str, Any]:
    found = conn.execute('SELECT id FROM agente_sesiones WHERE id = ?', (sesion_id,)).fetchone()
    if found is None:
        raise HTTPException(status_code=404, detail='Sesión del agente no encontrada.')
    ctx = load_context(conn, sesion_id)
    clear_focus(ctx)
    save_context(conn, sesion_id, ctx)
    conn.execute('UPDATE agente_sesiones SET actualizada_en = ? WHERE id = ?', (now(), sesion_id))
    conn.commit()
    return {'contexto': public_context(ctx)}


def list_runs(
    conn: sqlite3.Connection,
    *,
    sesion_id: str | None = None,
    estado: str | None = None,
    limit: int = 20,
) -> dict[str, Any]:
    where: list[str] = []
    params: list[Any] = []
    if sesion_id:
        where.append('sesion_id = ?')
        params.append(sesion_id)
    if estado:
        where.append('estado = ?')
        params.append(estado)
    clause = (' WHERE ' + ' AND '.join(where)) if where else ''
    rows = conn.execute(
        'SELECT * FROM agente_ejecuciones' + clause + ' ORDER BY id DESC LIMIT ?',
        [*params, limit],
    ).fetchall()
    return {'items': [_serialize_run(r) for r in rows]}


def get_run(conn: sqlite3.Connection, run_id: int) -> dict[str, Any]:
    row = conn.execute('SELECT * FROM agente_ejecuciones WHERE id = ?', (run_id,)).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail='Ejecución del agente no encontrada.')
    return _serialize_run(row)


def get_session_detail(conn: sqlite3.Connection, sesion_id: str) -> dict[str, Any]:
    found = conn.execute('SELECT * FROM agente_sesiones WHERE id = ?', (sesion_id,)).fetchone()
    if found is None:
        raise HTTPException(status_code=404, detail='Sesión del agente no encontrada.')
    ctx = load_context(conn, sesion_id)
    runs = conn.execute(
        'SELECT * FROM agente_ejecuciones WHERE sesion_id = ? ORDER BY id DESC',
        (sesion_id,),
    ).fetchall()
    return {
        'sesion_id': sesion_id,
        'creada_en': found['creada_en'],
        'actualizada_en': found['actualizada_en'],
        'contexto': public_context(ctx),
        'mensajes': _session_messages(conn, sesion_id),
        'ejecuciones': [_serialize_run(r) for r in runs],
    }
