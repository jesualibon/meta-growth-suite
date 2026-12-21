# Growth Suite (`meta-growth-suite`)

Suite modular en Python 3.11+ para gestionar el ciclo completo de anuncios de video **Click-to-WhatsApp** de bajo costo mediante CLI (`Typer` + `Rich`) y un panel web local (`FastAPI`), diseñada para operar a costo **$0** en local o en infraestructura ligera en la nube.

---

## Características principales

- **Descubrimiento y ranking de videos/Reels orgánicos (`cli discover`):** sincronización histórica paginada en solo lectura con desglose de desempeño (*velocidad suavizada*, volumen, frescura y elegibilidad promocional).
- **Planificación asistida por IA (`cli plan`):** interpreta descripciones en español usando `google-genai` con salida JSON estructurada validada por Pydantic, y valida intereses y ubicaciones contra `Targeting Search` y `Delivery Estimate` en **modo simulación puro** (cero escrituras en la cuenta publicitaria).
- **Publicación y normalización de video (`cli publish`):** procesa videos a formato vertical 9:16 listo para Reels con `FFmpeg` (`libx264`, `aac`, `faststart`), sanitiza nombres de archivo a ASCII y registra el `post_id` para reutilizar prueba social (`effective_object_story_id`).
- **Creación segura de campañas multi-anuncio (`cli launch` y panel web):** soporta 1 o múltiples videos dentro de 1 Campaign → 1 AdSet → N Ads en Click-to-WhatsApp, plantillas automáticas de saludo y preguntas frecuentes (icebreakers), programación opcional de fechas (`start_time` / `end_time` con mínimo 24 h) y restricción automática a solo Facebook (`feed`, `facebook_reels`) cuando algún video supera los `60 s`.
- **Guardrails inviolables de seguridad:**
  - `ENFORCE_PAUSED_ONLY=true`: toda campaña, conjunto y anuncio se crea obligatoriamente en estado `PAUSED`.
  - Límite estricto por `MAX_DAILY_BUDGET` antes de contactar cualquier API.
  - Confirmación explícita y clave de idempotencia en SQLite (modo WAL) para evitar duplicados.
  - Validador de cumplimiento de políticas (`shared/policy_guard.py`) para copy y mensajes.
- **Monitor de costos y segmentos ganadores (`cli monitor`, `cli winners`):** seguimiento de gasto, impresiones, clics, conversaciones y retención de video, con guardado y reutilización de audiencias destacadas.
- **Panel web local marca blanca (`cli web`):** interfaz clara en FastAPI + Jinja2 + Tailwind vinculada únicamente a `127.0.0.1`, con biblioteca histórica filtrable, constructor de campañas en 2 columnas con resumen en vivo y vista de campañas/monitor.

---

## Arquitectura de carpetas

```text
meta-growth-suite/
├── cli/
│   └── main.py                  # CLI unificada (check, plan, publish, launch, discover, monitor, winners, web)
├── shared/
│   ├── config.py                # Lectura de .env con Pydantic Settings (SecretStr) y límites de presupuesto
│   ├── db.py                    # Persistencia SQLite en modo WAL y migraciones idempotentes
│   ├── meta_client.py           # Cliente HTTP/SDK con guardrails PAUSED y saneo de errores
│   ├── models.py                # Esquemas Pydantic, validadores de objetivo y calendario
│   └── policy_guard.py          # Revisión preventiva de políticas de anuncios
├── publisher/
│   ├── video_processor.py       # Inspección y normalización vertical 9:16 con FFmpeg/ffprobe
│   └── reel_publisher.py        # Flujo de publicación de Reels y registro en SQLite
├── segmenter/
│   ├── intent_parser.py         # Parsing de texto natural a intención estructurada con Gemini
│   ├── targeting_validator.py   # Validación contra Targeting Search y Delivery Estimate
│   ├── campaign_builder.py      # Construcción segura de campañas multi-anuncio en PAUSED
│   ├── cost_monitor.py          # Evaluación de métricas y gestión de segmentos ganadores
│   └── dictionaries/            # Diccionarios JSON de señales, objetivos e icebreakers
├── discovery/
│   └── organic_ranker.py        # Sincronización histórica paginada y ranking de videos orgánicos
├── web/
│   ├── app.py                   # Rutas FastAPI locales (127.0.0.1)
│   └── templates/               # Plantillas Jinja2 marca blanca (Growth Suite)
├── deploy/
│   ├── setup_oracle.sh          # Script de aprovisionamiento para Ubuntu Server ARM64
│   └── systemd/                 # Unidades y timers para monitoreo y respaldos
├── docs/                        # Arquitectura, operaciones y hoja de ruta
├── tests/                       # Suite de pruebas unitarias e integración (100% mockeada)
├── .env.example                 # Plantilla de variables de entorno sin secretos
└── pyproject.toml               # Dependencias y configuración de pytest/ruff
```

---

## Requisitos previos

- **Python** `3.11+`
- **FFmpeg** y **ffprobe** instalados en el sistema (opcional si solo usas el panel o `--mock`)
- **SQLite 3** (incluido en Python)
- Credenciales de **Meta Marketing API / Graph API** (System User Token) para operación en vivo
- Clave de **Gemini API** (opcional; todos los comandos soportan `--mock` para pruebas locales sin credenciales)

---

## Instalación local y configuración

1. **Clonar el repositorio y crear el entorno virtual:**

   ```bash
   git clone https://github.com/jesualibon/meta-growth-suite.git
   cd meta-growth-suite
   python3 -m venv .venv
   .venv/bin/pip install --upgrade pip
   .venv/bin/pip install -e ".[dev]"
   ```

2. **Configurar variables de entorno:**

   ```bash
   cp .env.example .env
   chmod 600 .env
   ```

   Completa `.env` usando tus propios valores (los ejemplos abajo son **ficticios**):

   ```env
   META_SYSTEM_USER_TOKEN=
   META_APP_ID=100000000000000
   META_APP_SECRET=
   META_AD_ACCOUNT_ID=act_000000000000000
   META_PAGE_ID=100000000000000
   META_WHATSAPP_NUMBER=520000000000
   META_API_VERSION=v27.0

   GEMINI_API_KEY=
   GEMINI_MODEL=gemini-3.5-flash-lite

   MAX_DAILY_BUDGET=20.00
   DEFAULT_CURRENCY=USD
   DEFAULT_COUNTRY=MX
   DEFAULT_TIMEZONE=America/Mexico_City
   ENFORCE_PAUSED_ONLY=true

   DB_PATH=./data/meta_growth.db
   ```

   > **Nota:** `META_IG_USER_ID`, `META_WHATSAPP_PHONE_ID`, `META_AD_BENEFICIARY` y `META_AD_PAYER` son opcionales.

---

## Comandos principales

```bash
# Verificar configuración local (sin red) o conectividad en vivo (solo lectura)
.venv/bin/cli check --offline
.venv/bin/cli check --online

# Simular y guardar un borrador de segmentación (0 escrituras en la API)
.venv/bin/cli plan "Suplementos nutricionales en Ciudad Ejemplo por WhatsApp" \
  --budget 20 --mode whatsapp --mock

# Descubrir y rankear videos/Reels orgánicos (usa --mock para prueba offline)
.venv/bin/cli discover --all --top 10 --save-snapshot
.venv/bin/cli discover --limit 10 --top 5 --mock

# Procesar y publicar un video vertical (mock)
.venv/bin/cli publish ruta/al/video.mp4 --caption "Conoce nuestra línea de bienestar" --mock

# Crear campaña multi-anuncio en estado obligatorio PAUSED (mock)
.venv/bin/cli launch --draft-id 1 --meta-video-id 100000000000001 --mock

# Monitorear campañas y administrar segmentos ganadores (mock)
.venv/bin/cli monitor --mock
.venv/bin/cli winners list

# Iniciar el panel web local (solo escucha en 127.0.0.1)
.venv/bin/cli web --host 127.0.0.1 --port 8000
.venv/bin/cli web --host 127.0.0.1 --port 8000 --mock
```

> **Seguridad del panel web (HTTP Basic Auth):** si defines `WEB_AUTH_USERNAME` y `WEB_AUTH_PASSWORD` en `.env`, todas las rutas del panel exigen autenticación HTTP Basic incluso en `127.0.0.1`. Si no se configuran, solo se permite escuchar en `127.0.0.1` / `localhost`; intentar exponer el servidor en un host externo (como `0.0.0.0`) bloquea el arranque en modo *fail-closed*.

---

## Calidad y pruebas

```bash
.venv/bin/ruff check .
.venv/bin/pytest -v
```

La suite de pruebas está 100% mockeada y no realiza llamadas ni escrituras externas.

---

## Seguridad y advertencia operativa

- **Nunca subas** `.env`, `data/`, `backups/`, archivos `*.db`, `*.sqlite*`, llaves privadas (`*.key`, `*.pem`) ni videos temporales.
- Todas las campañas, conjuntos y anuncios creados por la CLI o el panel web se generan en estado **`PAUSED`** (`$0` de gasto). Revisa manualmente cada anuncio, presupuesto y segmentación antes de activarlo.
