# NOTES.md

> Nota: se usó asistencia de IA (Claude Code) durante todo el trabajo. Los transcripts del chat están disponibles si los necesitas.

## Qué hice y por qué

### 1. Rendimiento — eliminación de consultas N+1

El prototipo original cargaba cada objeto relacionado en un bucle de Python, generando una consulta SQL por fila. Con 100k posts eso se vuelve insostenible en tiempo de ejecución.

- Añadí `select_related("author")` en todos los endpoints de listado de posts: el JOIN del autor queda en la consulta principal.
- Añadí `prefetch_related(Prefetch("tags", queryset=Tag.objects.only(...)))`: trae solo las columnas de etiquetas que expone la API, en una sola consulta `WHERE post_id IN (...)`.
- Apliqué `.only("id", "title", "view_count", "created_at", "author__*")` al queryset de listados: excluye `body`, `is_published` y `updated_at` del `SELECT`. Solo el campo `body` puede sumar ~600 caracteres × 90k filas ≈ 54 MB de datos leídos y descartados en cada listado.
- Reemplacé la iteración de objetos `post.comments.order_by(...)` por una única consulta `.values(...)`: evita instanciar modelos de Django por cada comentario.
- Reemplacé el bucle `Tag.objects.get(slug=...)` por `Tag.objects.filter(slug__in=...)` + `post.tags.set(...)`: una consulta en lugar de N.
- Reemplacé `user.posts.count()` + `user.comments.count()` (dos consultas extra por petición de usuario) por anotaciones `Count` en el mismo queryset.
- Usé `F("view_count") + 1` con `save(update_fields=["view_count"])` para incrementar visitas de forma atómica y evitar condiciones de carrera read-modify-write.
- Configuré `CONN_MAX_AGE=60` en la base de datos: reutiliza la conexión a PostgreSQL entre peticiones en lugar de abrir y cerrar una por request.

### 2. Rendimiento — índices en base de datos

Sin índices, cada consulta que filtra u ordena cae en un sequential scan de toda la tabla.

| Índice | Tabla | Motivo |
|---|---|---|
| `(is_published, -created_at)` | `post` | Cubre el listado principal: `WHERE is_published = true ORDER BY created_at DESC` |
| `(post_id, created_at)` | `comment` | Cubre la carga de comentarios por post ordenados por fecha |
| `email` (B-tree) | `user` | `find_user_by_email` hace búsqueda puntual por email sin índice — full scan en cada llamada |
| `to_tsvector('english', title \|\| body)` (GIN) | `post` | Alimenta la búsqueda full-text con el operador `@@` (ver abajo) |

### 3. Rendimiento — full-text search en lugar de ILIKE

La búsqueda original usaba:

```python
Q(title__icontains=q) | Q(body__icontains=q)
```

Eso genera `ILIKE '%término%'` en SQL. El comodín al inicio (`%término`) impide usar índices B-tree y obliga a escanear todas las filas comparando cada `body` (hasta 600 caracteres). Con 100k filas se nota la lentitud.

Lo reemplacé por full-text nativo de PostgreSQL:

```python
vector = SearchVector("title", "body", config="english")
query  = SearchQuery(q, config="english")
qs.annotate(search=vector, rank=SearchRank(vector, query)).filter(search=query)
```

Genera `WHERE to_tsvector('english', title || body) @@ to_tsquery('english', ...)`. El índice GIN sobre esa expresión lo usa el planificador y convierte el scan en búsqueda por índice. Los resultados se ordenan primero por `SearchRank` (relevancia) y luego por fecha, mejor que el orden solo cronológico del prototipo.

### 4. Experiencia de desarrollo — contenedorización

Levantar el proyecto localmente exigía Postgres en el host, la versión correcta de Python y `createdb` manual. Lo sustituí por:

- **Dockerfile**: capa oficial de `uv` para instalaciones deterministas ancladas al lock file (`uv sync --frozen`). Corregí `PYTHONDONTWRITEBYTECODE` (en un borrador anterior estaba mal escrito como `PYTHONTOWRITEBYTECODE`).
- **docker-compose.yml**: levanta Postgres 16 con health check para que la app espere a que la base esté lista antes de migrar.
- **`core/settings.py`**: parámetros de conexión leídos desde variables de entorno con valores por defecto razonables, para que la misma imagen sirva en local y en cualquier entorno hospedado sin tocar código.

### 5. Preparación para producción — servidor de aplicación

El `CMD` del contenedor dejó de usar `runserver` (monohilo y con warning explícito en logs) y pasó a **Uvicorn** con 4 workers sobre `core.asgi:application`, puerto 8000, tras ejecutar migraciones al arranque. Se añadió `uvicorn[standard]` a `pyproject.toml` y se actualizó `uv.lock` para que el build con `--frozen` sea reproducible.

---

## Qué deliberadamente no hice

### Tope duro como red de seguridad

Los listados (`GET /posts`, `GET /posts/search`, `GET /posts/by-tag/{slug}`) aplican `LIMIT 1000` con un slice del queryset (`[:1000]`). Eso se traduce a `LIMIT N` en SQL: PostgreSQL deja de escanear tras las primeras 1.000 filas, la respuesta sigue siendo `list[PostListOut]` (contrato intacto) y los smoke tests pasan. Es un techo defensivo contra OOM, no una solución de paginación.

### Paginación — la pieza que más falta para producción real

El techo de 1.000 filas evita el peor caso (cargar decenas de miles de filas en memoria), pero **no** es paginación: el cliente no puede pedir la página 2 ni saber el total de resultados.

La solución correcta es paginación por límite/offset o por cursor. Django Ninja incluye `LimitOffsetPagination`; añadir `@paginate(LimitOffsetPagination)` a cada handler se resuelve en minutos. Sin embargo, envuelve la respuesta en `{"count": N, "items": [...]}`, lo que **cambia el esquema y rompería los smoke tests actuales**.

Dejé el contrato intacto, documenté el problema aquí e implementé optimizaciones seguras a nivel de base de datos y queryset. **La paginación es la prioridad número uno antes de poner el servicio detrás de un balanceador.**

### Autenticación / autorización

Fuera de alcance según el brief. Si continuara, usaría token auth de Django o un middleware JWT ligero (p. ej. `djangorestframework-simplejwt`) y protegería los endpoints de escritura (`POST /posts`, `POST /posts/{id}/comments`).

### Cobertura de tests

El brief lo marca explícitamente como no objetivo. Los smoke tests existentes siguen pasando tras estos cambios.

---

## Qué haría con un día más

1. **Paginación real basada en cursores** — implementar `@paginate(LimitOffsetPagination)` de Django Ninja o paginación por cursor (más eficiente en tablas grandes porque evita `OFFSET` costosos). Esto requiere una migración del contrato de la API y coordinación con los consumidores del servicio.
2. **Observabilidad** — añadir OpenTelemetry (o un APM como Datadog/New Relic) para instrumentar trazas distribuidas, métricas de tiempo de respuesta por endpoint y saturación de workers de Uvicorn en producción. Sin esto, diagnosticar regresiones de rendimiento en producción es trabajo a ciegas.
3. **Campo `SearchVectorField` mantenido** — sustituir el `SearchVector` calculado en cada consulta por una columna `tsvector` persistida actualizada con trigger en Postgres. Los vectores en tiempo de consulta recalculan `to_tsvector(...)` en cada fila coincidente; una columna almacenada se lee directamente del disco.
4. **Caché de respuestas** — el listado `GET /posts` cambia poco. Un caché de TTL corto (Redis + `django-redis`) absorbería picos sin tocar la base, ganando tiempo hasta tener paginación real.
5. **Pipeline de CI** — conectar los smoke tests a un workflow de GitHub Actions para validar índices y contratos en cada push.
6. **Gestión de secretos** — `SECRET_KEY` está en el repositorio. Moverla (y credenciales de BD) a variables de entorno o un gestor de secretos antes de cualquier despliegue público.
7. **Afinar workers y pooling** — evaluar número de workers de Uvicorn vs. conexiones Postgres (`CONN_MAX_AGE` ya está en 60; en carga alta podría hacer falta PgBouncer).

### Exclusión deliberada: Arquitectura Hexagonal / DDD

Se optó por no rediseñar el dominio hacia una arquitectura hexagonal o DDD. La razón es el principio **YAGNI** (*You Aren't Gonna Need It*) aplicado a las restricciones de tiempo de la prueba: esa abstracción no resolvía ninguno de los problemas de rendimiento en base de datos identificados, y añadía capas innecesarias sobre un prototipo que todavía no tiene los cimientos operacionales básicos (paginación, observabilidad, secretos). El esfuerzo de rediseño arquitectónico tiene sentido cuando el sistema ya es estable y escala; hacerlo antes es deuda de sobreingeniería.
