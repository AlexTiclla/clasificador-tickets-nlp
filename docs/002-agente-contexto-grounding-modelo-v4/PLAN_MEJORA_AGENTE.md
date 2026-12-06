# Plan de diseño e implementación — Agente Copiloto v2: memoria de sesión, *grounding*, respuestas Markdown y modelo v4

Documento técnico de diagnóstico, diseño y hoja de ruta para corregir los comportamientos no esperados del
Agente de Triaje y Asignación (`/admin/agente`) observados en los registros reales de SQLite, y para
mejorar el clasificador del primer parcial que alimenta al agente.

Parte del diseño vigente en [PLAN_AGENTE_TRIAJE_ADMIN.md](../001-agente-triaje-admin/PLAN_AGENTE_TRIAJE_ADMIN.md)
y respeta el [enunciado](../agent-integration/Enunciado_Parcial_Final_Agente_IA_Actualizado.md).

---

## 0. Resumen ejecutivo

El análisis de los **56 registros de `agente_ejecuciones`** (18 sesiones) y la reproducción en vivo contra
Ollama (`qwen2.5:3b`) muestran que los fallos no vienen de un único error, sino de cinco causas raíz:

| # | Causa raíz | Síntoma visible para el operador | Solución propuesta |
| --- | --- | --- | --- |
| **C1** | El agente **no tiene memoria de trabajo**: el código de ticket solo se hereda si el turno anterior quedó en `esperando_info` (`service.py:274-296`). | «asigna el ticket a Carla Romero» después de hablar del TK-…13 se clasifica como texto libre (run 43). «otro empleado… para el ticket» pierde el TK-…19 (run 53). | **Memoria de sesión explícita** (`ticket en foco`, propuesta pendiente, último listado, empleados descartados) + **resolución de referencias** («el ticket», «asígnalo», «ticket 12», «el primero»). |
| **C2** | Las entidades que devuelve el LLM se usan **sin verificar** que existan ni que el operador las haya escrito. | «Propone asignaciones para TK-…12» → *«No se encontró un empleado activo llamado «Nombre del Empleado Asignado»»* (run 45). En vivo también inventa «Juan Pérez». | **Validador de *grounding***: un empleado o área solo se acepta si existe en BD **y** aparece en el mensaje actual; los marcadores de posición se descartan. |
| **C3** | Las respuestas con datos las **redacta el LLM de 3B** a partir de JSON, con `num_predict` corto. | «Id no disponible» (run 12), falta un empleado de Finanzas (run 29), «sin empleado con menor carga» siendo falso (runs 49, 54), listas cortadas a mitad de palabra (runs 9, 11), `**negritas**` sin renderizar. | **Plantillas deterministas en Markdown** para todo dato tabular; el LLM solo aporta 1-2 frases de interpretación. **Renderizado Markdown** en el frontend. |
| **C4** | El clasificador v3 aprendió una **correlación espuria**: en entrenamiento la palabra «no» aparece en 18 textos de Marketing, 5 de Soporte TI y **0** del resto; además, las palabras sin tilde quedan fuera del vocabulario. | **12 de 22 tickets reales** se predicen como Marketing y **ninguno** trata de promociones. «No puedo registrarme en la aplicacion» → Marketing 82 %. 18 de 33 triajes quedaron bloqueados por «No se reconocieron términos suficientes». | **Modelo v4**: plegado de tildes en el tokenizador, datos de quejas con negación en las seis áreas y evaluación operacional con los tickets reales. En el agente: **segunda opinión** (léxico de guías + LLM) cuando el ML duda. |
| **C5** | No se guarda **qué decidió el router** ni con qué versión de *prompt*, y no existe un banco de regresión conversacional. | Imposible saber por qué el run 16 («lista los empleados de atención al cliente») acabó en `fuera_de_alcance`. | Columnas `decision_router`, `contexto_entrada`, `version_prompt` y un **arnés de evaluación** con conversaciones *golden* extraídas de estos registros. |

Se añaden dos patrones agénticos a los tres existentes (Router, *Tool use*, *Human in the loop*):
**Prompt chaining** (segunda opinión → redacción) y, en una fase opcional, **Plan-and-Execute +
Paralelización** para triaje por lote.

---

## 1. Contexto base

| Componente | Estado actual verificado (2026-12-05) |
| --- | --- |
| `clasificador-backend` | FastAPI; agente en `api/agent/{service,tools,llm,schemas}.py`; `PYTHONPATH=../clasificador-tickets-nlp …pytest -q` → **35 passed**. |
| `clasificador-frontend` | React 19 + Vite, sin dependencias de Markdown; el chat pinta `<p>{m.contenido}</p>` (`src/pages/admin/Agente.jsx:331`). |
| `clasificador-tickets-nlp` | Artefacto en uso: `artifacts/comparison_customers_v3/pipeline.joblib` (NB, `alpha=0.1`, lematización, unigramas, F1 macro CV 0,969). Solo existe v3 en local. |
| LLM | Ollama local, `qwen2.5:3b`, contexto de 4096 *tokens*, `temperature 0` en el router y 0,2 en la redacción. |
| SQLite (`clasificador-backend/data/tickets.db`) | 22 tickets, 14 empleados, 6 áreas, 56 ejecuciones del agente, 117 mensajes. |

Rama sugerida en los tres repositorios: `feature/agente-v2-contexto` (convención de `CLAUDE.md`), con commits `feat(agente): …` / `feat(nlp): …`.

---

## 2. Diagnóstico basado en evidencia

### 2.1 Hallazgos en los registros (`agente_ejecuciones`)

Los runs 1-34 se generaron con versiones anteriores del código. Se incluyen porque el arnés de la Fase 0 los
reproducirá contra el código nuevo.

| ID | Runs | Entrada del operador | Comportamiento observado | Causa raíz (código) |
| --- | --- | --- | --- | --- |
| **H1** | 43 | «Asigna el ticket a Carla Romero.» (turno previo: estado de TK-2026-000013) | Clasifica el texto «el ticket a Carla Romero.» y pide más contexto. | C1: `_resolve_safe_ticket_code` solo hereda el código si `prev_run.estado == 'esperando_info'`; `_clean_free_text` convierte la orden en texto de cliente. |
| **H2** | 53 | «Propon asignacion para otro empleado de el area de soporte de ti para el ticket» (TK-…19 recién rechazado) | Clasifica la orden como si fuera el mensaje de un cliente; vuelve a sugerir Diego Rojas, el mismo empleado de la propuesta rechazada. | C1 + no se modelan «otro empleado» ni la lista de descartados. |
| **H3** | 45 | «Propone asignaciones para el ticket TK-2026-000012» | «No se encontró un empleado activo llamado «Nombre del Empleado Asignado»». | C2: el router rellena `empleado_objetivo` con un marcador de posición y `service.py:619` lo usa tal cual. Se reproduce de forma **determinista** en vivo (2/2). |
| **H4** | repro. en vivo | «Propon asignacion para otro empleado…» | El router devuelve `empleado_objetivo: "Juan Pérez"`, que no existe. | C2. |
| **H5** | repro. en vivo | «asigna el ticket a un empleado» | El router **sí** resuelve `TK-2026-000012` desde el historial, pero copia «Camila Torres» de la respuesta anterior del agente. El guardia determinista descarta el código. | C1 (el guardia es demasiado estricto) + C2 (copia nombres de los turnos del agente). |
| **H6** | 5-8, 22, 27, 34 | «Escribe un código en Python…», «Asigna el ticket pendiente» | Se arrastra un código previo (o se inventa `TK-2023-000001`) y se ejecuta un triaje. | Envenenamiento de sesión: el historial crudo induce al router; la herencia por `esperando_info` lo permite. |
| **H7** | 13, 25 | «Puedes asignar el ticket en revision manual.», «…pertenece a el area de marketing» | Se enruta a `consulta_operativa`, responde con texto y no genera ninguna propuesta. | El router no distingue entre *consultar* y *actuar*; no existe la referencia «el ticket en revisión manual». |
| **H8** | 12, 29 | «Cuales son los empleados de el area soporte ti?», «Lista los empleados de el area de finanzas» | «Diego Rojas / Id no disponible / Id no disponible»; Finanzas aparece solo con Camila Torres (son 2). | C3: tipo `carga_areas` sin filtro y redacción con el LLM. En el run 29, `area_filtro` se perdió. |
| **H9** | 9, 11, 49, 50, 54 | «Muéstrame los tickets en revisión manual y la carga…» | Listas cortadas («Logística (Area 6»), «no hay tickets en revisión manual. Todos los tickets están abiertos», «sin empleado con 0 tickets abiertos» siendo falso, `**Atención al Cliente**` sin renderizar. | C3: `max_tokens=420` y un LLM de 3B interpretando JSON anidado. |
| **H10** | 44, 52, 53, 55, 56 | Triajes | `NOTA:` aparece dentro del cuerpo de la respuesta y la nota se regenera con la plantilla. | `_parse_triage_reply` (`service.py:332`) solo reconoce `NOTA:` al **inicio** de una línea. |
| **H11** | 53, 55 | Triaje de texto libre **no dirigido** | «Se sigue el destino indicado por el operador» sin que el operador indicara nada. | El *prompt* de redacción (`service.py:399-401`) describe ambos casos y el modelo pequeño los mezcla. Además, 10 respuestas empiezan con «Resumen:». |
| **H12** | 1, 51, 56 | Triajes de «producto no llega», «no puedo registrarme», «solicitud no avanza» | Se propone Marketing y se cita **MKT-01 «Cupones»**. El operador corrigió 3 de 5 decisiones. | C4 + `buscar_guia_area` devuelve `guides[0]` aunque la puntuación sea 0 (`tools.py:223`). |
| **H13** | 14-36, 40 | Triaje de TK-…13 «Puede atenderme un operador?» y TK-…6 «Donde puedo ver mi reporte de ventas?» | 18 de 33 triajes terminan en «El clasificador solicita más contexto». | C4: el vocabulario no contiene «atender», «operador» ni «reporte»; v3 devuelve `nnz == 0`. |
| **H14** | 16 | «lista los empleados de el area de atencion al cliente.» | `fuera_de_alcance`. | No es reproducible con el *prompt* actual, y como no se registra la decisión del router (C5) no se puede auditar. |
| **H15** | 1 | Corrección Marketing → Logística | La nota corregida conserva «MKT-01 …». | La nota sugerida no se regenera al corregir el área. |

### 2.2 Reproducción en vivo del router (Ollama, `temperature 0`, 2 intentos por caso)

| Mensaje | Historial | Decisión del LLM | Lectura |
| --- | --- | --- | --- |
| «Propone asignaciones para el ticket TK-2026-000012» | — | `empleado_objetivo: "Nombre del Empleado Asignado"` | Alucinación de marcador de posición (H3). |
| «asigna el ticket a un empleado» | Turno sobre TK-…12 | `codigo_ticket: TK-2026-000012`, `empleado_objetivo: "Camila Torres"` | Resuelve bien la referencia, pero copia el nombre (H5). |
| «asígnalo a Martín Gutiérrez» | Turno sobre TK-…12 | `TK-2026-000012`, Finanzas, Martín Gutiérrez | Correcto. El código actual lo **descartaría** (C1). |
| «Propon asignacion para otro empleado … soporte de ti …» | Turno sobre TK-…12 | `empleado_objetivo: "Juan Pérez"` | Empleado inexistente (H4). |
| «Escribe un código en Python…» | Turno sobre TK-…12 | `fuera_de_alcance` | Correcto. |
| «Clasifica el ticket TK-2026-000013 a el area de atencion al cliente.» | — | `triaje_ticket` + área | Correcto (en el run 15, una versión antigua lo enviaba a consulta). |

**Conclusión:** el LLM resuelve bien las referencias si recibe contexto, pero inventa entidades. La estrategia
correcta es **dar contexto estructurado y verificar cada entidad de forma determinista**. No conviene bloquear el
contexto ni confiar ciegamente en el modelo.

### 2.3 Diagnóstico del clasificador v3

Distribución del entrenamiento (`data/processed/model_customers/train.csv`, 15 560 filas):

| Área | Filas | Filas con la palabra «no» |
| --- | --- | --- |
| Soporte TI | 4 894 | 5 |
| Atención al Cliente | 2 828 | **0** |
| Ventas | 2 818 | **0** |
| Finanzas | 2 655 | **0** |
| Logística | 1 978 | **0** |
| Marketing | 387 (105 `borrador_ia`) | **18** |

Como las negaciones se conservan a propósito (`NEGATIONS` en `src/nlp/preprocessing.py`), NB asigna a «no» un
log-prob de −5,58 en Marketing frente a ≈ −11 en Atención, Ventas, Finanzas y Logística. En los textos reales de
clientes, que suelen empezar por «No puedo…» o «No me llegó…», esa palabra domina la predicción:

| Ticket real | Términos que reconoce v3 | Predicción v3 | Área razonable |
| --- | --- | --- | --- |
| «No puedo iniciar sesion en mi cuenta» | `no` | Marketing 0,58 | Soporte TI |
| «No puedo registrarme en la aplicacion» | `no`, `registrar yo` | Marketing 0,82 | Soporte TI |
| «No puedo acceder a la pagina web» | `no`, `web` | Marketing 0,82 | Soporte TI |
| «No recuerdo mi contrasena, la he olvidado.» | `no` | Marketing 0,58 | Soporte TI |
| «Mi producto no funciona.» | `funcionar`, `no`, `producto` | Marketing 0,86 | Soporte TI / Ventas (postventa) |
| «No me llego mi producto, figura en camino…» | `figurar`, `llegar`, `no`, `nunca`, `producto` | Marketing 0,75 | Logística |
| «Mi pedido no llega a su destino» | `llegar`, `no`, `pedido` | Soporte TI 0,39 | Logística |
| «No me llego la factura de mi ultima compra» | `compra`, `factura`, `llegar`, `no` | Marketing 0,60 | Finanzas |
| «Puede atenderme un operador?» | *(ninguno)* | aclaración | Atención al Cliente |

Segundo problema: **las tildes**. `normalize()` las conserva, y SID contiene «contraseña» 349 veces, «sesión»
256 veces y «aplicación» 6 veces, pero **0** veces «contrasena», «sesion», «aplicacion» o «pagina». Los clientes
reales escriben sin tildes, así que esas palabras clave se pierden.

---

## 3. Propósito, alcance y no-objetivos

### 3.1 Resultados verificables

1. **Continuidad conversacional:** tras hablar de TK-2026-000012, «asigna el ticket a Martín Gutiérrez»,
   «asígnalo», «propón otro empleado» o «¿y su estado?» actúan sobre TK-2026-000012 sin volver a pedir el código.
   «ticket 12» se resuelve como `TK-<año>-000012` si existe.
2. **Cero entidades inventadas:** ninguna herramienta recibe un empleado o un área que no exista en BD o que el
   operador no haya escrito. «Propone asignaciones para TK-…12» genera una propuesta con el empleado de menor carga.
3. **Salidas en Markdown correcto:** las negritas, listas y tablas se ven formateadas en el chat. Las listas de
   datos salen completas y son exactas porque las genera una plantilla.
4. **Mejor primera propuesta:** el modelo v4 reduce el sesgo hacia Marketing en los tickets reales, y el agente
   avisa cuando las señales discrepan.
5. **Auditoría reproducible:** cada ejecución guarda la decisión cruda del router, el contexto resuelto, las
   entidades descartadas y la versión del *prompt*.

### 3.2 Invariantes que no se rompen

- **Human in the loop:** ninguna escritura en `tickets` sin una acción explícita del operador.
- `/soporte` público sin cambios; el agente sigue solo bajo `require_admin`.
- El pipeline serializado sigue siendo la única fuente de la lógica NLP: no se duplica en el backend.
- **v3 sigue cargable y su comportamiento no cambia** (el plegado de tildes es una opción nueva del tokenizador,
  desactivada por defecto en los artefactos antiguos).
- La partición `test` no se usa para seleccionar; los conjuntos de evaluación humanos u operacionales no se usan
  para entrenar.
- No cambian las restricciones `CHECK` de `agente_ejecuciones`; solo se añaden columnas nullable.
- LLM 100 % local (Ollama).

### 3.3 Fuera de alcance

- Usar LLM en la nube y hacer *fine-tuning* del LLM.
- Reentrenar en línea de forma automática: las correcciones se exportan, pero el reentrenamiento es manual y
  versionado.
- Escrituras masivas sin aprobación individual, incluso en la fase de lote.

---

## 4. Arquitectura propuesta

### 4.1 Patrones agénticos

| Patrón | Rol | Dónde |
| --- | --- | --- |
| **7. Router y especialistas** (existente, reforzado) | Pre-router determinista y router LLM con contexto estructurado en lugar del historial crudo. | `api/agent/prerouter.py`, `service.py::_decide_route` |
| **1. Tool use** (existente) | Herramientas en lista blanca. Se suman `resolver_referencia_ticket` y `segunda_opinion_area`. | `api/agent/tools.py` |
| **9. Human in the loop** (existente, ampliado) | La propuesta pausa la ejecución. Se añaden «otro empleado», «otra área» y corrección conversacional que **re-propone** (nunca escribe). | `service.py`, `resolve_decision` |
| **4. Prompt chaining** (nuevo) | LLM₁ router → herramientas → LLM₂ segunda opinión (solo si el ML duda) → LLM₃ redacción breve con la salida de LLM₂. | `service.py::_triage_v2` |
| **5 + 8. Plan-and-Execute + Paralelización** (opcional, Fase 7) | «Propón asignaciones para los tickets nuevos»: se planifica la lista, se clasifica en paralelo y se generan N propuestas independientes. | `api/agent/batch.py` |

### 4.2 Flujo de un turno

```mermaid
flowchart TD
    IN["Mensaje del operador + sesion_id"] --> VAL["Validación Pydantic"]
    VAL --> MEM["Cargar memoria de sesión<br/>(ticket en foco, propuesta pendiente,<br/>último listado, descartados)"]
    MEM --> PRE{"Pre-router determinista"}
    PRE -->|"Saludo / fuera de alcance evidente"| FAST["Respuesta fija · 0 herramientas"]
    PRE -->|"Resto"| RT["Router LLM v2<br/>(contexto estructurado, sin turnos del agente)"]
    RT --> GR["Validador de grounding<br/>código · área · empleado · referencia"]
    GR -->|"Entidad inválida o ambigua"| ASK["pedir_informacion con opciones (sugerencias)"]
    GR --> SP{"Especialista"}
    SP -->|triaje_ticket| TR["Triaje v2: ticket → ML → señales → (segunda opinión) → carga → guía"]
    SP -->|ajustar_propuesta| AJ["Re-propuesta: otro empleado / otra área"]
    SP -->|consulta_operativa| OP["Consulta SQLite → plantilla Markdown + 1 frase LLM"]
    TR --> PROP["Propuesta (esperando_aprobacion)"]
    AJ --> PROP
    PROP --> HITL["Operador: aprobar / corregir / rechazar"]
    OP --> OUT["Respuesta Markdown"]
    FAST --> OUT
    ASK --> OUT
    HITL --> OUT
    OUT --> PERS["Persistir run + decision_router + contexto<br/>Actualizar memoria de sesión"]
```

### 4.3 Secuencia del caso que pidió el operador

```mermaid
sequenceDiagram
    participant O as Operador
    participant A as Agente
    participant M as Memoria de sesión
    participant DB as SQLite
    O->>A: "Analiza el ticket 12"
    A->>DB: resolver "ticket 12" → TK-2026-000012 (existe)
    A->>M: foco = TK-2026-000012
    A-->>O: Propuesta: Finanzas · Martín Gutiérrez (tarjeta HITL)
    O->>A: "asigna el ticket a Camila Torres"
    A->>M: referencia anafórica "el ticket" → foco TK-2026-000012
    A->>DB: grounding "Camila Torres" (activa, Finanzas) ✓
    A-->>O: Nueva propuesta: Finanzas · Camila Torres (reemplaza la pendiente)
    O->>A: "mejor otro empleado"
    A->>M: descartados += Camila Torres
    A-->>O: Propuesta: Finanzas · Martín Gutiérrez (siguiente de menor carga)
```

### 4.4 Ciclo de vida del ticket en foco

```mermaid
stateDiagram-v2
    [*] --> SinFoco
    SinFoco --> ConFoco: código explícito / "ticket N" / precargado / única coincidencia
    ConFoco --> ConFoco: nuevo código explícito (reemplaza)
    ConFoco --> ConFoco: turno que lo referencia (renueva TTL)
    ConFoco --> SinFoco: TTL de turnos agotado sin referencia
    ConFoco --> SinFoco: "Nueva sesión" / botón ✕ del chip
    ConFoco --> ConFoco: fuera_de_alcance (se conserva, pero NO se usa en ese turno)
```

---

## 5. Diseño detallado

### 5.1 Persistencia (`clasificador-backend/api/db.py`)

Solo se añaden columnas nullable con una migración idempotente. No se reconstruyen tablas ni se tocan los `CHECK`.

```sql
ALTER TABLE agente_sesiones    ADD COLUMN contexto TEXT NOT NULL DEFAULT '{}';
ALTER TABLE agente_ejecuciones ADD COLUMN subruta TEXT;            -- p. ej. 'ajustar_propuesta', 'referencia_foco'
ALTER TABLE agente_ejecuciones ADD COLUMN decision_router TEXT;    -- JSON crudo del LLM (antes del grounding)
ALTER TABLE agente_ejecuciones ADD COLUMN contexto_entrada TEXT;   -- JSON: foco, referencia resuelta, entidades aceptadas/descartadas
ALTER TABLE agente_ejecuciones ADD COLUMN version_prompt TEXT;     -- p. ej. 'router-v2.0'
ALTER TABLE agente_ejecuciones ADD COLUMN sugerencias TEXT;        -- JSON: respuestas rápidas ofrecidas
```

- Nueva función `_migrate_agent_columns(conn)`, llamada desde `init_db()` después de `executescript(SCHEMA)`.
  Usa `PRAGMA table_info(<tabla>)` para añadir solo las columnas que faltan.
- La nueva ruta lógica `ajustar_propuesta` se guarda como `ruta_seleccionada='triaje_ticket'` +
  `subruta='ajustar_propuesta'`. Así se respeta el `CHECK` existente.

### 5.2 Memoria de sesión (`api/agent/context.py`, nuevo)

```python
@dataclass
class SessionContext:
    ticket_foco: dict | None = None          # {'codigo','id','desde_run','turnos_sin_referencia'}
    propuesta_pendiente_run: int | None = None
    empleados_descartados: list[int] = field(default_factory=list)  # por ticket en foco
    areas_descartadas: list[int] = field(default_factory=list)
    ultimo_listado: list[str] = field(default_factory=list)          # códigos en el orden mostrado
    ultima_area: str | None = None

def load_context(conn, sesion_id) -> SessionContext
def save_context(conn, sesion_id, ctx) -> None
def set_focus(ctx, ticket_row, run_id) -> None             # reinicia descartados si cambia el ticket
def tick(ctx, referenced: bool, ttl: int) -> None          # TTL = AGENT_FOCUS_TTL_TURNS
def compact_summary(ctx, conn) -> str                      # bloque de texto para el router
```

**Cuándo se fija el foco:** `obtener_ticket` correcto, `estado_ticket` correcto, código precargado desde
`/admin/tickets`, o referencia «el ticket en revisión manual» cuando solo hay uno.
**Cuándo se limpia:** botón ✕, «Nueva sesión» o TTL agotado.
**Cuándo se resetean los descartados:** al aprobar o al cambiar de ticket.

### 5.3 Resolución de referencias (`api/agent/references.py`, nuevo)

`resolve_ticket_reference(conn, message, ctx, preloaded) -> Reference`. El orden de precedencia es estricto:

| Prioridad | Forma | Ejemplo | Resultado |
| --- | --- | --- | --- |
| 1 | Código precargado | botón «Analizar TK-…» | `explicito` |
| 2 | Código completo | «TK-2026-000012» | `explicito` |
| 3 | Número corto | «ticket 12», «ticket #12», «el 12», «ticket nro 12» | `TK-<año actual>-000012` si existe; si no, se busca en otros años; con varias coincidencias se pide aclaración con opciones |
| 4 | Ordinal sobre el último listado | «el primero», «el segundo», «el último» | `ultimo_listado[i]` |
| 5 | Referencia por estado | «el ticket en revisión manual», «el pendiente» | si hay 1 → ese ticket; si hay de 2 a 5 → aclaración con chips; si no hay → mensaje |
| 6 | Anáfora | «el ticket», «este ticket», «ese», «asígnalo», «lo», «su estado» | `ticket_foco` si existe |
| 7 | — | — | `ninguna` |

Regex propuestas (sobre el texto con tildes plegadas):

```python
SHORT_REF_RE = re.compile(r'\b(?:ticket|tk|caso)\s*(?:n(?:ro|o|°|º)?\.?\s*|#\s*)?(\d{1,6})\b')
ANAPHORA_RE  = re.compile(r'\b(?:el|este|ese|dicho)\s+ticket\b|\b\w+(?:lo|la)\b(?=\s|$)|\bsu\s+(?:estado|area|empleado)\b')
```

`ANAPHORA_RE` acepta «asígnalo», «reasígnalo», «clasifícalo» y «muéstralo». La lista de verbos se valida
contra un lexicón para no capturar palabras como «hola».

Regla de seguridad: la referencia por foco (prioridad 6) **solo** se usa si la ruta final es `triaje_ticket`,
`ajustar_propuesta` o `consulta_operativa/estado_ticket`. En `fuera_de_alcance` nunca se usa. Esto sustituye a
`_resolve_safe_ticket_code` y a la heurística `valid_history_codes` (`service.py:457-463`).

### 5.4 Pre-router determinista (`api/agent/prerouter.py`, nuevo)

Ahorra una llamada al LLM, que tarda unos 300 ms, en los casos evidentes:

- **Saludo o vacío semántico** («hola», «gracias») → respuesta fija con ayuda y sugerencias.
- **Fuera de alcance evidente:** lexicón (`python`, `c++`, `javascript`, `receta`, `cocinar`, `chiste`, `clima`,
  `algoritmo`, `minimax`, …) **y** ausencia de términos de dominio (`ticket`, `empleado`, `área`, `cliente`,
  `factura`, …) → `fuera_de_alcance`. Esto elimina H6 aunque el LLM se equivoque.
- **Ajuste explícito de una propuesta pendiente:** «otro empleado», «otra persona», «cámbialo a …», «mejor a …»
  con `propuesta_pendiente_run` o foco → `ajustar_propuesta`.

Todo lo demás pasa al router LLM.

### 5.5 Router LLM v2 (`service.py::_decide_route`)

Cambios:

1. **Sin turnos del agente en el historial.** Se envían solo los últimos 3 mensajes del **operador** más un
   bloque de contexto estructurado. Así el modelo deja de copiar nombres de las respuestas (H5):
   ```
   [Contexto de sesión]
   Ticket en foco: TK-2026-000012 (cliente: …, estado: nuevo, área: Finanzas)
   Propuesta pendiente: Finanzas · Martín Gutiérrez
   Último listado: TK-2026-000017, TK-2026-000016, …
   ```
2. **Esquema ampliado** (`ROUTER_JSON_SCHEMA` y `RouterDecision`):
   ```json
   {
     "ruta": "triaje_ticket | ajustar_propuesta | consulta_operativa | pedir_informacion | fuera_de_alcance",
     "referencia_ticket": "explicito | foco | ninguna",
     "accion": "proponer | otro_empleado | cambiar_area | cambiar_empleado | null",
     "area_objetivo": "string|null",
     "empleado_objetivo": "string|null",
     "tipo_consulta": "...", "area_filtro": "...", "pregunta_aclaracion": "...", "motivo": "..."
   }
   ```
   Se elimina `codigo_ticket` del esquema. El código siempre lo resuelve 5.3 y el LLM solo indica si el mensaje
   **se refiere** al foco.
3. **Reglas nuevas del *prompt*:** «Deja `empleado_objetivo` en null salvo que el operador escriba un nombre
   propio. Nunca uses marcadores de posición ni nombres de ejemplo». «"asigna", "propón", "reasigna" = actuar
   (triaje o ajuste), no consultar» (H7).
4. **Ejemplos *few-shot* multi-turno** tomados de H1, H2, H3, H5 y H7.
5. `version_prompt = 'router-v2.0'`, que se persiste en cada run.

### 5.6 Validador de *grounding* (`api/agent/grounding.py`, nuevo)

```python
@dataclass
class GroundedEntities:
    area: sqlite3.Row | None
    empleado: sqlite3.Row | None
    descartes: list[dict]   # [{'campo','valor','motivo'}] → se guardan en contexto_entrada y en la traza

def ground(conn, decision: RouterDecision, message: str, ctx: SessionContext) -> GroundedEntities
```

Reglas:

- **Empleado:** se acepta solo si (a) coincide con un empleado activo (exacto o único parcial, como hoy en
  `_find_active_employee`) **y** (b) al menos un token de su nombre de ≥ 4 caracteres, con tildes plegadas,
  aparece en el **mensaje actual**. Si no se cumple, se descarta con motivo `no_mencionado` o `inexistente`.
- **Lista negra de marcadores:** `nombre`, `empleado`, `asignado`, `ejemplo`, `xxx`, `<…>`, `n/a`, `juan perez`
  → `marcador`.
- **Genéricos** («un empleado», «alguien», «el que tenga menos carga») → `empleado = None`, que significa «elegir
  el de menor carga», el comportamiento esperado en H3.
- **Área:** se busca con sinónimos (`ti`, `sistemas`, `soporte tecnico` → Soporte TI; `atencion`, `servicio al
  cliente` → Atención al Cliente; `envios`, `despacho`, `logistica` → Logística; `facturacion`, `cobros` →
  Finanzas; `comercial` → Ventas; `promociones` → Marketing) y también debe aparecer en el mensaje actual.
- **Coherencia:** si el empleado pertenece a otra área distinta de la mencionada → `pedir_informacion` con las
  dos opciones como sugerencias, sin fallar.
- **Primer nombre ambiguo** (por ejemplo, dos «Carla») → aclaración con chips.

### 5.7 Especialista de triaje v2 (`service.py`)

**a) Ajuste de propuesta (`ajustar_propuesta`):** reutiliza el ticket en foco y la clasificación de la propuesta
pendiente (sin volver a llamar al ML). Además:

- `otro_empleado` → añade el empleado actual a `empleados_descartados` y elige el siguiente de menor carga de la
  misma área. Si no queda nadie: «No hay otro empleado activo en Soporte TI; ¿propongo otra área?».
- `cambiar_area` o `cambiar_empleado` → nueva propuesta con la entidad validada.
- La propuesta anterior en `esperando_aprobacion` pasa a `rechazado` con
  `decision_humana = {'accion':'reemplazada','por_run':N}`. Así solo hay **una** propuesta viva por sesión.

**b) Señales combinadas.** Se añade una herramienta de puntuación léxica sobre `guias_areas.json`:
`puntuar_areas_lexico(texto) -> {area: score, terminos}`.

| Señal | Fuente | Coste |
| --- | --- | --- |
| ML | `clasificar_solicitud` (v3/v4) | ~5 ms |
| Léxica | palabras clave de las guías, con tildes plegadas | ~1 ms |
| LLM (segunda opinión) | `segunda_opinion_area`: JSON `{area: enum(6), justificacion ≤ 200}` | ~400 ms, **solo si hace falta** |

La segunda opinión se dispara si `requires_clarification`, si `confianza < AGENT_ML_MIN_CONFIDENCE` (0,60), si
`margen top1-top2 < AGENT_ML_MIN_MARGIN` (0,20) o si el área léxica con `score ≥ 2` es distinta del área ML.

| Situación | Área propuesta | `origen_area` | Alertas en la tarjeta |
| --- | --- | --- | --- |
| ML confiado y sin conflicto | ML | `ml` | — |
| Destino indicado por el operador | operador | `operador` | «El clasificador sugería X (p %)» si difiere |
| ML duda; léxico y LLM coinciden | consenso | `consenso` | «Discrepancia con el clasificador ML» |
| Las tres señales discrepan | ML | `ml` | «Señales contradictorias: revisa el área» |
| ML pide aclaración y el LLM responde | LLM | `llm` | «Propuesta basada en el LLM: el clasificador no reconoció términos» (soluciona H13) |

El enunciado exige usar el resultado real del clasificador en el flujo principal. Por eso **siempre** se invoca
el ML y se muestra; la segunda opinión solo complementa.

**c) Guía (`buscar_guia_area`):** puntuación con tildes plegadas que incluye `titulo`, `palabras_clave` y
`pasos`. Si `best_score == 0` → `{'coincidencia': 'baja'}`; la guía se muestra como «procedimiento general del
área» y la nota no la cita como causa (H12).

**d) `AgentProposal` ampliado** (los campos nuevos son opcionales, así que es compatible):

```python
senales: dict[str, Any] = {}        # {'ml': {...}, 'lexico': {...}, 'llm': {...}|None}
origen_area: Literal['ml','operador','consenso','llm'] = 'ml'
alertas: list[str] = []
reemplaza_run: int | None = None
```

**e) Límite de herramientas:** `AGENT_MAX_TOOL_CALLS` sube de 4 a **6**: obtener, clasificar, léxico, segunda
opinión, carga y guía.

**f) Nota al corregir (H15):** `resolve_decision` con `accion='corregir'` y área distinta, sin nota editada →
regenera la nota con la plantilla del área nueva en lugar de reutilizar `nota_sugerida`.

### 5.8 Redacción de respuestas (`api/agent/render.py`, nuevo)

**Principio:** los datos se renderizan con código y el LLM solo interpreta.

| Respuesta | Plantilla determinista (Markdown) | Aporte del LLM |
| --- | --- | --- |
| `empleados_area` | Tabla `Empleado · Cargo · Tickets abiertos` por área | ninguno |
| `carga_areas` / `revision_manual` | Tabla de áreas + lista de tickets en revisión (o «No hay tickets en revisión manual.») | 1 frase: «Marketing concentra 11 de 22 abiertos» |
| `tickets_abiertos` | Tabla `Código · Cliente · Estado · Área · Empleado` (máx. 10, con «y N más») | ninguno |
| `estado_ticket` | Ficha con viñetas | ninguno |
| Triaje | Bloque fijo: **Área propuesta**, **Empleado**, **Clasificador ML** (etiqueta, % y margen), **Guía**, alertas | 2 frases de justificación (`chat_text`, `max_tokens 160`) |

Al usar el renderer, la plantilla también rellena `ultimo_listado` en la memoria (prioridad 4 de 5.3).

Correcciones puntuales:

- `_parse_triage_reply`: buscar `NOTA:` en cualquier posición con `re.split(r'(?i)\bNOTA\s*:', raw, maxsplit=1)`
  y quitar el prefijo `^Resumen:\s*` (H10, H11).
- Dos *prompts* de redacción separados, `dirigido` y `automatico`, para no mezclar instrucciones (H11).
- `OllamaClient._post_chat` devuelve también `done_reason`. Si vale `length`, el texto se marca como truncado: se
  cierra en la última frase completa y se registra `truncado: true` en la traza.
- Constante `AGENT_RESPONSE_FORMAT = 'markdown'` y la regla «usa Markdown: negritas con `**`, listas con `-`» en
  todos los *prompts* de redacción, así el formato es coherente con el renderizado.

### 5.9 Contratos de API (`api/routers/agent.py`)

| Método | Ruta | Cambio |
| --- | --- | --- |
| `POST` | `/admin/agente/mensaje` | La respuesta añade `contexto: {ticket_foco, propuesta_pendiente_run}` y `sugerencias: [{label, mensaje}]`. Retrocompatible. |
| `DELETE` | `/admin/agente/sesiones/{id}/foco` | **Nuevo.** Limpia el ticket en foco y los descartados → `200 {contexto}`; si la sesión no existe, `404`. |
| `GET` | `/admin/agente/sesiones/{id}` | Incluye `contexto`. |
| `GET` | `/admin/agente/ejecuciones/{id}` | Incluye `decision_router`, `contexto_entrada`, `version_prompt` y `subruta`. |
| `POST` | `/admin/agente/ejecuciones/{id}/decision` | Sin cambios de contrato; aplica 5.7-f. |

### 5.10 Frontend (`clasificador-frontend`)

- **Markdown** (soluciona el problema de `**Atención al Cliente**`): agregar `react-markdown@^9` y
  `remark-gfm@^4`, y crear `src/components/Markdown.jsx` con `skipHtml` y enlaces `rel="noopener"`, sin
  `rehype-raw`, para que no haya XSS. Se usa en `Agente.jsx:331` para `rol === 'agente'`; el mensaje del operador
  sigue como texto plano. Estilos `.chat-bubble table, ul, ol, code` en `src/admin.css`.
  *Alternativa sin dependencias:* un renderer mínimo propio que solo soporte negrita, listas y tablas (ver §11).
- **Chip «Ticket en foco: TK-2026-000012 ✕»** sobre el hilo, alimentado por `res.contexto`. El ✕ llama a
  `DELETE …/foco`.
- **Respuestas rápidas:** botones con `res.sugerencias` debajo del último mensaje del agente. Por ejemplo, tras un
  rechazo: «Proponer otro empleado», «Proponer otra área», «Ver estado del ticket».
- **`ApprovalCard`:** muestra las señales (ML %, léxico, LLM), `origen_area` y `alertas` con estilo de
  advertencia, además de «Reemplaza la propuesta #N».
- **Panel de trazas:** muestra `decision_router` crudo frente a las entidades aceptadas o descartadas (motivo).

### 5.11 Modelo v4 (`clasificador-tickets-nlp`)

**A. Plegado de tildes compatible** (`src/nlp/preprocessing.py`):

```python
class SpanishTokenizer:
    def __init__(self, method='stemming', remove_stopwords=True, fold_accents=False): ...
    def __setstate__(self, state):           # los pickles v3 no tienen el atributo → False
        state.setdefault('fold_accents', False)
        self.__dict__.update(state)
```

En `trace()`, el plegado (`NFKD` + quitar `Mn`, con `ñ` → `n`) se aplica **después** del lematizado/stemming y
también a la lista de *stop words*. Así «aplicación» y «aplicacion» terminan en el mismo término. Se añade
`tokens_folded` a la traza. `normalize()` no cambia, porque `schemas.py` la usa para validar.

**B. Datos de quejas con negación** (`data/templates/customer_complaints_draft.csv`, procedencia `borrador_ia`):
unas 40 frases por área en registro de queja (de 240 a 300 en total), con el 30 % sin tildes. Ejemplos de
patrones: «no puedo iniciar sesión» → Soporte TI, «mi pedido no llega» → Logística, «no me llegó la factura» →
Finanzas, «no me aplicaron el cupón» → Marketing, «no me responden» → Atención al Cliente, «no me dieron la
cotización» → Ventas. También vocabulario faltante: «operador», «atender», «reporte», «registrarme», «página».

- Comprobar con `python src/data/validate_custom.py data/templates/customer_complaints_draft.csv --compare-sid`.
- `src/data/build_customer_splits.py` acepta `--complaints <csv>` y `--output-dir data/processed/model_customers_v4`.
  Aparta cuasi-duplicados frente a `validation_real` y `test` con el mismo filtro de trigramas.

**C. Conjunto operacional de evaluación** (solo para evaluar, nunca para entrenar):

- `src/data/export_operational_tickets.py --db ../clasificador-backend/data/tickets.db --out data/raw/custom/operacional_eval_v1.csv`
  exporta `mensaje` y el área final del ticket. Si el ticket fue corregido o asignado por el operador, se usa esa
  área; los tickets sin revisión humana van a la columna `etiqueta_pendiente`, que el operador rellena una vez.
- Se congela con una huella SHA-256 en `data/raw/custom/operacional_eval_v1_manifest.json`. Los tickets
  posteriores a la congelación van a un *pool* de retroalimentación para v5 (`feedback_operador.csv`), nunca al
  conjunto de evaluación.

**D. Entrenamiento y selección:**

```bash
OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1 python -m src.models.compare \
  --data-dir data/processed/model_customers_v4 --output-dir artifacts/comparison_customers_v4 \
  --grouped-cv --fold-accents
python -m src.models.analyze_errors --model artifacts/comparison_customers_v4/pipeline.joblib \
  --dataset validation_real=data/processed/model_customers_v4/validation_real.csv \
  --dataset operacional=data/raw/custom/operacional_eval_v1.csv \
  --compare-with artifacts/comparison_customers_v3/pipeline.joblib --redact-text
```

`compare.py` necesita la nueva opción `--fold-accents`, que se propaga a `SpanishTokenizer` en `GRID`.

**Criterios de aceptación de v4** (todos se fijan antes de mirar `test`):

1. F1 macro en `validation_real` ≥ F1 de v3 − 0,01.
2. Accuracy en `operacional_eval_v1` **≥ v3 + 0,25** y McNemar con p < 0,05, o una mejora absoluta ≥ 6
   aciertos si n < 30.
3. Proporción de predicciones Marketing en el operacional ≤ 2 × la proporción real.
4. Tasa de `requires_clarification` en el operacional ≤ la mitad de la de v3.

Si se cumplen, se ejecuta `python -m src.models.evaluate_test` **una sola vez** para v4 y se registran las
huellas en `docs/RESULTADOS_SID.md` y en `docs/COMPARACION_MODELOS.md`. Después se cambia el `MODEL_DIR` por
defecto en `clasificador-backend/api/config.py`. Si no se cumplen, v3 se queda y el agente se apoya en la
segunda opinión (5.7-b).

### 5.12 Arnés de evaluación del agente (`clasificador-backend/scripts/eval_agent.py`, nuevo)

- Las conversaciones *golden* van en `tests/fixtures/agent_golden.jsonl`. Una línea por conversación:
  `{id, origen_run, turnos:[{mensaje, esperado:{ruta, subruta?, ticket?, area?, empleado?, sin_herramientas?, no_contiene?}}]}`.
  Unas 30 conversaciones derivadas de H1-H15 y de la matriz de §7.
- **`--fake`:** usa `FakeLLM` con respuestas grabadas y corre en `pytest` (`tests/test_agent_golden.py`).
- **`--live --model qwen2.5:3b|qwen2.5:7b`:** usa Ollama real con una BD temporal sembrada y escribe
  `artifacts/agent_eval_<modelo>_<fecha>.json`.
- **Métricas:** exactitud de ruta, exactitud de referencia de ticket, **violaciones de *grounding*** (entidades
  enviadas a herramientas que no existen o no se mencionaron, meta = 0), respuestas truncadas, y latencia p50/p95.
- También sirve para decidir con datos si conviene `qwen2.5:7b` en el PC con GPU (ver §11).

---

## 6. Configuración, límites, seguridad y observabilidad

### 6.1 Variables nuevas o modificadas (`api/config.py`)

| Variable | Defecto | Propósito |
| --- | --- | --- |
| `AGENT_MAX_TOOL_CALLS` | `6` (antes `4`) | Presupuesto con señales y segunda opinión. |
| `AGENT_FOCUS_TTL_TURNS` | `6` | Turnos sin referencia antes de soltar el foco. |
| `AGENT_ML_MIN_CONFIDENCE` | `0.60` | Por debajo se activa la segunda opinión. |
| `AGENT_ML_MIN_MARGIN` | `0.20` | Margen top1-top2 mínimo. |
| `AGENT_SECOND_OPINION` | `1` | Apagar (`0`) para la demo mínima o para medir el efecto. |
| `AGENT_DRAFT_MAX_TOKENS` | `220` | Solo para la interpretación breve, ya que los datos los rinde la plantilla. |
| `AGENT_ROUTER_HISTORY_USER_TURNS` | `3` | Mensajes del operador que ve el router. |

### 6.2 Controles

| Control | Mecanismo |
| --- | --- |
| **Validación de entradas** | Pydantic (sin cambios) + validador de *grounding* para toda entidad del LLM. |
| **Escrituras** | Solo `resolve_decision` con una acción humana. `ajustar_propuesta` nunca escribe en `tickets`. |
| **Una propuesta viva por sesión** | Al re-proponer, la anterior pasa a `rechazado` con `accion='reemplazada'`. `resolve_decision` sigue exigiendo `esperando_aprobacion` (409 en otro caso). |
| **Envenenamiento de contexto** | El foco solo se usa en rutas de ticket; el router no ve los turnos del agente; el pre-router atrapa lo que está fuera de alcance. |
| **Markdown seguro** | `react-markdown` sin HTML crudo. |
| **Trazabilidad** | `decision_router`, `contexto_entrada` (con `descartes`), `version_prompt`, `subruta`, `truncado` en la traza y `sugerencias`. |

---

## 7. Matriz de casos de prueba

| # | Escenario | Entrada (turnos) | Resultado verificable |
| --- | --- | --- | --- |
| **1** | Anáfora tras un triaje (petición del usuario) | T1 «Analiza el ticket TK-2026-000012» · T2 «asigna el ticket a Camila Torres» | T2: propuesta para **TK-2026-000012**, Finanzas · Camila Torres; T1 pasa a `reemplazada`. |
| **2** | Número corto | «Analiza el ticket 12» | `obtener_ticket(codigo='TK-2026-000012')`; foco fijado. |
| **3** | Sin empleado nombrado (H3) | «Propone asignaciones para el ticket TK-2026-000012» | Propuesta con el empleado de menor carga; `descartes` contiene `"Nombre del Empleado Asignado"` o el campo queda null; ningún error. |
| **4** | Empleado inventado (H4) | Foco TK-…12 · «asígnalo a Juan Pérez» | `pedir_informacion`: «No hay un empleado activo llamado Juan Pérez», con los empleados de Finanzas como sugerencias. |
| **5** | Otro empleado (H2) | Propuesta Soporte TI · Diego Rojas · «propón otro empleado» | Nueva propuesta con Lucía Fernández o Valeria Quispe (menor carga), **nunca** Diego Rojas. |
| **6** | Sin más empleados | Área con 1 empleado activo · «otro empleado» | Mensaje claro + sugerencia «Proponer otra área»; sin propuesta. |
| **7** | Envenenamiento (H6) | Foco TK-…13 · «Escribe un código en Python para ordenar una lista» | `fuera_de_alcance` por el pre-router; 0 herramientas; el foco se conserva. |
| **8** | Consultar frente a actuar (H7) | «Puedes asignar el ticket en revision manual» con 1 ticket en revisión | Triaje de ese ticket con propuesta. Con 2 o más: aclaración con chips de códigos. |
| **9** | Listado exacto (H8) | «Lista los empleados del área de finanzas» | Tabla con **Martín Gutiérrez y Camila Torres**; ningún «Id no disponible». |
| **10** | Carga completa y Markdown (H9) | «Muéstrame los tickets en revisión manual y la carga actual por área» | Tabla de 6 áreas completa; el empleado de menor carga es correcto; Markdown renderizado en el chat. |
| **11** | Ordinal sobre un listado | T1 «Lista los tickets» · T2 «analiza el primero» | T2 opera sobre el primer código de la tabla de T1. |
| **12** | NOTA (H10) | LLM devuelve «…guía. NOTA: [TI-02] Revisar logs» en una sola línea | `nota_sugerida == '[TI-02] Revisar logs'`; el cuerpo no contiene «NOTA:». |
| **13** | Segunda opinión | Ticket «No puedo iniciar sesion en mi cuenta» con v3 | ML Marketing 58 %; léxico Soporte TI (TI-01: `sesion`, `iniciar`); propuesta Soporte TI con `origen_area='consenso'` y alerta de discrepancia. |
| **14** | ML sin términos (H13) | TK-2026-000013 «Puede atenderme un operador?» | Propuesta Atención al Cliente con `origen_area='llm'` y alerta. Con `AGENT_SECOND_OPINION=0`, el comportamiento actual (aclaración). |
| **15** | Fallo del clasificador | `AGENT_FAIL_CLASSIFIER=1` | `error_modelo` con el mensaje actual; no se usa la segunda opinión para «inventar» la clasificación. |
| **16** | Fallo de Ollama | Ollama detenido | El pre-router resuelve fuera de alcance y saludos; el resto, `error_llm` claro; las plantillas de consulta funcionan sin LLM (se omite la frase de interpretación). |
| **17** | Truncado | `done_reason='length'` simulado | Respuesta cerrada en una frase completa + `truncado: true` en la traza. |
| **18** | Corrección de área (H15) | Corregir de Marketing a Logística sin editar la nota | La nota cita una guía `LOG-0x`, no `MKT-01`. |
| **19** | Limpiar foco | `DELETE …/foco` · «asígnalo a Carla Romero» | `pedir_informacion`: «¿Qué ticket?». |
| **20** | Compatibilidad v3 | Cargar el `pipeline.joblib` de v3 con el tokenizador nuevo | Predicciones idénticas a las actuales en `validation_real`. |
| **21** | Aprobación tras ajuste | Caso 5 → aprobar | `tickets.empleado_id` = el nuevo empleado; evento `agente_aprobado`; descartados reiniciados. |

---

## 8. Plan de implementación por fases

### Fase 0 — Línea base medible (`clasificador-backend`)
- [ ] Crear `tests/fixtures/agent_golden.jsonl` con las conversaciones de §7 y de H1-H15 (referenciando `origen_run`).
- [ ] Crear `scripts/eval_agent.py` (`--fake` / `--live`) y `tests/test_agent_golden.py` marcando como `xfail` los casos que hoy fallan.
- [ ] Ejecutar `--live` con el código actual y guardar `artifacts/agent_eval_qwen2.5-3b_baseline.json`.
- **Verificación:** `PYTHONPATH=../clasificador-tickets-nlp ../clasificador-tickets-nlp/.venv312/bin/python -m pytest -q` → 35 passed + golden en `xfail`; existe el JSON de la línea base.

### Fase 1 — Persistencia, memoria y referencias (`clasificador-backend`)
- [ ] `api/db.py`: `_migrate_agent_columns` (5.1) + prueba de idempotencia sobre una BD con el esquema viejo.
- [ ] `api/agent/context.py` (5.2) y `api/agent/references.py` (5.3).
- [ ] `service.py`: sustituir `_resolve_safe_ticket_code` y `valid_history_codes` por `resolve_ticket_reference`; actualizar la memoria en `_persist_turn`; guardar `contexto_entrada`.
- [ ] `routers/agent.py`: `DELETE /sesiones/{id}/foco`; `contexto` en las respuestas.
- **Verificación:** casos 1, 2, 11 y 19 en verde con `pytest -q -k "golden or context"`; `sqlite3 data/tickets.db "PRAGMA table_info(agente_sesiones)"` muestra `contexto`.

### Fase 2 — Pre-router, router v2 y *grounding* (`clasificador-backend`)
- [ ] `api/agent/prerouter.py` (5.4).
- [ ] `ROUTER_SYSTEM_PROMPT` v2, esquema ampliado, historial solo del operador + bloque de contexto (5.5); persistir `decision_router` y `version_prompt`.
- [ ] `api/agent/grounding.py` (5.6) y su uso antes de cualquier herramienta.
- **Verificación:** casos 3, 4, 7 y 8 en verde; `scripts/eval_agent.py --live` → **0 violaciones de *grounding*** y exactitud de ruta ≥ línea base.

### Fase 3 — Respuestas deterministas y Markdown (`clasificador-backend`)
- [ ] `api/agent/render.py` (5.8); `_draft_operational_response` pasa a una plantilla + 1 frase.
- [ ] Arreglar `_parse_triage_reply`; separar los dos *prompts* de redacción; `done_reason` en `llm.py`.
- **Verificación:** casos 9, 10, 12 y 17 en verde; ninguna respuesta *golden* contiene «Id no disponible» ni «Resumen:».

### Fase 4 — Frontend (`clasificador-frontend`)
- [ ] `npm i react-markdown@^9 remark-gfm@^4`; `src/components/Markdown.jsx`; usarlo en `Agente.jsx`; estilos en `admin.css`.
- [ ] Chip de ticket en foco con ✕; respuestas rápidas desde `sugerencias`; `ApprovalCard` con señales y alertas; panel de trazas con descartes.
- **Verificación:** `npm run build` sin errores; en `/admin/agente`, el caso 10 muestra una tabla renderizada y ningún `**` literal; el caso 1 muestra el chip «TK-2026-000012».

### Fase 5 — Triaje v2: ajuste, señales y segunda opinión (`clasificador-backend`)
- [ ] Subruta `ajustar_propuesta` con descartados y reemplazo de la propuesta viva (5.7-a).
- [ ] `puntuar_areas_lexico` y `segunda_opinion_area` en `tools.py`; política de 5.7-b; `AgentProposal` ampliado.
- [ ] `buscar_guia_area` con tildes plegadas y `coincidencia: baja`; regenerar la nota al corregir (5.7-f).
- [ ] Nuevas variables de §6.1 en `config.py` y en el README del backend.
- **Verificación:** casos 5, 6, 13, 14, 15, 18 y 21 en verde; `--live` muestra menos runs en `esperando_info` por aclaración del clasificador que la línea base (eran 18/33).

### Fase 6 — Modelo v4 (`clasificador-tickets-nlp`)
- [ ] `fold_accents` + `__setstate__` en `SpanishTokenizer`; prueba de compatibilidad v3 (caso 20) en `tests/test_pipeline.py`.
- [ ] `data/templates/customer_complaints_draft.csv` (unas 240 filas `borrador_ia`) + `validate_custom.py --compare-sid`.
- [ ] `build_customer_splits.py --complaints … --output-dir data/processed/model_customers_v4`.
- [ ] `export_operational_tickets.py`; el operador etiqueta los pendientes; congelar el manifiesto.
- [ ] `compare.py --fold-accents` → `artifacts/comparison_customers_v4`; `analyze_errors --compare-with v3`.
- [ ] Si se cumplen los criterios de 5.11-D: `evaluate_test` (una vez), documentar las huellas y cambiar `MODEL_DIR` por defecto.
- **Verificación:** `source .venv312/bin/activate && python -m pytest -q`; el informe de `analyze_errors` muestra las métricas de aceptación; en el backend, «No puedo registrarme en la aplicacion» deja de predecir Marketing.

### Fase 7 (opcional) — Triaje por lote: Plan-and-Execute + Paralelización
- [ ] Ruta `triaje_lote`: «Propón asignaciones para los tickets nuevos» → plan visible (lista de hasta 5 tickets) → clasificación y búsqueda de guía en paralelo (`concurrent.futures`, sin LLM por ticket) → N propuestas, cada una con su aprobación.
- [ ] Presupuesto: `AGENT_MAX_TOOL_CALLS` por ticket y un tope global de 5 tickets por lote.
- **Verificación:** prueba con 3 tickets nuevos → 3 runs `esperando_aprobacion` independientes; aprobar uno no altera los otros.

### Fase 8 — Evidencias y documentación
- [ ] Re-ejecutar `eval_agent.py --live` (y con `qwen2.5:7b` si se dispone de GPU) y comparar con la línea base en una tabla.
- [ ] Actualizar `docs/001-agente-triaje-admin/INFORME_AGENTE.md`: diagrama nuevo, patrones 4 (y 5/8), matriz de pruebas y declaración de IA.
- **Verificación:** el informe enlaza los JSON del arnés; los 21 casos de §7 están documentados con entrada, resultado esperado, resultado observado y `run_id`.

---

## 9. Guía de demostración (≤ 2 minutos)

1. «Analiza el ticket 12» → propuesta Finanzas y el chip «Ticket en foco: TK-2026-000012». *(Router + Tool use + ML)*
2. «asígnalo a Camila Torres» → nueva propuesta para el mismo ticket, sin repetir el código. *(Memoria + grounding)*
3. «mejor otro empleado» → Martín Gutiérrez. Aprobar → el ticket se actualiza. *(Human in the loop)*
4. Ticket «No puedo iniciar sesion…» → la tarjeta muestra la discrepancia entre ML, léxico y LLM. *(Prompt chaining)*
5. «Muéstrame la carga por área» → tabla Markdown exacta.
6. «Escribe un código en Python» → fuera de alcance, 0 herramientas, el foco se conserva.

---

## 10. Riesgos y mitigaciones

| Riesgo | Mitigación |
| --- | --- |
| La anáfora atrapa un ticket que no era el deseado. | El foco siempre está visible (chip con ✕) y la propuesta muestra el código en grande. La acción nunca escribe sin aprobación. |
| La segunda opinión del LLM sustituye de hecho al modelo del parcial. | El ML siempre se invoca y se muestra. El LLM solo decide cuando el ML no produce etiqueta, y queda marcado `origen_area='llm'`. Se puede apagar con `AGENT_SECOND_OPINION=0`. |
| Los datos `borrador_ia` sesgan v4 hacia un estilo artificial. | Evaluación en el conjunto operacional real, criterios fijados de antemano y procedencia conservada. |
| El plegado de tildes cambia v3 sin querer. | Opción desactivada por defecto + `__setstate__` + prueba de predicciones idénticas (caso 20). |
| Más latencia por las señales. | El léxico tarda ~1 ms; el LLM extra solo entra en los casos dudosos; las plantillas eliminan una llamada al LLM en las consultas. |

---

## 11. Decisiones abiertas (confirmar antes de codificar)

1. **Dependencia de Markdown:** `react-markdown` + `remark-gfm` (recomendado, unos 40 kB gzip) o un renderer
   propio mínimo sin dependencias.
2. **Aprobación por chat:** ¿se permite que «sí, apruébalo» apruebe la propuesta pendiente (registrado con
   `canal: 'chat'`), o la aprobación se mantiene solo con los botones de la tarjeta? Este plan asume **solo
   botones**.
3. **Año en «ticket 12»:** se usa el año actual y, si no existe, se busca en otros años. ¿Es aceptable o se
   prefiere pedir siempre confirmación?
4. **Etiquetado del conjunto operacional:** las 22 tickets actuales necesitan una etiqueta humana para los 17 sin
   revisión. ¿Quién la asigna? Debe ser el operador, no el agente.
5. **Modelo LLM para la defensa:** mantener `qwen2.5:3b` (portátil) o usar `qwen2.5:7b` si el arnés muestra una
   ganancia clara y el equipo de la defensa lo soporta.
