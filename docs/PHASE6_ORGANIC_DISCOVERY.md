# Fase 6 — Discovery y ranking de Reels/videos orgánicos ganadores

Diseño técnico basado en el sondeo en solo lectura contra **Meta Graph API `v27.0`** sobre una Página configurada en `META_PAGE_ID` (*Página de ejemplo*).

> **Alcance de este documento:** blueprint de arquitectura y contrato técnico antes de escribir código de producción. Todas las operaciones de Fase 6 serán **estrictamente de solo lectura (`GET`)** sobre Graph API; la promoción a Ads Manager sigue pasando por `cli launch` con confirmación explícita, `PAUSED` y `MAX_DAILY_BUDGET`.

---

## 1. Objetivo y estrategia (MVP sin permisos extra)

Detectar automáticamente los Reels y videos orgánicos de la Página con mayor tracción real para reutilizarlos en campañas Click-to-WhatsApp (`--story-id` / `--meta-video-id`), eligiendo el ángulo (`epigenetic_health` vs `mlm_wellness_business`), la restricción de colocaciones (`> 60 s` solo Facebook) y las plantillas de `page_welcome_message` adecuadas.

**Conclusión del sondeo real:** sí es posible construir un **MVP 100% funcional hoy** con los permisos actuales del System User Token (sin esperar `read_insights` ni `pages_read_user_content`), y enriquecer automáticamente el score cuando esos permisos opcionales se agreguen en el futuro.

---

## 2. Hallazgos reales en vivo — Meta Graph API `v27.0`

### 2.1 Permisos actuales del System User (`GET /me/permissions`)
- **Concedidos hoy:** `pages_show_list`, `ads_management`, `ads_read`, `pages_read_engagement`, `pages_manage_ads`, `pages_manage_posts`, `public_profile`.
- **Faltantes (opcionales, NO bloquean el MVP):**
  - `read_insights`: necesario para `GET /{video_id}/video_insights` (actualmente `HTTP 403 code=200`).
  - `pages_read_user_content`: necesario solo para leer resúmenes de `comments`/`reactions` en el nodo del post (actualmente `HTTP 400 code=10`).

### 2.2 Endpoints y campos verificados hoy (`HTTP 200` con Page Access Token)

| Endpoint | Estado | Campos verificados | Notas |
|---|---|---|---|
| `GET /{page_id}/videos` | `OK` (`200`) | `id`, `title`, `description`, `length`, `created_time`, `views`, `permalink_url`, `status`, `post_id` | Fuente principal para MVP (incluye Reels y videos). |
| `GET /{page_id}/video_reels` | `OK` (`200`) | `id`, `description`, `length`, `created_time`, `views`, `permalink_url`, `status`, `post_id` | Subconjunto de Reels; mismos IDs y métricas que `/videos`. |
| `GET /{page_id}/published_posts` | `OK` (`200`) | `id`, `message`, `created_time`, `permalink_url`, `is_eligible_for_promotion`, `promotable_id`, `status_type`, `attachments{type,media_type,target{id,url}}` | Permite cruzar `video_id` → `is_eligible_for_promotion` y `promotable_id`. |
| `GET /{page_id}_{post_id}` | `OK` (`200`) | `id`, `is_eligible_for_promotion`, `promotable_id` | Respaldo puntual para posts antiguos fuera del lote reciente de `/published_posts`. |

### 2.3 Estado de métricas de insights en `v27.0`

| Edge | Métrica | Estado actual | Diagnóstico |
|---|---|---|---|
| `/{video_id}/video_insights` | `blue_reels_play_count`, `fb_reels_total_plays`, `fb_reels_replay_count`, `post_video_views`, `post_video_avg_time_watched`, `post_video_view_time`, `post_video_likes_by_reaction_type`, `post_video_social_actions`, `total_video_views`, `total_video_10s_views`, `total_video_complete_views` | `403` (`#200`) | **Válidas en `v27.0`**, requieren agregar `read_insights`. |
| `/{video_id}/video_insights` | `post_video_views_unique`, `total_video_views_unique`, `total_video_impressions` | `400` (`#100`) | **Deprecadas / inválidas** en `v27.0`. |
| `/{post_id}/insights` | `post_media_view`, `post_clicks`, `post_reactions_by_type_total`, `post_video_views` | `200` (`[]`) | Válidas, pero devuelven lista vacía `[]` en Reels sin `read_insights`. |
| `/{post_id}/insights` | `post_impressions`, `post_impressions_unique` | `400` (`#100`) | **Deprecadas / inválidas** en `v27.0`. |

### 2.4 Muestra ilustrativa de 5 Reels (`META_PAGE_ID` — datos ficticios)

| Video ID | `post_id` | Vistas | Duración | Fecha | Elegibilidad / Estado | Extracto |
|---|---|---|---|---|---|---|
| `900000000000001` | `800000000000001` | `54` | `86.6 s` *(solo FB)* | `2026-12-13` | `eligible=true` | *"¿Conoces nuestra línea de bienestar..."* |
| `900000000000002` | `800000000000002` | `303` | `98.7 s` *(solo FB)* | `2026-12-05` | `eligible=true` | *"Consejos diarios de nutrición y hábitos..."* |
| `900000000000003` | `800000000000003` | `197` | `152.0 s` *(solo FB)* | `2026-11-24` | `eligible=true` | *"Historia de una clienta de bienestar..."* |
| `900000000000004` | `800000000000004` | `158` | `142.3 s` *(solo FB)* | `2026-10-30` | `video_status=ready` | *"Cómo iniciar un proyecto de distribución..."* |
| `900000000000005` | `800000000000005` | `295` | `108.8 s` *(solo FB)* | `2026-10-27` | `video_status=ready` | *"Experiencia en venta directa y bienestar..."* |

---

## 3. Arquitectura propuesta

```text
discovery/
├── __init__.py
└── organic_ranker.py      # Modelos Pydantic, scoring, filtros y MockDiscoveryMetaClient
shared/meta_client.py      # 4 métodos de solo lectura (GET)
shared/db.py               # Migración v2: tabla organic_snapshots
cli/main.py                # Subcomando `cli discover`
tests/
├── test_organic_ranker.py
└── test_cli_discover.py
```

### 3.1 Modelos en `discovery/organic_ranker.py`
- `OrganicVideoCandidate`: `meta_video_id`, `post_id`, `effective_object_story_id`, `description`, `permalink_url`, `created_time`, `age_days`, `duration_sec`, `views`, `views_per_day`, `views_delta`, `is_eligible_for_promotion`, `video_status`, `placement_mode` (`"facebook_only"` | `"facebook_instagram_stories"`), `suggested_angle` (`"epigenetic_health"` | `"mlm_wellness_business"` | `"hybrid"` | `"general"`), `policy_warnings`, `retention_metrics` (opcional), `score` (`0..100`), `suggested_launch_command`.
- `OrganicDiscoveryReport`: `page_id`, `scanned_count`, `eligible_count`, `insights_available`, `candidates`, `top_n`, `mock`.
- `OrganicVideoRanker`: orquesta la lectura, el cruce de elegibilidad, cálculo de métricas, scoring y persistencia opcional en SQLite.
- `MockDiscoveryMetaClient(MetaClient)`: datos deterministas para `cli discover --mock` sin red ni credenciales.

### 3.2 Nuevos métodos de solo lectura en `shared/meta_client.py`
1. `list_page_videos(limit: int = 20, *, page_id: str | None = None, timeout: float = 15.0) -> list[dict[str, Any]]` (Page Access Token → `GET /{page_id}/videos`).
2. `list_published_posts(limit: int = 40, *, page_id: str | None = None, timeout: float = 15.0) -> list[dict[str, Any]]` (Page Access Token → `GET /{page_id}/published_posts`).
3. `get_post_promotion_eligibility(story_id: str, *, timeout: float = 10.0) -> bool | None` (respaldo puntual si `post_id` no vino en el lote reciente).
4. `get_video_insights_optional(meta_video_id: str, *, timeout: float = 10.0) -> dict[str, Any] | None` (consulta métricas válidas en `v27.0`; ante `HTTP 403 code=200` devuelve `None` sin romper la ejecución).

---

## 4. Fórmula de ranking realista (`0–100`)

### 4.1 Filtros previos
- Solo videos con `video_status == "ready"`.
- Si `--only-promotable` está activo, excluir registros con `is_eligible_for_promotion is False`.
- Filtro opcional por `--angle` y `--max-duration`.

### 4.2 Métricas base MVP (100% disponibles hoy)
- `age_days = max((now_utc - created_time).total_seconds() / 86400.0, 1.0)`
- `views_per_day = views / (age_days + 7.0)` *(velocidad suavizada para evitar que videos recién subidos con pocas vistas distorsionen el ranking)*
- Opción CLI `--min-views` (default `0`) para filtrar videos con bajo volumen.
- `log_views = log10(views + 1)`
- `freshness`: `1.0` si `age_days <= 30`, `0.6` si `age_days <= 90`, `0.3` si `age_days > 90`.

### 4.3 Score normalizado por lote (`0–100`)
- `norm_velocity = views_per_day / max_views_per_day_in_batch` (o `0.0` si `max == 0`)
- `norm_volume = log_views / max_log_views_in_batch` (o `0.0` si `max == 0`)
- **Score base MVP:**
  ```text
  base_score = 100 * (0.55 * norm_velocity + 0.35 * norm_volume + 0.10 * freshness)
  ```
- **Bonos progresivos (sin penalizar si no hay datos):**
  - `views_delta` entre snapshots locales en `organic_snapshots`: detecta videos en despegue reciente sin requerir `read_insights`.
  - Si `read_insights` está concedido en el futuro: sumar bono acotado por `post_video_avg_time_watched` / `total_video_complete_views` / `fb_reels_replay_count`.

### 4.4 Etiquetado automático
- **Colocación:** `"facebook_only"` si `duration_sec > 60.0`; `"facebook_instagram_stories"` en caso contrario (alineado con `MAX_STORY_AND_IG_VIDEO_DURATION_SEC` de `campaign_builder.py`).
- **Ángulo sugerido:** reutiliza `detect_audience_angle(description)` de `segmenter/intent_parser.py`.
- **Elegibilidad en videos antiguos:** cuando un video no aparece en el lote inicial de `/published_posts`, se consulta `GET /{story_id}?fields=is_eligible_for_promotion` únicamente para el pool preseleccionado del Top (`max(top * 2, top + 3)`), degradando con gracia a `video_status == "ready"` si no tiene `post_id`.
- **Políticas:** evaluación estrictamente informativa con `evaluate_policy_compliance()` (nunca excluye testimonios del ranking).
- **Resolución real de `draft_id`:** `cli discover` consulta SQLite (`get_latest_draft_id_for_angle`) para incluir el `--draft-id <ID>` más reciente compatible con el ángulo sugerido.

---

## 5. Diseño del comando CLI (`cli discover`)

```bash
.venv/bin/cli discover --limit 20 --top 5 [--angle epigenetic_health|mlm_wellness_business|hybrid|general] \
  [--max-duration 90] [--only-promotable] [--save-snapshot] [--mock] [--json-output]
```

- **Salida Rich:** tabla ordenada por `score` con `#`, `video_id`, `post_id`, `vistas`, `vistas/día`, `duración`, `colocación`, `ángulo`, `elegible`, `policy` y `score`.
- **Integración directa con `cli launch`:** debajo de la tabla imprime el comando sugerido listo para copiar/ejecutar en `PAUSED` (sin escribir nada automáticamente):
  ```bash
  .venv/bin/cli launch --draft-id <id> --story-id <page_id>_<post_id> --meta-video-id <video_id> --facebook-only --strict-policy
  ```
  *(Omite `--facebook-only` cuando `duration_sec <= 60.0`.)*

---

## 6. Esquema SQLite propuesto (`organic_snapshots`)

Migración v2 compatible con WAL en `shared/db.py`:

```sql
CREATE TABLE IF NOT EXISTS organic_snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    page_id TEXT NOT NULL,
    meta_video_id TEXT NOT NULL,
    post_id TEXT,
    effective_object_story_id TEXT,
    snapshot_date TEXT NOT NULL,
    views INTEGER NOT NULL DEFAULT 0 CHECK (views >= 0),
    duration_sec REAL,
    is_eligible_for_promotion INTEGER,
    suggested_angle TEXT,
    score REAL,
    raw_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    UNIQUE(meta_video_id, snapshot_date)
);

CREATE INDEX IF NOT EXISTS idx_organic_snapshots_video_date
    ON organic_snapshots(meta_video_id, snapshot_date);
```

- Permite calcular `views_delta = views_hoy - views_snapshot_previo` para detectar videos orgánicos acelerando aunque `read_insights` siga pendiente.
- La idempotencia diaria por `(meta_video_id, snapshot_date)` hace seguro ejecutar `--save-snapshot` desde un timer `systemd --user` en el futuro.

---

## 7. Plan de pruebas unitarias

1. **`tests/test_organic_ranker.py`:**
   - Verifica que todas las llamadas hacia Meta sean exclusivamente `GET`.
   - Cálculo exacto de `age_days`, `views_per_day`, `score` y ordenamiento descendente.
   - Etiqueta automática `"facebook_only"` para `length > 60s` y `"facebook_instagram_stories"` para `length <= 60s`.
   - Detección de ángulo (`epigenetic_health` vs `mlm_wellness_business`) reutilizando `detect_audience_angle()`.
   - Degradación limpia ante `HTTP 403 code=200` (`read_insights` ausente) sin lanzar excepción.
   - Persistencia e idempotencia diaria de `organic_snapshots` en SQLite y cálculo de `views_delta`.
2. **`tests/test_cli_discover.py`:**
   - Smoke test de `cli discover --mock --limit 10 --top 5 --save-snapshot --json-output`.
   - Validación de salida Rich y comando sugerido `cli launch` (incluyendo `--facebook-only` para videos largos).
