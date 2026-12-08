"""Contratos tipados Pydantic para el agente IA de triaje y asignación."""
from __future__ import annotations

from typing import Annotated, Any, Literal

from pydantic import BaseModel, Field, StrictStr, field_validator, model_validator

from src.nlp.preprocessing import normalize

AGENT_ROUTES = Literal[
    'triaje_ticket',
    'ajustar_propuesta',
    'consulta_operativa',
    'pedir_informacion',
    'fuera_de_alcance',
]

AGENT_TICKET_REFS = Literal['explicito', 'foco', 'ninguna']

AGENT_ACTIONS = Literal[
    'proponer',
    'otro_empleado',
    'otra_area',
    'cambiar_area',
    'cambiar_empleado',
]

AGENT_ORIGIN_AREA = Literal['ml', 'operador', 'consenso', 'llm']

AGENT_QUERY_TYPES = Literal[
    'revision_manual',
    'carga_areas',
    'empleados_area',
    'tickets_abiertos',
    'estado_ticket',
]

AGENT_DECISIONS = Literal['aprobar', 'corregir', 'rechazar']


class AgentMessageInput(BaseModel):
    sesion_id: Annotated[StrictStr | None, Field(default=None, max_length=64)] = None
    mensaje: Annotated[StrictStr, Field(min_length=1, max_length=2000)]
    codigo_ticket: Annotated[StrictStr | None, Field(default=None, max_length=32)] = None

    @field_validator('sesion_id')
    @classmethod
    def clean_session(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        return cleaned or None

    @field_validator('mensaje')
    @classmethod
    def check_message(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned or not normalize(cleaned):
            raise ValueError('Escribe un mensaje con texto legible.')
        return cleaned

    @field_validator('codigo_ticket')
    @classmethod
    def clean_code(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip().upper()
        return cleaned or None


class AgentDecisionInput(BaseModel):
    accion: AGENT_DECISIONS
    area_id: int | None = None
    empleado_id: int | None = None
    nota: Annotated[StrictStr | None, Field(default=None, max_length=500)] = None

    @field_validator('area_id', 'empleado_id')
    @classmethod
    def check_positive_id(cls, value: int | None) -> int | None:
        if value is not None and value <= 0:
            raise ValueError('El identificador debe ser un entero positivo.')
        return value

    @field_validator('nota')
    @classmethod
    def clean_note(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        return cleaned or None

    @model_validator(mode='after')
    def check_correction_fields(self) -> AgentDecisionInput:
        if self.accion == 'corregir' and self.area_id is None:
            raise ValueError('Al corregir debes indicar un área válida.')
        return self


class RouterDecision(BaseModel):
    ruta: AGENT_ROUTES
    referencia_ticket: AGENT_TICKET_REFS = 'ninguna'
    accion: AGENT_ACTIONS | None = None
    codigo_ticket: str | None = None
    texto_a_clasificar: str | None = None
    area_objetivo: str | None = None
    empleado_objetivo: str | None = None
    tipo_consulta: AGENT_QUERY_TYPES | None = None
    area_filtro: str | None = None
    pregunta_aclaracion: str | None = None
    motivo: str = ''

    @field_validator(
        'codigo_ticket',
        'texto_a_clasificar',
        'area_objetivo',
        'empleado_objetivo',
        'area_filtro',
        'pregunta_aclaracion',
    )
    @classmethod
    def clean_optional_str(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        return cleaned or None

    @field_validator('referencia_ticket', mode='before')
    @classmethod
    def default_ref(cls, value: Any) -> str:
        if value in ('explicito', 'foco', 'ninguna'):
            return value
        return 'ninguna'

    @field_validator('accion', mode='before')
    @classmethod
    def clean_action(cls, value: Any) -> str | None:
        if value in ('proponer', 'otro_empleado', 'otra_area', 'cambiar_area', 'cambiar_empleado'):
            return value
        return None


class ToolTrace(BaseModel):
    nombre: str
    args: dict[str, Any] = Field(default_factory=dict)
    ok: bool
    resultado: dict[str, Any] | None = None
    error: str | None = None
    ms: int = 0


class AgentProposal(BaseModel):
    ticket_id: int
    codigo: str
    cliente_nombre: str
    mensaje_ticket: str
    etiqueta_predicha: str | None = None
    confianza: float | None = None
    probabilidades: dict[str, float] = Field(default_factory=dict)
    area_id: int
    area_nombre: str
    empleado_id: int | None = None
    empleado_nombre: str | None = None
    candidatos_empleados: list[dict[str, Any]] = Field(default_factory=list)
    guia_codigo: str
    guia_titulo: str
    guia_coincidencia: str = 'alta'
    nota_sugerida: str
    senales: dict[str, Any] = Field(default_factory=dict)
    origen_area: AGENT_ORIGIN_AREA = 'ml'
    alertas: list[str] = Field(default_factory=list)
    reemplaza_run: int | None = None
