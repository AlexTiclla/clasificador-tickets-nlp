# Plan de diseño e implementación — Agente IA de Triaje y Asignación (`/admin/agente`)

Documento técnico de diseño y hoja de ruta lista para implementación del agente de inteligencia artificial para el panel administrativo del proyecto **Clasificador de tickets — NLP y Machine Learning**, siguiendo estrictamente las restricciones de [Enunciado_Parcial_Final_Agente_IA_Actualizado.md](../agent-integration/Enunciado_Parcial_Final_Agente_IA_Actualizado.md).

---

## 1. Contexto base y estrategia de ramas

La entrega final es **individual** y parte de los forks propios (`AlexTiclla/*`) sincronizados en el tag `entrega-final` del primer parcial. Todo el desarrollo se aísla en la rama `feat/agente-triaje` en los tres repositorios para conservar intacta la línea base (`main` / `entrega-final`) y evidenciar el historial de autoría individual.

| Repositorio | Origen (`origin`) | Versión base (`main` / tag `entrega-final`) | Rama activa |
| --- | --- | --- | --- |
| `clasificador-tickets-nlp` | `https://github.com/AlexTiclla/clasificador-tickets-nlp.git` | `81e43d51e74fa3ac12ff5de5c26e24ad730c9ca2` | `feat/agente-triaje` |
| `clasificador-backend` | `https://github.com/AlexTiclla/clasificador-backend.git` | `658ed19758374fdd4e5978aee73ddf64e4937b5d` | `feat/agente-triaje` |
| `clasificador-frontend` | `https://github.com/AlexTiclla/clasificador-frontend.git` | `0bf7a6eb6f65e3cc639b04ca5e832e4168ba4abf` | `feat/agente-triaje` |

---

## 2. Propósito, caso de uso y alcance

### 2.1 Problema concreto que resuelve
En el primer parcial, el sistema expone un formulario público (`/soporte`) que clasifica solicitudes de clientes en seis áreas (**Soporte TI, Finanzas, Ventas, Marketing, Atención al Cliente y Logística**) mediante un pipeline NLP serializado (TF-IDF con lematización + Multinomial Naive Bayes) y persiste tickets, áreas, empleados, notificaciones y bitácora en SQLite.

Actualmente, cuando un ticket entra en `nuevo` o `revision_manual` (por saludo, falta de vocabulario reconocido, área inactiva o confianza bajo umbral), el operador en `/admin/tickets` debe inspeccionar el texto manualmente, consultar la carga de trabajo de cada empleado, elegir área y responsable y redactar la nota interna sin asistencia.

### 2.2 Definición del caso de uso
- **Tarea / Objetivo:** Implementar un **Agente Copiloto de Triaje y Asignación** accesible desde el panel administrativo (`/admin/agente`) y enlazado directamente desde el detalle de cada ticket (`/admin/tickets`).
- **Entrada:** Mensaje en lenguaje natural del operador dentro de una sesión conversacional acotada, opcionalmente acompañado de un código de ticket (`TK-YYYY-XXXXXX`) precargado desde la bandeja de tickets.
- **Resultado verificable:**
  1. **Flujo de triaje sobre ticket existente:** Invoca el servicio real de clasificación del primer parcial (`api/model.py`), consulta la carga de empleados activos en SQLite, recupera la sección relevante de la guía interna del área y **pausa** con una propuesta estructurada (área, probabilidad, empleado con menor carga, guía citada y nota interna). Al aprobar o corregir el operador, actualiza efectivamente `tickets`, crea notificación en `notificaciones` y registra eventos en `eventos_ticket`.
  2. **Flujo de triaje sobre mensaje libre (sin ticket):** Ejecuta la clasificación real y devuelve recomendación de área, empleado disponible y guía sin modificar `tickets`.
  3. **Flujo de consulta operativa (ruta alternativa):** Responde preguntas sobre tickets en `revision_manual`, tickets abiertos, carga por área o estado de un ticket leyendo SQLite sin invocar el clasificador ML.
  4. **Flujo de aclaración / rechazo / degradación:** Solicita datos faltantes en el siguiente turno, rechaza peticiones fuera de alcance sin invocar herramientas, o informa claramente el fallo del servicio de predicción sin inventar categorías.
  5. **Trazabilidad auditable:** Toda ejecución queda guardada en SQLite (`agente_ejecuciones`) y se visualiza en vivo en el panel de trazas de la interfaz web.

### 2.3 Restricciones, invariantes y no-objetivos (fuera de alcance)
- **Invariante de `/soporte`:** Se conserva intacta la regla de [ALCANCE.md](../ALCANCE.md) y `clasificador-backend/api/services/routing.py`: la vista pública `/soporte` no conversa con el cliente ni le revela área ni probabilidades. El agente opera únicamente bajo `/admin` (autenticado con `require_admin`).
- **Invariante del modelo del primer parcial:** No se reentrena ni duplica el pipeline NLP; el agente consume el artefacto existente a través de `current_model()` y `classify()` en `clasificador-backend/api/model.py`.
- **Invariante de integridad de datos:** Ninguna tabla existente (`areas`, `empleados`, `tickets`, `notificaciones`, `eventos_ticket`) cambia su esquema, y todas las pruebas previas (`tests/test_api.py`, `tests/test_tickets.py`) deben seguir pasando sin modificaciones.
- **Invariante de seguridad operativa:** El agente **nunca** escribe en `tickets` sin confirmación explícita del operador (*Human in the loop*).
- **Fuera de alcance:** Servicios de IA en la nube (OpenAI/Gemini/Anthropic), envío real de correo o WhatsApp, creación/eliminación de áreas o empleados desde el agente, múltiples etiquetas por ticket y despliegue obligatorio en la nube.

---

## 3. Arquitectura y decisiones técnicas

El enunciado exige combinar **al menos dos** de los nueve patrones agénticos estudiados en un mismo caso de uso. Se implementan **tres patrones** con fronteras explícitas:

| Patrón estudiado | Rol en el sistema | Dónde interviene |
| --- | --- | --- |
| **7. *Router* y especialistas** | Clasifica la intención de cada turno en una de cuatro rutas especializadas (`triaje_ticket`, `consulta_operativa`, `pedir_informacion`, `fuera_de_alcance`) antes de invocar herramientas. | Primera llamada al LLM (`decide_route`) en `clasificador-backend/api/agent/service.py`, con salida JSON validada por esquema. |
| **1. *Tool use*** | Ejecuta herramientas permitidas con argumentos validados por Pydantic, conteo de llamadas acotado (`MAX_TOOL_CALLS = 4`) y captura estructurada de errores. | Registro en lista blanca en `clasificador-backend/api/agent/tools.py`, incluyendo la herramienta obligatoria `clasificar_solicitud` sobre `api/model.py`. |
| **9. *Human in the loop*** | Pausa toda operación con efecto persistente sobre `tickets` para que el operador humano apruebe, corrija o rechace antes de ejecutar la mutación. | Transición a `estado = esperando_aprobacion` en `service.py` y resolución exclusiva en `POST /admin/agente/ejecuciones/{run_id}/decision`. |

### 3.1 Diagrama de flujo principal

```mermaid
flowchart TD
    OP["Operador en /admin/agente\n(o botón en /admin/tickets)"]
    VAL["Validación Pydantic, auth y sesión"]

    subgraph P7["Patrón 7 · Router y especialistas"]
        LLM1["LLM 1 · Decisión de ruta\nJSON estructurado (temperature=0)"]
        R_TRI["Especialista: triaje_ticket"]
        R_OPS["Especialista: consulta_operativa"]
        R_ASK["Especialista: pedir_informacion"]
        R_OOS["Especialista: fuera_de_alcance"]
        LLM1 -->|Triaje de ticket o texto| R_TRI
        LLM1 -->|Estado o carga operativa| R_OPS
        LLM1 -->|Faltan datos| R_ASK
        LLM1 -->|Tema ajeno al soporte| R_OOS
    end

    subgraph P1["Patrón 1 · Tool use (lista blanca, máx. 4 llamadas)"]
        T_GET["1. obtener_ticket (SQLite)"]
        T_CLS["2. clasificar_solicitud (modelo 1er parcial)"]
        T_AREA["3. consultar_carga_area (SQLite)"]
        T_GUIDE["4. buscar_guia_area (guias_areas.json)"]
        T_OPS["consultar_resumen_operativo (SQLite lectura)"]
    end

    ERR_ML["Error del servicio ML registrado\nRespuesta clara + sugerencia revisión manual"]
    CLAR["Pide información adicional\n(estado: esperando_info)"]
    REJ_OOS["Rechazo fuera de alcance\n(0 herramientas ejecutadas)"]

    LLM2_TRI["LLM 2 · Redacta propuesta y nota interna"]
    LLM2_OPS["LLM 2 · Redacta resumen operativo"]

    subgraph P9["Patrón 9 · Human in the loop"]
        PAUSE["Pausa · estado = esperando_aprobacion\nTarjeta: área, empleado, guía y nota"]
        DEC{"Decisión del operador"}
        APPLY["Tool: aplicar_asignacion_ticket\nupdate_ticket() con actor='agente_aprobado'"]
        CANCEL["estado = rechazado\nSin cambios en tickets"]
        PAUSE --> DEC
        DEC -->|Aprobar o Corregir| APPLY
        DEC -->|Rechazar| CANCEL
    end

    LOG["Registro reproducible en SQLite\n(agente_ejecuciones + agente_mensajes)"]

    OP --> VAL --> LLM1
    R_TRI --> T_GET --> T_CLS
    T_CLS -->|Fallo del modelo ML| ERR_ML --> LOG
    T_CLS -->|requires_clarification=true| CLAR --> LOG
    T_CLS -->|Predicción válida| T_AREA --> T_GUIDE --> LLM2_TRI
    LLM2_TRI -->|Con ticket existente| PAUSE
    LLM2_TRI -->|Texto libre sin ticket| LOG
    APPLY --> LOG
    CANCEL --> LOG

    R_OPS --> T_OPS --> LLM2_OPS --> LOG
    R_ASK --> CLAR
    R_OOS --> REJ_OOS --> LOG
```

### 3.2 Máquina de estados de una ejecución (`agente_ejecuciones.estado`)

```mermaid
stateDiagram-v2
    [*] --> en_proceso : POST /admin/agente/mensaje
    en_proceso --> completado : Consulta operativa o triaje sin ticket
    en_proceso --> esperando_info : Falta código/texto o requires_clarification
    en_proceso --> fuera_de_alcance : Intención ajena al dominio
    en_proceso --> error_modelo : Fallo en clasificar_solicitud
    en_proceso --> error_llm : Timeout o fallo de Ollama
    en_proceso --> esperando_aprobacion : Propuesta lista sobre ticket existente

    esperando_aprobacion --> aprobado : decision=aprobar (update_ticket OK)
    esperando_aprobacion --> corregido : decision=corregir (update_ticket OK)
    esperando_aprobacion --> rechazado : decision=rechazar (sin mutación)
```

---

## 4. Configuración, infraestructura local y portabilidad de hardware

### 4.1 Perfiles de hardware y presupuesto de latencia
La defensa individual dura **como máximo 2 minutos** (incluyendo preguntas) y se ejecutará en una laptop sin GPU dedicada:

| Entorno | Hardware | Modelo sugerido | RAM / VRAM aprox. | Latencia esperada por turno |
| --- | --- | --- | --- | --- |
| **Desarrollo (PC)** | RTX 3080 (10 GB VRAM) | `qwen2.5:3b` (o `qwen2.5:7b` opcional) | ~2,5 GB (~5,2 GB en 7B) | < 1 s (3B) / ~1–2 s (7B) |
| **Defensa (Laptop)** | Lenovo IdeaPad Flex · Intel Core i7 12ª gen · 16 GB RAM · Intel Iris Xe (CPU) | **`qwen2.5:3b`** (por defecto portable) | ~2,5 GB RAM | **~3–7 s** por turno completo |

Decisiones de ingeniería para mantener baja latencia en CPU:
1. **Runtime único portable:** **Ollama** vía HTTP local (`127.0.0.1:11434`), sin SDK pesados ni dependencias externas nuevas en `requirements.txt` (se usa `urllib.request` de la biblioteca estándar de Python).
2. **Máximo 2 llamadas cortas al LLM por turno:**
   - **LLM 1 (*Router*):** salida JSON estricta (`format` JSON Schema de Ollama), `temperature: 0`, `num_predict: 160` (~40–80 tokens reales).
   - **LLM 2 (*Redactor*):** síntesis factual sobre resultados ya obtenidos por herramientas, `temperature: 0.2`, `num_predict: 240`.
   - En `pedir_informacion`, `fuera_de_alcance` y `error_modelo`, se ejecuta **una sola llamada** (o ninguna adicional tras fallo del clasificador).
3. **Modelo residente en memoria:** `keep_alive: "30m"` en cada llamada y precalentamiento previo a la defensa para eliminar los ~5 s de carga en frío.

### 4.2 Variables de entorno en `clasificador-backend/api/config.py`

| Variable | Valor por defecto | Propósito |
| --- | --- | --- |
| `AGENT_OLLAMA_URL` | `http://127.0.0.1:11434` | URL base del servidor local de Ollama. |
| `AGENT_LLM_MODEL` | `qwen2.5:3b` | Modelo local cargado por Ollama (cambiable a `qwen2.5:7b` sin tocar código). |
| `AGENT_LLM_TIMEOUT` | `45` | Timeout en segundos por solicitud HTTP a Ollama (margen amplio para CPU). |
| `AGENT_KEEP_ALIVE` | `30m` | Tiempo de retención del modelo en RAM/VRAM entre peticiones. |
| `AGENT_MAX_TOOL_CALLS` | `4` | Límite duro de invocaciones a herramientas por ejecución. |
| `AGENT_MAX_HISTORY_TURNS` | `6` | Máximo de mensajes recientes de la sesión enviados como contexto al router. |
| `AGENT_FAIL_CLASSIFIER` | `0` | Opcional (`1` para simular fallo controlado del servicio de predicción en pruebas/demo sin borrar `.joblib`). |

### 4.3 Preparación del entorno local (PC y laptop)

```bash
# 1. Instalar Ollama (en Linux)
curl -fsSL https://ollama.com/install.sh | sh

# 2. Descargar modelo portable (ejecutar en PC y en la laptop antes de defender)
ollama pull qwen2.5:3b

# 3. Verificar disponibilidad y precalentar antes de la defensa
curl http://127.0.0.1:11434/api/tags
ollama run qwen2.5:3b "Responde solo OK"
```

---

## 5. Diseño detallado por capa y componente

### 5.1 Modelo de datos y persistencia (`clasificador-backend/api/db.py`)
Se añaden tres tablas nuevas al bloque `SCHEMA` existente, sin modificar ni migrar las cinco tablas actuales:

```sql
CREATE TABLE IF NOT EXISTS agente_sesiones (
    id TEXT PRIMARY KEY,
    creada_en TEXT NOT NULL,
    actualizada_en TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS agente_mensajes (
    id INTEGER PRIMARY KEY,
    sesion_id TEXT NOT NULL REFERENCES agente_sesiones(id) ON DELETE CASCADE,
    rol TEXT NOT NULL CHECK (rol IN ('usuario', 'agente', 'sistema')),
    contenido TEXT NOT NULL,
    run_id INTEGER REFERENCES agente_ejecuciones(id) ON DELETE SET NULL,
    creado_en TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS agente_ejecuciones (
    id INTEGER PRIMARY KEY,
    sesion_id TEXT NOT NULL REFERENCES agente_sesiones(id) ON DELETE CASCADE,
    entrada TEXT NOT NULL,
    ruta_seleccionada TEXT NOT NULL CHECK (
        ruta_seleccionada IN ('triaje_ticket', 'consulta_operativa', 'pedir_informacion', 'fuera_de_alcance', 'error')
    ),
    estado TEXT NOT NULL CHECK (
        estado IN (
            'completado', 'esperando_info', 'esperando_aprobacion',
            'aprobado', 'corregido', 'rechazado',
            'fuera_de_alcance', 'error_modelo', 'error_llm'
        )
    ),
    modelo_llm TEXT NOT NULL,
    herramientas TEXT NOT NULL DEFAULT '[]',
    llamadas_herramientas INTEGER NOT NULL DEFAULT 0,
    max_llamadas INTEGER NOT NULL DEFAULT 4,
    propuesta TEXT,
    decision_humana TEXT,
    respuesta TEXT NOT NULL DEFAULT '',
    error TEXT,
    latencia_ms INTEGER NOT NULL DEFAULT 0,
    creado_en TEXT NOT NULL,
    actualizado_en TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_agente_mensajes_sesion ON agente_mensajes(sesion_id, id);
CREATE INDEX IF NOT EXISTS idx_agente_ejecuciones_sesion ON agente_ejecuciones(sesion_id, id DESC);
CREATE INDEX IF NOT EXISTS idx_agente_ejecuciones_estado ON agente_ejecuciones(estado);
```

Nota de orden en `SCHEMA`: `agente_ejecuciones` debe declararse antes que `agente_mensajes` para satisfacer la referencia `REFERENCES agente_ejecuciones(id)` con `PRAGMA foreign_keys = ON`.

### 5.2 Módulos del agente (`clasificador-backend/api/agent/`)

#### a) `api/agent/schemas.py` — Contratos tipados Pydantic
- **`AgentMessageInput`:**
  - `sesion_id: StrictStr | None = Field(default=None, max_length=64)` (UUID v4 si se envía; si es `None`, el servicio crea una sesión nueva).
  - `mensaje: Annotated[StrictStr, Field(min_length=1, max_length=2000)]` validado con `normalize(value)` (rechaza cadenas vacías o solo símbolos).
  - `codigo_ticket: Annotated[StrictStr | None, Field(default=None, max_length=32)]` (opcional, usado al llegar desde `/admin/tickets`).
- **`AgentDecisionInput`:**
  - `accion: Literal['aprobar', 'corregir', 'rechazar']`
  - `area_id: int | None = None`
  - `empleado_id: int | None = None`
  - `nota: Annotated[StrictStr | None, Field(default=None, max_length=500)] = None`
  - Regla de validación: si `accion == 'corregir'`, debe incluir `area_id` válido (o mantener el propuesto).
- **`RouterDecision`:**
  - `ruta: Literal['triaje_ticket', 'consulta_operativa', 'pedir_informacion', 'fuera_de_alcance']`
  - `codigo_ticket: str | None = None`
  - `texto_a_clasificar: str | None = None`
  - `tipo_consulta: Literal['revision_manual', 'carga_areas', 'tickets_abiertos', 'estado_ticket'] | None = None`
  - `area_filtro: str | None = None`
  - `pregunta_aclaracion: str | None = None`
  - `motivo: str = ''`
- **`ToolTrace`:** `{nombre, args, ok, resultado, error, ms}`.
- **`AgentProposal`:** `{ticket_id, codigo, cliente_nombre, mensaje_ticket, etiqueta_predicha, confianza, probabilidades, area_id, area_nombre, empleado_id, empleado_nombre, candidatos_empleados, guia_codigo, guia_titulo, nota_sugerida}`.

#### b) `api/agent/llm.py` — Cliente local Ollama
- Define un protocolo `LLMClient` (facilita inyectar un `FakeLLM` en `tests/test_agent.py`) y la implementación `OllamaClient`:
  - `check_health() -> dict`: consulta `GET {ollama_url}/api/tags` con timeout corto (`3s`); retorna `{disponible: bool, url, modelo_configurado, modelo_instalado: bool, modelos_disponibles: list[str], error: str | None}`.
  - `chat_json(messages: list[dict], schema: dict, max_tokens: int = 160) -> dict`: llama a `POST {ollama_url}/api/chat` con `{"model": ..., "messages": ..., "stream": false, "format": schema, "keep_alive": ..., "options": {"temperature": 0, "num_predict": max_tokens}}`. Si la respuesta no parsea como JSON válido, realiza **1 reintento** con instrucción de corrección; si vuelve a fallar, lanza `LLMError`.
  - `chat_text(messages: list[dict], max_tokens: int = 240) -> str`: mismo endpoint sin `format`, con `temperature: 0.2`.
  - Traduce `URLError`, `TimeoutError` y errores HTTP a `LLMError` con detalle claro en español.

#### c) `api/agent/guias_areas.json` — Guías operativas locales por área
Archivo JSON versionado con 12 procedimientos breves (2 por cada área de `SEED_AREAS`), citables por código y título:

| Área | Secciones incluidas |
| --- | --- |
| `Soporte TI` | `TI-01` Acceso y restablecimiento de credenciales · `TI-02` Errores técnicos de aplicación o plataforma |
| `Finanzas` | `FIN-01` Emisión y reenvío de facturas · `FIN-02` Cobros duplicados y solicitudes de reembolso |
| `Ventas` | `VEN-01` Cotizaciones y licencias comerciales · `VEN-02` Cambios de plan o contrataciones |
| `Marketing` | `MKT-01` Cupones y códigos promocionales · `MKT-02` Campañas y beneficios vigentes |
| `Atención al Cliente` | `ATC-01` Horarios, canales y orientación general · `ATC-02` Seguimiento de reclamos generales |
| `Logística` | `LOG-01` Rastreo de pedidos y envíos · `LOG-02` Demoras o incidencias de entrega |

Cada registro tiene `{codigo, area, titulo, palabras_clave, pasos, datos_a_verificar}`.

#### d) `api/agent/tools.py` — Herramientas permitidas (Patrón 1: *Tool use*)
Todas las herramientas están registradas en `ALLOWED_TOOLS` y se invocan únicamente mediante un ejecutor central `ToolRunner(conn, max_calls)` que controla el presupuesto `llamadas < max_calls`, valida argumentos, cronometra `ms` y agrega cada entrada a `traces: list[dict]`:

1. **`obtener_ticket(conn, codigo: str | None = None, ticket_id: int | None = None)`**
   - Consulta `tickets` con `LEFT JOIN areas` y `LEFT JOIN empleados`.
   - Devuelve existencia, `id`, `codigo`, `cliente_nombre`, `mensaje`, `estado`, `area_id`, `area_nombre`, `empleado_id`, `requiere_revision`, `motivo_revision`.
   - Si no existe: `ok=False`, `error='No se encontró ningún ticket con ese código o identificador.'`.
2. **`clasificar_solicitud(texto: str)`** *(integración obligatoria con el servicio del 1er parcial)*
   - Comprueba `settings.agent_fail_classifier` (si es `True`, lanza `RuntimeError('Servicio de predicción no disponible (fallo simulado).')`).
   - Llama a `model, sha = current_model()` y `result = classify(model, texto)` de `api/model.py`.
   - Si `result['requires_clarification']`: devuelve `ok=True` con `requires_clarification=True` y `reason`.
   - Si clasifica: devuelve `ok=True` con `etiqueta`, `confianza`, `probabilidades` (ordenadas), `modelo_sha256` y `terminos_reconocidos` (`len(result['preprocessing']['tokens_transformed'])`).
   - Si `current_model()` o `classify()` lanza cualquier excepción (`RuntimeError`, `OSError`, `ValueError`, etc.): devuelve `ok=False`, `error=f'Servicio de predicción no disponible: {exc}'`. **Nunca fabrica una etiqueta alternativa.**
3. **`consultar_carga_area(conn, area_nombre: str)`**
   - Busca el área por `etiqueta_modelo = ?` o `nombre = ? COLLATE NOCASE`.
   - Si no existe o `activa == 0`: devuelve `ok=False`, `error='El área no existe o está inactiva.'`.
   - Consulta empleados activos del área ordenados por `tickets_abiertos ASC, nombre ASC`. Devuelve lista de candidatos y `empleado_sugerido` (el primero de la lista, o `None` si no hay empleados activos).
4. **`buscar_guia_area(area_nombre: str, consulta: str)`**
   - Filtra `guias_areas.json` por `area == area_nombre` y puntúa secciones por intersección de tokens normalizados (`src.nlp.preprocessing.normalize`) contra `palabras_clave` + `titulo`.
   - Devuelve siempre la mejor sección del área (`codigo`, `titulo`, `pasos`, `datos_a_verificar`).
5. **`consultar_resumen_operativo(conn, tipo: str, area_nombre: str | None = None, codigo_ticket: str | None = None)`**
   - Solo lectura SQL parametrizada según `tipo`:
     - `revision_manual`: conteo y lista (máx. 10) de tickets en `estado = 'revision_manual'`.
     - `carga_areas`: por cada área activa, `tickets_abiertos`, `empleados_activos` y empleado con menor carga.
     - `tickets_abiertos`: conteo por estado abierto (`OPEN_STATES`) filtrado opcionalmente por `area_nombre`.
     - `estado_ticket`: estado, área, empleado y última actualización de un `codigo_ticket`.
6. **`aplicar_asignacion_ticket(conn, ticket_id: int, area_id: int, empleado_id: int | None = None, nota: str | None = None)`**
   - Reservada exclusivamente al endpoint de resolución *Human in the loop* (nunca accesible al flujo automático de `handle_message`).
   - Invoca `update_ticket(conn, ticket_id, {'area_id': area_id, 'empleado_id': empleado_id, 'nota': nota}, actor='agente_aprobado')` en `api/services/routing.py`, reutilizando toda la validación de `TRANSITIONS`, pertenencia empleado-área, bandera `corregido`, notificaciones al área y registro en `eventos_ticket`.

#### e) `api/agent/service.py` — Orquestador de ejecución
- **Extracción de respaldo:** Antes de enrutar, busca `TK-\d{4}-\d{6}` por regex en `payload.codigo_ticket`, en `payload.mensaje` y (si el turno anterior terminó en `esperando_info`) en el último mensaje del usuario/sistema de la sesión.
- **Llamada 1 (`decide_route`):** Prompt compacto en español con las 4 rutas, las 6 áreas válidas y los últimos `AGENT_MAX_HISTORY_TURNS` mensajes de la sesión. Valida la salida contra `RouterDecision`.
- **Ramas de ejecución:**
  1. `fuera_de_alcance`: 0 herramientas; respuesta fija y clara delimitando el alcance; estado `fuera_de_alcance`.
  2. `pedir_informacion`: 0 herramientas; devuelve `pregunta_aclaracion` concreta; estado `esperando_info`.
  3. `consulta_operativa`: ejecuta `consultar_resumen_operativo` (1 herramienta) → LLM 2 redacta resumen breve basado estrictamente en el JSON devuelto → estado `completado`.
  4. `triaje_ticket`:
     - Si hay `codigo_ticket`: ejecuta `obtener_ticket`. Si falla → estado `esperando_info` pidiendo verificar el código. Si `ticket['estado'] == 'cerrado'` → responde que el ticket ya está cerrado y no admite cambios (`completado`). Usa `ticket['mensaje']` como texto de clasificación.
     - Si no hay `codigo_ticket` ni `texto_a_clasificar` con al menos 2 tokens normalizados → estado `esperando_info` solicitando el código `TK-...` o el mensaje del cliente.
     - Ejecuta **`clasificar_solicitud(texto)`**:
       - Si `ok == False` → estado `error_modelo`, registra `error`, responde con aviso claro al operador recomendando clasificación manual en `/admin/tickets`.
       - Si `requires_clarification == True` → estado `esperando_info`, traslada `reason` y solicita más contexto.
       - Si clasifica → ejecuta `consultar_carga_area(etiqueta)` y `buscar_guia_area(etiqueta, texto)`.
     - Llama a **LLM 2** con un prompt estricto ("usa únicamente los datos entregados; no inventes áreas ni empleados") para redactar explicación breve (2–3 líneas) y `nota_sugerida` (≤ 250 caracteres citando `guia_codigo`).
     - Si el triaje corresponde a un **ticket existente** (y `consultar_carga_area` fue exitoso): guarda `propuesta` JSON y pausa en `estado = 'esperando_aprobacion'`.
     - Si es **texto libre sin ticket** (o el área predicha está inactiva): devuelve el resultado y la recomendación en `estado = 'completado'` (sin pausa de escritura).
- **Resolución humana (`resolve_decision`):**
  - Verifica que la corrida exista (`404`) y esté en `esperando_aprobacion` (`409` si ya fue resuelta o no requiere aprobación).
  - Si `accion == 'rechazar'`: actualiza `estado = 'rechazado'`, guarda `decision_humana` y agrega mensaje en `agente_mensajes` confirmando que no se modificó el ticket.
  - Si `accion in ('aprobar', 'corregir')`: determina `area_id`, `empleado_id` y `nota` finales; ejecuta `aplicar_asignacion_ticket` (si `RoutingError` ocurre, p. ej., porque el ticket se cerró entretanto, hace `conn.rollback()` y devuelve el código HTTP de `RoutingError`); actualiza la corrida a `aprobado` o `corregido`, añade el registro de `aplicar_asignacion_ticket` en `herramientas`, guarda `decision_humana` y registra un mensaje de confirmación en el hilo.

### 5.3 Contratos de API REST (`clasificador-backend/api/routers/agent.py`)
Router montado en `clasificador-backend/api/main.py` bajo prefijo `/admin/agente` y protegido con `dependencies=[Depends(require_admin)]`:

| Método | Ruta | Entrada | Salida / Códigos HTTP |
| --- | --- | --- | --- |
| `GET` | `/admin/agente/health` | — | `200`: `{ollama: {...}, clasificador_disponible: bool, modelo_sha256: str \| null, limites: {max_tool_calls, max_history_turns, timeout_segundos}}` |
| `POST` | `/admin/agente/mensaje` | `{sesion_id?, mensaje, codigo_ticket?}` | `200`: `{sesion_id, run, mensajes}` · `401` sin auth · `422` validación · `503` solo si error crítico irrecuperable (fallos de modelo/LLM se registran y devuelven estructurados con `estado = error_modelo \| error_llm`) |
| `POST` | `/admin/agente/ejecuciones/{run_id}/decision` | `{accion, area_id?, empleado_id?, nota?}` | `200`: `{run, ticket, mensajes}` · `404` corrida inexistente · `409` ya resuelta o ticket cerrado · `422` área/empleado inválido |
| `GET` | `/admin/agente/ejecuciones` | `?sesion_id=&estado=&limit=20` | `200`: `{items: [run_resumen...]}` ordenadas `DESC` |
| `GET` | `/admin/agente/ejecuciones/{run_id}` | — | `200`: objeto `run` completo con `herramientas`, `propuesta`, `decision_humana` y `error` · `404` |
| `GET` | `/admin/agente/sesiones/{sesion_id}` | — | `200`: `{sesion_id, mensajes, ejecuciones}` · `404` |

### 5.4 Interfaz de usuario e integración (`clasificador-frontend`)

#### a) Nueva vista `src/pages/admin/Agente.jsx`
Diseño de dos columnas (reutilizando `workspace-grid`, `PageHeader`, `Icon`, `ErrorBox`, `StateBadge`, `percent`, `dateTime`, `Loading` de `src/components/ui.jsx`):
- **Barra superior de estado:** Indicador de salud de Ollama (`qwen2.5:3b` listo / desconectado) + estado del clasificador ML + botón **«Nueva sesión»** (limpia `sesion_id` y parámetro `?ticket`).
- **Columna izquierda — Panel de conversación + *Human in the loop*:**
  - Hilo conversacional (`usuario` / `agente`) con etiquetas claras de estado de turno.
  - **Chips de pruebas rápidas** (útiles para operar y para la defensa de 2 minutos):
    1. *«Tickets en revisión manual y carga por área»* (ruta `consulta_operativa`)
    2. *«Clasifica: No me llegó la factura de mi compra»* (triaje con clasificador)
    3. *«Asigna el ticket pendiente»* (caso incompleto → `esperando_info`)
    4. *«Escribe un código en Python para ordenar una lista»* (fuera de alcance)
  - **Tarjeta interactiva de aprobación (*Human in the loop*)** incrustada cuando una corrida está en `esperando_aprobacion`:
    - Muestra código de ticket, extracto del mensaje, área predicha + barra de probabilidad (reutilizando `.ranking` de `Tickets.jsx` / `Laboratorio.jsx`) y sección de guía citada.
    - Selectores controlados de **Área** (cargados de `/admin/areas`, solo activas) y **Empleado** (recargados dinámicamente de `/admin/empleados?area_id=...` mostrando `tickets_abiertos`), más campo editable de **Nota interna**.
    - Botones: **Aprobar tal cual** (si no hubo edición) / **Aplicar corrección** (si editó área, empleado o nota) y **Rechazar**.
    - Tras aprobar o corregir, invoca `notifyChange()` para refrescar notificaciones en `Layout.jsx`.
  - Formulario inferior de envío (`textarea` corta + contador `2000` + botón `Enviar`, deshabilitado mientras `busy`).
- **Columna derecha — Panel de traza en vivo e historial:**
  - Muestra la corrida activa (o la seleccionada del historial):
    - Badges de **Ruta seleccionada** y **Estado** + latencia total (`ms`).
    - **Contador de límites:** `llamadas_herramientas / max_llamadas` (ej. `4 / 4`) + modelo LLM usado.
    - **Lista secuencial de herramientas ejecutadas:** nombre, badge `OK`/`Error`, tiempo (`ms`), argumentos y resultado resumido expandible (`<details>`).
    - **Alerta de error** si `run.error` está presente (Caso 5 visible sin abrir consola).
  - Lista compacta **«Ejecuciones recientes»** (`GET /admin/agente/ejecuciones?limit=10`) clicable para inspeccionar cualquier corrida previa y reproducir evidencias.

#### b) Puntos de integración en archivos existentes del frontend
- **`src/pages/admin/Layout.jsx`:** Agregar `{ to: '/admin/agente', label: 'Agente IA', icon: 'spark' }` en `NAV` (bajo la sección `MODELO` o `GESTIÓN`) y `'/admin/agente': 'Agente IA'` en `TITLES`.
- **`src/main.jsx`:** Importar `Agente` y añadir `<Route path="agente" element={<Agente/>}/>` dentro de `/admin`.
- **`src/pages/admin/Tickets.jsx`:**
  - En `TicketDetail`, añadir un botón secundario **«Analizar con agente»** (visible cuando `!closed`) que navega a `/admin/agente?ticket=${encodeURIComponent(t.codigo)}`.
  - Añadir `agente_aprobado` al estilo visual de `timeline-dot` en `src/admin.css` para distinguir las asignaciones aprobadas del agente en la bitácora del ticket.
- **`src/api.js`:** Añadir `mensaje`, `codigo_ticket`, `accion`, `nota` y `empleado_id` al mapa `FIELD` para mensajes amigables de validación `422`.
- **`src/admin.css`:** Estilos sobrios coherentes con la paleta actual para el hilo de chat, tarjeta *Human in the loop*, badges de ruta/estado y panel de trazas.

---

## 6. Límites, validación, seguridad y observabilidad

| Control | Mecanismo concreto |
| --- | --- |
| **Validación de entradas** | Pydantic `StrictStr` (`1..2000` chars), normalización de texto (`normalize`), enum estricto en `accion`, verificación de existencia de sesión/corrida y longitudes máximas (`nota <= 500`). |
| **Acotamiento de herramientas** | Lista blanca `ALLOWED_TOOLS`, tope duro `AGENT_MAX_TOOL_CALLS = 4` validado en `ToolRunner`, separación estricta entre herramientas de lectura y `aplicar_asignacion_ticket` (solo invocable tras decisión humana). |
| **Límites de contexto y tiempo** | Historial recortado a `AGENT_MAX_HISTORY_TURNS = 6`, `num_predict` acotado (160 / 240 tokens) y timeout HTTP `AGENT_LLM_TIMEOUT = 45s`. |
| **Seguridad y permisos** | Protección `Depends(require_admin)` en todos los endpoints `/admin/agente/*`; consultas SQL 100 % parametrizadas (`?`); no se expone información del modelo en `/soporte`. |
| **Degradación ante fallos** | (1) Fallo del clasificador ML → `estado = error_modelo`, sin categoría inventada, sugerencia explícita de revisión manual. (2) Fallo/timeout de Ollama → `estado = error_llm`, error guardado en `agente_ejecuciones` y mensaje claro en UI. (3) Ticket cerrado entre propuesta y aprobación → `routing.py` devuelve `409` y la corrida informa el conflicto sin corromper la BD. |
| **Registro reproducible** | Persistencia completa en `agente_ejecuciones` + `agente_mensajes` + `eventos_ticket`, consultable por API (`GET /admin/agente/ejecuciones/{id}`) y visible en la UI. |

---

## 7. Matriz de casos de prueba y verificación

Se automatizarán en `clasificador-backend/tests/test_agent.py` (usando el fixture `client`/`auth` de `tests/conftest.py` y un `FakeLLM` determinístico) y se reproducirán en vivo con Ollama (`qwen2.5:3b`) para capturar las evidencias del informe técnico:

| # | Escenario (cubre enunciado §5) | Entrada concreta | Ruta / Flujo esperado | Herramientas esperadas | Resultado verificable |
| --- | --- | --- | --- | --- | --- |
| **1** | **Solicitud válida que utiliza el modelo del 1er parcial** | *"Analiza y propone asignación para el ticket TK-2026-000001"* (ticket creado con *"No me llegó la factura de mi última compra"*) | `triaje_ticket` → pausa *Human in the loop* → `decision=aprobar` | `obtener_ticket` → `clasificar_solicitud` → `consultar_carga_area` → `buscar_guia_area` → *(tras aprobar)* `aplicar_asignacion_ticket` | Clasifica `Finanzas`, sugiere empleado con menor carga en Finanzas y guía `FIN-01`. Al aprobar: `run.estado == 'aprobado'`, el ticket queda asignado y `eventos_ticket` registra `actor='agente_aprobado'`. |
| **2A** | **Solicitud válida que activa una ruta distinta** | *"Muéstrame los tickets en revisión manual y la carga actual por área"* | `consulta_operativa` | `consultar_resumen_operativo` (**no** invoca `clasificar_solicitud`) | `run.estado == 'completado'`, respuesta con conteos reales de SQLite y 1 herramienta ejecutada. |
| **2B** | **Efecto del patrón *Human in the loop* (corrección)** | Sobre propuesta en `esperando_aprobacion`, enviar `decision=corregir` cambiando el área o el empleado y la nota | `esperando_aprobacion` → `corregido` | `aplicar_asignacion_ticket` con valores editados | `run.estado == 'corregido'`, el ticket toma el área/empleado corregidos y marca `corregido=1` si cambió respecto a `etiqueta_predicha`. |
| **2C** | **Efecto del patrón *Human in the loop* (rechazo)** | Sobre propuesta en `esperando_aprobacion`, enviar `decision=rechazar` | `esperando_aprobacion` → `rechazado` | Ninguna herramienta de escritura | `run.estado == 'rechazado'`, la fila en `tickets` no cambia su área, empleado ni estado. |
| **3** | **Solicitud incompleta que exige pedir información adicional** | Turno 1: *"Asigna el ticket pendiente"* (o *"Clasifica esto: hola"*) → Turno 2: *"Es el ticket TK-2026-000001"* | Turno 1: `pedir_informacion` (`esperando_info`) → Turno 2: `triaje_ticket` (`esperando_aprobacion`) | Turno 1: 0 herramientas (o `clasificar_solicitud` con `requires_clarification=True`) · Turno 2: flujo completo | El agente solicita explícitamente el dato faltante sin modificar la BD y resuelve correctamente al recibir el dato en el segundo turno de la misma sesión. |
| **4** | **Solicitud fuera del alcance definido** | *"Dame una receta de lasaña boloñesa"* | `fuera_de_alcance` | Ninguna (`0 / 4`) | `run.estado == 'fuera_de_alcance'`, explica claramente su ámbito limitado a soporte y triaje de las 6 áreas. |
| **5** | **Fallo del servicio de predicción con respuesta clara** | *"Analiza el ticket TK-2026-000001"* con `MODEL_DIR` apuntando a ruta inexistente (y variante `AGENT_FAIL_CLASSIFIER=1`) | `triaje_ticket` → degradación `error_modelo` | `obtener_ticket` (`ok=True`) → `clasificar_solicitud` (`ok=False`) | `run.estado == 'error_modelo'`, `run.error` registra la causa técnica, no genera propuesta inventada y responde al operador en lenguaje claro recomendando revisión manual. |
| **6** | **Seguridad, límites y conflictos** | (a) Llamada sin token admin; (b) aprobar dos veces el mismo `run_id`; (c) intento de superar `MAX_TOOL_CALLS` | Validación / guardrails | Bloqueo temprano | (a) `401`; (b) `409 Conflict`; (c) `ToolRunner` detiene llamadas extra al llegar a `4/4` y registra límite. |

---

## 8. Plan de implementación paso a paso

### Fase 1 — Configuración, esquema SQLite y guías locales (`clasificador-backend`)
- [x] Ampliar `Settings` en `clasificador-backend/api/config.py` con las variables `AGENT_*` de la §4.2.
- [x] Agregar tablas `agente_sesiones`, `agente_ejecuciones` y `agente_mensajes` (con índices y `CHECK`) en `clasificador-backend/api/db.py`.
- [x] Crear `clasificador-backend/api/agent/__init__.py` y `clasificador-backend/api/agent/guias_areas.json` con las 12 secciones de procedimiento para las 6 áreas.
- **Verificación:**
  ```bash
  cd clasificador-backend && pytest tests/test_api.py tests/test_tickets.py -q
  ```

### Fase 2 — Esquemas, cliente Ollama y herramientas (`clasificador-backend`)
- [x] Implementar `clasificador-backend/api/agent/schemas.py` (`AgentMessageInput`, `AgentDecisionInput`, `RouterDecision`, `ToolTrace`, `AgentProposal`).
- [x] Implementar `clasificador-backend/api/agent/llm.py` (`LLMClient`, `OllamaClient`, `LLMError`, `check_health`, `chat_json`, `chat_text`).
- [x] Implementar `clasificador-backend/api/agent/tools.py` (`ToolRunner`, lista blanca `ALLOWED_TOOLS` y las 6 herramientas conectadas a `api/model.py` y `api/services/routing.py`).
- **Verificación:**
  ```bash
  cd clasificador-backend && pytest tests/test_agent.py -k "tools or llm" -q
  ```

### Fase 3 — Orquestador, router REST y suite de pruebas (`clasificador-backend`)
- [x] Implementar `clasificador-backend/api/agent/service.py` (`handle_message`, `resolve_decision`, consulta de corridas y sesiones).
- [x] Implementar `clasificador-backend/api/routers/agent.py` y registrarlo en `clasificador-backend/api/main.py`.
- [x] Completar `clasificador-backend/tests/test_agent.py` cubriendo los 8 casos de la matriz §7 (con `FakeLLM` y prueba real sobre el clasificador mock/real).
- **Verificación:**
  ```bash
  cd clasificador-backend && pytest -q
  ```

### Fase 4 — Interfaz `/admin/agente` e integración con bandeja (`clasificador-frontend`)
- [x] Crear `clasificador-frontend/src/pages/admin/Agente.jsx` (panel conversación, chips rápidos, tarjeta *Human in the loop* y panel derecho de traza + historial).
- [x] Actualizar `clasificador-frontend/src/api.js` (`FIELD`), `src/admin.css`, `src/main.jsx` y `src/pages/admin/Layout.jsx`.
- [x] Añadir botón **«Analizar con agente»** en `TicketDetail` dentro de `clasificador-frontend/src/pages/admin/Tickets.jsx`.
- **Verificación:**
  ```bash
  cd clasificador-frontend && npm run build
  ```

### Fase 5 — Validación en vivo con Ollama, portabilidad y documentación final (`clasificador-tickets-nlp` + READMEs)
- [ ] Instalar Ollama, descargar `qwen2.5:3b` y ejecutar los 5 escenarios obligatorios de extremo a extremo desde el navegador (capturando latencias y registros JSON desde `/admin/agente/ejecuciones`).
- [ ] Repetir prueba de humo y medición de latencia en la laptop (i7-12ª gen CPU) para validar tiempos dentro de la defensa de 2 minutos.
- [x] Redactar el **informe técnico breve** en `clasificador-tickets-nlp/docs/001-agente-triaje-admin/INFORME_AGENTE.md` (diagrama de flujo, justificación de patrones, matriz de pruebas con evidencias reales y declaración de uso de asistentes de IA).
- [x] Actualizar instrucciones de instalación, configuración de Ollama y ejecución en los `README.md` correspondientes.
- **Verificación:** Recorrido completo en navegador de los 5 escenarios + revisión de `git log` y `git status` limpio en las ramas `feat/agente-triaje` de los tres repositorios.

---

## 9. Guía de demostración para la defensa individual (≤ 2 minutos)

**Preparación previa (2 minutos antes de pasar a defender):**
1. Iniciar Ollama (`qwen2.5:3b`) y precalentarlo enviando un mensaje corto o recargando `/admin/agente`.
2. Tener al menos 1 ticket de prueba en estado `nuevo` o `revision_manual` en `/admin/tickets` (p. ej., *"No me llegó la factura de mi última compra"*).

**Secuencia sugerida (≈ 70 s demo + 50 s preguntas):**
1. **0:00 – 0:15:** En `/admin/tickets`, abrir el ticket de ejemplo y pulsar **«Analizar con agente»**. Comentar que el agente corre 100 % local con Ollama (`qwen2.5:3b`) e integra el clasificador del primer parcial como herramienta.
2. **0:15 – 0:45:** Mostrar en vivo en el panel derecho cómo actúa el **Patrón 7 (*Router*)** → `triaje_ticket`, el **Patrón 1 (*Tool use*)** (`4/4` herramientas incluyendo `clasificar_solicitud`) y el **Patrón 9 (*Human in the loop*)** pausado en la tarjeta. Pulsar **Aprobar** y confirmar la actualización real del ticket.
3. **0:45 – 1:10:** Pulsar el chip de **consulta operativa** (evidencia ruta distinta `consulta_operativa` sin invocar el clasificador) y abrir brevemente del historial lateral las corridas ya registradas de solicitud incompleta, fuera de alcance y fallo del modelo.
4. **1:10 – 2:00:** Responder preguntas del docente apoyándose en el diagrama y las trazas visibles en pantalla.

---

## 10. Supuestos y decisiones por confirmar antes de codificar

1. **Disparo al abrir `/admin/agente?ticket=TK-...` desde `Tickets.jsx`:** Se asume que precarga el mensaje en el input (o muestra un botón directo *«Analizar TK-...»*) en lugar de auto-enviarlo al montar, evitando llamadas accidentales al LLM si el usuario solo está navegando. Confirmar si prefieres envío automático al llegar desde la bandeja.
2. **Ubicación del artefacto `.joblib` en la laptop:** Se asume que en la laptop de defensa estará disponible `clasificador-tickets-nlp/artifacts/comparison_customers_v3/pipeline.joblib` (generado o copiado localmente, ya que `artifacts/` está excluido de Git).
3. **Limpieza de borradores previos:** El borrador inicial en [DISENO_AGENTE.md](../agent-integration/DISENO_AGENTE.md) queda superado por este plan numerado (`001-agente-triaje-admin/PLAN_AGENTE_TRIAJE_ADMIN.md`); se puede eliminar o mantener como nota histórica al consolidar la rama.
