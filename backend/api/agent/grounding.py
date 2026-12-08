"""Validador determinista de grounding (§5.6): impide entidades inventadas o no mencionadas."""
from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass, field
from typing import Any

from api.agent.context import SessionContext
from api.agent.references import FREE_TEXT_PREFIX_RE, fold_text
from api.agent.schemas import RouterDecision

PLACEHOLDER_TOKENS = frozenset({
    'nombre', 'empleado', 'asignado', 'asignada', 'ejemplo', 'xxx',
    'placeholder', 'desconocido', 'ninguno', 'null', 'none', 'pendiente',
    'usuario', 'operador', 'persona', 'agente', 'disponible',
})
PLACEHOLDER_NAMES = frozenset({
    'juan perez', 'maria perez', 'fulano', 'mengano', 'john doe', 'jane doe',
    'n/a', 'na', 'sin asignar', 'por definir',
    'nombre del empleado', 'nombre del empleado asignado',
    'empleado asignado', 'empleado disponible', 'empleado de menor carga',
})
GENERIC_EMPLOYEE_RE = re.compile(
    r'^(?:un|una|algun|alguna|otro|otra|cualquier|el\s+que\s+tenga\s+menos\s+carga|'
    r'el\s+de\s+menor\s+carga|el\s+disponible|alguien|nadie)'
    r'(?:\s+(?:empleado|persona|agente|tecnico|analista))?$'
)
BRACKET_PLACEHOLDER_RE = re.compile(r'[<>\[\]{}]')

# Sinónimos de áreas (los más específicos primero para evitar colisiones)
AREA_SYNONYMS: dict[str, tuple[str, ...]] = {
    'Soporte TI': (
        'soporte de ti', 'soporte ti', 'soporte tecnico', 'mesa de ayuda',
        'sistemas', 'informatica', 'ti', 'it',
    ),
    'Atención al Cliente': (
        'atencion al cliente', 'servicio al cliente', 'atencion', 'sac',
    ),
    'Logística': (
        'logistica', 'despachos', 'despacho', 'envios', 'envio', 'entregas',
    ),
    'Finanzas': (
        'finanzas', 'facturacion', 'cobranzas', 'cobranza', 'cobros', 'contabilidad',
    ),
    'Ventas': (
        'ventas', 'comercial', 'cotizaciones',
    ),
    'Marketing': (
        'marketing', 'promociones', 'campanas', 'mercadeo', 'publicidad',
    ),
}

# Fallback para detectar un nombre propio desconocido escrito tras "a/para <Nombre Apellido>"
UNKNOWN_PERSON_AFTER_PREP_RE = re.compile(
    r'\b(?:as[ií]gn(?:a|ar|alo|ala)|reas[ií]gn(?:a|ar|alo|ala)|c[aá]mbi(?:a|ar|alo|ala)|'
    r'der[ií]v(?:a|ar|alo|ala)|p[aá]s(?:a|ar|alo|ala))\b[^.\n]{0,30}?\b(?:a|para)\s+'
    r'([A-ZÁÉÍÓÚÑ][a-záéíóúñ]{2,}(?:\s+[A-ZÁÉÍÓÚÑ][a-záéíóúñ]{2,})?)\b',
    re.IGNORECASE,
)
_NON_PERSON_FIRST_WORDS = frozenset({
    'soporte', 'finanzas', 'ventas', 'marketing', 'atencion', 'logistica',
    'area', 'departamento', 'ticket', 'cliente', 'otro', 'otra', 'un', 'una', 'el', 'la',
})


@dataclass
class GroundedEntities:
    area: dict[str, Any] | None = None
    empleado: dict[str, Any] | None = None
    area_filtro: dict[str, Any] | None = None
    descartes: list[dict[str, str]] = field(default_factory=list)
    necesita_aclaracion: bool = False
    mensaje_aclaracion: str | None = None
    sugerencias: list[dict[str, str]] = field(default_factory=list)

    def to_audit_dict(self) -> dict[str, Any]:
        return {
            'area': self.area['nombre'] if self.area else None,
            'empleado': self.empleado['nombre'] if self.empleado else None,
            'area_filtro': self.area_filtro['nombre'] if self.area_filtro else None,
            'descartes': list(self.descartes),
            'necesita_aclaracion': self.necesita_aclaracion,
        }


def _phrase_in_text(phrase: str, folded_msg: str) -> bool:
    if not phrase:
        return False
    return bool(re.search(r'(?<![a-z0-9])' + re.escape(phrase) + r'(?![a-z0-9])', folded_msg))


def _load_active_areas(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute(
        'SELECT id, nombre, etiqueta_modelo, activa FROM areas WHERE activa = 1 ORDER BY length(nombre) DESC'
    ).fetchall()
    return [dict(r) for r in rows]


def _load_active_employees(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute(
        'SELECT e.id, e.nombre, e.cargo, e.area_id, a.nombre AS area_nombre, a.activa AS area_activa '
        'FROM empleados e JOIN areas a ON a.id = e.area_id '
        'WHERE e.activo = 1 AND a.activa = 1 ORDER BY length(e.nombre) DESC, e.nombre ASC'
    ).fetchall()
    return [dict(r) for r in rows]


def _resolve_area_by_name(areas: list[dict[str, Any]], raw_name: str) -> dict[str, Any] | None:
    target = fold_text(raw_name)
    if not target:
        return None
    for area in areas:
        if fold_text(area['nombre']) == target:
            return area
        if area.get('etiqueta_modelo') and fold_text(area['etiqueta_modelo']) == target:
            return area
    for canonical, synonyms in AREA_SYNONYMS.items():
        if target in synonyms or target == fold_text(canonical):
            for area in areas:
                if fold_text(area['nombre']) == fold_text(canonical):
                    return area
    return None


def _area_mentioned_in_message(area: dict[str, Any], folded_msg: str) -> bool:
    canonical_folded = fold_text(area['nombre'])
    if _phrase_in_text(canonical_folded, folded_msg):
        return True
    for canonical, synonyms in AREA_SYNONYMS.items():
        if fold_text(canonical) == canonical_folded:
            if any(_phrase_in_text(syn, folded_msg) for syn in synonyms):
                return True
    return False


def detect_area_in_message(conn: sqlite3.Connection, message: str) -> dict[str, Any] | None:
    areas = _load_active_areas(conn)
    folded_msg = fold_text(message)
    # 1. Nombre exacto de área
    for area in areas:
        if _phrase_in_text(fold_text(area['nombre']), folded_msg):
            return area
    # 2. Sinónimos ordenados por longitud descendente
    candidates: list[tuple[int, str, str]] = []
    for canonical, synonyms in AREA_SYNONYMS.items():
        for syn in synonyms:
            candidates.append((len(syn), syn, canonical))
    for _, syn, canonical in sorted(candidates, key=lambda item: -item[0]):
        if _phrase_in_text(syn, folded_msg):
            for area in areas:
                if fold_text(area['nombre']) == fold_text(canonical):
                    return area
    return None


def _match_employees(employees: list[dict[str, Any]], query: str) -> list[dict[str, Any]]:
    target = fold_text(query)
    if not target:
        return []
    exact = [e for e in employees if fold_text(e['nombre']) == target]
    if exact:
        return exact
    partial = [
        e for e in employees
        if target in fold_text(e['nombre']) or fold_text(e['nombre']) in target
    ]
    if partial:
        return partial
    q_tokens = [t for t in re.findall(r'[a-z0-9]+', target) if len(t) >= 4]
    if not q_tokens:
        return []
    return [
        e for e in employees
        if any(t in re.findall(r'[a-z0-9]+', fold_text(e['nombre'])) for t in q_tokens)
    ]


def _employee_mentioned_in_message(raw_value: str, folded_msg: str) -> bool:
    tokens = [t for t in re.findall(r'[a-z0-9]+', fold_text(raw_value)) if len(t) >= 4]
    if not tokens:
        return False
    return any(_phrase_in_text(tok, folded_msg) for tok in tokens)


def _is_placeholder(raw_value: str) -> bool:
    if BRACKET_PLACEHOLDER_RE.search(raw_value):
        return True
    folded = fold_text(raw_value)
    if folded in PLACEHOLDER_NAMES:
        return True
    tokens = set(re.findall(r'[a-z0-9]+', folded))
    # Si contiene palabras típicas de plantilla como "nombre", "empleado", "asignado", "ejemplo"
    if tokens & PLACEHOLDER_TOKENS:
        return True
    return False


def _focus_area_employees(conn: sqlite3.Connection, ctx: SessionContext, fallback_area: dict[str, Any] | None) -> list[dict[str, Any]]:
    area_id = fallback_area['id'] if fallback_area else None
    if area_id is None and ctx.ticket_foco and ctx.ticket_foco.get('codigo'):
        row = conn.execute(
            'SELECT area_id FROM tickets WHERE UPPER(codigo) = UPPER(?)',
            (ctx.ticket_foco['codigo'],),
        ).fetchone()
        if row and row['area_id']:
            area_id = row['area_id']
    if area_id is not None:
        rows = conn.execute(
            'SELECT id, nombre FROM empleados WHERE activo = 1 AND area_id = ? ORDER BY nombre ASC',
            (area_id,),
        ).fetchall()
        if rows:
            return [dict(r) for r in rows]
    rows = conn.execute('SELECT id, nombre FROM empleados WHERE activo = 1 ORDER BY nombre ASC LIMIT 5').fetchall()
    return [dict(r) for r in rows]


def _detect_employee_in_message(
    employees: list[dict[str, Any]],
    folded_msg: str,
) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    # 1. Nombre completo exacto en el mensaje
    for emp in employees:
        if _phrase_in_text(fold_text(emp['nombre']), folded_msg):
            return emp, [emp]
    # 2. Primer nombre o apellido único (≥ 4 letras) tras preposición "a/para/con"
    prep_match = re.search(r'\b(?:a|para|con)\s+([a-z]{4,})\b', folded_msg)
    if prep_match:
        token = prep_match.group(1)
        if token not in _NON_PERSON_FIRST_WORDS:
            matches = [
                emp for emp in employees
                if token in re.findall(r'[a-z0-9]+', fold_text(emp['nombre']))
            ]
            if len(matches) == 1:
                return matches[0], matches
            if len(matches) > 1:
                return None, matches
    return None, []


def ground(
    conn: sqlite3.Connection,
    decision: RouterDecision,
    message: str,
    ctx: SessionContext,
) -> GroundedEntities:
    """Valida todas las entidades propuestas por el router contra SQLite y el mensaje actual."""
    result = GroundedEntities()
    folded_msg = fold_text(message)
    areas = _load_active_areas(conn)
    employees = _load_active_employees(conn)

    # --- 1. Validar área objetivo ---
    detected_area = detect_area_in_message(conn, message)
    if decision.area_objetivo:
        resolved = _resolve_area_by_name(areas, decision.area_objetivo)
        if resolved is None:
            result.descartes.append({
                'campo': 'area_objetivo',
                'valor': decision.area_objetivo,
                'motivo': 'inexistente',
            })
        elif not _area_mentioned_in_message(resolved, folded_msg):
            result.descartes.append({
                'campo': 'area_objetivo',
                'valor': decision.area_objetivo,
                'motivo': 'no_mencionada',
            })
        else:
            result.area = resolved
    if result.area is None and detected_area is not None:
        # Solo adopta el área detectada si el mensaje no es texto libre de cliente "Clasifica: ..."
        if not FREE_TEXT_PREFIX_RE.match(folded_msg):
            result.area = detected_area

    # --- 2. Validar área filtro (consultas operativas) ---
    if decision.area_filtro:
        resolved_f = _resolve_area_by_name(areas, decision.area_filtro)
        if resolved_f is None:
            result.descartes.append({
                'campo': 'area_filtro',
                'valor': decision.area_filtro,
                'motivo': 'inexistente',
            })
        elif not _area_mentioned_in_message(resolved_f, folded_msg):
            result.descartes.append({
                'campo': 'area_filtro',
                'valor': decision.area_filtro,
                'motivo': 'no_mencionada',
            })
        else:
            result.area_filtro = resolved_f
    if result.area_filtro is None and detected_area is not None:
        result.area_filtro = detected_area

    # --- 3. Validar empleado objetivo ---
    direct_emp, direct_matches = _detect_employee_in_message(employees, folded_msg)
    if len(direct_matches) > 1 and direct_emp is None:
        result.necesita_aclaracion = True
        names = ', '.join(f"**{m['nombre']}** ({m['area_nombre']})" for m in direct_matches)
        result.mensaje_aclaracion = f'Encontré varios empleados activos con ese nombre: {names}. ¿A cuál te refieres?'
        result.sugerencias = [
            {'label': f"{m['nombre']} ({m['area_nombre']})", 'mensaje': f"Asigna el ticket a {m['nombre']}"}
            for m in direct_matches
        ]
        return result

    raw_emp = decision.empleado_objetivo
    if raw_emp:
        folded_emp = fold_text(raw_emp)
        if GENERIC_EMPLOYEE_RE.match(folded_emp):
            result.descartes.append({'campo': 'empleado_objetivo', 'valor': raw_emp, 'motivo': 'generico'})
        elif _is_placeholder(raw_emp) and not _employee_mentioned_in_message(raw_emp, folded_msg):
            result.descartes.append({'campo': 'empleado_objetivo', 'valor': raw_emp, 'motivo': 'marcador'})
        elif not _employee_mentioned_in_message(raw_emp, folded_msg):
            # El LLM copió o inventó un nombre que el operador NO escribió (H4/H5)
            motivo = 'marcador' if _is_placeholder(raw_emp) else 'no_mencionado'
            result.descartes.append({'campo': 'empleado_objetivo', 'valor': raw_emp, 'motivo': motivo})
        else:
            # El operador SÍ escribió este nombre en el mensaje actual
            matches = _match_employees(employees, raw_emp)
            if len(matches) == 1:
                result.empleado = matches[0]
            elif len(matches) > 1:
                result.necesita_aclaracion = True
                names = ', '.join(f"**{m['nombre']}** ({m['area_nombre']})" for m in matches)
                result.mensaje_aclaracion = f'Hay varios empleados activos que coinciden con «{raw_emp}»: {names}. ¿A cuál te refieres?'
                result.sugerencias = [
                    {'label': f"{m['nombre']} ({m['area_nombre']})", 'mensaje': f"Asigna el ticket a {m['nombre']}"}
                    for m in matches
                ]
                return result
            else:
                result.descartes.append({'campo': 'empleado_objetivo', 'valor': raw_emp, 'motivo': 'inexistente'})
                result.necesita_aclaracion = True
                suggestions_emps = _focus_area_employees(conn, ctx, result.area)
                result.mensaje_aclaracion = (
                    f'No hay un empleado activo llamado **{raw_emp.strip()}**. '
                    'Puedes elegir uno de los empleados activos disponibles:'
                )
                result.sugerencias = [
                    {'label': e['nombre'], 'mensaje': f"Asigna el ticket a {e['nombre']}"}
                    for e in suggestions_emps
                ]
                return result

    if result.empleado is None and direct_emp is not None:
        result.empleado = direct_emp

    # Fallback: el operador escribió explícitamente "asígnalo a <Nombre Desconocido>" pero el LLM dejó empleado_objetivo=None
    if result.empleado is None and result.area is None:
        unk = UNKNOWN_PERSON_AFTER_PREP_RE.search(message)
        if unk:
            candidate = unk.group(1).strip()
            first_word = fold_text(candidate.split()[0])
            if first_word not in _NON_PERSON_FIRST_WORDS:
                matches = _match_employees(employees, candidate)
                if len(matches) == 1:
                    result.empleado = matches[0]
                elif not matches:
                    result.descartes.append({'campo': 'empleado_objetivo', 'valor': candidate, 'motivo': 'inexistente'})
                    result.necesita_aclaracion = True
                    suggestions_emps = _focus_area_employees(conn, ctx, result.area)
                    result.mensaje_aclaracion = (
                        f'No hay un empleado activo llamado **{candidate}**. '
                        'Puedes elegir uno de los empleados activos disponibles:'
                    )
                    result.sugerencias = [
                        {'label': e['nombre'], 'mensaje': f"Asigna el ticket a {e['nombre']}"}
                        for e in suggestions_emps
                    ]
                    return result

    # --- 4. Coherencia empleado <-> área ---
    if result.empleado is not None and result.area is not None:
        if result.empleado['area_id'] != result.area['id']:
            result.necesita_aclaracion = True
            result.mensaje_aclaracion = (
                f"**{result.empleado['nombre']}** pertenece a **{result.empleado['area_nombre']}**, "
                f"no a **{result.area['nombre']}**. ¿Cómo prefieres continuar?"
            )
            result.sugerencias = [
                {
                    'label': f"Asignar a {result.empleado['nombre']} ({result.empleado['area_nombre']})",
                    'mensaje': f"Asigna el ticket a {result.empleado['nombre']}",
                },
                {
                    'label': f"Proponer en {result.area['nombre']} (menor carga)",
                    'mensaje': f"Asigna el ticket al área de {result.area['nombre']}",
                },
            ]
            return result

    return result
