"""Patrones 5 + 8 (Plan-and-Execute + Paralelización): triaje por lote de tickets nuevos."""
from __future__ import annotations

import concurrent.futures
import json
import sqlite3
import time
from typing import Any

from api.agent.render import build_default_note
from api.agent.schemas import AgentProposal
from api.agent.tools import (
    ToolRunner,
    buscar_guia_area,
    clasificar_solicitud,
    puntuar_areas_lexico,
)
from api.config import settings
from api.db import now


def _analyze_ticket_cpu(ticket: dict[str, Any]) -> dict[str, Any]:
    """Trabajo CPU de solo lectura seguro para ejecutar en paralelo por ticket (sin LLM ni SQLite)."""
    started_cls = time.perf_counter()
    cls_res = clasificar_solicitud(ticket['mensaje'])
    cls_ms = max(0, int((time.perf_counter() - started_cls) * 1000))

    started_lex = time.perf_counter()
    lex_res = puntuar_areas_lexico(ticket['mensaje'])
    lex_ms = max(0, int((time.perf_counter() - started_lex) * 1000))

    cls_data = cls_res.get('resultado') if cls_res.get('ok') else None
    lex_data = lex_res.get('resultado') if lex_res.get('ok') else None

    target_area = None
    origen_area = 'ml'
    alertas: list[str] = []

    if cls_data and not cls_data.get('requires_clarification'):
        target_area = cls_data.get('etiqueta')
        if lex_data and lex_data.get('area_top') and lex_data.get('score_top', 0) >= 2:
            if lex_data['area_top'] != target_area:
                alertas.append(
                    f"Discrepancia léxica: las guías sugieren {lex_data['area_top']} frente a {target_area} (ML)."
                )
    elif lex_data and lex_data.get('area_top') and lex_data.get('score_top', 0) >= 2:
        target_area = lex_data['area_top']
        origen_area = 'consenso'
        alertas.append('Clasificador ML sin términos suficientes; sugerencia apoyada en señales léxicas.')

    guia_res = None
    guia_ms = 0
    if target_area:
        started_g = time.perf_counter()
        guia_res = buscar_guia_area(target_area, ticket['mensaje'])
        guia_ms = max(0, int((time.perf_counter() - started_g) * 1000))

    return {
        'ticket': ticket,
        'cls_res': cls_res,
        'cls_ms': cls_ms,
        'lex_res': lex_res,
        'lex_ms': lex_ms,
        'guia_res': guia_res,
        'guia_ms': guia_ms,
        'target_area': target_area,
        'origen_area': origen_area,
        'alertas': alertas,
    }


def execute_batch_triage(
    conn: sqlite3.Connection,
    *,
    sesion_id: str,
    entrada: str,
    modelo_llm: str,
    version_prompt: str,
    max_tickets: int | None = None,
) -> dict[str, Any]:
    """Planifica hasta N tickets nuevos, clasifica en paralelo y crea N propuestas independientes."""
    limit = max_tickets if max_tickets is not None else settings.agent_batch_max_tickets
    rows = conn.execute(
        'SELECT t.id, t.codigo, t.cliente_nombre, t.mensaje, t.estado '
        "FROM tickets t WHERE t.estado = 'nuevo' AND t.empleado_id IS NULL "
        'ORDER BY t.id ASC LIMIT ?',
        (limit,),
    ).fetchall()
    tickets = [dict(r) for r in rows]
    plan = [{'ticket_id': t['id'], 'codigo': t['codigo'], 'cliente': t['cliente_nombre']} for t in tickets]

    if not tickets:
        return {
            'plan': [],
            'runs': [],
            'markdown': '### Triaje por lote\n\nNo hay tickets en estado `nuevo` pendientes de asignación.',
            'listed_codes': [],
        }

    # Etapa paralela (Patrón 8 · Paralelización): ML + léxico + guía sin tocar SQLite ni LLM
    workers = min(4, len(tickets))
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        analyzed = list(pool.map(_analyze_ticket_cpu, tickets))

    created_runs: list[dict[str, Any]] = []
    stamp = now()
    table_lines = [
        f'### Plan de triaje por lote ({len(tickets)} tickets nuevos)',
        '',
        '| Run | Ticket | Área propuesta | Empleado sugerido | Estado |',
        '| ---: | --- | --- | --- | --- |',
    ]

    for item in analyzed:
        started_item = time.perf_counter()
        tk = item['ticket']
        cls_res = item['cls_res']
        lex_res = item['lex_res']
        guia_res = item['guia_res']
        target_area = item['target_area']
        origen_area = item['origen_area']
        alertas = list(item['alertas'])

        traces: list[dict[str, Any]] = [
            {
                'nombre': 'obtener_ticket',
                'args': {'codigo': tk['codigo']},
                'ok': True,
                'resultado': {'id': tk['id'], 'codigo': tk['codigo'], 'estado': tk['estado']},
                'error': None,
                'ms': 0,
            },
            {
                'nombre': 'clasificar_solicitud',
                'args': {'texto': tk['mensaje']},
                'ok': bool(cls_res.get('ok')),
                'resultado': cls_res.get('resultado'),
                'error': cls_res.get('error'),
                'ms': item['cls_ms'],
            },
            {
                'nombre': 'puntuar_areas_lexico',
                'args': {'texto': tk['mensaje']},
                'ok': bool(lex_res.get('ok')),
                'resultado': lex_res.get('resultado'),
                'error': lex_res.get('error'),
                'ms': item['lex_ms'],
            },
        ]

        if not cls_res.get('ok'):
            lat_ms = max(0, int((time.perf_counter() - started_item) * 1000))
            run_id = conn.execute(
                'INSERT INTO agente_ejecuciones ('
                'sesion_id, entrada, ruta_seleccionada, subruta, estado, modelo_llm, herramientas, '
                'llamadas_herramientas, max_llamadas, propuesta, decision_humana, respuesta, '
                'error, latencia_ms, creado_en, actualizado_en, version_prompt, contexto_entrada'
                ') VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, ?, ?, ?, ?, ?, ?, ?)',
                (
                    sesion_id,
                    f"[Lote] {entrada} ({tk['codigo']})",
                    'triaje_ticket',
                    'triaje_lote',
                    'error_modelo',
                    modelo_llm,
                    json.dumps(traces, ensure_ascii=False),
                    len(traces),
                    settings.agent_max_tool_calls,
                    f"Error del clasificador al procesar `{tk['codigo']}`.",
                    cls_res.get('error'),
                    lat_ms,
                    stamp,
                    stamp,
                    version_prompt,
                    json.dumps({'lote': True, 'codigo': tk['codigo']}, ensure_ascii=False),
                ),
            ).lastrowid
            table_lines.append(f"| `#{run_id}` | `{tk['codigo']}` | — | — | `error_modelo` |")
            created_runs.append({'id': run_id, 'codigo': tk['codigo'], 'estado': 'error_modelo'})
            continue

        if not target_area:
            lat_ms = max(0, int((time.perf_counter() - started_item) * 1000))
            run_id = conn.execute(
                'INSERT INTO agente_ejecuciones ('
                'sesion_id, entrada, ruta_seleccionada, subruta, estado, modelo_llm, herramientas, '
                'llamadas_herramientas, max_llamadas, propuesta, decision_humana, respuesta, '
                'error, latencia_ms, creado_en, actualizado_en, version_prompt, contexto_entrada'
                ') VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, ?, NULL, ?, ?, ?, ?, ?)',
                (
                    sesion_id,
                    f"[Lote] {entrada} ({tk['codigo']})",
                    'triaje_ticket',
                    'triaje_lote',
                    'esperando_info',
                    modelo_llm,
                    json.dumps(traces, ensure_ascii=False),
                    len(traces),
                    settings.agent_max_tool_calls,
                    f"El clasificador solicita más contexto para `{tk['codigo']}`.",
                    lat_ms,
                    stamp,
                    stamp,
                    version_prompt,
                    json.dumps({'lote': True, 'codigo': tk['codigo']}, ensure_ascii=False),
                ),
            ).lastrowid
            table_lines.append(f"| `#{run_id}` | `{tk['codigo']}` | — | — | `esperando_info` |")
            created_runs.append({'id': run_id, 'codigo': tk['codigo'], 'estado': 'esperando_info'})
            continue

        # Consulta carga de área en el hilo principal (SQLite seguro)
        runner = ToolRunner(conn, max_calls=settings.agent_max_tool_calls, allow_write=False)
        carga_res = runner.run('consultar_carga_area', area_nombre=target_area)
        traces.extend(runner.traces)
        if guia_res is not None:
            traces.append({
                'nombre': 'buscar_guia_area',
                'args': {'area_nombre': target_area, 'consulta': tk['mensaje']},
                'ok': bool(guia_res.get('ok')),
                'resultado': guia_res.get('resultado'),
                'error': guia_res.get('error'),
                'ms': item['guia_ms'],
            })

        carga_data = carga_res.get('resultado') if carga_res.get('ok') else None
        guia_data = guia_res.get('resultado') if (guia_res and guia_res.get('ok')) else None
        cls_data = cls_res['resultado']
        lex_data = lex_res['resultado'] if lex_res.get('ok') else {}

        if carga_data is None:
            continue

        suggested_emp = carga_data.get('empleado_sugerido')
        guia_codigo = guia_data['codigo'] if guia_data else 'SIN-GUIA'
        guia_titulo = guia_data['titulo'] if guia_data else 'Procedimiento estándar'
        guia_coinc = guia_data.get('coincidencia', 'baja') if guia_data else 'baja'
        nota = build_default_note(
            area_nombre=carga_data['area_nombre'],
            empleado_nombre=suggested_emp['nombre'] if suggested_emp else None,
            guia_codigo=guia_codigo,
            guia_titulo=guia_titulo,
            guia_coincidencia=guia_coinc,
        )
        proposal = AgentProposal(
            ticket_id=tk['id'],
            codigo=tk['codigo'],
            cliente_nombre=tk['cliente_nombre'],
            mensaje_ticket=tk['mensaje'],
            etiqueta_predicha=cls_data.get('etiqueta'),
            confianza=cls_data.get('confianza'),
            probabilidades=cls_data.get('probabilidades') or {},
            area_id=carga_data['area_id'],
            area_nombre=carga_data['area_nombre'],
            empleado_id=suggested_emp['id'] if suggested_emp else None,
            empleado_nombre=suggested_emp['nombre'] if suggested_emp else None,
            candidatos_empleados=carga_data['candidatos'],
            guia_codigo=guia_codigo,
            guia_titulo=guia_titulo,
            guia_coincidencia=guia_coinc,
            nota_sugerida=nota,
            senales={'ml': cls_data, 'lexico': lex_data, 'llm': None},
            origen_area=origen_area,
            alertas=alertas,
        )
        lat_ms = max(0, int((time.perf_counter() - started_item) * 1000))
        run_id = conn.execute(
            'INSERT INTO agente_ejecuciones ('
            'sesion_id, entrada, ruta_seleccionada, subruta, estado, modelo_llm, herramientas, '
            'llamadas_herramientas, max_llamadas, propuesta, decision_humana, respuesta, '
            'error, latencia_ms, creado_en, actualizado_en, version_prompt, contexto_entrada'
            ') VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, NULL, ?, ?, ?, ?, ?)',
            (
                sesion_id,
                f"[Lote] {entrada} ({tk['codigo']})",
                'triaje_ticket',
                'triaje_lote',
                'esperando_aprobacion',
                modelo_llm,
                json.dumps(traces, ensure_ascii=False),
                len(traces),
                settings.agent_max_tool_calls,
                json.dumps(proposal.model_dump(), ensure_ascii=False),
                f"Propuesta en lote para `{tk['codigo']}`: **{proposal.area_nombre}** · **{proposal.empleado_nombre or 'Sin asignar'}**.",
                lat_ms,
                stamp,
                stamp,
                version_prompt,
                json.dumps({'lote': True, 'codigo': tk['codigo']}, ensure_ascii=False),
            ),
        ).lastrowid
        table_lines.append(
            f"| `#{run_id}` | `{tk['codigo']}` | **{proposal.area_nombre}** | "
            f"{proposal.empleado_nombre or 'Sin asignar'} | `esperando_aprobacion` |"
        )
        created_runs.append({'id': run_id, 'codigo': tk['codigo'], 'estado': 'esperando_aprobacion'})

    table_lines.extend([
        '',
        'Cada propuesta es independiente y requiere aprobación individual desde el historial o las tarjetas de decisión.',
    ])
    return {
        'plan': plan,
        'runs': created_runs,
        'markdown': '\n'.join(table_lines),
        'listed_codes': [t['codigo'] for t in tickets],
    }
