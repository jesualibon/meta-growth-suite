# Arquitectura — `meta-growth-suite`

Suite modular en Python 3.11+ diseñada para operar a **costo \$0** en **Oracle Cloud Always Free ARM64** mediante CLI (`Typer` + `Rich`), optimizada para atraer compradores reales hacia WhatsApp a bajo costo.

---

## 1. Visión general y módulos

```text
meta-growth-suite/
├── cli/                  # Interfaz CLI unificada (Typer + Rich)
├── shared/               # Núcleo compartido: configuración, SQLite WAL, modelos Pydantic y MetaClient
├── publisher/            # Procesamiento FFmpeg y publicación orgánica/Reels (Fase 3)
├── segmenter/            # Parser con Gemini, validación Meta y monitoreo de costos (Fases 2-4)
│   └── dictionaries/     # Diccionarios JSON de objetivos WhatsApp, señales de compra y ubicaciones
├── deploy/               # Despliegue Oracle Cloud ARM64 + systemd (Fase 5)
├── tests/                # Suite de pruebas unitarias offline (pytest)
└── docs/                 # Documentación técnica y hoja de ruta
```

Grafo de dependencias interno en `shared/`:

`models.py` → `config.py` → `db.py` → `meta_client.py` (estrictamente acíclico).

---

## 2. Objetivos prioritarios de campaña (v1.0)

1. **Principal — Click-to-WhatsApp (`OUTCOME_ENGAGEMENT`)**
   - `objective`: `OUTCOME_ENGAGEMENT`
   - `destination_type`: `WHATSAPP`
   - `optimization_goal`: `CONVERSATIONS`
   - Enfoque: optimizar directamente a conversaciones iniciadas con intención de compra.

2. **Alternativo — Tráfico a enlace `wa.me` (`OUTCOME_TRAFFIC`)**
   - `objective`: `OUTCOME_TRAFFIC`
   - `destination_type`: `WEBSITE`
   - URL generada con mensaje prellenado de intención de compra (`https://wa.me/<digits>?text=...`).
   - Exclusión estricta de `audience_network` en `publisher_platforms` para evitar clics accidentales o de baja calidad.

---

## 3. Reglas inviolables de seguridad y calidad

| # | Regla | Dónde se aplica |
|---|-------|-----------------|
| 1 | Todo anuncio, conjunto y campaña debe crearse en estado `PAUSED`. | `Settings.enforce_paused_only`, `CampaignBlueprint` (`Literal["PAUSED"]`), `MetaClient.assert_paused_status`, `Database` (`CHECK`). |
| 2 | Ninguna llamada de creación puede superar `MAX_DAILY_BUDGET`; falla **antes** de contactar a Meta. | `Settings.validate_daily_budget`, `CampaignBlueprint.enforce_budget_limit`, `MetaClient.assert_budget_allowed` y `build_campaign_creation_payloads`. |
| 3 | Ningún interés o ubicación generada por IA pasa directo al anuncio: requiere validación contra `Targeting Search` y evaluación con `Delivery Estimate`. | `InterestSpec.validated_via_meta`, `GeoLocationSpec.validated_via_meta`, `ValidatedTargeting.delivery_estimate`, `MetaClient.assert_targeting_validated`. |
| 4 | Toda escritura en Meta Ads requiere confirmación explícita del usuario y clave de idempotencia en SQLite. | `MetaClient.guard_write_operation`, tabla `idempotency_keys`, `campaigns.idempotency_key UNIQUE`. |
| 5 | Si el video ya fue publicado por `publisher`, el anuncio prioriza `effective_object_story_id` para reutilizar prueba social antes de subir un `.mp4` nuevo. | `CreativeAssetSpec.preferred_source_type`, `Database.get_published_story_id`, `MetaClient.resolve_creative_source`. |

---

## 4. Persistencia SQLite en modo WAL

La base de datos (`DB_PATH`) se inicializa en modo **WAL** (`PRAGMA journal_mode = WAL;`), `PRAGMA synchronous = NORMAL;`, `PRAGMA foreign_keys = ON;` y `PRAGMA busy_timeout = 5000;` mediante migración versionada en `schema_migrations`:

- `videos`: inventario de videos locales procesados con FFmpeg, SHA-256 único (`file_sha256`), `meta_video_id` y `effective_object_story_id`.
- `drafts`: borradores de segmentación generados por IA + validación Meta antes de lanzarse.
- `campaigns`: campañas, ad sets y anuncios creados en `PAUSED`, ligados a `idempotency_key` única y fuente creativa (`effective_object_story_id` o `video_id`).
- `metrics`: snapshots diarios de desempeño (gasto, impresiones, clics, conversaciones iniciadas, costo por conversación).
- `winning_segments`: segmentos ganadores con métricas agregadas y score para reutilización futura.
- `idempotency_keys`: registro transaccional de operaciones de escritura (`IN_PROGRESS`, `COMPLETED`, `FAILED`) para evitar duplicados ante reintentos.
