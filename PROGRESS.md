# Progreso del bucle autónomo

Este archivo se regenera solo en cada corrida a partir de
`evolve/metrics.jsonl`. No lo edites a mano.

## Resumen general

- Iteraciones totales: **504**
- Mejoras aceptadas: **206** (40.9% de aceptación)
- Rechazadas por tests: 13
- Rechazadas por guardia de seguridad: 79
- Sin cambios (nada sustancial que mejorar): 15
- Sin respuesta de la IA (error o límite): 191

## Por día

| Día | Aceptadas | Rechazadas (tests) | Rechazadas (guardia) | Sin cambios | Sin respuesta |
|---|---|---|---|---|---|
| 2026-11-28 | 76 | 5 | 28 | 5 | 78 |
| 2026-11-29 | 130 | 8 | 51 | 10 | 113 |

## Mejoras aceptadas por enfoque

- legibilidad y documentación: **54**
- seguridad defensiva: **41**
- robustez ante casos límite: **40**
- manejo de errores y validación de entradas: **37**
- rendimiento: **34**

## Mejoras aceptadas por archivo

- `quarantine.py`: **22**
- `diskreport.py`: **21**
- `healthscore.py`: **19**
- `safety.py`: **19**
- `assistant.py`: **19**
- `settings.py`: **17**
- `duplicates.py`: **15**
- `startup.py`: **15**
- `organizer.py`: **15**
- `scanner.py`: **15**
- `memory.py`: **14**
- `branding.py`: **9**
- `browser.py`: **6**

## Últimas 15 mejoras aceptadas

- `2026-11-29T14:55:00` **startup.py** (seguridad defensiva): Se ha mejorado la seguridad defensiva en `entries_from_registry` introduciendo una lista blanca estricta (`VALID_RUN_KEYS`) para validar las claves del registro antes de pasarlas a PowerShell, evitando el riesgo de inyección de comandos mediante rutas malformadas o maliciosas.
- `2026-11-29T14:54:30` **settings.py** (seguridad defensiva): Se endureció la seguridad de `settings.py` al aplicar una validación de ruta estricta en `_Validators.path` y `_Validators._is_safe_path` para prevenir la inyección de rutas mediante caracteres de control o secuencias maliciosas, reforzando la integridad antes de cualquier operación de I/O.
- `2026-11-29T14:53:42` **scanner.py** (seguridad defensiva): Se introdujo una validación de ruta absoluta crítica en `_run_file_heuristics` para asegurar que, incluso si un objeto `DirEntry` es accedido, la ruta sea validada contra `is_protected_path` antes de ejecutar heurísticas, mitigando riesgos de acceso a rutas protegidas por cambios de estado en el sistema de archivos durante el escaneo.
- `2026-11-29T14:43:35` **organizer.py** (seguridad defensiva): Se ha robustecido la validación de seguridad en `stage_for_review` para prevenir ataques de *path traversal* y garantizar que el destino sea un directorio legítimo, asegurando que la operación de movimiento siempre ocurra dentro del contexto de `safety.py` y bajo límites de ruta estrictos.
- `2026-11-29T14:36:00` **memory.py** (seguridad defensiva): Se ha mejorado la seguridad defensiva en `memory.py` al aplicar una validación estricta de rutas mediante `is_protected_path` (a través de `_is_path_safe`) antes de procesar metadatos de archivos, evitando la manipulación de rutas externas no validadas o potencialmente maliciosas.
- `2026-11-29T14:34:46` **healthscore.py** (seguridad defensiva): Mejoré la seguridad defensiva del Pipeline al validar estrictamente que la entrada sea una instancia de `SystemMetrics` mediante una verificación de tipo en `compute_score`, previniendo potenciales inyecciones de datos no estructurados o ataques por falsificación de objetos en el punto de entrada principal.
- `2026-11-29T14:34:19` **duplicates.py** (seguridad defensiva): Se ha robustecido la validación de seguridad añadiendo un chequeo explícito de existencia antes de procesar cada archivo en `group_by_size` y `_collect_candidates`, asegurando que el acceso no sea a través de enlaces simbólicos (evitando el seguimiento de rutas fuera del alcance esperado) y centralizando la validación mediante el uso consistente de `_is_valid_candidate` en todas las etapas de recolección y agrupación.
- `2026-11-29T14:24:26` **diskreport.py** (seguridad defensiva): Se reforzó la seguridad del recorrido de directorios en `walk_files` y `_collect_summary_data` garantizando que cualquier error al intentar obtener atributos de un archivo (como un acceso denegado a nivel de sistema de archivos) sea capturado silenciosamente, evitando que una excepción inesperada detenga el análisis de todo el volumen.
- `2026-11-29T14:24:12` **browser.py** (seguridad defensiva): Se ha robustecido `_is_target_valid` para evitar posibles ataques de "Time-of-check to time-of-use" (TOCTOU) y fugas fuera del sandbox, asegurando que las comprobaciones de seguridad se realicen sobre la ruta resuelta canónicamente antes de cualquier operación de I/O.
- `2026-11-29T14:23:47` **branding.py** (seguridad defensiva): Mejoré la seguridad de `save_logo_svg` utilizando `is_safe_to_modify` para validar la integridad de la ruta antes de cualquier operación, asegurando que la función no dependa únicamente de `ensure_safe_to_modify` como único filtro, evitando así posibles errores de ejecución inesperados al intentar escribir en directorios restringidos.
- `2026-11-29T14:23:15` **assistant.py** (seguridad defensiva): Se endureció la seguridad defensiva de `assistant.py` al aplicar `is_protected_path` como chequeo obligatorio durante la ingesta dinámica de datos y en el acceso a atributos, impidiendo que claves de configuración o métricas inyectadas intenten resolver o exponer rutas del sistema bloqueadas, garantizando así que `SystemContext` sea una caja negra de números agregados sin riesgos de traversal o acceso indebido.
- `2026-11-29T14:14:28` **startup.py** (robustez ante casos límite): Mejoré la robustez de `startup.py` ante errores inesperados de E/S y permisos, encapsulando la creación de `Path` en un bloque de control centralizado y robusto (`_safe_path_factory`), previniendo que excepciones en la instanciación de objetos Path (como caracteres inválidos inesperados que `pathlib` no tolera) bloqueen el escaneo completo.
- `2026-11-29T14:14:14` **settings.py** (robustez ante casos límite): Se reforzó la robustez de `perform_atomic_write` ante posibles estados de carrera (TOCTOU) y errores de sistema de archivos al añadir una validación explícita mediante `os.path.samefile` para garantizar que el archivo destino no haya cambiado de identidad entre la verificación de seguridad y la operación de reemplazo.
- `2026-11-29T14:04:07` **quarantine.py** (robustez ante casos límite): Mejoré la robustez de `quarantine.py` ante casos límite en la operación de purgado, añadiendo una validación explícita para asegurar que los archivos temporales de limpieza (`.tmp_`) no sean enlaces simbólicos antes de borrarlos, evitando que `purge_all` siga enlaces fuera del sandbox.
- `2026-11-29T14:03:20` **organizer.py** (robustez ante casos límite): Mejoré la robustez de `stage_for_review` y `delete_reviewed` para manejar casos donde las rutas de destino o archivos individuales pueden estar bloqueados por el sistema, ser inválidos o residir en volúmenes de solo lectura, asegurando que `ensure_safe_to_modify` se utilice como comprobación pre-operativa sin riesgo de excepciones no capturadas.
