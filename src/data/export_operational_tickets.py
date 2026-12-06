"""Exporta tickets operacionales de SQLite para evaluación (nunca para entrenamiento) y congela su manifiesto.

- Tickets revisados o corregidos por el operador humano llevan su área confirmada en `department`.
- Tickets sin revisión humana quedan con `department` vacío y `etiqueta_pendiente = PENDIENTE`
  para que el operador los etiquete una vez antes de congelar el conjunto con `--freeze`.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import sqlite3
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

from src.models.train import LABELS, ROOT

EXPORT_COLUMNS = (
    'ticket_id',
    'codigo',
    'text',
    'department',
    'etiqueta_pendiente',
    'source',
    'revisado_por_humano',
)


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def export_tickets(db_path: Path, out_path: Path) -> dict[str, int]:
    if not db_path.is_file():
        raise SystemExit(f'Base de datos SQLite no encontrada: {db_path}')

    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            """
            SELECT
                t.id,
                t.codigo,
                t.mensaje,
                a.nombre AS area_nombre,
                t.corregido,
                t.empleado_id,
                EXISTS (
                    SELECT 1 FROM eventos_ticket e
                    WHERE e.ticket_id = t.id AND e.actor IN ('admin', 'agente_aprobado')
                ) AS tiene_evento_humano
            FROM tickets t
            LEFT JOIN areas a ON a.id = t.area_id
            ORDER BY t.id ASC
            """
        ).fetchall()
    finally:
        conn.close()

    out_path.parent.mkdir(parents=True, exist_ok=True)
    reviewed = 0
    pending = 0
    with out_path.open('w', encoding='utf-8', newline='') as f:
        writer = csv.DictWriter(f, fieldnames=EXPORT_COLUMNS)
        writer.writeheader()
        for r in rows:
            human_reviewed = bool(r['tiene_evento_humano'] or r['corregido'] or r['empleado_id'] is not None)
            area = r['area_nombre'] if (human_reviewed and r['area_nombre'] in LABELS) else ''
            if area:
                reviewed += 1
                pend = ''
                src = 'operacional_humano'
            else:
                pending += 1
                pend = 'PENDIENTE'
                src = 'operacional_pendiente'
            writer.writerow({
                'ticket_id': r['id'],
                'codigo': r['codigo'],
                'text': r['mensaje'].strip(),
                'department': area,
                'etiqueta_pendiente': pend,
                'source': src,
                'revisado_por_humano': '1' if area else '0',
            })
    return {'total': len(rows), 'revisados_humano': reviewed, 'etiqueta_pendiente': pending}


def freeze_manifest(csv_path: Path, manifest_path: Path) -> dict:
    if not csv_path.is_file():
        raise SystemExit(f'CSV operacional no encontrado: {csv_path}')
    if manifest_path.exists():
        raise SystemExit(f'El manifiesto congelado ya existe ({manifest_path}); no se sobrescribió.')

    with csv_path.open('r', encoding='utf-8-sig', newline='') as f:
        reader = csv.DictReader(f)
        rows = list(reader)

    if not rows:
        raise SystemExit('El archivo operacional está vacío.')
    pending = [r.get('codigo') or str(i + 2) for i, r in enumerate(rows) if (r.get('department') or '').strip() not in LABELS]
    if pending:
        raise SystemExit(
            f'Hay {len(pending)} tickets sin etiqueta humana válida ({", ".join(pending[:5])}...). '
            'Completa la columna `department` antes de congelar.'
        )

    by_dept = dict(sorted(Counter(r['department'].strip() for r in rows).items()))
    payload = {
        'dataset': str(csv_path.relative_to(ROOT) if csv_path.is_relative_to(ROOT) else csv_path),
        'dataset_sha256': sha256(csv_path),
        'records': len(rows),
        'by_department': by_dept,
        'frozen_at': datetime.now(timezone.utc).isoformat(timespec='seconds'),
        'note': 'Conjunto operacional congelado solo para evaluación (nunca para entrenamiento).',
    }
    manifest_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    return payload


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--db', type=Path, default=ROOT.parent / 'clasificador-backend/data/tickets.db')
    parser.add_argument('--out', type=Path, default=ROOT / 'data/raw/custom/operacional_eval_v1.csv')
    parser.add_argument('--freeze', action='store_true',
                        help='Congela la huella SHA-256 en operacional_eval_v1_manifest.json tras completar etiquetas.')
    parser.add_argument('--manifest', type=Path, default=None)
    args = parser.parse_args()

    if args.freeze:
        manifest_path = args.manifest or args.out.with_name(args.out.stem + '_manifest.json')
        payload = freeze_manifest(args.out, manifest_path)
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        stats = export_tickets(args.db, args.out)
        print(json.dumps({'archivo': str(args.out), **stats}, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
