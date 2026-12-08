# Plan de diseño e implementación — Agente IA de Triaje y Asignación (`/admin/agente`)

Documento técnico de diseño y hoja de ruta para la ampliación del proyecto del primer parcial (**Clasificador de tickets — NLP y Machine Learning**) conforme a los requisitos de [Enunciado_Parcial_Final_Agente_IA_Actualizado.md](./Enunciado_Parcial_Final_Agente_IA_Actualizado.md).

---

## 1. Versión base del proyecto y estrategia de ramas

El trabajo final es **individual** y parte de los forks propios (`AlexTiclla/*`) sincronizados en el tag `entrega-final` del primer parcial. El desarrollo se aísla en la rama `feat/agente-triaje` en los tres repositorios para mantener trazable el historial de autoría individual sin alterar la versión base (`main` / `entrega-final`).

| Repositorio | Fork individual (`origin`) | Versión base (`main` / tag `entrega-final`) | Rama de trabajo |
| --- | --- | --- | --- |
| `clasificador-tickets-nlp` | `https://github.com/AlexTiclla/clasificador-tickets-nlp.git` | `81e43d51e74fa3ac12ff5de5c26e24ad730c9ca2` | `feat/agente-triaje` |
| `clasificador-backend` | `https://github.com/AlexTiclla/clasificador-backend.git` | `658ed19758374fdd4e5978aee73ddf64e4937b5d` | `feat/agente-triaje` |
| `clasificador-frontend` | `https://github.com/AlexTiclla/clasificador-frontend.git` | `0bf7a6eb6f65e3cc639b04ca5e832e4168ba4abf` | `feat/agente-triaje` |

---

## 2. Propósito, caso de uso y alcance

### 2.1 Problema concreto que resuelve
En el primer parcial, el sistema clasifica solicitudes públicas de `/soporte` en seis áreas (**Soporte TI, Finanzas, Ventas, Marketing, Atención al Cliente y Logística**) y las guarda en SQLite (`tickets`), enviando a `revision_manual` los casos con saludo, vocabulario desconocido, área inactiva o baja confianza. Sin embargo, el operador del panel administrativo debe revisar manualmente cada ticket, consultar la carga de empleados, redactar la nota interna y decidir la asignación sin asistencia.

### 2.2 Definición del caso de uso
- **Tarea:** **Agente Copiloto de Triaje y Asignación de Tickets** integrado en el panel administrativo (`/admin/agente`) y conectado desde el detalle de cada ticket (`/admin/tickets`).
- **Entrada:** Instrucción en lenguaje natural del operador dentro de una sesión conversacional acotada (por ejemplo: analizar un ticket por código `TK-YYYY-XXXXXX`, clasificar un texto nuevo de cliente, consultar la carga operativa de un área o listar tickets en `revision_manual`).
- **Resultado verificable:**
  1. En flujo de triaje sobre ticket existente: clasificación real obtenida del servicio del primer parcial (`api/model.py`), empleado recomendado con menor carga activa en esa área, guía operativa citada y **propuesta pausada para aprobación humana** que, al aprobarse o corregirse, actualiza efectivamente `tickets`, `notificaciones` y `eventos_ticket` en SQLite.
  2. En flujo de triaje sobre texto libre (sin ticket): clasificación real, área recomendada, empleado disponible y guía sugerida sin modificar la base de datos.
  3. En flujo de consulta operativa: resumen factual basado en consultas de solo lectura a SQLite (sin invocar el clasificador).
  4. En todos los casos: **registro auditable y reproducible** en SQLite (`agente_ejecuciones`) visible en tiempo real en la interfaz web.

### 2.3 Restricciones conservadas del primer parcial
- Se respeta la regla de `ALCANCE.md` y `api/services/routing.py`: la página pública `/soporte` **no** revela al cliente el área predicha ni probabilidades; el agente opera exclusivamente dentro de `/admin` (autenticado con `require_admin`).
- No se duplica el pipeline NLP ni se entrena otro modelo de clasificación: el agente invoca el servicio real existente (`current_model()` y `classify()` en `clasificador-backend/api/model.py`).
- El agente **nunca** ejecuta mutaciones en la base de datos sin confirmación explícita del operador (*Human in the loop*).
- No se integran servicios externos de IA en la nube, correo ni mensajería real: toda la inferencia del LLM es **100 % local** vía Ollama.

---

## 3. Patrones de diseño agéntico elegidos

El enunciado exige implementar **al menos dos** de los nueve patrones estudiados en un mismo caso de uso. Esta arquitectura implementa **tres patrones complementarios**, con responsabilidad claramente delimitada:

| Patrón estudiado | Rol en el sistema | Dónde interviene |
| --- | --- | --- |
| **7. *Router* y especialistas** | Clasifica la intención de la solicitud del operador y selecciona una ruta especializada antes de ejecutar herramientas. | Primera llamada estructurada al LLM (`decide_route()` en `api/agent/service.py`). Separa `triaje_ticket`, `consulta_operativa`, `pedir_informacion` y `fuera_de_alcance`. |
| **1. *Tool use*** | Invoca herramientas permitidas con argumentos validados por Pydantic y usa sus resultados reales en el flujo principal. | Capa `api/agent/tools.py`, ejecutada con lista blanca y tope `MAX_TOOL_CALLS = 4`. Expone el clasificador del primer parcial (`clasificar_solicitud`) y herramientas de SQLite/guías. |
| **9. *Human in the loop*** | Pausa toda acción con efecto en la base de datos para que el operador humano la apruebe, corrija o rechace. | Al completar el triaje de un ticket, el estado queda en `esperando_aprobacion`; la herramienta `aplicar_asignacion_ticket` solo se ejecuta al recibir `POST /admin/agente/ejecuciones/{run_id}/decision`. |

### 3.1 Diagrama de flujo del agente

```mermaid
flowchart TD
    OP["Operador en /admin/agente\n(o botón «Analizar con agente» en /admin/tickets)"]
    VAL["Validación de entrada, sesión y límites"]

    subgraph P7["Patrón 7 · Router y especialistas"]
        LLM1["LLM 1 · Clasificador de intención\nSalida JSON estructurada (temperature=0)"]
        R_TRI["Especialista: triaje_ticket"]
        R_OPS["Especialista: consulta_operativa"]
        R_ASK["Especialista: pedir_informacion"]
        R_OOS["Especialista: fuera_de_alcance"]
        LLM1 -->|Triaje de ticket o mensaje| R_TRI
        LLM1 -->|Estado, carga o pendientes| R_OPS
        LLM1 -->|Datos faltantes o ambiguos| R_ASK
        LLM1 -->|Tema ajeno al soporte| R_OOS
    end

    subgraph P1["Patrón 1 · Tool use (lista blanca, máx. 4 llamadas)"]
        T_GET["1. obtener_ticket (SQLite, si hay código/ID)"]
        T_CLS["2. clasificar_solicitud (servicio ML del 1er parcial)"]
        T_AREA["3. consultar_carga_area (empleados activos en SQLite)"]
        T_GUIDE["4. buscar_guia_area (guias_areas.json)"]
        T_OPS["consultar_resumen_operativo (SQLite solo lectura)"]
    end

    ERR_ML["Registro de error del clasificador\nRespuesta clara + sugerencia de revisión manual"]
    CLAR["Pide información adicional\n(continúa en siguiente turno)"]
    REJ_OOS["Rechazo cortés fuera de alcance\n(0 herramientas ejecutadas)"]

    LLM2_TRI["LLM 2 · Redacta resumen y nota interna\ncon evidencia real de herramientas"]
    LLM2_OPS["LLM 2 · Redacta respuesta operativa\ncon datos de SQLite"]

    subgraph P9["Patrón 9 · Human in the loop"]
        PAUSE["Pausa · estado = esperando_aprobacion\nTarjeta: área, empleado sugerido, nota y guía"]
        DEC{"Decisión del operador"}
        APPLY["Tool: aplicar_asignacion_ticket\nupdate_ticket() con actor='agente_aprobado'"]
        CANCEL["estado = rechazado\nSin cambios en tickets"]
        PAUSE --> DEC
        DEC -->|Aprobar o Corregir| APPLY
        DEC -->|Rechazar| CANCEL
    end

    LOG["Persistencia auditable en SQLite\n(agente_ejecuciones + agente_mensajes)"]

    OP --> VAL --> LLM1
    R_TRI --> T_GET --> T_CLS
    T_CLS -->|Fallo del servicio ML| ERR_ML --> LOG
    T_CLS -->|requires_clarification=true| CLAR --> LOG
    T_CLS -->|Etiqueta + probabilidades OK| T_AREA --> T_GUIDE --> LLM2_TRI
    LLM2_TRI -->|Sobre ticket existente| PAUSE
    LLM2_TRI -->|Solo texto libre| LOG
    APPLY --> LOG
    CANCEL --> LOG

    R_OPS --> T_OPS --> LLM2_OPS --> LOG
    R_ASK --> CLAR
    R_OOS --> REJ_OOS --> LOG
```

---

## 4. Estrategia de LLM local y portabilidad de hardware

### 4.1 Perfiles de hardware contemplados
- **PC de desarrollo:** GPU NVIDIA RTX 3080 (10 GB VRAM).
- **Laptop de defensa (≤ 2 minutos):** Lenovo IdeaPad Flex, Intel Core i7 12ª generación, 16 GB RAM, gráficos integrados Intel Iris Xe (inferencia en **CPU**).

### 4.2 Motor y selección de modelo
- **Runtime:** **Ollama** (API HTTP local en `http://127.0.0.1:11434`, idéntico en Linux y Windows, sin claves externas ni dependencia de internet durante la defensa).
- **Modelo recomendado por defecto (portable):** `qwen2.5:3b` (~1,9 GB en disco, ~2,5 GB en RAM).
  - **Motivos:** buen dominio de español, alta fidelidad siguiendo esquemas JSON estructurados (`format` de Ollama), sin tokens largos de razonamiento oculto (*thinking*) que ralenticen CPU, y latencia estimada de **2 a 6 segundos por turno** en un i7 de 12ª generación (y **< 1 segundo** en RTX 3080).
- **Modelo opcional de mayor capacidad (solo desarrollo o si se valida latencia en laptop):** `qwen2.5:7b` (~4,7 GB). Cambiar entre ambos requiere únicamente editar `AGENT_LLM_MODEL` en `.env`.

### 4.3 Optimizaciones obligatorias para CPU y defensa de 2 minutos
1. **Máximo 2 llamadas cortas al LLM por turno:**
   - Llamada 1 (*Router*): salida JSON estructurada (`format` JSON Schema), `temperature: 0`, `num_predict: 160`.
   - Llamada 2 (*Redactor*): resumen conciso con hechos ya recuperados por herramientas, `temperature: 0.2`, `num_predict: 260`.
   - En las rutas `pedir_informacion`, `fuera_de_alcance` y fallo del clasificador, se requiere solo **1 llamada** (o 0 llamadas extra tras error).
2. **Modelo precalentado en memoria:** Enviar `keep_alive: "30m"` en cada petición a Ollama y ejecutar una consulta de prueba (`GET /admin/agente/health` o un prompt corto) antes de iniciar la defensa para evitar los ~5 s de carga en frío.
3. **Degradación explícita si Ollama no responde:** Timeout configurable (`AGENT_LLM_TIMEOUT=45` s en CPU) y mensaje de error claro (`503` o estado `error_llm` registrado) sin bloquear el resto del panel administrativo.

### 4.4 Instalación y verificación rápida de Ollama (PC y laptop)
```bash
# Linux (PC actual)
curl -fsSL https://ollama.com/install.sh | sh

# Descargar modelo portable (hacer en PC y en laptop antes de la defensa)
ollama pull qwen2.5:3b

# (Opcional en PC con RTX 3080 para pruebas comparativas)
ollama pull qwen2.5:7b

# Verificar que responde localmente
curl http://127.0.0.1:11434/api/tags
```

---

## 5. Diseño detallado del Backend (`clasificador-backend`)

### 5.1 Configuración en `api/config.py`
Agregar al dataclass `Settings` variables de entorno con valores por defecto seguros:

| Variable de entorno | Valor por defecto | Propósito |
| --- | --- | --- |
| `AGENT_OLLAMA_URL` | `http://127.0.0.1:11434` | URL base del servidor local de Ollama. |
| `AGENT_LLM_MODEL` | `qwen2.5:3b` | Modelo local usado por el agente. |
| `AGENT_LLM_TIMEOUT` | `45` | Tiempo máximo (segundos) por llamada a Ollama. |
| `AGENT_KEEP_ALIVE` | `30m` | Tiempo que Ollama mantiene cargado el modelo en RAM/VRAM. |
| `AGENT_MAX_TOOL_CALLS` | `4` | Límite duro de invocaciones a herramientas por corrida. |
| `AGENT_MAX_HISTORY_TURNS` | `6` | Máximo de mensajes previos incluidos como contexto de sesión. |
| `AGENT_FAIL_CLASSIFIER` | `0` | Opcional (`1` solo para pruebas controladas): fuerza fallo del servicio de predicción para reproducir el Caso 5 sin borrar `.joblib`. |

> Nota sobre el Caso 5: en pruebas reales también se validará con `MODEL_DIR` apuntando a un directorio inválido o sin `pipeline.joblib`, demostrando que `current_model()` falla de verdad y el agente responde limpiamente.

### 5.2 Persistencia en `api/db.py`
Agregar tres tablas nuevas al `SCHEMA` existente (sin modificar las tablas actuales `areas`, `empleados`, `tickets`, `notificaciones`, `eventos_ticket`):

```sql
CREATE TABLE IF NOT EXISTS agente_sesiones (
    id TEXT PRIMARY KEY,
    creada_en TEXT NOT NULL,
    actualizada_en TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS agente_mensajes (
    id INTEGER PRIMARY KEY,
    sesion_id TEXT NOT NULL REFERENCES agente_sesiones(id) ON DELETE CASCADE,
    rol TEXT NOT NULL,            -- 'usuario' | 'agente' | 'sistema'
    contenido TEXT NOT NULL,
    run_id INTEGER,
    creado_en TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS agente_ejecuciones (
    id INTEGER PRIMARY KEY,
    sesion_id TEXT NOT NULL REFERENCES agente_sesiones(id) ON DELETE CASCADE,
    entrada TEXT NOT NULL,
    ruta_seleccionada TEXT NOT NULL, -- 'triaje_ticket' | 'consulta_operativa' | 'pedir_informacion' | 'fuera_de_alcance' | 'error'
    estado TEXT NOT NULL,            -- 'completado' | 'esperando_info' | 'esperando_aprobacion' | 'aprobado' | 'corregido' | 'rechazado' | 'fuera_de_alcance' | 'error_modelo' | 'error_llm'
    modelo_llm TEXT NOT NULL,
    herramientas TEXT NOT NULL DEFAULT '[]', -- JSON: [{nombre, args, ok, resultado, error, ms}]
    llamadas_herramientas INTEGER NOT NULL DEFAULT 0,
    max_llamadas INTEGER NOT NULL DEFAULT 4,
    propuesta TEXT,                  -- JSON de acción pendiente (Human in the loop)
    decision_humana TEXT,            -- JSON: {accion, area_id, empleado_id, nota, decidido_en}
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

### 5.3 Módulos nuevos en `api/agent/`

#### a) `api/agent/llm.py` — Cliente Ollama
- Usa `urllib.request` (biblioteca estándar) o `httpx` sin añadir dependencias pesadas.
- Métodos principales:
  - `check_health() -> dict`: consulta `GET /api/tags`, comprueba si Ollama está activo y si `AGENT_LLM_MODEL` está descargado.
  - `chat_json(messages, json_schema, max_tokens=160) -> dict`: llama a `POST /api/chat` con `stream: false`, `temperature: 0`, `format: json_schema`, `keep_alive`. Valida que el JSON devuelto cumpla el esquema Pydantic esperado (con 1 reintento acotado si el JSON viene malformado).
  - `chat_text(messages, max_tokens=260) -> str`: genera la respuesta breve en español apoyándose solo en los datos devueltos por las herramientas.
- Permite inyección de dependencia de un cliente falso (*fake LLM*) en `pytest` para pruebas determinísticas sin depender del servidor Ollama.

#### b) `api/agent/guias_areas.json` — Guías operativas locales
Archivo JSON versionado con procedimientos breves y verificables para las **6 áreas exactas** de `SEED_AREAS` (`Soporte TI`, `Finanzas`, `Ventas`, `Marketing`, `Atención al Cliente`, `Logística`), con secciones identificables (`codigo`, `titulo`, `palabras_clave`, `pasos`, `datos_a_verificar`). Ejemplo:
- `Soporte TI`: `TI-01 Acceso y contraseñas`, `TI-02 Errores de aplicación`.
- `Finanzas`: `FIN-01 Facturación y comprobantes`, `FIN-02 Cobros y reembolsos`.
- `Ventas`: `VEN-01 Cotizaciones y licencias`, `VEN-02 Cambios de plan`.
- `Marketing`: `MKT-01 Cupones y promociones`, `MKT-02 Campañas vigentes`.
- `Atención al Cliente`: `ATC-01 Horarios y orientación general`, `ATC-02 Reclamos generales`.
- `Logística`: `LOG-01 Seguimiento de envíos`, `LOG-02 Incidencias de entrega`.

#### c) `api/agent/tools.py` — Herramientas permitidas (Patrón 1: *Tool use*)
Registro estricto en lista blanca (`ALLOWED_TOOLS`). Cada ejecución valida argumentos con Pydantic, mide latencia (`ms`), captura errores sin tumbar el proceso y devuelve un objeto uniforme `{ok, data, error, ms}`:

1. **`obtener_ticket(codigo: str | None, ticket_id: int | None)`**
   - Busca el ticket en SQLite por código (`TK-YYYY-XXXXXX`, insensible a mayúsculas) o `id`.
   - Si el ticket está `cerrado`, informa explícitamente que no admite reasignación (respetando `routing.py`).
2. **`clasificar_solicitud(texto: str)`** *(integración obligatoria con el 1er parcial)*
   - Si `settings.agent_fail_classifier` está activo, lanza `RuntimeError('Fallo simulado del servicio de predicción.')`.
   - Llama a `current_model()` y `classify(model, texto)` de `api/model.py`.
   - Devuelve: `etiqueta`, `confianza`, `probabilidades`, `requires_clarification`, `reason`, `modelo_sha256` y `terminos_reconocidos`.
   - Si el servicio falla (`RuntimeError`, `OSError`, etc.), devuelve `ok=False` con mensaje claro; **nunca inventa una predicción**.
3. **`consultar_carga_area(area_nombre: str)`**
   - Busca el área por `etiqueta_modelo` o `nombre` (verificando `activa = 1`).
   - Lista empleados activos del área ordenados por `tickets_abiertos ASC, nombre ASC` y selecciona al candidato sugerido con menor carga.
4. **`buscar_guia_area(area_nombre: str, consulta: str)`**
   - Recupera la sección más pertinente de `guias_areas.json` para esa área usando coincidencia léxica normalizada (reutilizando `normalize` de `src.nlp.preprocessing`).
   - Devuelve el código de sección, título y pasos breves para citar en la respuesta.
5. **`consultar_resumen_operativo(tipo: Literal['revision_manual', 'carga_areas', 'tickets_abiertos', 'estado_ticket'], area_nombre: str | None, codigo_ticket: str | None)`**
   - Consultas SQL de solo lectura sobre `tickets`, `areas` y `empleados`.
   - Alimenta la ruta `consulta_operativa` (**Caso de prueba 2**, ruta distinta que no usa el clasificador ML).
6. **`aplicar_asignacion_ticket(ticket_id: int, area_id: int, empleado_id: int | None, nota: str | None)`** *(solo bajo aprobación humana)*
   - Invoca directamente `update_ticket(conn, ticket_id, changes, actor='agente_aprobado')` en `api/services/routing.py`.
   - Hereda automáticamente todas las reglas de negocio ya probadas: validación de estados (`TRANSITIONS`), pertenencia empleado-área, notificación al área, marca `corregido` si el humano cambia el área predicha y registro en `eventos_ticket`.

#### d) `api/agent/service.py` — Orquestador y máquina de estados
1. **Validación y límites iniciales:**
   - Verifica longitud del mensaje (`1..2000` caracteres, texto legible con `normalize`).
   - Crea o carga la sesión (`agente_sesiones`) y recupera los últimos `AGENT_MAX_HISTORY_TURNS` mensajes.
   - Inicializa contador `tool_calls = 0` con límite duro `AGENT_MAX_TOOL_CALLS = 4`. Si una ruta intenta excederlo, detiene la ejecución y registra el límite alcanzado.
2. **Paso 1 — Decisión de ruta (LLM 1, JSON estructurado):**
   Esquema de salida esperado del router:
   ```json
   {
     "ruta": "triaje_ticket | consulta_operativa | pedir_informacion | fuera_de_alcance",
     "codigo_ticket": "TK-2026-000001 o null",
     "texto_a_clasificar": "texto del cliente si viene en el mensaje o null",
     "tipo_consulta": "revision_manual | carga_areas | tickets_abiertos | estado_ticket | null",
     "area_filtro": "nombre de área o null",
     "pregunta_aclaracion": "pregunta concreta si ruta == pedir_informacion",
     "motivo": "explicación breve de la decisión"
   }
   ```
   - Respaldo determinístico seguro: también se extrae por regex `TK-\d{4}-\d{6}` si el operador mencionó un código en el mensaje actual o turno inmediato anterior, evitando pérdidas de formato en modelos de 3B.
3. **Paso 2 — Ejecución según ruta:**
   - **`fuera_de_alcance`:** 0 herramientas ejecutadas. Responde indicando claramente que el agente solo atiende triaje, clasificación y consultas operativas de soporte (Soporte TI, Finanzas, Ventas, Marketing, Atención al Cliente y Logística). Estado: `fuera_de_alcance`.
   - **`pedir_informacion`:** 0 herramientas ejecutadas (o 1 si verificó un ticket inexistente). Devuelve `pregunta_aclaracion` específica para que el operador responda en el siguiente turno. Estado: `esperando_info`.
   - **`consulta_operativa`:** Ejecuta `consultar_resumen_operativo(...)` (1 herramienta). Llama a LLM 2 para sintetizar los resultados reales en español claro. Estado: `completado`.
   - **`triaje_ticket`:**
     - Si hay `codigo_ticket`: ejecuta `obtener_ticket`. Si no existe → pide aclaración con estado `esperando_info`. Si está `cerrado` → informa que no puede modificarse y termina en `completado`. Toma `ticket['mensaje']` como texto a clasificar.
     - Si no hay `codigo_ticket` ni `texto_a_clasificar` suficiente → pasa a `esperando_info` pidiendo el código `TK-...` o el texto del cliente.
     - Ejecuta **`clasificar_solicitud(texto)`**:
       - Si `ok == False` (fallo del servicio de predicción) → registra error, estado `error_modelo`, respuesta clara explicando que el clasificador no está disponible y recomendando revisión manual.
       - Si `requires_clarification == True` (saludo o texto sin vocabulario reconocido) → estado `esperando_info`, pide al operador ampliar el contexto del problema del cliente.
       - Si clasifica correctamente → ejecuta `consultar_carga_area(etiqueta)` y `buscar_guia_area(etiqueta, texto)` (total 3 o 4 herramientas, dentro del límite `MAX_TOOL_CALLS = 4`).
     - Llama a **LLM 2** para redactar una recomendación breve y una `nota_sugerida` citando la sección de la guía.
     - Si el triaje fue sobre un **ticket existente**, **pausa** con estado `esperando_aprobacion` guardando `propuesta` JSON (área sugerida, confianza, top probabilidades, empleado recomendado, lista de empleados del área, nota sugerida, sección citada).
     - Si el triaje fue sobre **texto libre** (sin ticket), devuelve el análisis con estado `completado`.
4. **Paso 3 — Resolución *Human in the loop* (`resolve_decision(run_id, payload)`):**
   - Solo acepta ejecuciones en estado `esperando_aprobacion` (si no, responde `409 Conflict`).
   - `accion == "rechazar"`: marca estado `rechazado`, guarda `decision_humana`, agrega mensaje de confirmación al hilo sin tocar `tickets`.
   - `accion == "aprobar"` o `"corregir"`:
     - Usa `area_id`, `empleado_id` y `nota` de la propuesta (en `aprobar`) o los ajustados por el operador (en `corregir`).
     - Ejecuta `aplicar_asignacion_ticket(...)` → `update_ticket(..., actor='agente_aprobado')`.
     - Actualiza la corrida a estado `aprobado` o `corregido`, añade la ejecución de la herramienta al registro `herramientas`, agrega el mensaje de confirmación al hilo y devuelve tanto la corrida actualizada como el ticket actualizado.

### 5.4 Endpoints REST en `api/routers/agent.py`
Todos los endpoints viven bajo `/admin/agente` protegidos con `Depends(require_admin)` y registrados en `api/main.py`:

| Método | Ruta | Descripción |
| --- | --- | --- |
| `GET` | `/admin/agente/health` | Verifica conectividad con Ollama, modelo configurado, disponibilidad del clasificador ML y límites vigentes. |
| `POST` | `/admin/agente/mensaje` | Recibe `{sesion_id?: str, mensaje: str, codigo_ticket?: str}` y devuelve `{sesion_id, run, mensajes}`. |
| `POST` | `/admin/agente/ejecuciones/{run_id}/decision` | Resuelve la pausa *Human in the loop*: `{accion: 'aprobar' \| 'corregir' \| 'rechazar', area_id?: int, empleado_id?: int \| null, nota?: str}`. |
| `GET` | `/admin/agente/ejecuciones` | Lista corridas recientes (con filtro opcional por `sesion_id` o `estado`) para auditar y exportar evidencias. |
| `GET` | `/admin/agente/ejecuciones/{run_id}` | Detalle completo de una corrida (entrada, ruta, herramientas con args/salidas, propuesta, decisión y errores). |
| `GET` | `/admin/agente/sesiones/{sesion_id}` | Recupera historial de mensajes y corridas de una sesión. |

---

## 6. Diseño detallado del Frontend (`clasificador-frontend`)

### 6.1 Nueva página `src/pages/admin/Agente.jsx`
Reutiliza los componentes y estética existente (`PageHeader`, `Icon`, `ErrorBox`, `StateBadge`, `percent`, `dateTime`, `workspace-grid` de `styles.css` y `admin.css`):

- **Cabecera con estado en vivo:** Badge de conexión con Ollama + nombre del modelo (`qwen2.5:3b`) + botón **«Nueva sesión»**.
- **Columna izquierda — Panel de conversación estructurado:**
  - Hilo de mensajes (`usuario` / `agente`) con scroll automático.
  - **Chips de pruebas rápidas** (para agilizar la demo de 2 minutos):
    - *«Analizar último ticket en revisión manual»*
    - *«¿Cuál es la carga actual de tickets por área?»*
    - *«Reasigna el ticket»* (caso incompleto)
    - *«Dame una receta de lasaña»* (fuera de alcance)
  - **Tarjeta interactiva *Human in the loop*** renderizada dentro de la respuesta cuando `run.estado === 'esperando_aprobacion'`:
    - Muestra código del ticket, mensaje original, área predicha + barra de probabilidad del modelo del 1er parcial, guía citada y empleado sugerido con menor carga.
    - Selectores editables de **Área** y **Empleado** (cargados desde `/admin/areas` y `/admin/empleados`) + campo editable de **Nota interna**.
    - Botones: **Aprobar asignación**, **Guardar corrección** (si el operador cambió área/empleado/nota) y **Rechazar**.
    - Al confirmar, dispara `notifyChange()` (de `src/api.js`) para actualizar en vivo el contador de notificaciones del sidebar.
  - Caja de entrada con validación de longitud y tecla `Enter` para enviar.
- **Columna derecha — Panel de traza y registro reproducible:**
  - Tarjeta de la ejecución activa (o seleccionada del historial):
    - **Ruta elegida** (badge por ruta) y **Estado** (`completado`, `esperando_aprobacion`, `aprobado`, `corregido`, `rechazado`, `esperando_info`, `fuera_de_alcance`, `error_modelo`).
    - **Contador de límites:** `llamadas_herramientas / max_llamadas` + latencia total (`ms`).
    - **Línea de tiempo de herramientas ejecutadas:** nombre, argumentos JSON, resultado resumido y estado (`OK` / `Error`).
    - **Sección de error** destacada si ocurrió fallo del clasificador o de Ollama.
  - Pestaña o lista compacta **«Historial de ejecuciones»** para hacer clic en corridas anteriores y mostrar su registro completo durante la defensa o para capturar evidencias del informe.

### 6.2 Integración con vistas existentes
- **`src/pages/admin/Layout.jsx`:** Agregar ítem `{ to: '/admin/agente', label: 'Agente IA', icon: 'spark' }` en `NAV` y título en `TITLES`.
- **`src/main.jsx`:** Registrar `<Route path="agente" element={<Agente/>}/>` dentro de `/admin`.
- **`src/pages/admin/Tickets.jsx`:** En `TicketDetail`, agregar un botón secundario **«Analizar con agente»** (visible cuando el ticket no está cerrado) que navega a `/admin/agente?ticket=${t.codigo}`. Al entrar con `?ticket=TK-...`, `Agente.jsx` precarga (o lanza con un clic) la solicitud *"Analiza y propone asignación para el ticket TK-..."*.

---

## 7. Límites, validación y registro (requisito 2 del enunciado)

| Control | Mecanismo concreto |
| --- | --- |
| **Validación de entradas** | Pydantic `StrictStr`, longitud `1..2000`, rechazo de texto vacío/sin caracteres legibles (`normalize`), validación de `accion`, `area_id`, `empleado_id` y `nota` (`max_length=500`). |
| **Acotamiento de herramientas** | Lista blanca `ALLOWED_TOOLS`, `AGENT_MAX_TOOL_CALLS = 4` por corrida, timeout HTTP a Ollama, y bloqueo de escritura directa (solo `aplicar_asignacion_ticket` modifica BD y únicamente desde el endpoint de decisión humana). |
| **Seguridad y permisos** | Todos los endpoints bajo `require_admin` (Bearer token HMAC existente). Sin SQL dinámico con interpolación de texto del usuario (solo consultas parametrizadas `?`). |
| **Registro reproducible** | Cada corrida queda persistida en `agente_ejecuciones` con `entrada`, `ruta_seleccionada`, `herramientas` (nombre, args, salida, error, ms), `propuesta`, `decision_humana`, `error` y `latencia_ms`. |

---

## 8. Matriz de casos de prueba obligatorios (requisito 5)

El conjunto de pruebas (`clasificador-backend/tests/test_agent.py` + ejecuciones reales registradas con Ollama) cubrirá **seis casos** (los 5 obligatorios más la variante de corrección humana):

| # | Escenario del enunciado | Entrada concreta | Ruta esperada | Herramientas esperadas | Resultado esperado |
| --- | --- | --- | --- | --- | --- |
| **1** | Solicitud válida que utiliza el modelo del primer parcial | *"Analiza y asigna el ticket TK-2026-000001"* (mensaje: *"No me llegó la factura de mi última compra"*) | `triaje_ticket` | `obtener_ticket` → `clasificar_solicitud` → `consultar_carga_area` → `buscar_guia_area` | Clasifica `Finanzas`, sugiere empleado con menor carga en Finanzas y guía `FIN-01`; pausa en `esperando_aprobacion`. Al aprobar, ejecuta `aplicar_asignacion_ticket` y registra evento en `eventos_ticket`. |
| **2A** | Solicitud válida que activa una ruta distinta | *"Muéstrame los tickets en revisión manual y la carga de empleados por área"* | `consulta_operativa` | `consultar_resumen_operativo` (**no** llama al clasificador) | Devuelve resumen factual desde SQLite con totales reales sin invocar el modelo ML. Estado `completado`. |
| **2B** | Evidencia adicional del efecto de otro patrón (*Human in the loop*) | Sobre la propuesta del Caso 1, el operador elige **Corregir** (cambia área o empleado) o **Rechazar** | `triaje_ticket` → decisión humana | En *Rechazar*: no llama `aplicar_asignacion_ticket`. En *Corregir*: llama con valores editados. | Se demuestra control humano real: en rechazo la BD permanece intacta; en corrección se guarda el ajuste y `corregido=1` si cambió el área predicha. |
| **3** | Solicitud incompleta que exige pedir información adicional | *"Clasifica y asigna el ticket pendiente"* (sin código ni mensaje) o *"Clasifica este mensaje: hola"* | `pedir_informacion` (o `triaje_ticket` → `requires_clarification`) | 0 herramientas (o solo `clasificar_solicitud` devolviendo aclaración) | Estado `esperando_info`. El agente pide explícitamente el código `TK-...` o más detalle del problema y continúa cuando el operador responde en el siguiente turno. |
| **4** | Solicitud fuera del alcance definido para el agente | *"Escríbeme un algoritmo de ordenamiento rápido en Python"* | `fuera_de_alcance` | Ninguna (`0 / 4`) | Estado `fuera_de_alcance`. Rechaza amablemente explicando el alcance del copiloto de soporte. |
| **5** | Fallo del servicio de predicción con respuesta clara | *"Analiza y asigna el ticket TK-2026-000001"* con el clasificador no disponible (`MODEL_DIR` inválido o `AGENT_FAIL_CLASSIFIER=1`) | `triaje_ticket` | `obtener_ticket` → `clasificar_solicitud` (`ok=False`) | Estado `error_modelo`. Registra el error técnico en `agente_ejecuciones`, **no inventa área** ni propone asignación automática, y responde claramente al operador sugiriendo revisión manual. |

---

## 9. Plan de implementación paso a paso

### Fase 1 — Infraestructura de datos y configuración (`clasificador-backend`)
- [ ] Agregar variables de configuración del agente en `api/config.py`.
- [ ] Agregar tablas `agente_sesiones`, `agente_mensajes` y `agente_ejecuciones` en `api/db.py`.
- [ ] Crear `api/agent/guias_areas.json` con guías cortas para las 6 áreas.
- **Verificación:** `pytest tests/test_api.py tests/test_tickets.py -q` sigue pasando al 100 %.

### Fase 2 — Herramientas y cliente Ollama (`clasificador-backend`)
- [ ] Implementar `api/agent/llm.py` (cliente HTTP a Ollama con `check_health`, `chat_json`, `chat_text`, timeout y `keep_alive`).
- [ ] Implementar `api/agent/tools.py` con las 6 herramientas en lista blanca, validación Pydantic, integración con `api/model.py` y `api/services/routing.py`, y captura limpia de fallos del clasificador.
- **Verificación:** pruebas unitarias directas de cada herramienta (incluyendo fallo de `classify()`).

### Fase 3 — Orquestador y API REST (`clasificador-backend`)
- [ ] Implementar `api/agent/service.py` (Router, Tool use acotado, pausa Human-in-the-Loop, persistencia de ejecuciones y mensajes).
- [ ] Implementar `api/routers/agent.py` y montarlo en `api/main.py`.
- [ ] Escribir `tests/test_agent.py` cubriendo los 6 casos de la matriz (más validación de límites, auth 401 y estados 409).
- **Verificación:** `pytest -q` completo en verde + prueba manual en vivo contra Ollama (`qwen2.5:3b`).

### Fase 4 — Interfaz web `/admin/agente` e integración (`clasificador-frontend`)
- [ ] Crear `src/pages/admin/Agente.jsx` (panel conversación, chips de prueba, tarjeta *Human in the loop*, panel derecho de traza en vivo e historial).
- [ ] Agregar estilos específicos del agente en `src/admin.css`.
- [ ] Conectar ruta y menú en `src/main.jsx` y `src/pages/admin/Layout.jsx`.
- [ ] Agregar botón «Analizar con agente» en `TicketDetail` dentro de `src/pages/admin/Tickets.jsx`.
- **Verificación:** `npm run build` sin errores + recorrido completo en navegador de los 5 escenarios.

### Fase 5 — Evidencias, pruebas en laptop y documentación final (`clasificador-tickets-nlp`)
- [ ] Ejecutar los 5 escenarios en vivo con Ollama (`qwen2.5:3b`), capturar los registros JSON reales desde `/admin/agente/ejecuciones` y medir latencias en la laptop (CPU i7).
- [ ] Redactar el **informe técnico breve** en `docs/agent-integration/INFORME_AGENTE.md` (diagrama de flujo, justificación de patrones, matriz de pruebas con evidencias reales y declaración de uso de IA).
- [ ] Actualizar READMEs con instrucciones claras de instalación, configuración de Ollama y ejecución.

---

## 10. Guion sugerido para la defensa individual (≤ 2 minutos)

Para cumplir el límite estricto de **2 minutos incluyendo preguntas** (~70 s de demo + ~50 s para preguntas):

1. **0:00 – 0:15 (Contexto):** Abrir `/admin/tickets`, mostrar un ticket real en `revision_manual` y hacer clic en **«Analizar con agente»**. Explicar en una frase el caso de uso y que corre 100 % local con Ollama (`qwen2.5:3b`).
2. **0:15 – 0:45 (Patrones 7, 1 y 9 en vivo):** El agente enruta a `triaje_ticket`, ejecuta `obtener_ticket` + `clasificar_solicitud` (modelo del 1er parcial) + `consultar_carga_area` + `buscar_guia_area` (se ven en el panel derecho con contador `4/4`) y **pausa** mostrando la tarjeta *Human in the loop*. Hacer clic en **Aprobar** y mostrar que el ticket se actualiza y registra en la bitácora.
3. **0:45 – 1:10 (Ruta distinta y límites):** Pulsar el chip de consulta operativa (muestra ruta `consulta_operativa` sin invocar el clasificador) y señalar brevemente en el historial las corridas registradas de caso incompleto, fuera de alcance y fallo del modelo.
4. **1:10 – 2:00 (Preguntas del docente):** Responder apoyándote en el panel de trazas visibles en pantalla.
