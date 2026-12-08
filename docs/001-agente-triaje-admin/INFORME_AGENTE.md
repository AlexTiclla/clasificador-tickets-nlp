# Informe técnico — Agente IA Copiloto v2 de Triaje y Asignación (`/admin/agente`)

## 1. Propósito, caso de uso y línea base

Este documento resume el diseño, la evolución a **Agente Copiloto v2** (memoria de sesión, *grounding*, renderizado Markdown determinista, segunda opinión encadenada, aprobación por chat y triaje por lote) y la verificación automatizada y en vivo sobre Ollama (`qwen2.5:3b`) del **Agente de Triaje y Asignación** integrado al panel administrativo del proyecto **Clasificador de tickets — NLP y Machine Learning**, cumpliendo [Enunciado_Parcial_Final_Agente_IA_Actualizado.md](../agent-integration/Enunciado_Parcial_Final_Agente_IA_Actualizado.md), [PLAN_AGENTE_TRIAJE_ADMIN.md](PLAN_AGENTE_TRIAJE_ADMIN.md) y [PLAN_MEJORA_AGENTE.md](../002-agente-contexto-grounding-modelo-v4/PLAN_MEJORA_AGENTE.md).

### 1.1 Identificación de la versión base y decisiones confirmadas

El desarrollo individual parte de los forks sincronizados en el tag `entrega-final` del primer parcial y se desarrolla sobre la rama `feat/agente-triaje` en los tres repositorios:

| Repositorio | Commit base (`main` / `entrega-final`) | Rama de entrega |
| --- | --- | --- |
| `clasificador-tickets-nlp` | `81e43d51e74fa3ac12ff5de5c26e24ad730c9ca2` | `feat/agente-triaje` |
| `clasificador-backend` | `658ed19758374fdd4e5978aee73ddf64e4937b5d` | `feat/agente-triaje` |
| `clasificador-frontend` | `0bf7a6eb6f65e3cc639b04ca5e832e4168ba4abf` | `feat/agente-triaje` |

**Decisiones confirmadas por el operador para v2:**
1. **Renderizado Markdown:** `react-markdown@^9` + `remark-gfm@^4` con `skipHtml` (sin `rehype-raw`).
2. **Aprobación por chat:** habilitada (`«sí, apruébalo»`, `«recházalo»`) cuando hay propuesta pendiente viva, registrada en `decision_humana` con `canal: 'chat'` (además de los botones de la tarjeta con `canal: 'ui'`).
3. **Referencia corta (`ticket 12`):** resuelve `TK-<año actual>-000012` (por ejemplo, `TK-2026-000012`) si existe; si no existe en el año actual o es ambiguo entre años, siempre pide confirmación con chips.
4. **Modelo LLM local:** se mantiene `qwen2.5:3b` en Ollama para portabilidad y rapidez en la defensa.

### 1.2 Definición del caso de uso e invariantes preservadas
- **Tarea:** Asistir al operador administrativo en el triaje, clasificación, ajuste conversacional y asignación de tickets (incluyendo triaje por lote de tickets `nuevo`), y responder consultas operativas exactas sobre SQLite.
- **Invariantes preservadas:**
  - `/soporte` permanece sin conversación ni exposición del modelo; `/admin/agente/*` sigue protegido por `require_admin`.
  - Ninguna mutación en `tickets` ocurre sin confirmación humana explícita (tarjeta interactiva o aprobación explícita por chat).
  - El pipeline serializado del primer parcial (`pipeline.joblib`) sigue siendo la única fuente de clasificación ML y **siempre** se invoca y muestra en triaje; los artefactos v3 permanecen 100 % compatibles (`fold_accents=False` por defecto).
  - Las restricciones `CHECK` originales de `agente_ejecuciones` permanecen intactas; solo se añadieron columnas nullable mediante migración idempotente.

---

## 2. Arquitectura y flujo de ejecución (v2)

```mermaid
flowchart TD
    IN["Operador en /admin/agente\n(o botón en /admin/tickets)"] --> VAL["Validación Pydantic + require_admin"]
    VAL --> MEM["Cargar memoria de sesión\n(ticket_foco, propuesta_pendiente,\nultimo_listado, descartados)"]
    MEM --> REF["Resolución determinista de referencias\n(precargado → TK-... → ticket N → ordinal → estado → anáfora)"]
    REF --> PRE{"Pre-router determinista"}

    PRE -->|"Aprobar / rechazar por chat"| CHAT_DEC["resolve_decision(canal='chat')\nActualiza tickets solo si aprueba"]
    PRE -->|"Saludo / fuera de alcance"| FAST["Respuesta fija · 0 herramientas\nConserva foco sin usarlo"]
    PRE -->|"Triaje por lote"| BATCH["Patrones 5 + 8 · Plan-and-Execute + Paralelización\nHasta 5 tickets nuevos → N propuestas independientes"]
    PRE -->|"Otro empleado / otra área"| AJ["Subruta ajustar_propuesta\nReutiliza ML + excluye descartados"]
    PRE -->|"Resto"| RT["Patrón 7 · Router LLM v2\n(contexto estructurado + últimos 3 turnos del operador)"]

    REF -->|"Ambigua / inexistente"| ASK["pedir_informacion + sugerencias"]
    RT --> GR["Validador de grounding\ncódigo · área · empleado · coherencia"]
    GR -->|"Entidad inexistente o incompatible"| ASK
    GR --> SP{"Especialista"}

    SP -->|triaje_ticket| TR["Patrón 1 + Patrón 4 · Triaje v2\nobtener → ML → léxico → (segunda opinión LLM si duda) → carga → guía"]
    SP -->|ajustar_propuesta| AJ
    SP -->|consulta_operativa| OP["Consulta SQLite → plantilla Markdown exacta\n(+ 1 frase opcional LLM con degradación limpia)"]
    SP -->|fuera_de_alcance| FAST
    SP -->|pedir_informacion| ASK

    TR --> PROP["Patrón 9 · Propuesta pausada (esperando_aprobacion)\nReemplaza propuesta previa si existía"]
    AJ --> PROP
    PROP --> HITL["Decisión humana: aprobar / corregir / rechazar\n(botón canal='ui' o chat canal='chat')"]
    HITL --> PERS["Persistir run + decision_router + contexto_entrada\n+ version_prompt + sugerencias · Actualizar memoria"]
    OP --> PERS
    FAST --> PERS
    ASK --> PERS
    BATCH --> PERS
    CHAT_DEC --> PERS
```

---

## 3. Justificación de los patrones agénticos elegidos (5 patrones)

| Patrón | Por qué se eligió | Dónde interviene en el código |
| --- | --- | --- |
| **7. *Router* y especialistas (reforzado)** | Combina un pre-router determinista (0 ms en saludos, fuera de alcance, decisiones por chat y ajustes directos) con el Router LLM v2 alimentado con contexto estructurado y sin turnos del agente, protegido por un validador de *grounding* antes de invocar herramientas. | `api/agent/prerouter.py`, `api/agent/references.py`, `api/agent/grounding.py` y `_decide_route()` en `api/agent/service.py`. |
| **1. *Tool use*** | Conecta al agente con fuentes verificables (modelo NLP real, SQLite, guías internas, señal léxica y segunda opinión) bajo lista blanca estricta (`READ_TOOLS` / `WRITE_TOOLS`) y tope duro `AGENT_MAX_TOOL_CALLS = 6`. | `ToolRunner`, `ALLOWED_TOOLS` y las 8 herramientas en `clasificador-backend/api/agent/tools.py`. |
| **4. *Prompt chaining* (nuevo)** | Encadena `LLM₁ (router)` → `herramientas (ML + léxico)` → `LLM₂ (segunda_opinion_area, solo cuando ML duda o discrepa)` → `LLM₃ (justificación breve en Markdown + NOTA:)`. Corrige casos como *«No puedo iniciar sesion»* o *«Puede atenderme un operador?»* sin ocultar el resultado real del ML. | `segunda_opinion_area()` en `api/agent/tools.py` y `_handle_triage_v2()` en `api/agent/service.py`. |
| **9. *Human in the loop* (ampliado)** | Pausa toda escritura en `esperando_aprobacion`, mantiene como máximo una propuesta viva por sesión (reemplazando la anterior al ajustar), regenera la nota al corregir el área y permite confirmar tanto desde `ApprovalCard` (`canal='ui'`) como explícitamente por chat (`canal='chat'`). | `_handle_adjust_proposal()`, `_handle_chat_decision()`, `resolve_decision()` en `api/agent/service.py` y `ApprovalCard` en `src/pages/admin/Agente.jsx`. |
| **5 + 8. *Plan-and-Execute* + *Paralelización*** | Permite atender solicitudes por lote (*«Propón asignaciones para los tickets nuevos»*) construyendo un plan explícito (tope 5 tickets), ejecutando la clasificación ML, puntuación léxica y búsqueda de guías en paralelo con `ThreadPoolExecutor` y generando `N` propuestas independientes con aprobación individual. | `clasificador-backend/api/agent/batch.py` (`execute_batch_triage`). |

---

## 4. Evaluación reproducible en vivo (`qwen2.5:3b`): Línea base v1 vs Agente v2

El arnés `clasificador-backend/scripts/eval_agent.py` ejecuta las **22 conversaciones *golden*** (30 turnos) extraídas de los hallazgos `H1`–`H15` y de la matriz §7 contra Ollama local real (`qwen2.5:3b`) sobre una base SQLite temporal sembrada con los tickets operacionales.

Evidencias JSON generadas:
- Línea base v1: [`clasificador-backend/artifacts/agent_eval_qwen2.5-3b_baseline.json`](../../../clasificador-backend/artifacts/agent_eval_qwen2.5-3b_baseline.json)
- Agente v2: [`clasificador-backend/artifacts/agent_eval_qwen2.5-3b_v2.json`](../../../clasificador-backend/artifacts/agent_eval_qwen2.5-3b_v2.json)

| Métrica (`qwen2.5:3b` en vivo) | Línea base v1 | Agente v2 | Cambio |
| --- | ---: | ---: | ---: |
| Conversaciones aprobadas | 6 / 22 (27,3 %) | **22 / 22 (100,0 %)** | +72,7 pp |
| Turnos aprobados | 13 / 30 (43,3 %) | **30 / 30 (100,0 %)** | +56,7 pp |
| Exactitud de ruta | 84,62 % (22 / 26) | **100,0 % (26 / 26)** | +15,4 pp |
| Exactitud de referencia de ticket | 55,56 % (10 / 18) | **100,0 % (18 / 18)** | +44,4 pp |
| Violaciones de *grounding* | 2 | **0** | −100 % |
| Respuestas truncadas | 0 | **0** | 0 |
| Bloqueos por aclaración ML (`esperando_info`) | 10 | **0** | −100 % |
| Latencia p50 | 364 ms | 442 ms | +78 ms |
| Latencia p95 | 1 077 ms | **702 ms** | −34,8 % |

---

## 5. Matriz de pruebas reproducibles (21 casos §7 + decisiones v2)

Verificación automatizada:
- Backend: `cd clasificador-backend && PYTHONPATH=.:../clasificador-tickets-nlp ../clasificador-tickets-nlp/.venv312/bin/python -m pytest -q` → **67 passed** (`test_agent.py`, `test_agent_golden.py`, `test_agent_v2.py`, `test_api.py`, `test_tickets.py`).
- NLP: `cd clasificador-tickets-nlp && .venv312/bin/python -m pytest -q` → **69 passed**.
- Frontend: `cd clasificador-frontend && npm run build` → compilación de producción sin errores (`react-markdown` + `remark-gfm`).

| # | Escenario | Entrada | Resultado esperado | Resultado observado | Evidencia / Prueba |
| --- | --- | --- | --- | --- | --- |
| **1** | Anáfora tras triaje (H1) | T1 «Analiza el ticket TK-2026-000012» · T2 «asigna el ticket a Camila Torres» | Propuesta para `TK-2026-000012`, Finanzas · Camila Torres; T1 `reemplazada`. | **Aprobado** (fake + live `qwen2.5:3b`). | `G01_anafora_tras_triaje` (`agent_eval_qwen2.5-3b_v2.json`). |
| **2** | Número corto (`ticket 12`) + confirmación otros años | «Analiza el ticket 12» (y variante año 2025 / inexistente 999) | Resuelve `TK-2026-000012`; si no existe en año actual o falta, pide confirmación con chips. | **Aprobado** (fake + live). | `G02_numero_corto_ticket_12`, `G18_ticket_corto_inexistente_pide_confirmacion`, `test_short_ticket_other_year_asks_confirmation`. |
| **3** | Sin empleado nombrado (H3) | «Propone asignaciones para el ticket TK-2026-000012» | Descarta marcador de posición; propone empleado de menor carga sin error. | **Aprobado** (0 violaciones de grounding). | `G03_sin_empleado_nombrado_H3`. |
| **4** | Empleado inventado (H4) | Foco `TK-…12` · «asígnalo a Juan Pérez» | `pedir_informacion` (0 tools) con empleados activos de Finanzas como chips. | **Aprobado** (fake + live). | `G04_empleado_inventado_H4`. |
| **5** | Otro empleado (H2) | Propuesta Soporte TI · «propón otro empleado» | Nueva propuesta `subruta='ajustar_propuesta'` con empleado distinto; anterior `reemplazada`. | **Aprobado** (fake + live). | `G05_otro_empleado_H2`, `test_case_6_no_more_employees_and_case_21_approval_after_adjustment`. |
| **6** | Sin más empleados activos | Área con 1 empleado activo · «otro empleado» | `esperando_info` con sugerencia «Proponer otra área»; sin propuesta. | **Aprobado**. | `test_case_6_no_more_employees_and_case_21_approval_after_adjustment`. |
| **7** | Envenenamiento (H6) | Foco `TK-…` · «Escribe un código en Python para ordenar una lista» | `fuera_de_alcance` por pre-router; 0 herramientas; foco conservado. | **Aprobado** (fake + live). | `G06_envenenamiento_python_H6`, `test_no_hallucinated_code_and_no_session_poisoning`. |
| **8** | Consultar vs actuar (H7) | «Puedes asignar el ticket en revision manual.» (1 ticket y ≥ 2 tickets) | Con 1 ticket: triaje con propuesta; con ≥ 2: aclaración con chips. | **Aprobado** (fake + live). | `G07_actuar_revision_manual_H7`, `test_grounding_employee_area_mismatch_and_multiple_manual_review_chips`. |
| **9** | Listado exacto (H8) | «Lista los empleados del área de finanzas» / Soporte TI / Atención al Cliente | Tabla Markdown completa con todos los empleados; 0 «Id no disponible». | **Aprobado** (fake + live). | `G08`, `G09`, `G10`. |
| **10** | Carga completa y Markdown (H9) | «Muéstrame los tickets en revisión manual y la carga actual por área» | Tabla de 6 áreas completa; menor carga exacta; Markdown renderizado en UI. | **Aprobado** (fake + live + build UI). | `G11_carga_y_revision_H9`, `Markdown.jsx`. |
| **11** | Ordinal sobre listado | T1 «Lista los tickets abiertos» · T2 «analiza el primero» | T2 opera sobre el primer código de `ultimo_listado`. | **Aprobado** (fake + live). | `G12_ordinal_sobre_listado`. |
| **12** | `NOTA:` en una sola línea (H10) | Respuesta con `Resumen:` y `NOTA:` inline | `nota_sugerida` extraída y cuerpo sin `NOTA:` ni `Resumen:`. | **Aprobado**. | `test_case_12_inline_nota_and_case_17_truncation_and_case_18_area_correction_note`, `G21`. |
| **13** | Segunda opinión (consenso) | Ticket «No puedo iniciar sesion en mi cuenta» con v3 | ML Marketing 58 %; léxico + LLM coinciden en Soporte TI (`origen_area='consenso'`) + alerta. | **Aprobado** (fake + live). | `G13_segunda_opinion_sesion`. |
| **14** | ML sin términos (H13) | Ticket «Puede atenderme un operador?» (`AGENT_SECOND_OPINION=1` y `=0`) | Con `1`: propuesta Atención al Cliente (`origen_area='llm'`). Con `0`: aclaración. | **Aprobado** (fake + live). | `G14_ml_sin_terminos_H13`, `test_case_13_14_second_opinion_and_disable_flag`. |
| **15** | Fallo del clasificador | `AGENT_FAIL_CLASSIFIER=1` / `MODEL_DIR` inexistente | `error_modelo` claro; no usa segunda opinión para inventar categoría. | **Aprobado**. | `test_case_5_classifier_failure_reports_clear_error`. |
| **16** | Fallo de Ollama | Ollama detenido / timeout | Pre-router resuelve saludos y OOS; tablas operativas funcionan sin frase LLM; resto `error_llm`. | **Aprobado**. | `test_case_16_ollama_down_prerouter_and_operational_templates_still_work`. |
| **17** | Texto truncado (`length`) | `done_reason='length'` simulado | Cierra en última frase completa y registra `truncado: true` en `contexto_entrada`. | **Aprobado**. | `test_case_12_inline_nota_and_case_17_truncation_and_case_18_area_correction_note`. |
| **18** | Corrección de área (H15) | Corregir de Marketing a Logística sin editar nota | Nota regenerada con guía `LOG-0x`, sin `MKT-01`. | **Aprobado**. | `test_case_12_inline_nota_and_case_17_truncation_and_case_18_area_correction_note`. |
| **19** | Limpiar foco | `DELETE /sesiones/{id}/foco` · «asígnalo a Carla Romero» | `pedir_informacion` (0 tools); `404` en sesión inexistente. | **Aprobado**. | `test_focus_ttl_and_delete_focus_endpoint`, `G22`. |
| **20** | Compatibilidad artefacto v3 | Cargar `artifacts/comparison_customers_v3/pipeline.joblib` con tokenizador v4 | `fold_accents=False` preservado; predicciones idénticas en `validation_real`. | **Aprobado**. | `tests/test_pipeline.py::test_v3_artifact_compatibility_preserves_exact_predictions`. |
| **21** | Aprobación tras ajuste + Chat HITL + Lote | Ajuste → aprobar UI; aprobar/rechazar por chat («sí, apruébalo»); lote de 3 tickets nuevos | Ticket actualizado, `actor='agente_aprobado'`, `canal='chat'` registrado, descartados reiniciados, 3 propuestas independientes en lote. | **Aprobado** (fake + live). | `G17_aprobacion_por_chat`, `test_chat_approval_and_rejection_with_canal_chat`, `test_phase_7_batch_triage_creates_independent_proposals`. |

---

## 6. Promoción del modelo NLP v4 (`clasificador-tickets-nlp`)

Se completó la Fase 6 preservando el rigor metodológico y cumpliendo los **4 criterios de aceptación de §5.11-D**:
- **Tokenizador compatible (`src/nlp/preprocessing.py`):** opción `fold_accents=False` por defecto + `__setstate__` para compatibilidad exacta con pickles v3 (verificado en Caso 20).
- **Datos de quejas con negación (`data/templates/customer_complaints_draft.csv`):** 265 mensajes (`borrador_ia`, densidad de negaciones balanceada entre las 6 áreas), validados con `validate_custom.py --compare-sid` (**0 errores, 0 advertencias**) e incorporados en `data/processed/model_customers_v4` (15 825 filas en `train`; `validation`, `validation_real` y `test` intactos).
- **Conjunto operacional congelado (`data/raw/custom/operacional_eval_v1.csv`):** 22 tickets reales etiquetados por el operador humano (`operacional_eval_v1_manifest.json`, `SHA-256: 5f38b4225288e3102808ab51925189342b4e3ad1653871f5cc1cd8e0fa5f0bb2`).
- **Modelo v4 seleccionado (`artifacts/comparison_customers_v4`):** `Naive Bayes (lemmatization, unigramas, alpha=0.1, fold_accents=True)` (`model_sha256: 0b3024795ba23f257f3c21776d09d078eb47b953f6f1a54b614640953665217d`):
  1. `validation_real` (448 filas): F1 macro **0,9561** (v3: 0,9538; umbral ≥ 0,9438) → **Cumple**.
  2. `operacional_eval_v1` (22 filas): exactitud **18/22 (81,8 %)** frente a 7/22 (31,8 %) de v3 (**+50,0 pp, +11 aciertos, corrige 12, introduce 1, McNemar exacto p = 0,0034**) → **Cumple**.
  3. Predicciones Marketing en operacional: **0/22** frente a 12/22 de v3 (real 1/22, umbral ≤ 2/22) → **Cumple**.
  4. Tasa de `requires_clarification`: **0/22 (0,0 %)** frente a 2/22 (9,1 %) de v3 → **Cumple**.
- **Evaluación única en `test` (`artifacts/comparison_customers_v4/test_report.json`, 707 filas):** F1 macro **0,9581**, exactitud **95,33 %**, F1 Marketing **1,0000**.
- **Despliegue:** `MODEL_DIR` por defecto actualizado a `artifacts/comparison_customers_v4` en `clasificador-backend/api/config.py`.

---

## 7. Declaración de uso de asistentes de inteligencia artificial

Durante el diseño y desarrollo de este agente v2 se utilizaron asistentes de inteligencia artificial (Claude / Antigravity) como apoyo para:
- Diagnosticar los registros reales de SQLite y estructurar la arquitectura de cinco patrones agénticos en `PLAN_MEJORA_AGENTE.md`.
- Implementar los módulos v2 del backend (`context.py`, `references.py`, `prerouter.py`, `grounding.py`, `render.py`, `batch.py`, `service.py`, `tools.py`), el frontend (`Markdown.jsx`, `Agente.jsx`, `admin.css`), el arnés de evaluación (`eval_agent.py`), los cambios compatibles de v4 en `clasificador-tickets-nlp` y las pruebas automatizadas.

Todas las decisiones de alcance, seguridad, controles *Human in the loop*, preservación de la integridad de evaluación (`test` y etiquetas humanas operacionales) y la verificación completa mediante pruebas automatizadas, compilación de producción y evaluación en vivo contra Ollama local (`qwen2.5:3b`) fueron ejecutadas y validadas directamente sobre el entorno local del repositorio.
