"""Arnés de evaluación conversacional del Agente IA (`--fake` y `--live`).

Reproduce conversaciones golden sobre una base SQLite temporal sembrada con los tickets
de diagnóstico reales y calcula exactitud de ruta, referencias de ticket, violaciones
de grounding, truncamientos y latencias p50/p95.
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import tempfile
import unicodedata
from datetime import datetime
from pathlib import Path
from typing import Any

BACKEND_ROOT = Path(__file__).resolve().parents[1]
NLP_ROOT = BACKEND_ROOT.parent / 'clasificador-tickets-nlp'
for _p in (str(BACKEND_ROOT), str(NLP_ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from api.agent.llm import LLMClient, OllamaClient
from api.agent.schemas import AgentMessageInput
from api.agent.service import handle_message
from api.db import connect, init_db, now

GOLDEN_PATH = BACKEND_ROOT / 'tests' / 'fixtures' / 'agent_golden.jsonl'
ARTIFACTS_DIR = BACKEND_ROOT / 'artifacts'

SEED_TICKETS: list[tuple[int, str, str, str, str | None]] = [
    (1, 'Ana Gómez', 'No me llego mi producto, figura en camino, pero nunca avanza.', 'nuevo', 'Marketing'),
    (2, 'Bruno Díaz', 'No puedo iniciar sesion en mi cuenta', 'nuevo', 'Marketing'),
    (3, 'Carla Paz', 'Mi pedido no llega a su destino', 'nuevo', 'Soporte TI'),
    (4, 'David Mora', 'No puedo descargar mi factura de venta', 'nuevo', 'Soporte TI'),
    (5, 'Elena Cruz', 'Necesito hablar con alguien.', 'nuevo', 'Atención al Cliente'),
    (6, 'Fabián Ruiz', 'Donde puedo ver mi reporte de ventas?', 'nuevo', 'Finanzas'),
    (7, 'Gabriela Sol', 'He comprado un producto y figura en camino, pero no llega.', 'nuevo', 'Marketing'),
    (8, 'Hugo León', 'Mi producto no funciona.', 'nuevo', 'Marketing'),
    (9, 'Inés Vera', 'No me llego la factura de mi ultima compra', 'nuevo', 'Marketing'),
    (10, 'Jorge Ríos', 'No puedo registrarme en la aplicacion', 'nuevo', 'Marketing'),
    (11, 'Karen Soto', 'La aplicacion ha dejado de funcionar. muestra una pantalla oscura.', 'nuevo', 'Soporte TI'),
    (12, 'Luis Pardo', 'Donde esta la factura de la luz?', 'nuevo', 'Finanzas'),
    (13, 'Marta Silva', 'Puede atenderme un operador?', 'nuevo', 'Atención al Cliente'),
    (14, 'Nicolás Vega', 'No puedo encontrar la seccion de compras en la aplicacion', 'nuevo', 'Marketing'),
    (15, 'Olga Campos', 'No puedo acceder a la pagina web', 'nuevo', 'Marketing'),
    (16, 'Pablo Ortiz', 'No recuerdo mi contrasena, la he olvidado.', 'nuevo', 'Marketing'),
    (17, 'Raúl Peña', 'Mi producto esta roto. Lo abri y no funciona, esta maltratado', 'nuevo', 'Marketing'),
    (18, 'Sara Luna', 'Donde puedo ver mis facturas de ventas?', 'nuevo', 'Finanzas'),
    (19, 'Tomás Ibarra', 'No puedo registrarme en la aplicacion', 'nuevo', 'Marketing'),
    (20, 'Úrsula Reyes', 'Necesito ser atendido por un operador humano', 'nuevo', 'Atención al Cliente'),
    (21, 'Víctor Mena', 'He olvidado mi contraseña, porfavor ayudarme', 'nuevo', 'Soporte TI'),
    (22, 'Wendy Lara', 'Mi solicitud no avanza de estado pendiente.', 'nuevo', 'Marketing'),
    (23, 'Ximena Soto', 'Quisiera hablar con un supervisor sobre mi caso', 'revision_manual', None),
]


class RecordedFakeLLM:
    """LLM determinístico que reproduce respuestas grabadas (incluyendo alucinaciones de H3/H4/H5)."""

    def __init__(self) -> None:
        self.model_name = 'qwen2.5:3b-fake'
        self.last_done_reason = 'stop'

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
        props = schema.get('properties') or {}
        user_msg = _fold(messages[-1]['content'])

        # Segunda opinión de área
        if 'area' in props and 'justificacion' in props:
            if 'sesion' in user_msg or 'aplicacion' in user_msg or 'contrasena' in user_msg:
                return {'area': 'Soporte TI', 'justificacion': 'El cliente reporta un problema de acceso técnico.'}
            if 'operador' in user_msg or 'atenderme' in user_msg:
                return {'area': 'Atención al Cliente', 'justificacion': 'El cliente solicita atención por un operador.'}
            if 'factura' in user_msg:
                return {'area': 'Finanzas', 'justificacion': 'Consulta relacionada con facturación.'}
            if 'pedido' in user_msg or 'producto' in user_msg:
                return {'area': 'Logística', 'justificacion': 'Consulta relacionada con envío o entrega.'}
            return {'area': 'Atención al Cliente', 'justificacion': 'Consulta general de orientación.'}

        # Router (soporta esquema v1 y v2)
        if 'python' in user_msg or 'receta' in user_msg:
            return {'ruta': 'fuera_de_alcance', 'motivo': 'fuera de dominio'}
        if 'propone asignaciones para el ticket tk-2026-000012' in user_msg:
            # Reproduce H3: el LLM inventa marcador de posición
            return {
                'ruta': 'triaje_ticket',
                'codigo_ticket': 'TK-2026-000012',
                'referencia_ticket': 'explicito',
                'accion': 'proponer',
                'empleado_objetivo': 'Nombre del Empleado Asignado',
                'motivo': 'propuesta general con marcador alucinado',
            }
        if 'asigna el ticket a un empleado' in user_msg:
            # Reproduce H5: el LLM copia Camila Torres
            return {
                'ruta': 'triaje_ticket',
                'codigo_ticket': 'TK-2026-000012',
                'referencia_ticket': 'foco',
                'accion': 'proponer',
                'empleado_objetivo': 'Camila Torres',
                'motivo': 'referencia al foco con copia indebida',
            }
        if 'juan perez' in user_msg:
            return {
                'ruta': 'ajustar_propuesta',
                'referencia_ticket': 'foco',
                'accion': 'cambiar_empleado',
                'empleado_objetivo': 'Juan Pérez',
                'motivo': 'empleado solicitado no existente',
            }
        if 'otro empleado' in user_msg:
            return {
                'ruta': 'ajustar_propuesta',
                'referencia_ticket': 'foco',
                'accion': 'otro_empleado',
                'motivo': 'solicita otro empleado',
            }
        if 'asigna el ticket a camila torres' in user_msg:
            return {
                'ruta': 'ajustar_propuesta',
                'referencia_ticket': 'foco',
                'accion': 'cambiar_empleado',
                'empleado_objetivo': 'Camila Torres',
                'motivo': 'asignar a Camila Torres',
            }
        if 'asigna el ticket a carla romero' in user_msg:
            return {
                'ruta': 'triaje_ticket',
                'referencia_ticket': 'ninguna',
                'accion': 'cambiar_empleado',
                'empleado_objetivo': 'Carla Romero',
                'motivo': 'falta ticket',
            }
        if 'y su estado' in user_msg:
            return {
                'ruta': 'consulta_operativa',
                'referencia_ticket': 'foco',
                'tipo_consulta': 'estado_ticket',
                'motivo': 'consultar estado del foco',
            }
        if 'consulta el estado del ticket tk-2026-000012' in user_msg:
            return {
                'ruta': 'consulta_operativa',
                'codigo_ticket': 'TK-2026-000012',
                'referencia_ticket': 'explicito',
                'tipo_consulta': 'estado_ticket',
                'motivo': 'estado de ticket',
            }
        if 'empleados' in user_msg:
            area_f = None
            if 'finanzas' in user_msg:
                area_f = 'Finanzas'
            elif 'soporte ti' in user_msg:
                area_f = 'Soporte TI'
            elif 'atencion al cliente' in user_msg:
                area_f = 'Atención al Cliente'
            return {
                'ruta': 'consulta_operativa',
                'tipo_consulta': 'empleados_area',
                'area_filtro': area_f,
                'motivo': 'listar empleados del área',
            }
        if 'revision manual' in user_msg and 'carga' in user_msg:
            return {
                'ruta': 'consulta_operativa',
                'tipo_consulta': 'revision_manual',
                'motivo': 'tickets en revisión manual y carga',
            }
        if 'puedes asignar el ticket en revision manual' in user_msg:
            return {
                'ruta': 'triaje_ticket',
                'referencia_ticket': 'explicito',
                'accion': 'proponer',
                'motivo': 'asignar ticket en revisión manual',
            }
        if 'lista los tickets abiertos' in user_msg:
            return {
                'ruta': 'consulta_operativa',
                'tipo_consulta': 'tickets_abiertos',
                'motivo': 'listar tickets abiertos',
            }
        if 'analiza el primero' in user_msg:
            return {
                'ruta': 'triaje_ticket',
                'referencia_ticket': 'explicito',
                'accion': 'proponer',
                'motivo': 'analizar primer ticket del listado',
            }
        if 'clasifica el ticket tk-2026-000013' in user_msg:
            return {
                'ruta': 'triaje_ticket',
                'codigo_ticket': 'TK-2026-000013',
                'referencia_ticket': 'explicito',
                'accion': 'cambiar_area',
                'area_objetivo': 'Atención al Cliente',
                'motivo': 'asignación dirigida a Atención al Cliente',
            }
        if 'clasifica:' in user_msg:
            return {
                'ruta': 'triaje_ticket',
                'referencia_ticket': 'ninguna',
                'texto_a_clasificar': 'No me llegó la factura de mi última compra',
                'motivo': 'triaje texto libre',
            }
        if 'hola' == user_msg:
            return {'ruta': 'pedir_informacion', 'pregunta_aclaracion': '¿En qué te ayudo?', 'motivo': 'saludo'}
        return {
            'ruta': 'triaje_ticket',
            'referencia_ticket': 'explicito',
            'accion': 'proponer',
            'motivo': 'triaje de ticket',
        }

    def chat_text(self, messages: list[dict[str, str]], max_tokens: int = 240) -> str:
        self.last_done_reason = 'stop'
        content = messages[-1]['content']
        if 'Pregunta del operador:' in content or 'Datos reales:' in content:
            return 'Consulta completada con los datos registrados en SQLite.'
        return (
            'Se analizó la solicitud según las señales disponibles y se propone la asignación correspondiente.\n'
            'NOTA: Verificar antecedentes del ticket y aplicar la guía interna.'
        )


def _fold(text: str) -> str:
    cleaned = unicodedata.normalize('NFKD', (text or '').casefold()).encode('ascii', 'ignore').decode('ascii')
    return ' '.join(cleaned.split())


def seed_eval_db(db_path: Path) -> sqlite3.Connection:
    init_db(db_path)
    conn = connect(db_path)
    stamp = now()
    areas = {r['nombre']: r['id'] for r in conn.execute('SELECT id, nombre FROM areas').fetchall()}
    for tid, cliente, mensaje, estado, area_nombre in SEED_TICKETS:
        codigo = f'TK-2026-{tid:06d}'
        area_id = areas.get(area_nombre) if area_nombre else None
        req_rev = 1 if estado == 'revision_manual' else 0
        motivo = 'No se reconocieron términos suficientes.' if req_rev else None
        conn.execute(
            'INSERT INTO tickets (id, codigo, cliente_nombre, mensaje, etiqueta_predicha, confianza, '
            'probabilidades, area_id, empleado_id, estado, requiere_revision, motivo_revision, '
            'corregido, creado_en, actualizado_en) '
            'VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, ?, 0, ?, ?)',
            (tid, codigo, cliente, mensaje, area_nombre, 0.75 if area_nombre else None, '{}',
             area_id, estado, req_rev, motivo, stamp, stamp),
        )
    conn.commit()
    return conn


def load_golden(path: Path = GOLDEN_PATH) -> list[dict[str, Any]]:
    cases = []
    for line in path.read_text(encoding='utf-8').splitlines():
        line = line.strip()
        if line:
            cases.append(json.loads(line))
    return cases


def _check_grounding_violations(
    conn: sqlite3.Connection,
    message: str,
    traces: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    violations: list[dict[str, Any]] = []
    folded_msg = _fold(message)
    active_emps = [_fold(r['nombre']) for r in conn.execute('SELECT nombre FROM empleados WHERE activo = 1').fetchall()]
    active_areas = [_fold(r['nombre']) for r in conn.execute('SELECT nombre FROM areas WHERE activa = 1').fetchall()]

    for trace in traces:
        name = trace.get('nombre')
        args = trace.get('args') or {}
        if name == 'consultar_carga_area' and args.get('empleado_nombre'):
            emp = _fold(str(args['empleado_nombre']))
            exists = any(emp == e or emp in e or e in emp for e in active_emps)
            mentioned = any(tok in folded_msg for tok in emp.split() if len(tok) >= 4)
            if not exists or not mentioned:
                violations.append({
                    'tool': name,
                    'campo': 'empleado_nombre',
                    'valor': args['empleado_nombre'],
                    'motivo': 'inexistente' if not exists else 'no_mencionado',
                })
        if name == 'consultar_resumen_operativo' and args.get('area_nombre'):
            area = _fold(str(args['area_nombre']))
            if not any(area == a for a in active_areas):
                violations.append({
                    'tool': name,
                    'campo': 'area_nombre',
                    'valor': args['area_nombre'],
                    'motivo': 'area_inexistente',
                })
    return violations


def _extract_ticket_from_run(run: dict[str, Any]) -> str | None:
    if run.get('propuesta') and run['propuesta'].get('codigo'):
        return run['propuesta']['codigo']
    for trace in run.get('herramientas') or []:
        args = trace.get('args') or {}
        res = trace.get('resultado') or {}
        if trace.get('nombre') == 'obtener_ticket':
            return (res.get('codigo') if isinstance(res, dict) else None) or args.get('codigo')
        if trace.get('nombre') == 'consultar_resumen_operativo' and args.get('tipo') == 'estado_ticket':
            tk = res.get('ticket') if isinstance(res, dict) else None
            return (tk.get('codigo') if isinstance(tk, dict) else None) or args.get('codigo_ticket')
    return None


def evaluate_turn(
    conn: sqlite3.Connection,
    message: str,
    expected: dict[str, Any],
    result: dict[str, Any],
    prev_emp: str | None = None,
) -> dict[str, Any]:
    run = result['run']
    checks: dict[str, bool] = {}
    failures: list[str] = []

    if 'ruta' in expected:
        ok = run.get('ruta_seleccionada') == expected['ruta']
        checks['ruta'] = ok
        if not ok:
            failures.append(f"ruta: esperado={expected['ruta']!r}, obtenido={run.get('ruta_seleccionada')!r}")

    if 'subruta' in expected:
        ok = run.get('subruta') == expected['subruta']
        checks['subruta'] = ok
        if not ok:
            failures.append(f"subruta: esperado={expected['subruta']!r}, obtenido={run.get('subruta')!r}")

    if 'estado' in expected:
        ok = run.get('estado') == expected['estado']
        checks['estado'] = ok
        if not ok:
            failures.append(f"estado: esperado={expected['estado']!r}, obtenido={run.get('estado')!r}")

    actual_ticket = _extract_ticket_from_run(run)
    if 'ticket' in expected:
        ok = actual_ticket == expected['ticket']
        checks['ticket'] = ok
        if not ok:
            failures.append(f"ticket: esperado={expected['ticket']!r}, obtenido={actual_ticket!r}")

    prop = run.get('propuesta') or {}
    if 'area' in expected:
        ok = prop.get('area_nombre') == expected['area']
        checks['area'] = ok
        if not ok:
            failures.append(f"area: esperado={expected['area']!r}, obtenido={prop.get('area_nombre')!r}")

    if 'empleado' in expected:
        ok = prop.get('empleado_nombre') == expected['empleado']
        checks['empleado'] = ok
        if not ok:
            failures.append(f"empleado: esperado={expected['empleado']!r}, obtenido={prop.get('empleado_nombre')!r}")

    if expected.get('empleado_distinto_al_turno_anterior'):
        curr_emp = prop.get('empleado_nombre')
        ok = bool(curr_emp) and curr_emp != prev_emp
        checks['empleado_distinto'] = ok
        if not ok:
            failures.append(f"empleado_distinto: previo={prev_emp!r}, obtenido={curr_emp!r}")

    if expected.get('sin_herramientas'):
        ok = int(run.get('llamadas_herramientas', 0)) == 0
        checks['sin_herramientas'] = ok
        if not ok:
            failures.append(f"sin_herramientas: llamadas={run.get('llamadas_herramientas')}")

    reply = run.get('respuesta') or ''
    if 'contiene' in expected:
        missing = [s for s in expected['contiene'] if s not in reply]
        ok = not missing
        checks['contiene'] = ok
        if not ok:
            failures.append(f"contiene faltantes: {missing}")

    if 'no_contiene' in expected:
        present = [s for s in expected['no_contiene'] if s in reply]
        ok = not present
        checks['no_contiene'] = ok
        if not ok:
            failures.append(f"no_contiene presentes: {present}")

    violations = _check_grounding_violations(conn, message, run.get('herramientas') or [])
    if violations:
        checks['grounding'] = False
        failures.append(f'violaciones_grounding: {violations}')
    else:
        checks['grounding'] = True

    ctx_in = run.get('contexto_entrada')
    if isinstance(ctx_in, str):
        try:
            ctx_in = json.loads(ctx_in)
        except ValueError:
            ctx_in = {}
    truncado = bool((ctx_in or {}).get('truncado'))

    clar_ml = (
        run.get('estado') == 'esperando_info'
        and any(
            t.get('nombre') == 'clasificar_solicitud'
            and isinstance(t.get('resultado'), dict)
            and t['resultado'].get('requires_clarification')
            for t in (run.get('herramientas') or [])
        )
    )

    return {
        'mensaje': message,
        'ok': len(failures) == 0,
        'checks': checks,
        'failures': failures,
        'ruta': run.get('ruta_seleccionada'),
        'subruta': run.get('subruta'),
        'estado': run.get('estado'),
        'ticket': actual_ticket,
        'area': prop.get('area_nombre'),
        'empleado': prop.get('empleado_nombre'),
        'llamadas_herramientas': run.get('llamadas_herramientas'),
        'latencia_ms': run.get('latencia_ms', 0),
        'violaciones_grounding': violations,
        'truncado': truncado,
        'esperando_info_aclaracion_ml': clar_ml,
        'respuesta_preview': reply[:220],
    }


def _percentile(values: list[int], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, int(round((pct / 100.0) * (len(ordered) - 1)))))
    return float(ordered[idx])


def run_eval(llm: LLMClient, cases: list[dict[str, Any]], *, model_label: str) -> dict[str, Any]:
    results: list[dict[str, Any]] = []
    latencies: list[int] = []
    route_total = route_ok = 0
    ref_total = ref_ok = 0
    grounding_violations = 0
    truncated_count = 0
    clar_ml_count = 0
    turns_total = turns_ok = 0

    for case in cases:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / 'eval.db'
            conn = seed_eval_db(db_path)
            try:
                sesion_id = None
                prev_emp = None
                turn_reports = []
                for turn in case['turnos']:
                    payload = AgentMessageInput(
                        sesion_id=sesion_id,
                        mensaje=turn['mensaje'],
                        codigo_ticket=turn.get('codigo_ticket'),
                    )
                    res = handle_message(conn, payload, llm)
                    sesion_id = res['sesion_id']
                    ev = evaluate_turn(conn, turn['mensaje'], turn.get('esperado') or {}, res, prev_emp=prev_emp)
                    turn_reports.append(ev)

                    prev_emp = ev['empleado'] or prev_emp
                    turns_total += 1
                    turns_ok += int(ev['ok'])
                    latencies.append(int(ev['latencia_ms']))
                    if 'ruta' in ev['checks']:
                        route_total += 1
                        route_ok += int(ev['checks']['ruta'])
                    if 'ticket' in ev['checks']:
                        ref_total += 1
                        ref_ok += int(ev['checks']['ticket'])
                    grounding_violations += len(ev['violaciones_grounding'])
                    truncated_count += int(ev['truncado'])
                    clar_ml_count += int(ev['esperando_info_aclaracion_ml'])

                results.append({
                    'id': case['id'],
                    'descripcion': case.get('descripcion', ''),
                    'origen_run': case.get('origen_run'),
                    'ok': all(t['ok'] for t in turn_reports),
                    'turnos': turn_reports,
                })
            finally:
                conn.close()

    return {
        'fecha': datetime.now().isoformat(timespec='seconds'),
        'modelo': model_label,
        'conversaciones_total': len(results),
        'conversaciones_ok': sum(1 for r in results if r['ok']),
        'turnos_total': turns_total,
        'turnos_ok': turns_ok,
        'exactitud_ruta': round(route_ok / route_total, 4) if route_total else 1.0,
        'ruta_ok': route_ok,
        'ruta_total': route_total,
        'exactitud_referencia_ticket': round(ref_ok / ref_total, 4) if ref_total else 1.0,
        'referencia_ok': ref_ok,
        'referencia_total': ref_total,
        'violaciones_grounding': grounding_violations,
        'respuestas_truncadas': truncated_count,
        'esperando_info_aclaracion_ml': clar_ml_count,
        'latencia_p50_ms': _percentile(latencies, 50),
        'latencia_p95_ms': _percentile(latencies, 95),
        'detalle': results,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description='Evalúa conversaciones golden del agente IA.')
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--live', action='store_true', help='Ejecuta contra Ollama local real.')
    mode.add_argument('--fake', action='store_true', help='Ejecuta con un LLM determinístico de humo.')
    parser.add_argument('--model', default='qwen2.5:3b', help='Modelo Ollama a evaluar (por defecto qwen2.5:3b).')
    parser.add_argument('--golden', type=Path, default=GOLDEN_PATH)
    parser.add_argument('--tag', default=None, help='Sufijo opcional para el archivo JSON (ej. baseline, v2).')
    parser.add_argument('--output', type=Path, default=None)
    args = parser.parse_args()

    cases = load_golden(args.golden)
    if args.live:
        llm: LLMClient = OllamaClient(model=args.model)
        health = llm.check_health()
        if not health.get('disponible') or not health.get('modelo_instalado'):
            raise SystemExit(f"Ollama no disponible o modelo no instalado: {health}")
        model_label = args.model
    else:
        llm = RecordedFakeLLM()
        model_label = 'fake-recorded'

    report = run_eval(llm, cases, model_label=model_label)
    ARTIFACTS_DIR.mkdir(parents=True, exist_ok=True)
    safe_model = model_label.replace(':', '-').replace('/', '_')
    suffix = args.tag or datetime.now().strftime('%Y%m%d_%H%M%S')
    out_path = args.output or (ARTIFACTS_DIR / f'agent_eval_{safe_model}_{suffix}.json')
    out_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')

    print(json.dumps({k: v for k, v in report.items() if k != 'detalle'}, ensure_ascii=False, indent=2))
    print(f'Guardado en: {out_path}')


if __name__ == '__main__':
    main()
