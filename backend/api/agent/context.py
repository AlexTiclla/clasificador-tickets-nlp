"""Memoria de trabajo explícita por sesión del agente (`agente_sesiones.contexto`)."""
from __future__ import annotations

import json
import sqlite3
from dataclasses import asdict, dataclass, field
from typing import Any

from api.config import settings


@dataclass
class SessionContext:
    ticket_foco: dict[str, Any] | None = None
    propuesta_pendiente_run: int | None = None
    empleados_descartados: list[int] = field(default_factory=list)
    areas_descartadas: list[int] = field(default_factory=list)
    ultimo_listado: list[str] = field(default_factory=list)
    ultima_area: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: dict[str, Any] | None) -> SessionContext:
        if not isinstance(raw, dict):
            return cls()
        foco = raw.get('ticket_foco')
        if not isinstance(foco, dict) or not foco.get('codigo'):
            foco = None
        prop = raw.get('propuesta_pendiente_run')
        prop_id = int(prop) if isinstance(prop, int) and prop > 0 else None
        emps = [int(x) for x in (raw.get('empleados_descartados') or []) if isinstance(x, int)]
        areas = [int(x) for x in (raw.get('areas_descartadas') or []) if isinstance(x, int)]
        listado = [str(c) for c in (raw.get('ultimo_listado') or []) if isinstance(c, str) and c]
        ultima_area = raw.get('ultima_area') if isinstance(raw.get('ultima_area'), str) else None
        return cls(
            ticket_foco=foco,
            propuesta_pendiente_run=prop_id,
            empleados_descartados=emps,
            areas_descartadas=areas,
            ultimo_listado=listado[:15],
            ultima_area=ultima_area,
        )


def load_context(conn: sqlite3.Connection, sesion_id: str) -> SessionContext:
    row = conn.execute('SELECT contexto FROM agente_sesiones WHERE id = ?', (sesion_id,)).fetchone()
    if row is None or not row['contexto']:
        return SessionContext()
    try:
        parsed = json.loads(row['contexto'])
    except (ValueError, TypeError):
        return SessionContext()
    ctx = SessionContext.from_dict(parsed)

    # Verifica que la propuesta pendiente siga viva en SQLite
    if ctx.propuesta_pendiente_run is not None:
        run_row = conn.execute(
            'SELECT estado FROM agente_ejecuciones WHERE id = ?',
            (ctx.propuesta_pendiente_run,),
        ).fetchone()
        if run_row is None or run_row['estado'] != 'esperando_aprobacion':
            ctx.propuesta_pendiente_run = None
    return ctx


def save_context(conn: sqlite3.Connection, sesion_id: str, ctx: SessionContext) -> None:
    conn.execute(
        'UPDATE agente_sesiones SET contexto = ? WHERE id = ?',
        (json.dumps(ctx.to_dict(), ensure_ascii=False), sesion_id),
    )


def set_focus(
    ctx: SessionContext,
    ticket_row: sqlite3.Row | dict[str, Any],
    run_id: int | None = None,
) -> None:
    codigo = ticket_row['codigo']
    ticket_id = int(ticket_row['id'])
    prev_code = ctx.ticket_foco.get('codigo') if ctx.ticket_foco else None
    if prev_code != codigo:
        ctx.empleados_descartados = []
        ctx.areas_descartadas = []
    ctx.ticket_foco = {
        'codigo': codigo,
        'id': ticket_id,
        'desde_run': run_id if run_id is not None else (ctx.ticket_foco.get('desde_run') if ctx.ticket_foco else None),
        'turnos_sin_referencia': 0,
    }


def clear_focus(ctx: SessionContext) -> None:
    ctx.ticket_foco = None
    ctx.empleados_descartados = []
    ctx.areas_descartadas = []


def tick(ctx: SessionContext, referenced: bool, ttl: int | None = None) -> None:
    if not ctx.ticket_foco:
        return
    limit = ttl if ttl is not None else settings.agent_focus_ttl_turns
    if referenced:
        ctx.ticket_foco['turnos_sin_referencia'] = 0
        return
    missed = int(ctx.ticket_foco.get('turnos_sin_referencia', 0)) + 1
    if missed >= limit:
        clear_focus(ctx)
    else:
        ctx.ticket_foco['turnos_sin_referencia'] = missed


def public_context(ctx: SessionContext) -> dict[str, Any]:
    return {
        'ticket_foco': ctx.ticket_foco,
        'propuesta_pendiente_run': ctx.propuesta_pendiente_run,
    }


def compact_summary(ctx: SessionContext, conn: sqlite3.Connection) -> str:
    """Genera el bloque de contexto estructurado para el Router v2 (sin texto libre del agente)."""
    lines: list[str] = []
    if ctx.ticket_foco and ctx.ticket_foco.get('codigo'):
        row = conn.execute(
            'SELECT t.codigo, t.cliente_nombre, t.estado, a.nombre AS area_nombre, e.nombre AS empleado_nombre '
            'FROM tickets t '
            'LEFT JOIN areas a ON a.id = t.area_id '
            'LEFT JOIN empleados e ON e.id = t.empleado_id '
            'WHERE UPPER(t.codigo) = UPPER(?)',
            (ctx.ticket_foco['codigo'],),
        ).fetchone()
        if row is not None:
            area_txt = row['area_nombre'] or 'sin área'
            emp_txt = f", empleado actual: {row['empleado_nombre']}" if row['empleado_nombre'] else ''
            lines.append(
                f"Ticket en foco: {row['codigo']} (cliente: {row['cliente_nombre']}, "
                f"estado: {row['estado']}, área: {area_txt}{emp_txt})"
            )
        else:
            lines.append(f"Ticket en foco: {ctx.ticket_foco['codigo']}")

    if ctx.propuesta_pendiente_run is not None:
        run_row = conn.execute(
            'SELECT id, estado, propuesta FROM agente_ejecuciones WHERE id = ?',
            (ctx.propuesta_pendiente_run,),
        ).fetchone()
        if run_row is not None and run_row['estado'] == 'esperando_aprobacion' and run_row['propuesta']:
            try:
                prop = json.loads(run_row['propuesta'])
                emp_label = prop.get('empleado_nombre') or 'sin empleado asignado'
                lines.append(
                    f"Propuesta pendiente (run #{run_row['id']}): ticket {prop.get('codigo')} → "
                    f"área {prop.get('area_nombre')} · {emp_label}"
                )
            except (ValueError, TypeError):
                pass

    if ctx.ultimo_listado:
        preview = ', '.join(ctx.ultimo_listado[:5])
        lines.append(f'Último listado de tickets mostrados: {preview}')

    if ctx.ultima_area:
        lines.append(f'Última área consultada: {ctx.ultima_area}')

    if not lines:
        return '[Contexto de sesión]\nSin ticket en foco ni propuesta pendiente.'
    return '[Contexto de sesión]\n' + '\n'.join(lines)
