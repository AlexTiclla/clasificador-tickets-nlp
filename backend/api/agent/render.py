"""Plantillas deterministas en Markdown (§5.8): los datos se rinden con código y el LLM solo interpreta."""
from __future__ import annotations

import re
from typing import Any

AGENT_RESPONSE_FORMAT = 'markdown'

_LEADING_SUMMARY_RE = re.compile(r'^(?:Resumen|Justificaci[oó]n|Respuesta)\s*:\s*', re.IGNORECASE)
_NOTA_SPLIT_RE = re.compile(r'(?i)\bNOTA\s*:')
_SENTENCE_END_RE = re.compile(r'^(.*[.!?])(?:\s+[^.!?]*)?$', re.DOTALL)


def _cell(value: Any, default: str = '—') -> str:
    if value is None or value == '':
        return default
    return str(value).replace('|', '\\|').replace('\n', ' ').strip()


def _pct(value: float | None) -> str:
    if value is None:
        return '—'
    return f'{value * 100:.1f} %'


def trim_truncated_text(text: str) -> str:
    """Cierra limpiamente en la última frase completa si el LLM cortó por `done_reason='length'`."""
    cleaned = (text or '').strip()
    if not cleaned:
        return ''
    if cleaned[-1] in '.!?':
        return cleaned
    match = _SENTENCE_END_RE.match(cleaned)
    if match and match.group(1).strip():
        return match.group(1).strip()
    # Si no hubo punto todavía, recorta al último espacio para no cortar a mitad de palabra
    if ' ' in cleaned:
        return cleaned.rsplit(' ', 1)[0].rstrip(',;:') + '.'
    return cleaned + '.'


def clean_triage_llm_reply(
    raw_text: str,
    *,
    area_nombre: str,
    empleado_nombre: str | None,
    guia_codigo: str,
    guia_titulo: str,
    guia_coincidencia: str = 'alta',
    truncated: bool = False,
) -> tuple[str, str]:
    """Separa `NOTA:` en cualquier posición (H10), quita prefijo `Resumen:` (H11) y respeta `guia_coincidencia`."""
    parts = _NOTA_SPLIT_RE.split(raw_text or '', maxsplit=1)
    body_raw = parts[0].strip()
    note_raw = parts[1].strip() if len(parts) > 1 else ''

    if truncated:
        body_raw = trim_truncated_text(body_raw)

    body_lines = []
    for line in body_raw.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        stripped = _LEADING_SUMMARY_RE.sub('', stripped).strip()
        if stripped:
            body_lines.append(stripped)
    body = ' '.join(body_lines).strip()
    body = _LEADING_SUMMARY_RE.sub('', body).strip()

    low_match = guia_coincidencia == 'baja'
    if note_raw:
        note_first = ' '.join(note_raw.splitlines()).strip()
        if not low_match and guia_codigo and guia_codigo != 'SIN-GUIA' and guia_codigo.upper() not in note_first.upper():
            note_first = f'[{guia_codigo}] {note_first}'
        nota = note_first[:250].rstrip()
    else:
        nota = build_default_note(
            area_nombre=area_nombre,
            empleado_nombre=empleado_nombre,
            guia_codigo=guia_codigo,
            guia_titulo=guia_titulo,
            guia_coincidencia=guia_coincidencia,
        )

    return body, nota


def build_default_note(
    *,
    area_nombre: str,
    empleado_nombre: str | None,
    guia_codigo: str,
    guia_titulo: str,
    guia_coincidencia: str = 'alta',
) -> str:
    assignee = f' Asignar a {empleado_nombre}.' if empleado_nombre else ''
    if guia_coincidencia == 'baja' or not guia_codigo or guia_codigo == 'SIN-GUIA':
        return f'Triaje IA: área {area_nombre} (procedimiento general del área).{assignee}'[:250]
    return f'Triaje IA: área {area_nombre} según guía {guia_codigo} ({guia_titulo}).{assignee}'[:250]


def _render_areas_load_table(areas: list[dict[str, Any]]) -> list[str]:
    if not areas:
        return ['_No hay áreas activas registradas._']
    lines = [
        '| Área | Tickets abiertos | Empleados activos | Menor carga |',
        '| --- | ---: | ---: | --- |',
    ]
    for area in areas:
        emp = area.get('empleado_menor_carga')
        if emp and emp.get('nombre'):
            menor = f"{emp['nombre']} ({emp.get('tickets_abiertos', 0)} abiertos)"
        else:
            menor = 'Sin empleados activos'
        lines.append(
            f"| **{_cell(area.get('area_nombre'))}** | {area.get('tickets_abiertos', 0)} | "
            f"{area.get('empleados_activos', 0)} | {_cell(menor)} |"
        )
    return lines


def render_operational(data: dict[str, Any], insight: str | None = None) -> tuple[str, list[str]]:
    """Genera Markdown exacto desde los datos de SQLite y devuelve también los códigos listados."""
    tipo = data.get('tipo')
    listed_codes: list[str] = []
    sections: list[str] = []

    if tipo == 'empleados_area':
        areas = data.get('areas') or []
        if not areas:
            sections.append('No se encontraron áreas activas.')
        for area in areas:
            emps = area.get('empleados') or []
            sections.append(f"### Empleados — {area['area_nombre']} ({area.get('empleados_activos', len(emps))} activos)")
            if not emps:
                sections.append('_No hay empleados activos en esta área._')
            else:
                table = [
                    '| Empleado | Cargo | Tickets abiertos |',
                    '| --- | --- | ---: |',
                ]
                for e in emps:
                    table.append(
                        f"| **{_cell(e.get('nombre'))}** | {_cell(e.get('cargo'))} | {e.get('tickets_abiertos', 0)} |"
                    )
                sections.append('\n'.join(table))
        return '\n\n'.join(sections), listed_codes

    if tipo == 'carga_areas':
        areas = data.get('areas') or []
        sections.append('### Carga actual por área')
        sections.append('\n'.join(_render_areas_load_table(areas)))
        if insight:
            sections.append(f'> {insight.strip()}')
        return '\n\n'.join(sections), listed_codes

    if tipo == 'revision_manual':
        total = int(data.get('total_revision_manual', 0))
        tickets = data.get('tickets') or []
        listed_codes = [t['codigo'] for t in tickets if t.get('codigo')]
        sections.append(f'### Tickets en revisión manual ({total})')
        if not tickets:
            sections.append('No hay tickets en revisión manual.')
        else:
            table = [
                '| Código | Cliente | Motivo | Mensaje |',
                '| --- | --- | --- | --- |',
            ]
            for tk in tickets:
                msg = (tk.get('mensaje') or '').strip()
                if len(msg) > 70:
                    msg = msg[:67].rstrip() + '…'
                table.append(
                    f"| `{_cell(tk.get('codigo'))}` | {_cell(tk.get('cliente_nombre'))} | "
                    f"{_cell(tk.get('motivo_revision'))} | {_cell(msg)} |"
                )
            sections.append('\n'.join(table))
            if total > len(tickets):
                sections.append(f'_…y {total - len(tickets)} tickets más en revisión manual._')

        carga = data.get('carga_por_area') or []
        sections.append('### Carga actual por área')
        sections.append('\n'.join(_render_areas_load_table(carga)))
        if insight:
            sections.append(f'> {insight.strip()}')
        return '\n\n'.join(sections), listed_codes

    if tipo == 'tickets_abiertos':
        total = int(data.get('total_abiertos', 0))
        area_filtro = data.get('area_filtro')
        por_estado = data.get('por_estado') or {}
        tickets = data.get('tickets') or []
        listed_codes = [t['codigo'] for t in tickets if t.get('codigo')]
        heading = f'### Tickets abiertos — {area_filtro} ({total})' if area_filtro else f'### Tickets abiertos ({total})'
        sections.append(heading)
        if por_estado:
            summary_bits = ', '.join(f'**{k}**: {v}' for k, v in sorted(por_estado.items()))
            sections.append(f'Distribución por estado: {summary_bits}.')
        if not tickets:
            sections.append('No hay tickets abiertos que coincidan con el filtro.')
        else:
            table = [
                '| Código | Cliente | Estado | Área | Empleado |',
                '| --- | --- | --- | --- | --- |',
            ]
            for tk in tickets:
                table.append(
                    f"| `{_cell(tk.get('codigo'))}` | {_cell(tk.get('cliente_nombre'))} | "
                    f"{_cell(tk.get('estado'))} | {_cell(tk.get('area_nombre'), 'Sin área')} | "
                    f"{_cell(tk.get('empleado_nombre'), 'Sin asignar')} |"
                )
            sections.append('\n'.join(table))
            if total > len(tickets):
                sections.append(f'_…y {total - len(tickets)} tickets abiertos más._')
        return '\n\n'.join(sections), listed_codes

    if tipo == 'estado_ticket':
        tk = data.get('ticket') or {}
        if tk.get('codigo'):
            listed_codes = [tk['codigo']]
        rev = 'Sí' if tk.get('requiere_revision') else 'No'
        if tk.get('requiere_revision') and tk.get('motivo_revision'):
            rev = f"Sí ({tk['motivo_revision']})"
        lines = [
            f"### Estado del ticket `{_cell(tk.get('codigo'))}`",
            '',
            f"- **Cliente:** {_cell(tk.get('cliente_nombre'))}",
            f"- **Estado:** `{_cell(tk.get('estado'))}`",
            f"- **Área:** {_cell(tk.get('area_nombre'), 'Sin área')}",
            f"- **Empleado asignado:** {_cell(tk.get('empleado_nombre'), 'Sin asignar')}",
            f'- **Revisión manual:** {rev}',
            f"- **Última actualización:** {_cell(tk.get('actualizado_en'))}",
        ]
        return '\n'.join(lines), listed_codes

    return 'Consulta operativa completada.', listed_codes


ORIGIN_LABELS = {
    'ml': 'clasificador ML',
    'operador': 'indicado por el operador',
    'consenso': 'consenso léxico + LLM',
    'llm': 'segunda opinión LLM',
}


def render_triage_markdown(
    *,
    ticket: dict[str, Any] | None,
    area_nombre: str,
    origen_area: str,
    empleado: dict[str, Any] | None,
    clasificacion: dict[str, Any],
    guia: dict[str, Any] | None,
    alertas: list[str],
    justification: str | None = None,
    reemplaza_run: int | None = None,
) -> str:
    """Bloque determinista de triaje en Markdown + 1-2 frases de interpretación."""
    if ticket:
        header = f"### Propuesta de triaje — `{ticket['codigo']}`"
    else:
        header = '### Resultado de clasificación (texto libre)'

    origin_label = ORIGIN_LABELS.get(origen_area, origen_area)
    if empleado and empleado.get('nombre'):
        emp_line = f"**{empleado['nombre']}** ({empleado.get('tickets_abiertos', 0)} tickets abiertos)"
    else:
        emp_line = '_Sin empleado activo disponible en el área_'

    if clasificacion.get('requires_clarification'):
        ml_line = f"Solicita aclaración ({clasificacion.get('reason') or 'sin términos conocidos'})"
    else:
        margin_txt = f" · margen {_pct(clasificacion.get('margen'))}" if clasificacion.get('margen') is not None else ''
        ml_line = f"**{clasificacion.get('etiqueta')}** ({_pct(clasificacion.get('confianza'))}{margin_txt})"

    if guia:
        if guia.get('coincidencia') == 'baja':
            guide_line = f"Procedimiento general del área (`{guia['codigo']}` · {guia['titulo']})"
        else:
            guide_line = f"`{guia['codigo']}` — {guia['titulo']}"
    else:
        guide_line = 'Procedimiento estándar del área'

    lines = [
        header,
        '',
        f'- **Área propuesta:** **{area_nombre}** *(origen: {origin_label})*',
        f'- **Empleado sugerido:** {emp_line}',
        f'- **Clasificador ML:** {ml_line}',
        f'- **Guía interna:** {guide_line}',
    ]
    if reemplaza_run is not None:
        lines.append(f'- **Actualización:** Reemplaza la propuesta pendiente `#{reemplaza_run}`.')
    if alertas:
        lines.append('- **Alertas:** ' + ' · '.join(alertas))

    if justification and justification.strip():
        lines.extend(['', justification.strip()])

    return '\n'.join(lines)
