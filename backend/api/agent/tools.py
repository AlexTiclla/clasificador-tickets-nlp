"""Herramientas permitidas (Patrón 1 · Tool use) y ejecutor acotado ToolRunner."""
from __future__ import annotations

import json
import sqlite3
import time
import unicodedata
from functools import lru_cache
from pathlib import Path
from typing import Any

from api.agent.llm import LLMClient, LLMError
from api.config import settings
from api.db import OPEN_STATES
from api.model import classify, current_model
from api.services.routing import RoutingError, update_ticket
from src.nlp.preprocessing import normalize

GUIDES_PATH = Path(__file__).resolve().with_name('guias_areas.json')
OPEN_SQL = ','.join(f"'{s}'" for s in OPEN_STATES)
VALID_AREAS = (
    'Soporte TI',
    'Finanzas',
    'Ventas',
    'Marketing',
    'Atención al Cliente',
    'Logística',
)
_LEX_IGNORED = frozenset({
    'no', 'ni', 'el', 'la', 'los', 'las', 'un', 'una', 'unos', 'unas', 'de', 'del',
    'al', 'a', 'en', 'con', 'por', 'para', 'mi', 'mis', 'su', 'sus', 'me', 'te', 'se',
    'y', 'o', 'que', 'es', 'son', 'esta', 'estan', 'si', 'mas', 'muy', 'pero', 'como',
})

SECOND_OPINION_SCHEMA: dict[str, Any] = {
    'type': 'object',
    'properties': {
        'area': {'type': 'string', 'enum': list(VALID_AREAS)},
        'justificacion': {'type': 'string'},
    },
    'required': ['area', 'justificacion'],
}

READ_TOOLS = frozenset({
    'obtener_ticket',
    'clasificar_solicitud',
    'puntuar_areas_lexico',
    'segunda_opinion_area',
    'consultar_carga_area',
    'buscar_guia_area',
    'consultar_resumen_operativo',
})
WRITE_TOOLS = frozenset({'aplicar_asignacion_ticket'})
ALLOWED_TOOLS = READ_TOOLS | WRITE_TOOLS


def _plain(text: str) -> str:
    norm = normalize(text)
    return unicodedata.normalize('NFKD', norm).encode('ascii', 'ignore').decode('ascii')


def _find_area(conn: sqlite3.Connection, area_nombre: str) -> sqlite3.Row | None:
    cleaned = (area_nombre or '').strip()
    if not cleaned:
        return None
    direct = conn.execute(
        'SELECT id, nombre, etiqueta_modelo, activa FROM areas '
        'WHERE etiqueta_modelo = ? OR nombre = ? COLLATE NOCASE',
        (cleaned, cleaned),
    ).fetchone()
    if direct is not None:
        return direct
    target = _plain(cleaned)
    if not target:
        return None
    for row in conn.execute('SELECT id, nombre, etiqueta_modelo, activa FROM areas').fetchall():
        if _plain(row['nombre']) == target or (row['etiqueta_modelo'] and _plain(row['etiqueta_modelo']) == target):
            return row
    return None


def _find_active_employee(
    conn: sqlite3.Connection,
    empleado_nombre: str,
    area_id: int | None = None,
) -> sqlite3.Row | None:
    target = _plain(empleado_nombre or '')
    if not target:
        return None
    query = (
        'SELECT e.id, e.nombre, e.cargo, e.area_id, a.nombre AS area_nombre, a.activa AS area_activa '
        'FROM empleados e JOIN areas a ON a.id = e.area_id WHERE e.activo = 1'
    )
    params: list[Any] = []
    if area_id is not None:
        query += ' AND e.area_id = ?'
        params.append(area_id)
    rows = conn.execute(query + ' ORDER BY e.nombre ASC', params).fetchall()
    for row in rows:
        if _plain(row['nombre']) == target:
            return row
    matches = [row for row in rows if target in _plain(row['nombre']) or _plain(row['nombre']) in target]
    return matches[0] if len(matches) == 1 else None


@lru_cache(maxsize=1)
def load_guides() -> list[dict[str, Any]]:
    return json.loads(GUIDES_PATH.read_text(encoding='utf-8'))


def obtener_ticket(
    conn: sqlite3.Connection,
    codigo: str | None = None,
    ticket_id: int | None = None,
) -> dict[str, Any]:
    if not codigo and ticket_id is None:
        return {'ok': False, 'error': 'Debes indicar un código de ticket o un identificador.'}
    query = (
        'SELECT t.id, t.codigo, t.cliente_nombre, t.mensaje, t.estado, '
        't.area_id, a.nombre AS area_nombre, t.empleado_id, e.nombre AS empleado_nombre, '
        't.requiere_revision, t.motivo_revision, t.etiqueta_predicha, t.confianza '
        'FROM tickets t '
        'LEFT JOIN areas a ON a.id = t.area_id '
        'LEFT JOIN empleados e ON e.id = t.empleado_id '
    )
    if ticket_id is not None:
        row = conn.execute(query + 'WHERE t.id = ?', (ticket_id,)).fetchone()
    else:
        row = conn.execute(query + 'WHERE UPPER(t.codigo) = UPPER(?)', (str(codigo).strip(),)).fetchone()
    if row is None:
        return {'ok': False, 'error': 'No se encontró ningún ticket con ese código o identificador.'}
    data = dict(row)
    data['requiere_revision'] = bool(data['requiere_revision'])
    return {'ok': True, 'resultado': data}


def clasificar_solicitud(texto: str) -> dict[str, Any]:
    cleaned = (texto or '').strip()
    if not cleaned:
        return {'ok': False, 'error': 'No se recibió texto para clasificar.'}
    try:
        if settings.agent_fail_classifier:
            raise RuntimeError('Servicio de predicción no disponible (fallo simulado).')
        model, sha = current_model()
        result = classify(model, cleaned)
    except Exception as exc:
        return {'ok': False, 'error': f'Servicio de predicción no disponible: {exc}'}

    if result['requires_clarification']:
        es_saludo = (result.get('reason') or '').strip() == 'Describe tu solicitud con más detalle.'
        return {
            'ok': True,
            'resultado': {
                'requires_clarification': True,
                'es_saludo': es_saludo,
                'reason': result['reason'],
                'etiqueta': None,
                'confianza': None,
                'margen': None,
                'probabilidades': {},
                'modelo_sha256': sha,
                'terminos_reconocidos': len(result['preprocessing']['tokens_transformed']),
            },
        }

    probs = dict(sorted(result['probabilities'].items(), key=lambda item: item[1], reverse=True))
    label = result['label']
    ordered_vals = list(probs.values())
    margen = round(ordered_vals[0] - ordered_vals[1], 6) if len(ordered_vals) >= 2 else ordered_vals[0]
    return {
        'ok': True,
        'resultado': {
            'requires_clarification': False,
            'es_saludo': False,
            'reason': None,
            'etiqueta': label,
            'confianza': probs[label],
            'margen': margen,
            'probabilidades': probs,
            'modelo_sha256': sha,
            'terminos_reconocidos': len(result['preprocessing']['tokens_transformed']),
        },
    }


def puntuar_areas_lexico(texto: str) -> dict[str, Any]:
    """Puntúa las seis áreas usando las palabras clave y títulos de `guias_areas.json` (tildes plegadas)."""
    tokens = {t for t in _plain(texto or '').split() if len(t) >= 3 and t not in _LEX_IGNORED}
    scores: dict[str, int] = {area: 0 for area in VALID_AREAS}
    terminos_por_area: dict[str, set[str]] = {area: set() for area in VALID_AREAS}

    for guide in load_guides():
        area = guide['area']
        if area not in scores:
            continue
        keywords = {
            _plain(w) for w in guide.get('palabras_clave', [])
            if _plain(w) and _plain(w) not in _LEX_IGNORED and len(_plain(w)) >= 3
        }
        title_tokens = {
            t for t in _plain(guide.get('titulo', '')).split()
            if len(t) >= 4 and t not in _LEX_IGNORED
        }
        kw_hits = tokens & keywords
        title_hits = (tokens & title_tokens) - kw_hits
        scores[area] += len(kw_hits) * 2 + len(title_hits)
        terminos_por_area[area].update(kw_hits | title_hits)

    ordered = sorted(scores.items(), key=lambda item: (-item[1], item[0]))
    top_area, top_score = ordered[0]
    second_score = ordered[1][1] if len(ordered) > 1 else 0
    if top_score == 0 or top_score == second_score:
        area_top = None
    else:
        area_top = top_area

    return {
        'ok': True,
        'resultado': {
            'scores': scores,
            'terminos_por_area': {k: sorted(v) for k, v in terminos_por_area.items() if v},
            'area_top': area_top,
            'score_top': top_score,
        },
    }


def segunda_opinion_area(
    llm: LLMClient | None,
    texto: str,
    ml_etiqueta: str | None = None,
    ml_confianza: float | None = None,
    lexico_top: str | None = None,
) -> dict[str, Any]:
    """Patrón 4 (Prompt chaining): consulta al LLM local una segunda opinión estructurada cuando el ML duda."""
    if llm is None:
        return {'ok': False, 'error': 'Cliente LLM no disponible para segunda opinión.'}
    messages = [
        {
            'role': 'system',
            'content': (
                'Eres un clasificador experto de soporte al cliente. Clasifica el mensaje del cliente en '
                f'exactamente UNA de las seis áreas: {", ".join(VALID_AREAS)}.\n'
                'Definición breve de cada área:\n'
                '- Soporte TI: acceso, contraseña, inicio de sesión, registro, errores de app/web/sistema, producto digital que no funciona.\n'
                '- Finanzas: facturas, boletas, comprobantes fiscales, cobros duplicados, reembolsos, reportes de facturación.\n'
                '- Ventas: cotizaciones, precios, contratación, cambio de plan o suscripción.\n'
                '- Marketing: cupones de descuento, códigos promocionales, campañas, sorteos, puntos de fidelidad.\n'
                '- Atención al Cliente: hablar con un operador humano, horarios, canales, quejas o seguimiento general de reclamos.\n'
                '- Logística: pedidos, envíos, rastreo, paquetes que no llegan, productos dañados o maltratados en entrega.\n'
                'Devuelve ÚNICAMENTE JSON válido con {"area": "<una de las 6>", "justificacion": "<máximo 180 caracteres>"}.'
            ),
        },
        {
            'role': 'user',
            'content': json.dumps(
                {
                    'mensaje_cliente': texto,
                    'senales_previas': {
                        'ml_etiqueta': ml_etiqueta,
                        'ml_confianza': round(ml_confianza, 3) if ml_confianza is not None else None,
                        'lexico_sugerido': lexico_top,
                    },
                },
                ensure_ascii=False,
            ),
        },
    ]
    try:
        raw = llm.chat_json(messages, schema=SECOND_OPINION_SCHEMA, max_tokens=120)
    except LLMError as exc:
        return {'ok': False, 'error': str(exc)}

    area = str(raw.get('area') or '').strip()
    if area not in VALID_AREAS:
        return {'ok': False, 'error': f'Área fuera de lista blanca en segunda opinión: {area!r}.'}
    just = ' '.join(str(raw.get('justificacion') or '').split())[:200]
    return {
        'ok': True,
        'resultado': {
            'area': area,
            'justificacion': just or f'El contenido del mensaje corresponde al área de {area}.',
        },
    }


def consultar_carga_area(
    conn: sqlite3.Connection,
    area_nombre: str | None = None,
    empleado_nombre: str | None = None,
    exclude_employee_ids: list[int] | None = None,
) -> dict[str, Any]:
    area: sqlite3.Row | None = None
    requested_emp: sqlite3.Row | None = None

    if area_nombre and area_nombre.strip():
        area = _find_area(conn, area_nombre)
        if area is None or not area['activa']:
            return {'ok': False, 'error': 'El área no existe o está inactiva.'}

    if empleado_nombre and empleado_nombre.strip():
        requested_emp = _find_active_employee(conn, empleado_nombre)
        if requested_emp is None:
            return {'ok': False, 'error': f'No se encontró un empleado activo llamado «{empleado_nombre.strip()}».'}
        if not requested_emp['area_activa']:
            return {'ok': False, 'error': f"El área «{requested_emp['area_nombre']}» del empleado está inactiva."}
        if area is not None and requested_emp['area_id'] != area['id']:
            return {
                'ok': False,
                'error': (
                    f"El empleado «{requested_emp['nombre']}» pertenece a «{requested_emp['area_nombre']}», "
                    f"no a «{area['nombre']}»."
                ),
            }
        if area is None:
            area = conn.execute(
                'SELECT id, nombre, etiqueta_modelo, activa FROM areas WHERE id = ?',
                (requested_emp['area_id'],),
            ).fetchone()

    if area is None:
        return {'ok': False, 'error': 'Debes indicar el nombre del área o del empleado.'}

    rows = conn.execute(
        f'SELECT e.id, e.nombre, e.cargo, '
        f'(SELECT COUNT(*) FROM tickets t WHERE t.empleado_id = e.id AND t.estado IN ({OPEN_SQL})) AS tickets_abiertos '
        f'FROM empleados e WHERE e.area_id = ? AND e.activo = 1 '
        f'ORDER BY tickets_abiertos ASC, e.nombre ASC',
        (area['id'],),
    ).fetchall()
    candidatos = [dict(r) for r in rows]
    excluded = set(exclude_employee_ids or [])
    disponibles = [c for c in candidatos if c['id'] not in excluded]
    suggested = None
    if requested_emp is not None:
        suggested = next((c for c in candidatos if c['id'] == requested_emp['id']), None)
    if suggested is None and disponibles:
        suggested = disponibles[0]
    elif suggested is None and not excluded and candidatos:
        suggested = candidatos[0]

    return {
        'ok': True,
        'resultado': {
            'area_id': area['id'],
            'area_nombre': area['nombre'],
            'etiqueta_modelo': area['etiqueta_modelo'],
            'empleados_activos': len(candidatos),
            'candidatos': candidatos,
            'candidatos_disponibles': disponibles,
            'sin_mas_empleados': bool(excluded and not disponibles),
            'empleado_sugerido': suggested,
        },
    }


def buscar_guia_area(area_nombre: str, consulta: str) -> dict[str, Any]:
    cleaned_area = _plain(area_nombre or '')
    guides = [g for g in load_guides() if _plain(g['area']) == cleaned_area]
    if not guides:
        return {'ok': False, 'error': f'No hay guías internas registradas para el área «{area_nombre}».'}
    query_tokens = {t for t in _plain(consulta or '').split() if len(t) >= 3 and t not in _LEX_IGNORED}
    best = guides[0]
    best_score = 0
    for guide in guides:
        keywords = {
            _plain(w) for w in guide.get('palabras_clave', [])
            if _plain(w) and _plain(w) not in _LEX_IGNORED and len(_plain(w)) >= 3
        }
        title_tokens = {t for t in _plain(guide.get('titulo', '')).split() if len(t) >= 4 and t not in _LEX_IGNORED}
        step_tokens = {
            t for step in guide.get('pasos', [])
            for t in _plain(step).split()
            if len(t) >= 4 and t not in _LEX_IGNORED
        }
        score = (
            len(query_tokens & keywords) * 2
            + len(query_tokens & title_tokens)
            + len(query_tokens & step_tokens)
        )
        if score > best_score:
            best_score = score
            best = guide
    if best_score == 0:
        coincidencia = 'baja'
    elif best_score >= 2:
        coincidencia = 'alta'
    else:
        coincidencia = 'media'
    return {
        'ok': True,
        'resultado': {
            'codigo': best['codigo'],
            'area': best['area'],
            'titulo': best['titulo'],
            'pasos': best['pasos'],
            'datos_a_verificar': best['datos_a_verificar'],
            'coincidencia': coincidencia,
            'puntaje': best_score,
        },
    }


def consultar_resumen_operativo(
    conn: sqlite3.Connection,
    tipo: str,
    area_nombre: str | None = None,
    codigo_ticket: str | None = None,
) -> dict[str, Any]:
    if tipo == 'revision_manual':
        total = conn.execute("SELECT COUNT(*) FROM tickets WHERE estado = 'revision_manual'").fetchone()[0]
        rows = conn.execute(
            'SELECT t.id, t.codigo, t.cliente_nombre, t.mensaje, t.motivo_revision, t.creado_en '
            "FROM tickets t WHERE t.estado = 'revision_manual' ORDER BY t.id DESC LIMIT 10"
        ).fetchall()
        carga = _areas_load(conn)
        return {
            'ok': True,
            'resultado': {
                'tipo': 'revision_manual',
                'total_revision_manual': total,
                'tickets': [dict(r) for r in rows],
                'carga_por_area': carga,
            },
        }

    if tipo == 'carga_areas':
        area_row = None
        if area_nombre:
            area_row = _find_area(conn, area_nombre)
            if area_row is None:
                return {'ok': False, 'error': f'No se encontró el área «{area_nombre}».'}
        return {
            'ok': True,
            'resultado': {
                'tipo': 'carga_areas',
                'areas': _areas_load(conn, area_id=area_row['id'] if area_row else None, include_employees=True),
            },
        }

    if tipo == 'empleados_area':
        area_row = None
        if area_nombre:
            area_row = _find_area(conn, area_nombre)
            if area_row is None:
                return {'ok': False, 'error': f'No se encontró el área «{area_nombre}».'}
        areas_data = _areas_load(conn, area_id=area_row['id'] if area_row else None, include_employees=True)
        return {
            'ok': True,
            'resultado': {
                'tipo': 'empleados_area',
                'areas': [
                    {
                        'area_nombre': a['area_nombre'],
                        'empleados_activos': a['empleados_activos'],
                        'empleados': [
                            {
                                'nombre': e['nombre'],
                                'cargo': e['cargo'],
                                'tickets_abiertos': e['tickets_abiertos'],
                            }
                            for e in a['empleados']
                        ],
                    }
                    for a in areas_data
                ],
            },
        }

    if tipo == 'tickets_abiertos':
        params: list[Any] = []
        where = f't.estado IN ({OPEN_SQL})'
        area_match = None
        if area_nombre:
            area = _find_area(conn, area_nombre)
            if area is None:
                return {'ok': False, 'error': f'No se encontró el área «{area_nombre}».'}
            area_match = area['nombre']
            where += ' AND t.area_id = ?'
            params.append(area['id'])
        rows = conn.execute(
            f'SELECT t.estado, COUNT(*) AS cantidad FROM tickets t WHERE {where} GROUP BY t.estado',
            params,
        ).fetchall()
        por_estado = {r['estado']: r['cantidad'] for r in rows}
        ticket_rows = conn.execute(
            f'SELECT t.codigo, t.cliente_nombre, t.estado, a.nombre AS area_nombre, '
            f'e.nombre AS empleado_nombre, substr(t.mensaje, 1, 55) AS resumen_mensaje '
            f'FROM tickets t LEFT JOIN areas a ON a.id = t.area_id LEFT JOIN empleados e ON e.id = t.empleado_id '
            f'WHERE {where} ORDER BY t.id DESC LIMIT 10',
            params,
        ).fetchall()
        return {
            'ok': True,
            'resultado': {
                'tipo': 'tickets_abiertos',
                'area_filtro': area_match,
                'total_abiertos': sum(por_estado.values()),
                'por_estado': por_estado,
                'tickets': [dict(r) for r in ticket_rows],
            },
        }

    if tipo == 'estado_ticket':
        if not codigo_ticket:
            return {'ok': False, 'error': 'Indica el código del ticket (TK-...) para consultar su estado.'}
        row = conn.execute(
            'SELECT t.id, t.codigo, t.cliente_nombre, t.estado, t.requiere_revision, t.motivo_revision, '
            'a.nombre AS area_nombre, e.nombre AS empleado_nombre, t.actualizado_en '
            'FROM tickets t LEFT JOIN areas a ON a.id = t.area_id LEFT JOIN empleados e ON e.id = t.empleado_id '
            'WHERE UPPER(t.codigo) = UPPER(?)',
            (codigo_ticket.strip(),),
        ).fetchone()
        if row is None:
            return {'ok': False, 'error': f'No se encontró el ticket «{codigo_ticket}».'}
        data = dict(row)
        data['requiere_revision'] = bool(data['requiere_revision'])
        return {'ok': True, 'resultado': {'tipo': 'estado_ticket', 'ticket': data}}

    return {'ok': False, 'error': f'Tipo de consulta operativa no permitido: {tipo}.'}


def _areas_load(
    conn: sqlite3.Connection,
    *,
    area_id: int | None = None,
    include_employees: bool = False,
) -> list[dict[str, Any]]:
    where = 'WHERE a.activa = 1'
    params: list[Any] = []
    if area_id is not None:
        where += ' AND a.id = ?'
        params.append(area_id)
    areas = conn.execute(
        f'SELECT a.id, a.nombre, '
        f'(SELECT COUNT(*) FROM tickets t WHERE t.area_id = a.id AND t.estado IN ({OPEN_SQL})) AS tickets_abiertos, '
        f'(SELECT COUNT(*) FROM empleados e WHERE e.area_id = a.id AND e.activo = 1) AS empleados_activos '
        f'FROM areas a {where} ORDER BY a.nombre',
        params,
    ).fetchall()
    summary = []
    for area in areas:
        emp_rows = conn.execute(
            f'SELECT e.id, e.nombre, e.cargo, '
            f'(SELECT COUNT(*) FROM tickets t WHERE t.empleado_id = e.id AND t.estado IN ({OPEN_SQL})) AS tickets_abiertos '
            f'FROM empleados e WHERE e.area_id = ? AND e.activo = 1 '
            f'ORDER BY tickets_abiertos ASC, e.nombre ASC',
            (area['id'],),
        ).fetchall()
        empleados = [dict(r) for r in emp_rows]
        item: dict[str, Any] = {
            'area_id': area['id'],
            'area_nombre': area['nombre'],
            'tickets_abiertos': area['tickets_abiertos'],
            'empleados_activos': area['empleados_activos'],
            'empleado_menor_carga': empleados[0] if empleados else None,
        }
        if include_employees:
            item['empleados'] = empleados
        summary.append(item)
    return summary


def aplicar_asignacion_ticket(
    conn: sqlite3.Connection,
    ticket_id: int,
    area_id: int,
    empleado_id: int | None = None,
    nota: str | None = None,
) -> dict[str, Any]:
    """Mutación controlada reservada al flujo Human in the loop."""
    changes: dict[str, Any] = {'area_id': area_id, 'empleado_id': empleado_id, 'nota': nota}
    try:
        updated = update_ticket(conn, ticket_id, changes, actor='agente_aprobado')
    except RoutingError:
        conn.rollback()
        raise
    return {
        'ok': True,
        'resultado': {
            'ticket_id': updated['id'],
            'codigo': updated['codigo'],
            'area_id': updated['area_id'],
            'empleado_id': updated['empleado_id'],
            'estado': updated['estado'],
            'corregido': bool(updated['corregido']),
        },
    }


class ToolRunner:
    """Ejecutor central en lista blanca que acota llamadas y construye la traza auditable."""

    def __init__(
        self,
        conn: sqlite3.Connection,
        max_calls: int | None = None,
        allow_write: bool = False,
        llm: LLMClient | None = None,
    ) -> None:
        self.conn = conn
        self.max_calls = max_calls if max_calls is not None else settings.agent_max_tool_calls
        self.allow_write = allow_write
        self.llm = llm
        self.traces: list[dict[str, Any]] = []
        self.calls: int = 0
        self.limit_reached: bool = False

    def run(self, name: str, **kwargs: Any) -> dict[str, Any]:
        started = time.perf_counter()
        clean_args = {k: v for k, v in kwargs.items() if v is not None}

        if name not in ALLOWED_TOOLS:
            out = {'ok': False, 'error': f'Herramienta «{name}» no permitida.'}
            self._record(name, clean_args, out, started)
            return out

        if name in WRITE_TOOLS and not self.allow_write:
            out = {'ok': False, 'error': 'Operación de escritura bloqueada: requiere aprobación humana.'}
            self._record(name, clean_args, out, started)
            return out

        if self.calls >= self.max_calls:
            self.limit_reached = True
            out = {
                'ok': False,
                'error': f'Límite de llamadas a herramientas alcanzado ({self.max_calls}/{self.max_calls}).',
            }
            self._record(name, clean_args, out, started)
            return out

        self.calls += 1
        if name == 'obtener_ticket':
            out = obtener_ticket(self.conn, **kwargs)
        elif name == 'clasificar_solicitud':
            out = clasificar_solicitud(**kwargs)
        elif name == 'puntuar_areas_lexico':
            out = puntuar_areas_lexico(**kwargs)
        elif name == 'segunda_opinion_area':
            out = segunda_opinion_area(self.llm, **kwargs)
        elif name == 'consultar_carga_area':
            out = consultar_carga_area(self.conn, **kwargs)
        elif name == 'buscar_guia_area':
            out = buscar_guia_area(**kwargs)
        elif name == 'consultar_resumen_operativo':
            out = consultar_resumen_operativo(self.conn, **kwargs)
        elif name == 'aplicar_asignacion_ticket':
            out = aplicar_asignacion_ticket(self.conn, **kwargs)
        else:  # pragma: no cover - protegido por ALLOWED_TOOLS
            out = {'ok': False, 'error': f'Herramienta «{name}» no implementada.'}

        self._record(name, clean_args, out, started)
        return out

    def _record(self, name: str, args: dict[str, Any], out: dict[str, Any], started: float) -> None:
        ms = max(0, int((time.perf_counter() - started) * 1000))
        self.traces.append({
            'nombre': name,
            'args': args,
            'ok': bool(out.get('ok')),
            'resultado': out.get('resultado'),
            'error': out.get('error'),
            'ms': ms,
        })
