"""Pre-router determinista (§5.4): ahorra llamadas LLM en casos evidentes y habilita HITL por chat."""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Literal

from api.agent.context import SessionContext
from api.agent.references import TicketReference, fold_text

PreRouteKind = Literal[
    'saludo',
    'fuera_de_alcance',
    'aprobar_chat',
    'rechazar_chat',
    'ajustar_propuesta',
    'triaje_lote',
]


@dataclass
class PreRouteDecision:
    kind: PreRouteKind
    accion: str | None = None
    motivo: str = ''
    respuesta: str | None = None
    sugerencias: list[dict[str, str]] = field(default_factory=list)


_PUNCT_STRIP_RE = re.compile(r'[^a-z0-9\s]+')

GREETING_RE = re.compile(
    r'^(?:hola|buenos\s+dias|buenas\s+tardes|buenas\s+noches|buenas|hey|saludos|'
    r'que\s+tal|gracias|muchas\s+gracias|perfecto\s+gracias|listo\s+gracias|ayuda)$'
)

APPROVE_CHAT_RE = re.compile(
    r'^(?:(?:si|ok|vale|dale|listo)\s+)?'
    r'(?:aprueba(?:lo|la|me)?|aprobar(?:\s+(?:la\s+)?(?:propuesta|asignacion))?|'
    r'confirmo(?:\s+(?:la\s+)?(?:propuesta|asignacion))?|confirmar(?:\s+(?:la\s+)?(?:propuesta|asignacion))?|'
    r'acepto(?:\s+(?:la\s+)?(?:propuesta|asignacion))?|aceptar(?:\s+(?:la\s+)?propuesta)?|'
    r'aprobado|si\s+confirmo|si\s+dale|si\s+por\s+favor\s+aprueba(?:lo|la)?)$'
)

REJECT_CHAT_RE = re.compile(
    r'^(?:no\s+)?'
    r'(?:rechaza(?:lo|la)?|rechazar(?:\s+(?:la\s+)?(?:propuesta|asignacion))?|'
    r'cancela(?:lo|la)?|cancelar(?:\s+(?:la\s+)?(?:propuesta|asignacion))?|'
    r'descarta(?:lo|la)?|descartar(?:\s+(?:la\s+)?propuesta)?|'
    r'no\s+la\s+apruebes|no\s+apruebo|no\s+confirmar)$'
)

OTHER_EMP_RE = re.compile(
    r'\b(?:otro\s+empleado|otra\s+persona|otro\s+agente|otro\s+tecnico|otro\s+analista|'
    r'alguien\s+mas|otra\s+opcion\s+de\s+empleado|cambia(?:lo|la)?\s+de\s+empleado)\b'
)
OTHER_AREA_RE = re.compile(
    r'\b(?:otra\s+area|otro\s+departamento|cambia(?:lo|la)?\s+de\s+area)\b'
)

BATCH_TRIAGE_RE = re.compile(
    r'\b(?:propon(?:e|er)?|genera(?:r)?|haz|realiza(?:r)?|ejecuta(?:r)?|analiza(?:r)?|triaje)\b'
    r'.{0,45}\b(?:tickets\s+nuevos|los\s+tickets\s+nuevos|por\s+lote|en\s+lote|lote\s+de\s+tickets)\b'
)

OOS_TERMS = frozenset({
    'python', 'javascript', 'typescript', 'java', 'cpp', 'html', 'css',
    'algoritmo', 'minimax', 'receta', 'cocinar', 'lasana', 'bolonesa', 'pasta',
    'chiste', 'poema', 'clima', 'futbol', 'pelicula', 'cancion', 'horoscopo',
    'ecuacion', 'trigonometria', 'traduce', 'traducir', 'cuentame',
})
OOS_PHRASES = (
    'c++', 'codigo en ', 'programa en ', 'ordenar una lista', 'capital de ',
    'cuanto es ', 'receta de ',
)
DOMAIN_TERMS = frozenset({
    'ticket', 'tickets', 'empleado', 'empleados', 'trabajador', 'trabajadores',
    'area', 'areas', 'cliente', 'factura', 'facturas', 'facturacion', 'cobro',
    'reembolso', 'envio', 'pedido', 'paquete', 'cupon', 'promocion', 'soporte',
    'finanzas', 'ventas', 'marketing', 'logistica', 'atencion', 'triaje',
    'asignar', 'asigna', 'asignalo', 'reasigna', 'reasignalo', 'asignacion',
    'asignaciones', 'clasifica', 'clasificar', 'revision', 'carga', 'propuesta',
    'guia', 'tk', 'operador', 'aplicacion', 'contrasena', 'sesion', 'producto',
})

GREETING_REPLY = (
    'Hola, soy el **Agente Copiloto de Triaje y Asignación**. Puedo ayudarte a:\n\n'
    '- Analizar y proponer asignación para un ticket (por ejemplo, `TK-2026-000012` o `ticket 12`).\n'
    '- Ajustar propuestas activas («propón otro empleado», «asígnalo a …») o aprobarlas desde el chat.\n'
    '- Consultar la carga por área, tickets en revisión manual, tickets abiertos o empleados por área.'
)

GREETING_SUGGESTIONS = [
    {'label': 'Revisión manual y carga', 'mensaje': 'Muéstrame los tickets en revisión manual y la carga actual por área'},
    {'label': 'Listar tickets abiertos', 'mensaje': 'Lista los tickets abiertos'},
    {'label': 'Clasificar texto libre', 'mensaje': 'Clasifica: Necesito una copia de mi factura de compra'},
]


def _clean_plain(text: str) -> str:
    return ' '.join(_PUNCT_STRIP_RE.sub(' ', fold_text(text)).split())


def preroute(
    message: str,
    ctx: SessionContext,
    ref: TicketReference,
) -> PreRouteDecision | None:
    """Evalúa reglas deterministas antes de invocar al Router LLM."""
    folded = fold_text(message)
    cleaned = _clean_plain(message)
    tokens = set(cleaned.split())

    # 1. Aprobación o rechazo por chat cuando existe una propuesta pendiente viva
    if ctx.propuesta_pendiente_run is not None:
        if APPROVE_CHAT_RE.match(cleaned):
            return PreRouteDecision(
                kind='aprobar_chat',
                accion='aprobar',
                motivo='Aprobación explícita de la propuesta pendiente por chat.',
            )
        if REJECT_CHAT_RE.match(cleaned):
            return PreRouteDecision(
                kind='rechazar_chat',
                accion='rechazar',
                motivo='Rechazo explícito de la propuesta pendiente por chat.',
            )

    # 2. Saludos o cortesías sin referencia a ticket ni términos de dominio
    if ref.tipo == 'ninguna' and not ref.anafora_sin_foco and GREETING_RE.match(cleaned):
        return PreRouteDecision(
            kind='saludo',
            motivo='Saludo o vacío semántico resuelto por pre-router.',
            respuesta=GREETING_REPLY,
            sugerencias=list(GREETING_SUGGESTIONS),
        )

    # 3. Fuera de alcance evidente (sin términos del dominio de soporte)
    has_domain = bool(tokens & DOMAIN_TERMS) or ref.tipo in ('explicito', 'numero_corto', 'ordinal', 'estado')
    has_oos = bool(tokens & OOS_TERMS) or any(phrase in folded for phrase in OOS_PHRASES)
    if has_oos and not has_domain:
        return PreRouteDecision(
            kind='fuera_de_alcance',
            motivo='Solicitud fuera de alcance detectada por pre-router determinista.',
        )

    # 4. Triaje por lote (Plan-and-Execute + Paralelización)
    if BATCH_TRIAGE_RE.search(folded):
        return PreRouteDecision(
            kind='triaje_lote',
            motivo='Triaje por lote de tickets nuevos detectado por pre-router.',
        )

    # 5. Ajuste explícito de propuesta pendiente o ticket en foco ("otro empleado" / "otra área")
    has_focus_or_pending = ctx.propuesta_pendiente_run is not None or ctx.ticket_foco is not None
    if has_focus_or_pending and ref.tipo in ('foco', 'ninguna', 'explicito', 'numero_corto'):
        if OTHER_EMP_RE.search(folded):
            return PreRouteDecision(
                kind='ajustar_propuesta',
                accion='otro_empleado',
                motivo='Solicitud explícita de otro empleado detectada por pre-router.',
            )
        if OTHER_AREA_RE.search(folded):
            return PreRouteDecision(
                kind='ajustar_propuesta',
                accion='otra_area',
                motivo='Solicitud explícita de otra área detectada por pre-router.',
            )

    return None
