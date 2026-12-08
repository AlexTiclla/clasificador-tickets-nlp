"""Resolución determinista de referencias a tickets (precedencia estricta §5.3)."""
from __future__ import annotations

import re
import sqlite3
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime
from typing import Literal

from api.agent.context import SessionContext

FULL_CODE_RE = re.compile(r'\bTK-(\d{4})-(\d{1,6})\b', re.IGNORECASE)
SHORT_REF_RE = re.compile(r'\b(?:ticket|tk|caso)\s*(?:n(?:ro|o|°|º)?\.?\s*|#\s*)?(\d{1,6})\b')
HASH_REF_RE = re.compile(r'(?:^|\s)#(\d{1,6})\b')
ACTION_EL_NUM_RE = re.compile(
    r'\b(?:analiza|analizar|asigna|asignar|reasigna|reasignar|clasifica|clasificar|revisa|revisar|'
    r'consulta|consultar|estado|propone|proponer|ver|triaje)\b[^0-9]{0,20}\b(?:el|al|del)\s+(\d{1,6})\b'
)

ORDINAL_MAP: dict[str, int] = {
    'primero': 0,
    'primer': 0,
    'primera': 0,
    'segundo': 1,
    'segunda': 1,
    'tercero': 2,
    'tercer': 2,
    'tercera': 2,
    'cuarto': 3,
    'cuarta': 3,
    'quinto': 4,
    'quinta': 4,
    'ultimo': -1,
    'ultima': -1,
}
ORDINAL_RE = re.compile(
    r'\b(?:el|al|del|la)\s+(primero|primer|primera|segundo|segunda|tercero|tercer|tercera|'
    r'cuarto|cuarta|quinto|quinta|ultimo|ultima)\b'
)

PLURAL_QUERY_RE = re.compile(
    r'\b(?:los\s+tickets|muestrame|muestra\s+los|lista(?:r)?\s+los|cuales\s+son|cuantos\s+tickets|todos\s+los)\b'
)
SINGULAR_REV_MANUAL_RE = re.compile(
    r'\b(?:el|al|ese|un)\s+ticket\s+(?:en\s+|de\s+)?revision\s+manual\b|'
    r'\b(?:asigna|asignar|analiza|analizar|clasifica|clasificar|revisa|revisar|propone|proponer)\b'
    r'.{0,40}\brevision\s+manual\b'
)

ANAPHORA_PHRASE_RE = re.compile(
    r'\b(?:el|este|ese|dicho|al|del)\s+ticket\b|'
    r'\b(?:su|del)\s+(?:estado|area|empleado|asignacion|propuesta)\b|'
    r'\b(?:y\s+su\s+estado|como\s+esta\s+(?:el\s+ticket|ese|este)?|que\s+estado\s+tiene)\b|'
    r'\b(?:otro\s+empleado|otra\s+persona|otra\s+area|mejor\s+(?:a|con|en|otro|otra)|cambia(?:lo|la)?\s+a)\b'
)

# Verbos con enclítico -lo/-la válidos para anáfora (evita falsos positivos como "hola", "sola", "palo")
_CLITIC_STEMS = (
    'asigna', 'asignar', 'reasigna', 'reasignar', 'clasifica', 'clasificar',
    'analiza', 'analizar', 'muestra', 'mostrar', 'revisa', 'revisar',
    'cambia', 'cambiar', 'envia', 'enviar', 'deriva', 'derivar',
    'pasa', 'pasar', 'mueve', 'mover', 'propon', 'proponer',
    'actualiza', 'actualizar', 'consulta', 'consultar',
    'aprueba', 'aprobar', 'rechaza', 'rechazar',
)
CLITIC_ANAPHORA_RE = re.compile(
    r'\b(?:' + '|'.join(_CLITIC_STEMS) + r')(?:lo|la)\b'
)

FREE_TEXT_PREFIX_RE = re.compile(
    r'^(?:clasifica(?:r)?(?:\s+(?:esto|el\s+mensaje|este\s+mensaje))?|'
    r'analiza(?:r)?\s+(?:este\s+mensaje|el\s+mensaje|esto))\s*:'
)

ReferenceKind = Literal[
    'explicito',
    'numero_corto',
    'ordinal',
    'estado',
    'foco',
    'ambigua',
    'no_encontrada',
    'ninguna',
]


@dataclass
class TicketReference:
    tipo: ReferenceKind
    codigo: str | None = None
    ticket_id: int | None = None
    candidatos: list[str] = field(default_factory=list)
    mensaje_aclaracion: str | None = None
    sugerencias: list[dict[str, str]] = field(default_factory=list)
    usa_foco: bool = False
    anafora_sin_foco: bool = False

    def to_audit_dict(self) -> dict[str, object]:
        return {
            'tipo': self.tipo,
            'codigo': self.codigo,
            'usa_foco': self.usa_foco,
            'candidatos': self.candidatos,
            'anafora_sin_foco': self.anafora_sin_foco,
        }


def fold_text(text: str) -> str:
    cleaned = unicodedata.normalize('NFKD', (text or '').casefold()).encode('ascii', 'ignore').decode('ascii')
    return ' '.join(cleaned.split())


def extract_full_code(text: str | None) -> str | None:
    if not text:
        return None
    match = FULL_CODE_RE.search(text)
    if not match:
        return None
    return f'TK-{match.group(1)}-{int(match.group(2)):06d}'


def _extract_short_number(folded: str) -> int | None:
    for regex in (SHORT_REF_RE, HASH_REF_RE, ACTION_EL_NUM_RE):
        match = regex.search(folded)
        if match:
            num = int(match.group(1))
            if num > 0:
                return num
    return None


def _has_anaphora(folded: str) -> bool:
    return bool(ANAPHORA_PHRASE_RE.search(folded) or CLITIC_ANAPHORA_RE.search(folded))


def resolve_ticket_reference(
    conn: sqlite3.Connection,
    message: str,
    ctx: SessionContext,
    *,
    preloaded: str | None = None,
    current_year: int | None = None,
) -> TicketReference:
    """Resuelve referencias a tickets en orden estricto de precedencia."""
    # 1. Código precargado
    pre_code = extract_full_code(preloaded)
    if pre_code:
        row = conn.execute('SELECT id, codigo FROM tickets WHERE UPPER(codigo) = UPPER(?)', (pre_code,)).fetchone()
        return TicketReference(
            tipo='explicito',
            codigo=row['codigo'] if row else pre_code,
            ticket_id=row['id'] if row else None,
        )

    # 2. Código completo explícito en el mensaje
    explicit = extract_full_code(message)
    if explicit:
        row = conn.execute('SELECT id, codigo FROM tickets WHERE UPPER(codigo) = UPPER(?)', (explicit,)).fetchone()
        return TicketReference(
            tipo='explicito',
            codigo=row['codigo'] if row else explicit,
            ticket_id=row['id'] if row else None,
        )

    folded = fold_text(message)
    if FREE_TEXT_PREFIX_RE.match(folded):
        return TicketReference(tipo='ninguna')

    # 3. Número corto ("ticket 12", "ticket #12", "el 12"): intenta año actual; si no existe, pide confirmación
    short_num = _extract_short_number(folded)
    if short_num is not None:
        year = current_year or datetime.now().year
        target_code = f'TK-{year}-{short_num:06d}'
        row = conn.execute(
            'SELECT id, codigo FROM tickets WHERE UPPER(codigo) = UPPER(?)',
            (target_code,),
        ).fetchone()
        if row is not None:
            return TicketReference(
                tipo='numero_corto',
                codigo=row['codigo'],
                ticket_id=row['id'],
            )
        # No existe en el año actual: buscar en otros años y PEDIR CONFIRMACIÓN (decisión del usuario)
        other_rows = conn.execute(
            'SELECT id, codigo FROM tickets WHERE codigo LIKE ? ORDER BY id DESC LIMIT 5',
            (f'TK-%-{short_num:06d}',),
        ).fetchall()
        if other_rows:
            codes = [r['codigo'] for r in other_rows]
            return TicketReference(
                tipo='ambigua',
                candidatos=codes,
                mensaje_aclaracion=(
                    f"No encontré `{target_code}` en el año actual, pero existen coincidencias en otros años: "
                    f"{', '.join(f'`{c}`' for c in codes)}. ¿Confirmas a cuál te refieres?"
                ),
                sugerencias=[
                    {'label': f'Confirmar {c}', 'mensaje': f'Analiza el ticket {c}'}
                    for c in codes
                ],
            )
        return TicketReference(
            tipo='no_encontrada',
            mensaje_aclaracion=(
                f"No encontré ningún ticket número **{short_num}** (busqué `{target_code}`). "
                '¿Puedes confirmar el código completo (`TK-AAAA-NNNNNN`)?'
            ),
            sugerencias=[
                {'label': 'Listar tickets abiertos', 'mensaje': 'Lista los tickets abiertos'},
            ],
        )

    # 4. Ordinal sobre último listado ("analiza el primero", "asigna el último")
    ord_match = ORDINAL_RE.search(folded)
    if ord_match:
        idx = ORDINAL_MAP[ord_match.group(1)]
        if ctx.ultimo_listado and (-len(ctx.ultimo_listado) <= idx < len(ctx.ultimo_listado)):
            code = ctx.ultimo_listado[idx]
            row = conn.execute('SELECT id, codigo FROM tickets WHERE UPPER(codigo) = UPPER(?)', (code,)).fetchone()
            return TicketReference(
                tipo='ordinal',
                codigo=row['codigo'] if row else code,
                ticket_id=row['id'] if row else None,
            )
        return TicketReference(
            tipo='ambigua',
            mensaje_aclaracion=(
                'No tengo un listado reciente de tickets con esa posición. '
                'Indícame el código `TK-AAAA-NNNNNN` o pídelo primero con «Lista los tickets abiertos».'
            ),
            sugerencias=[
                {'label': 'Listar tickets abiertos', 'mensaje': 'Lista los tickets abiertos'},
            ],
        )

    # 5. Referencia singular por estado ("el ticket en revisión manual")
    if SINGULAR_REV_MANUAL_RE.search(folded) and not PLURAL_QUERY_RE.search(folded):
        rows = conn.execute(
            "SELECT id, codigo, cliente_nombre FROM tickets WHERE estado = 'revision_manual' ORDER BY id DESC LIMIT 6"
        ).fetchall()
        if len(rows) == 1:
            return TicketReference(
                tipo='estado',
                codigo=rows[0]['codigo'],
                ticket_id=rows[0]['id'],
            )
        if len(rows) > 1:
            codes = [r['codigo'] for r in rows[:5]]
            return TicketReference(
                tipo='ambigua',
                candidatos=codes,
                mensaje_aclaracion=(
                    f"Hay **{len(rows)}** tickets en revisión manual ({', '.join(f'`{c}`' for c in codes)}). "
                    '¿Con cuál deseas trabajar?'
                ),
                sugerencias=[
                    {'label': f'Analizar {c}', 'mensaje': f'Analiza el ticket {c}'}
                    for c in codes
                ],
            )
        return TicketReference(
            tipo='no_encontrada',
            mensaje_aclaracion='Actualmente no hay tickets en estado de **revisión manual**.',
            sugerencias=[
                {'label': 'Listar tickets abiertos', 'mensaje': 'Lista los tickets abiertos'},
            ],
        )

    # 6. Anáfora ("el ticket", "asígnalo", "su estado", "otro empleado")
    if _has_anaphora(folded):
        if ctx.ticket_foco and ctx.ticket_foco.get('codigo'):
            return TicketReference(
                tipo='foco',
                codigo=ctx.ticket_foco['codigo'],
                ticket_id=ctx.ticket_foco.get('id'),
                usa_foco=True,
            )
        return TicketReference(tipo='ninguna', anafora_sin_foco=True)

    # 7. Sin referencia
    return TicketReference(tipo='ninguna')
