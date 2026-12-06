# Proyecto final

## 1. Propósito y alcance

Cada estudiante desarrollará un agente de inteligencia artificial para la aplicación del primer parcial. El agente resolverá una tarea concreta del mismo dominio. La solución aprovechará el servicio de predicción existente.

## 2. Requisitos de implementación

- **Caso de uso.** Definir la tarea, la información de entrada y el resultado verificable que recibirá el usuario.
- **Integración.** Ofrecer acceso al agente desde la aplicación web. Exponer el servicio original como herramienta del agente y utilizar su resultado real de clasificación, regresión o agrupamiento en el flujo principal.
- **Decisión durante la ejecución.** Emplear un modelo de lenguaje para decidir, según la solicitud o el resultado de una herramienta, si corresponde pedir información, ejecutar una operación permitida o responder.
- **Límites y registro.** Validar las entradas y acotar las llamadas a herramientas. Registrar la ruta seleccionada, las herramientas ejecutadas, sus resultados y los errores para reproducir la demostración.

## 3. Patrones de diseño agéntico

Cada estudiante podrá elegir cualquiera de los nueve patrones estudiados. Implementará al menos dos en un mismo caso de uso. El informe justificará su elección e indicará dónde interviene cada patrón.

| Patrón estudiado | Comportamiento esperado |
| --- | --- |
| 1. *Tool use* | Solicita herramientas con argumentos definidos y utiliza sus resultados. |
| 2. *Planning* | Propone un plan de acciones y verifica su orden y viabilidad antes de ejecutarlo. |
| 3. ReAct | Alterna decisiones y acciones según los resultados observados. |
| 4. *Prompt chaining* | Encadena llamadas al modelo y usa la salida de una como entrada de la siguiente. |
| 5. *Plan-and-Execute* | Separa la elaboración del plan de su ejecución y lo ajusta cuando corresponde. |
| 6. CodeAct | Expresa acciones mediante código y las ejecuta en un entorno aislado. |
| 7. *Router* y especialistas | Dirige la solicitud hacia un flujo especializado según su intención. |
| 8. Paralelización | Ejecuta tareas independientes de forma concurrente y combina sus resultados. |
| 9. *Human in the loop* | Pausa una acción para que una persona la apruebe, corrija o rechace. |

## 4. Ejemplo orientativo con RAG

Una mesa de ayuda utiliza generación aumentada por recuperación (RAG). Un usuario informa que el laboratorio perdió la conexión a internet. El agente clasifica la incidencia y recomienda un procedimiento documentado.

- ***Router* y especialistas.** El agente deriva la incidencia a atención técnica y consulta el clasificador del primer parcial. Si recibe una pregunta general, envía el texto directamente al flujo documental.
- ***Prompt chaining.*** Una primera llamada al modelo formula la consulta con la categoría devuelta o la pregunta recibida. El sistema recupera fragmentos del manual. Una segunda llamada redacta la recomendación y cita la sección consultada.

```mermaid
flowchart TD
    S["Solicitud del usuario"]

    subgraph P7["Patrón 7 · Enrutamiento y especialistas"]
        I["Identificar la intención"]
        AT["Atención técnica\nConsulta el clasificador del primer parcial"]
        CD["Consulta documental\nTrabaja con la pregunta del usuario"]
        I -->|Incidencia| AT
        I -->|Pregunta general| CD
    end

    subgraph P4["Patrón 4 · Encadenamiento"]
        L1["Primera llamada al modelo\nFormula la consulta de búsqueda"]
        RD["Recuperación documental\nObtiene fragmentos del manual"]
        L2["Segunda llamada al modelo\nRedacta la respuesta y cita la sección"]
        L1 --> RD --> L2
    end

    S --> I
    AT -->|Categoría y descripción| L1
    CD -->|Pregunta| L1
```

Figura 1. Flujo del agente para la mesa de ayuda

En este ejemplo, el clasificador asigna la categoría «Redes». El agente recomienda comprobar si la incidencia afecta a otros equipos. La respuesta cita la sección «Pérdida de conectividad» del manual técnico.

## 5. Pruebas y evidencias

Cada estudiante documentará al menos cinco casos reproducibles. Cada caso incluirá entrada, resultado esperado, resultado observado y registro de ejecución. El conjunto de pruebas cubrirá los siguientes escenarios.

- Solicitud válida que utiliza el modelo del primer parcial.
- Solicitud válida que activa una ruta distinta o evidencia el efecto de otro patrón.
- Solicitud incompleta que exige pedir información adicional.
- Solicitud fuera del alcance definido para el agente.
- Fallo del servicio de predicción con una respuesta clara para el usuario.

## 6. Entrega y defensa

- **Repositorio individual.** Identificar la versión del proyecto base e incluir el código del agente, el historial de autoría y las instrucciones de instalación, configuración y ejecución.
- **Informe técnico breve.** Incluir un diagrama del flujo, la justificación de los patrones y la matriz de pruebas. Declarar el uso de asistentes de inteligencia artificial durante el desarrollo, si corresponde.
- **Defensa individual.** Cada estudiante demostrará su caso de uso y explicará cómo intervienen los patrones elegidos. El docente formulará preguntas. La defensa completa, incluidas las preguntas, durará como máximo dos minutos.
