# Cierre de la entrega

La entrega usa un monorepositorio: NLP en la raíz, `backend/` y `frontend/`. La etiqueta `entrega-final` debe identificar el commit evaluado de `main`.

## Documentos y presentación

- [Informe técnico](INFORME_TECNICO.md): problema, dataset, NLP, comparación, arquitectura, límites y declaración de asistencia de IA.
- [Contribuciones](../CONTRIBUCIONES.md): nombres registrados en Git, aportes y enlaces a commits y PR reales.
- [Comparación detallada](COMPARACION_MODELOS.md): métricas por clase y matrices de confusión.
- Diapositivas en [PDF](PRESENTACION.pdf) y [HTML interactivo](PRESENTACION.html): presentación sin conexión; en HTML se navega con flechas.

## Etiquetar la versión entregada

Después del ensayo completo, desde la raíz del repositorio y sin cambios pendientes:

```bash
git fetch origin
git tag -a entrega-final -m "Entrega final: clasificador de solicitudes de clientes" origin/main
git push origin refs/tags/entrega-final
```

No usar `--force` para mover una etiqueta publicada. Si ya existe, verificar con el equipo y el docente a qué versión debe corresponder.

## Comprobación para la defensa

Clonar el repositorio desde `entrega-final` y seguir el [README](../README.md) para instalar dependencias, generar los artefactos y levantar API y frontend. Ensayar soporte, autenticación, tickets, agente, laboratorio y métricas. Cada integrante debe preparar la explicación de sus commits y una modificación pequeña en vivo.

La consigna establece presentación el 3 de noviembre y último commit evaluable antes de las 23:59 del día anterior. Para 2026 corresponde al 2 de noviembre, 23:59. El tag identifica la versión acordada; no vuelve evaluable un commit fuera del plazo.
