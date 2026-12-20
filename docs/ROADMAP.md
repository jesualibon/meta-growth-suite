# Roadmap — `meta-growth-suite`

Plan de ejecución estricto por fases. No se avanza de fase sin revisión y aprobación explícita.

| Fase | Alcance | Estado |
|------|---------|--------|
| **Fase 0** | Estructura obligatoria de carpetas, `pyproject.toml`, `.env.example`, `docs/ARCHITECTURE.md`, `docs/ROADMAP.md` y comando `cli check` (Meta, Gemini, FFmpeg, SQLite WAL, diccionarios). | Completada (aprobada) |
| **Fase 1** | Núcleo `shared/` (`config.py`, `models.py`, `db.py`, `meta_client.py`), migración inicial SQLite WAL (`videos`, `drafts`, `campaigns`, `metrics`, `winning_segments`, `idempotency_keys`), diccionarios JSON en `segmenter/dictionaries/` y suite `pytest`. | Completada (aprobada) |
| **Fase 2** | `segmenter/intent_parser.py` (Gemini JSON), `segmenter/targeting_validator.py` (`Targeting Search` + `Delivery Estimate`) y comando `cli plan` en modo simulación. | Completada (aprobada) |
| **Fase 3** | Módulo `publisher/` completo (`video_processor.py`, `reel_publisher.py`), `segmenter/campaign_builder.py` y comandos `cli publish` / `cli launch` seguros en `PAUSED` con confirmación e idempotencia. | Completada (aprobada) |
| **Fase 4** | `segmenter/cost_monitor.py` y comandos `cli monitor` y `cli winners` (`list`, `save`, `apply`) para alertas de costo y promoción de segmentos ganadores. | Completada (aprobada) |
| **Fase 5** | Scripts de despliegue en Oracle Cloud Always Free ARM64 (`deploy/setup_oracle.sh`, unidades `systemd/` y `docs/OPERATIONS.md`). | Completada (aprobada) |
| **Fase 6** | Discovery y ranking de Reels/videos orgánicos ganadores (`discovery/organic_ranker.py`, migración SQLite v2 `organic_snapshots`, `cli discover`). Documentado en [PHASE6_ORGANIC_DISCOVERY.md](PHASE6_ORGANIC_DISCOVERY.md). | Completada (probada en vivo) |

---

## Criterios de salida Fase 0 + Fase 1

- [x] Estructura completa de directorios y archivos base.
- [x] Modelos Pydantic y guardrails para las 5 reglas inviolables.
- [x] Base SQLite en modo WAL con las 5 tablas requeridas + control de migraciones e idempotencia.
- [x] Diccionarios JSON enfocados en WhatsApp e intención de compra.
- [x] Comando `cli check` funcional en modo `--offline` y `--online`.
- [x] Suite `pytest` offline pasando al 100%.

---

## Operación local en producción (Linux — Bienestar y Distribución)

- [x] Integración perfiles de producción (`mlm_wellness_business`, `epigenetic_health`, filtro de intereses, `shared/policy_guard.py`, campos opcionales `META_AD_BENEFICIARY`/`META_AD_PAYER`).
- [x] Conexión real verificada (`cli check --online` 8/8 `OK` con `META_PAGE_ID` y `META_AD_ACCOUNT_ID`).
- [x] Planificación real en modo simulación (`cli plan --mode whatsapp --strict-policy`) y auditoría de intereses/políticas para ambos ángulos.
- [x] Timers locales en Linux (`systemd --user` con `Persistent=true`) para `monitor` y `backup`.
- [x] Ajustes de filtros/diccionarios detectados en auditoría (`Travel, places and events`, falso positivo `DAU=0`, semillas reales en Meta ES y regla de afirmaciones científicas en `policy_guard.py`).
- [x] Soporte `cli launch --story-id <page_id>_<post_id>`, `--meta-video-id <id>` y `--facebook-only` (auto-restricción a `facebook`: `feed`, `facebook_reels` para videos `> 60 s` evitando alertas en Instagram/Stories).
- [x] Primer lanzamiento real en `PAUSED` (`META_AD_ACCOUNT_ID`, `campaign_id`/`adset_id` solo Facebook, `creative_id` con `page_welcome_message`/icebreakers, `ad_id` en `PAUSED`).
- [x] Plantillas por defecto de mensaje de bienvenida parametrizadas con `BUSINESS_NAME` + 4 icebreakers (`<= 80` chars) por ángulo (`epigenetic_health`, `mlm_wellness_business`, `default`) verificadas en Meta Graph API `v27.0`.
- [x] Migración SQLite v3 (`campaign_ads` + catálogo histórico `organic_videos` con miniaturas) y sincronización paginada `--all`.
- [x] Soporte multi-anuncio (2+ videos por Campaign/AdSet en `PAUSED` con regla `> 60 s` mixta y `page_welcome_message`).
- [x] Migración SQLite v4 (`start_time`/`end_time` en `campaigns`) y copy editable `primary_text_override`.
- [x] Panel web local marca blanca **Growth Suite** (`web/` + `.venv/bin/cli web --host 127.0.0.1 --port 8000`) con FastAPI + Jinja2 + Tailwind CDN.
- [ ] Primera publicación real de video local (`cli publish`) cuando se requiera subir `.mp4` nuevo.
- [ ] Migración opcional a VPS (Oracle/GCP) cuando se decida operar 24/7.
