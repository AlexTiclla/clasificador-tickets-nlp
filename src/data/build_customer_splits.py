"""Crea versiones de particiones agregando borradores aprobados de clientes (v3 y v4).

Sin argumentos conserva exactamente el comportamiento v3 (30 borradores en `model_customers`).
Con `--complaints <csv> --output-dir <dir>` incorpora además quejas con negación (v4),
bloqueando cuasi-duplicados (Jaccard de trigramas >= 0.85) frente a validation, validation_real y test.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import sys
from collections import Counter, defaultdict
from pathlib import Path

from src.data.build_splits import COLUMNS, ROOT, THRESHOLD, grams, read_csv
from src.data.validate_custom import validate

BASE = ROOT / 'data/processed/model'
DRAFT = ROOT / 'data/templates/internal_support_draft.csv'
OUT = ROOT / 'data/processed/model_customers'


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _has_overlap(g: frozenset[str], reference: list[frozenset[str]], index: dict[str, set[int]]) -> bool:
    overlaps: Counter[int] = Counter()
    for token in g:
        overlaps.update(index.get(token, ()))
    return any(
        overlap / (len(g) + len(reference[i]) - overlap) >= THRESHOLD
        for i, overlap in overlaps.items()
    )


def _add_to_index(g: frozenset[str], reference: list[frozenset[str]], index: dict[str, set[int]]) -> None:
    idx = len(reference)
    reference.append(g)
    for token in g:
        index[token].add(idx)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--base-dir', type=Path, default=None, help='Directorio base con train/validation/validation_real/test')
    parser.add_argument('--draft', type=Path, default=None, help='CSV de los 30 borradores aprobados')
    parser.add_argument('--complaints', type=Path, default=None, help='CSV adicional de quejas con negación (v4)')
    parser.add_argument('--output-dir', type=Path, default=None, help='Directorio de salida')
    # Cuando se invoca desde pytest sin argumentos propios, ignorar sys.argv de pytest
    args = parser.parse_args([] if argv is None and 'pytest' in sys.modules else argv)

    base_dir = args.base_dir or BASE
    draft_path = args.draft or DRAFT
    out_dir = args.output_dir or OUT

    if validate(draft_path, compare_sid=False):
        raise SystemExit('Los borradores tienen errores de formato.')
    drafts = read_csv(draft_path, COLUMNS[:-1])
    if (len(drafts) != 30 or Counter(r['department'] for r in drafts) != {'Marketing': 15, 'Soporte TI': 15}
        or any(r['source'] != 'borrador_ia' for r in drafts)):
        raise SystemExit('El archivo no coincide con los 30 borradores aprobados.')

    complaints_rows: list[dict[str, str]] = []
    if args.complaints is not None:
        if validate(args.complaints, compare_sid=False):
            raise SystemExit(f'{args.complaints} tiene errores de formato.')
        complaints_rows = read_csv(args.complaints, COLUMNS[:-1])
        if any(r['source'] not in ('borrador_ia', 'propio_humano') for r in complaints_rows):
            raise SystemExit('Fuente inválida en el archivo de quejas.')

    names = ('train', 'validation', 'validation_real', 'test')
    # Solo se usa el test para bloquear solapamientos, sin mostrar sus textos.
    splits = {name: read_csv(base_dir / f'{name}.csv', COLUMNS) for name in names}
    index: dict[str, set[int]] = defaultdict(set)
    reference: list[frozenset[str]] = []
    for name in ('test', 'validation_real', 'validation', 'train'):
        for row in splits[name]:
            _add_to_index(grams(row['text']), reference, index)

    for line, row in enumerate(drafts, 2):
        g = grams(row['text'])
        if _has_overlap(g, reference, index):
            raise SystemExit(f'Línea {line}: posible similitud entre datos; revisar antes de generar.')
        _add_to_index(g, reference, index)

    accepted_complaints: list[dict[str, str]] = []
    quarantined_complaints = 0
    for row in complaints_rows:
        g = grams(row['text'])
        if _has_overlap(g, reference, index):
            quarantined_complaints += 1
            continue
        _add_to_index(g, reference, index)
        accepted_complaints.append(dict(row, original_split='complaints_v4_train'))

    if out_dir.exists() and any(out_dir.iterdir()):
        raise SystemExit(f'{out_dir} ya contiene archivos; no se sobrescribió.')
    out_dir.mkdir(parents=True, exist_ok=True)

    extra_train = [dict(r, original_split='customer_draft_train') for r in drafts] + accepted_complaints
    for name in names:
        rows = splits[name] + (extra_train if name == 'train' else [])
        with (out_dir / f'{name}.csv').open('w', encoding='utf-8', newline='') as f:
            writer = csv.DictWriter(f, fieldnames=COLUMNS)
            writer.writeheader()
            writer.writerows(rows)

    manifest = {
        'base_sha256': {n: digest(base_dir / f'{n}.csv') for n in names},
        'draft_sha256': digest(draft_path),
        'draft_count': len(drafts),
        'complaints_sha256': digest(args.complaints) if args.complaints else None,
        'complaints_accepted': len(accepted_complaints),
        'complaints_quarantined': quarantined_complaints,
        'outputs_sha256': {n: digest(out_dir / f'{n}.csv') for n in names},
        'counts': {n: len(splits[n]) + (len(extra_train) if n == 'train' else 0) for n in names},
        'note': (
            'Borradores de IA (v3 + quejas con negación v4); test, validation y validation_real conservados '
            'sin alteraciones; filtro de similitud por Jaccard de trigramas >= 0.85.'
            if args.complaints
            else 'Borradores de IA aprobados por usuario; test conservado; similitud aproximada.'
        ),
    }
    (out_dir / 'manifest.json').write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    print(json.dumps(manifest['counts'], ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main(sys.argv[1:])
