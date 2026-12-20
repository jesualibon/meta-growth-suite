"""Capa de persistencia SQLite en modo WAL compartido entre módulos."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from shared.models import (
    CampaignAdRecord,
    CampaignObjective,
    CampaignRecord,
    CreativeSourceType,
    DestinationType,
    DraftRecord,
    DraftStatus,
    IdempotencyConflictError,
    MetricRecord,
    OptimizationGoal,
    OrganicSnapshotRecord,
    OrganicVideoCatalogRecord,
    VideoRecord,
    VideoStatus,
    WinningSegmentRecord,
)

INITIAL_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS schema_migrations (
    version INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    applied_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS videos (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    local_path TEXT NOT NULL,
    processed_path TEXT,
    file_sha256 TEXT NOT NULL UNIQUE,
    duration_sec REAL,
    width INTEGER,
    height INTEGER,
    meta_video_id TEXT,
    effective_object_story_id TEXT,
    status TEXT NOT NULL DEFAULT 'PENDING' CHECK (status IN ('PENDING', 'PROCESSED', 'PUBLISHED', 'FAILED')),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_videos_status ON videos(status);
CREATE INDEX IF NOT EXISTS idx_videos_story_id ON videos(effective_object_story_id);

CREATE TABLE IF NOT EXISTS drafts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    video_id INTEGER REFERENCES videos(id) ON DELETE SET NULL,
    prompt_text TEXT NOT NULL,
    objective TEXT NOT NULL CHECK (objective IN ('OUTCOME_ENGAGEMENT', 'OUTCOME_TRAFFIC')),
    intent_json TEXT NOT NULL,
    validated_targeting_json TEXT,
    daily_budget REAL NOT NULL CHECK (daily_budget > 0),
    currency TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'DRAFT' CHECK (status IN ('DRAFT', 'VALIDATED', 'LAUNCHED', 'REJECTED')),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_drafts_status ON drafts(status);

CREATE TABLE IF NOT EXISTS campaigns (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    draft_id INTEGER REFERENCES drafts(id) ON DELETE SET NULL,
    video_id INTEGER REFERENCES videos(id) ON DELETE SET NULL,
    idempotency_key TEXT NOT NULL UNIQUE,
    name TEXT NOT NULL,
    objective TEXT NOT NULL CHECK (objective IN ('OUTCOME_ENGAGEMENT', 'OUTCOME_TRAFFIC')),
    destination_type TEXT NOT NULL CHECK (destination_type IN ('WHATSAPP', 'WEBSITE')),
    optimization_goal TEXT NOT NULL CHECK (optimization_goal IN ('CONVERSATIONS', 'LINK_CLICKS', 'LANDING_PAGE_VIEWS')),
    daily_budget REAL NOT NULL CHECK (daily_budget > 0),
    currency TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'PAUSED' CHECK (status IN ('PAUSED')),
    meta_campaign_id TEXT,
    meta_adset_id TEXT,
    meta_creative_id TEXT,
    meta_ad_id TEXT,
    creative_source_type TEXT NOT NULL CHECK (creative_source_type IN ('effective_object_story_id', 'video_id')),
    effective_object_story_id TEXT,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_campaigns_objective ON campaigns(objective);
CREATE INDEX IF NOT EXISTS idx_campaigns_meta_id ON campaigns(meta_campaign_id);

CREATE TABLE IF NOT EXISTS metrics (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    campaign_id INTEGER NOT NULL REFERENCES campaigns(id) ON DELETE CASCADE,
    metric_date TEXT NOT NULL,
    impressions INTEGER NOT NULL DEFAULT 0 CHECK (impressions >= 0),
    clicks INTEGER NOT NULL DEFAULT 0 CHECK (clicks >= 0),
    spend REAL NOT NULL DEFAULT 0 CHECK (spend >= 0),
    conversations_started INTEGER NOT NULL DEFAULT 0 CHECK (conversations_started >= 0),
    cost_per_conversation REAL,
    ctr REAL,
    raw_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    UNIQUE(campaign_id, metric_date)
);

CREATE INDEX IF NOT EXISTS idx_metrics_campaign_date ON metrics(campaign_id, metric_date);

CREATE TABLE IF NOT EXISTS winning_segments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    campaign_id INTEGER REFERENCES campaigns(id) ON DELETE SET NULL,
    niche TEXT NOT NULL,
    country_code TEXT NOT NULL,
    objective TEXT NOT NULL CHECK (objective IN ('OUTCOME_ENGAGEMENT', 'OUTCOME_TRAFFIC')),
    targeting_json TEXT NOT NULL,
    avg_cost_per_conversation REAL NOT NULL CHECK (avg_cost_per_conversation >= 0),
    total_conversations INTEGER NOT NULL DEFAULT 0 CHECK (total_conversations >= 0),
    total_spend REAL NOT NULL DEFAULT 0 CHECK (total_spend >= 0),
    score REAL NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_winning_segments_score ON winning_segments(score DESC);

CREATE TABLE IF NOT EXISTS idempotency_keys (
    key TEXT PRIMARY KEY,
    operation TEXT NOT NULL,
    request_hash TEXT NOT NULL,
    response_json TEXT,
    status TEXT NOT NULL CHECK (status IN ('IN_PROGRESS', 'COMPLETED', 'FAILED')),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
"""

MIGRATION_002_ORGANIC_SNAPSHOTS_SQL = """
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
"""

MIGRATION_003_CAMPAIGN_ADS_AND_ORGANIC_VIDEOS_SQL = """
CREATE TABLE IF NOT EXISTS campaign_ads (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    campaign_id INTEGER NOT NULL REFERENCES campaigns(id) ON DELETE CASCADE,
    meta_creative_id TEXT,
    meta_ad_id TEXT,
    creative_source_type TEXT NOT NULL CHECK (creative_source_type IN ('effective_object_story_id', 'video_id')),
    creative_source_id TEXT,
    ad_name TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'PAUSED' CHECK (status IN ('PAUSED')),
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_campaign_ads_campaign ON campaign_ads(campaign_id);
CREATE INDEX IF NOT EXISTS idx_campaign_ads_source ON campaign_ads(creative_source_id);

CREATE TABLE IF NOT EXISTS organic_videos (
    meta_video_id TEXT PRIMARY KEY,
    page_id TEXT NOT NULL,
    post_id TEXT,
    effective_object_story_id TEXT,
    thumbnail_url TEXT,
    title TEXT,
    description TEXT NOT NULL DEFAULT '',
    permalink_url TEXT,
    created_time TEXT,
    duration_sec REAL,
    views INTEGER NOT NULL DEFAULT 0 CHECK (views >= 0),
    views_per_day REAL NOT NULL DEFAULT 0,
    views_delta INTEGER,
    is_eligible_for_promotion INTEGER,
    video_status TEXT NOT NULL DEFAULT 'ready',
    placement_mode TEXT NOT NULL DEFAULT 'facebook_instagram_stories',
    suggested_angle TEXT NOT NULL DEFAULT 'general',
    policy_warnings_json TEXT NOT NULL DEFAULT '[]',
    score REAL NOT NULL DEFAULT 0,
    score_breakdown_json TEXT NOT NULL DEFAULT '{}',
    reasons_json TEXT NOT NULL DEFAULT '[]',
    synced_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_organic_videos_score ON organic_videos(score DESC);
"""


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat()


class Database:
    """Gestor SQLite en modo WAL compartido entre `publisher`, `segmenter` y `cli`."""

    def __init__(self, db_path: Path | str) -> None:
        self.db_path = Path(db_path)

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        """Abre una conexión SQLite configurada con WAL, FK y busy_timeout."""
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.db_path, timeout=5.0)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA journal_mode = WAL;")
            conn.execute("PRAGMA synchronous = NORMAL;")
            conn.execute("PRAGMA foreign_keys = ON;")
            conn.execute("PRAGMA busy_timeout = 5000;")
            with conn:
                yield conn
        finally:
            conn.close()

    def initialize(self) -> None:
        """Ejecuta la migración inicial de esquema de forma idempotente."""
        with self.connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS schema_migrations (
                    version INTEGER PRIMARY KEY,
                    name TEXT NOT NULL,
                    applied_at TEXT NOT NULL
                );
                """
            )
            row = conn.execute(
                "SELECT version FROM schema_migrations WHERE version = 1"
            ).fetchone()
            if row is None:
                conn.executescript(INITIAL_SCHEMA_SQL)
                conn.execute(
                    "INSERT INTO schema_migrations (version, name, applied_at) VALUES (?, ?, ?)",
                    (1, "001_initial_schema", _utc_now_iso()),
                )
            row_v2 = conn.execute(
                "SELECT version FROM schema_migrations WHERE version = 2"
            ).fetchone()
            if row_v2 is None:
                conn.executescript(MIGRATION_002_ORGANIC_SNAPSHOTS_SQL)
                conn.execute(
                    "INSERT INTO schema_migrations (version, name, applied_at) VALUES (?, ?, ?)",
                    (2, "002_organic_snapshots", _utc_now_iso()),
                )
            row_v3 = conn.execute(
                "SELECT version FROM schema_migrations WHERE version = 3"
            ).fetchone()
            if row_v3 is None:
                conn.executescript(MIGRATION_003_CAMPAIGN_ADS_AND_ORGANIC_VIDEOS_SQL)
                # Backfill automático para campañas creadas antes de `campaign_ads`
                conn.execute(
                    """
                    INSERT INTO campaign_ads (
                        campaign_id, meta_creative_id, meta_ad_id,
                        creative_source_type, creative_source_id, ad_name, status, created_at
                    )
                    SELECT
                        c.id,
                        c.meta_creative_id,
                        c.meta_ad_id,
                        c.creative_source_type,
                        COALESCE(
                            c.effective_object_story_id,
                            (SELECT v.meta_video_id FROM videos v WHERE v.id = c.video_id)
                        ),
                        c.name || ' - Ad',
                        'PAUSED',
                        c.created_at
                    FROM campaigns c
                    WHERE NOT EXISTS (
                        SELECT 1 FROM campaign_ads ca WHERE ca.campaign_id = c.id
                    );
                    """
                )
                conn.execute(
                    "INSERT INTO schema_migrations (version, name, applied_at) VALUES (?, ?, ?)",
                    (3, "003_campaign_ads_and_organic_videos", _utc_now_iso()),
                )
            row_v4 = conn.execute(
                "SELECT version FROM schema_migrations WHERE version = 4"
            ).fetchone()
            if row_v4 is None:
                cols = {
                    str(col["name"])
                    for col in conn.execute("PRAGMA table_info(campaigns)").fetchall()
                }
                if "start_time" not in cols:
                    conn.execute("ALTER TABLE campaigns ADD COLUMN start_time TEXT NULL;")
                if "end_time" not in cols:
                    conn.execute("ALTER TABLE campaigns ADD COLUMN end_time TEXT NULL;")
                conn.execute(
                    "INSERT INTO schema_migrations (version, name, applied_at) VALUES (?, ?, ?)",
                    (4, "004_campaign_schedule_columns", _utc_now_iso()),
                )

    def get_journal_mode(self) -> str:
        with self.connect() as conn:
            row = conn.execute("PRAGMA journal_mode;").fetchone()
            return str(row[0]).lower() if row else ""

    def list_tables(self) -> list[str]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name;"
            ).fetchall()
            return [str(r["name"]) for r in rows]

    def get_applied_migrations(self) -> list[tuple[int, str]]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT version, name FROM schema_migrations ORDER BY version ASC;"
            ).fetchall()
            return [(int(r["version"]), str(r["name"])) for r in rows]

    # ------------------------------------------------------------------
    # Videos
    # ------------------------------------------------------------------

    def upsert_video(
        self,
        *,
        local_path: str,
        file_sha256: str,
        processed_path: str | None = None,
        duration_sec: float | None = None,
        width: int | None = None,
        height: int | None = None,
        meta_video_id: str | None = None,
        effective_object_story_id: str | None = None,
        status: VideoStatus = VideoStatus.PENDING,
    ) -> VideoRecord:
        now = _utc_now_iso()
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO videos (
                    local_path, processed_path, file_sha256, duration_sec, width, height,
                    meta_video_id, effective_object_story_id, status, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(file_sha256) DO UPDATE SET
                    local_path = excluded.local_path,
                    processed_path = COALESCE(excluded.processed_path, videos.processed_path),
                    duration_sec = COALESCE(excluded.duration_sec, videos.duration_sec),
                    width = COALESCE(excluded.width, videos.width),
                    height = COALESCE(excluded.height, videos.height),
                    meta_video_id = COALESCE(excluded.meta_video_id, videos.meta_video_id),
                    effective_object_story_id = COALESCE(
                        excluded.effective_object_story_id, videos.effective_object_story_id
                    ),
                    status = excluded.status,
                    updated_at = excluded.updated_at;
                """,
                (
                    local_path,
                    processed_path,
                    file_sha256,
                    duration_sec,
                    width,
                    height,
                    meta_video_id,
                    effective_object_story_id,
                    status.value,
                    now,
                    now,
                ),
            )
            row = conn.execute("SELECT * FROM videos WHERE file_sha256 = ?", (file_sha256,)).fetchone()
            return self._row_to_video(row)

    def get_video(self, video_id: int) -> VideoRecord | None:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM videos WHERE id = ?", (video_id,)).fetchone()
            return self._row_to_video(row) if row else None

    def get_video_by_sha256(self, file_sha256: str) -> VideoRecord | None:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM videos WHERE file_sha256 = ?", (file_sha256,)).fetchone()
            return self._row_to_video(row) if row else None

    def get_published_story_id(self, video_id: int) -> str | None:
        """Retorna el `effective_object_story_id` publicado para reutilizar prueba social."""
        with self.connect() as conn:
            row = conn.execute(
                "SELECT effective_object_story_id FROM videos WHERE id = ? AND effective_object_story_id IS NOT NULL",
                (video_id,),
            ).fetchone()
            return str(row["effective_object_story_id"]) if row else None

    # ------------------------------------------------------------------
    # Drafts
    # ------------------------------------------------------------------

    def create_draft(
        self,
        *,
        prompt_text: str,
        objective: CampaignObjective,
        intent_json: dict[str, Any],
        daily_budget: Decimal,
        currency: str,
        video_id: int | None = None,
        validated_targeting_json: dict[str, Any] | None = None,
        status: DraftStatus = DraftStatus.DRAFT,
    ) -> DraftRecord:
        now = _utc_now_iso()
        with self.connect() as conn:
            cursor = conn.execute(
                """
                INSERT INTO drafts (
                    video_id, prompt_text, objective, intent_json, validated_targeting_json,
                    daily_budget, currency, status, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    video_id,
                    prompt_text,
                    objective.value,
                    json.dumps(intent_json, ensure_ascii=False),
                    json.dumps(validated_targeting_json, ensure_ascii=False)
                    if validated_targeting_json is not None
                    else None,
                    float(daily_budget),
                    currency.upper(),
                    status.value,
                    now,
                    now,
                ),
            )
            row = conn.execute("SELECT * FROM drafts WHERE id = ?", (cursor.lastrowid,)).fetchone()
            return self._row_to_draft(row)

    def get_draft(self, draft_id: int) -> DraftRecord | None:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM drafts WHERE id = ?", (draft_id,)).fetchone()
            return self._row_to_draft(row) if row else None

    def list_drafts(self, limit: int = 50) -> list[DraftRecord]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM drafts WHERE status != 'REJECTED' ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
            return [self._row_to_draft(row) for row in rows]

    def get_latest_draft_id_for_angle(self, angle_or_niche: str) -> int | None:
        """Resuelve el `draft_id` más reciente (no rechazado) compatible con el ángulo indicado."""
        target = angle_or_niche.strip().lower()
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT id, intent_json FROM drafts WHERE status != 'REJECTED' ORDER BY id DESC"
            ).fetchall()
        for row in rows:
            try:
                intent_data = json.loads(row["intent_json"]) if row["intent_json"] else {}
            except (TypeError, ValueError):
                intent_data = {}
            angle = str(intent_data.get("audience_angle") or "").lower()
            inner = intent_data.get("intent") if isinstance(intent_data.get("intent"), dict) else {}
            niche = str(inner.get("niche") or intent_data.get("niche") or "").lower()
            if target in ("epigenetic_health", "wellness_clients"):
                if angle == "wellness_clients" or "epigenet" in niche:
                    return int(row["id"])
            elif target in ("mlm_wellness_business", "business_partners"):
                if angle == "business_partners" or "mlm" in niche:
                    return int(row["id"])
            elif target == "hybrid":
                if angle == "hybrid":
                    return int(row["id"])
            else:
                return int(row["id"])
        return None

    def update_draft_status(
        self,
        draft_id: int,
        status: DraftStatus,
        *,
        video_id: int | None = None,
    ) -> DraftRecord | None:
        """Actualiza el estado de un borrador y opcionalmente vincula un video."""
        now = _utc_now_iso()
        with self.connect() as conn:
            conn.execute(
                """
                UPDATE drafts
                SET status = ?,
                    video_id = COALESCE(?, video_id),
                    updated_at = ?
                WHERE id = ?
                """,
                (status.value, video_id, now, draft_id),
            )
            row = conn.execute("SELECT * FROM drafts WHERE id = ?", (draft_id,)).fetchone()
            return self._row_to_draft(row) if row else None

    # ------------------------------------------------------------------
    # Campaigns
    # ------------------------------------------------------------------

    def create_campaign(
        self,
        *,
        idempotency_key: str,
        name: str,
        objective: CampaignObjective,
        destination_type: DestinationType,
        optimization_goal: OptimizationGoal,
        daily_budget: Decimal,
        currency: str,
        creative_source_type: CreativeSourceType,
        draft_id: int | None = None,
        video_id: int | None = None,
        meta_campaign_id: str | None = None,
        meta_adset_id: str | None = None,
        meta_creative_id: str | None = None,
        meta_ad_id: str | None = None,
        effective_object_story_id: str | None = None,
        start_time: datetime | None = None,
        end_time: datetime | None = None,
    ) -> CampaignRecord:
        now = _utc_now_iso()
        start_iso = start_time.isoformat(timespec="seconds") if start_time is not None else None
        end_iso = end_time.isoformat(timespec="seconds") if end_time is not None else None
        with self.connect() as conn:
            try:
                cursor = conn.execute(
                    """
                    INSERT INTO campaigns (
                        draft_id, video_id, idempotency_key, name, objective, destination_type,
                        optimization_goal, daily_budget, currency, status, meta_campaign_id,
                        meta_adset_id, meta_creative_id, meta_ad_id, creative_source_type,
                        effective_object_story_id, start_time, end_time, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'PAUSED', ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        draft_id,
                        video_id,
                        idempotency_key,
                        name,
                        objective.value,
                        destination_type.value,
                        optimization_goal.value,
                        float(daily_budget),
                        currency.upper(),
                        meta_campaign_id,
                        meta_adset_id,
                        meta_creative_id,
                        meta_ad_id,
                        creative_source_type.value,
                        effective_object_story_id,
                        start_iso,
                        end_iso,
                        now,
                    ),
                )
            except sqlite3.IntegrityError as exc:
                if "idempotency_key" in str(exc):
                    raise IdempotencyConflictError(
                        f"Ya existe una campaña registrada con idempotency_key={idempotency_key}."
                    ) from exc
                raise
            row = conn.execute("SELECT * FROM campaigns WHERE id = ?", (cursor.lastrowid,)).fetchone()
            return self._row_to_campaign(row)

    def get_campaign(self, campaign_id: int) -> CampaignRecord | None:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM campaigns WHERE id = ?", (campaign_id,)).fetchone()
            return self._row_to_campaign(row) if row else None

    def get_campaign_by_idempotency_key(self, idempotency_key: str) -> CampaignRecord | None:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM campaigns WHERE idempotency_key = ?", (idempotency_key,)
            ).fetchone()
            return self._row_to_campaign(row) if row else None

    def list_campaigns(self, limit: int = 50) -> list[CampaignRecord]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM campaigns ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
            return [self._row_to_campaign(row) for row in rows]

    # ------------------------------------------------------------------
    # Metrics
    # ------------------------------------------------------------------

    def record_metric(
        self,
        *,
        campaign_id: int,
        metric_date: date,
        impressions: int = 0,
        clicks: int = 0,
        spend: Decimal = Decimal(0),
        conversations_started: int = 0,
        cost_per_conversation: Decimal | None = None,
        ctr: Decimal | None = None,
        raw_json: dict[str, Any] | None = None,
    ) -> MetricRecord:
        now = _utc_now_iso()
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO metrics (
                    campaign_id, metric_date, impressions, clicks, spend,
                    conversations_started, cost_per_conversation, ctr, raw_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(campaign_id, metric_date) DO UPDATE SET
                    impressions = excluded.impressions,
                    clicks = excluded.clicks,
                    spend = excluded.spend,
                    conversations_started = excluded.conversations_started,
                    cost_per_conversation = excluded.cost_per_conversation,
                    ctr = excluded.ctr,
                    raw_json = excluded.raw_json;
                """,
                (
                    campaign_id,
                    metric_date.isoformat(),
                    impressions,
                    clicks,
                    float(spend),
                    conversations_started,
                    float(cost_per_conversation) if cost_per_conversation is not None else None,
                    float(ctr) if ctr is not None else None,
                    json.dumps(raw_json or {}, ensure_ascii=False),
                    now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM metrics WHERE campaign_id = ? AND metric_date = ?",
                (campaign_id, metric_date.isoformat()),
            ).fetchone()
            return self._row_to_metric(row)

    def list_metrics(self, campaign_id: int) -> list[MetricRecord]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM metrics WHERE campaign_id = ? ORDER BY metric_date DESC",
                (campaign_id,),
            ).fetchall()
            return [self._row_to_metric(row) for row in rows]

    # ------------------------------------------------------------------
    # Winning segments
    # ------------------------------------------------------------------

    def save_winning_segment(
        self,
        *,
        niche: str,
        country_code: str,
        objective: CampaignObjective,
        targeting_json: dict[str, Any],
        avg_cost_per_conversation: Decimal,
        total_conversations: int,
        total_spend: Decimal,
        score: float,
        campaign_id: int | None = None,
    ) -> WinningSegmentRecord:
        now = _utc_now_iso()
        with self.connect() as conn:
            cursor = conn.execute(
                """
                INSERT INTO winning_segments (
                    campaign_id, niche, country_code, objective, targeting_json,
                    avg_cost_per_conversation, total_conversations, total_spend, score, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    campaign_id,
                    niche,
                    country_code.upper(),
                    objective.value,
                    json.dumps(targeting_json, ensure_ascii=False),
                    float(avg_cost_per_conversation),
                    total_conversations,
                    float(total_spend),
                    score,
                    now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM winning_segments WHERE id = ?", (cursor.lastrowid,)
            ).fetchone()
            return self._row_to_winning_segment(row)

    def list_winning_segments(self, limit: int = 20) -> list[WinningSegmentRecord]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM winning_segments ORDER BY score DESC, id DESC LIMIT ?",
                (limit,),
            ).fetchall()
            return [self._row_to_winning_segment(row) for row in rows]

    def get_winning_segment(self, winner_id: int) -> WinningSegmentRecord | None:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM winning_segments WHERE id = ?",
                (winner_id,),
            ).fetchone()
            return self._row_to_winning_segment(row) if row else None

    # ------------------------------------------------------------------
    # Idempotency keys
    # ------------------------------------------------------------------

    def register_idempotency_key(self, key: str, operation: str, request_hash: str) -> None:
        """Registra una clave de idempotencia o falla si ya fue usada/en progreso."""
        now = _utc_now_iso()
        with self.connect() as conn:
            existing = conn.execute(
                "SELECT status, operation FROM idempotency_keys WHERE key = ?",
                (key,),
            ).fetchone()
            if existing is not None:
                if existing["status"] in ("IN_PROGRESS", "COMPLETED"):
                    raise IdempotencyConflictError(
                        f"Operación '{existing['operation']}' ya registrada con idempotency_key='{key}' "
                        f"(estado={existing['status']})."
                    )
                conn.execute(
                    """
                    UPDATE idempotency_keys
                    SET operation = ?, request_hash = ?, status = 'IN_PROGRESS', response_json = NULL, updated_at = ?
                    WHERE key = ?
                    """,
                    (operation, request_hash, now, key),
                )
                return

            conn.execute(
                """
                INSERT INTO idempotency_keys (key, operation, request_hash, response_json, status, created_at, updated_at)
                VALUES (?, ?, ?, NULL, 'IN_PROGRESS', ?, ?)
                """,
                (key, operation, request_hash, now, now),
            )

    def complete_idempotency_key(self, key: str, response_payload: dict[str, Any]) -> None:
        now = _utc_now_iso()
        with self.connect() as conn:
            conn.execute(
                """
                UPDATE idempotency_keys
                SET status = 'COMPLETED', response_json = ?, updated_at = ?
                WHERE key = ?
                """,
                (json.dumps(response_payload, ensure_ascii=False, default=str), now, key),
            )

    def fail_idempotency_key(self, key: str, error_message: str) -> None:
        now = _utc_now_iso()
        with self.connect() as conn:
            conn.execute(
                """
                UPDATE idempotency_keys
                SET status = 'FAILED', response_json = ?, updated_at = ?
                WHERE key = ?
                """,
                (json.dumps({"error": error_message}, ensure_ascii=False), now, key),
            )

    def get_idempotency_record(self, key: str) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM idempotency_keys WHERE key = ?", (key,)).fetchone()
            return dict(row) if row else None

    # ------------------------------------------------------------------
    # Row mappers
    # ------------------------------------------------------------------

    @staticmethod
    def _row_to_video(row: sqlite3.Row) -> VideoRecord:
        return VideoRecord(
            id=row["id"],
            local_path=row["local_path"],
            processed_path=row["processed_path"],
            file_sha256=row["file_sha256"],
            duration_sec=row["duration_sec"],
            width=row["width"],
            height=row["height"],
            meta_video_id=row["meta_video_id"],
            effective_object_story_id=row["effective_object_story_id"],
            status=VideoStatus(row["status"]),
            created_at=datetime.fromisoformat(row["created_at"]),
            updated_at=datetime.fromisoformat(row["updated_at"]),
        )

    @staticmethod
    def _row_to_draft(row: sqlite3.Row) -> DraftRecord:
        return DraftRecord(
            id=row["id"],
            video_id=row["video_id"],
            prompt_text=row["prompt_text"],
            objective=CampaignObjective(row["objective"]),
            intent_json=json.loads(row["intent_json"]),
            validated_targeting_json=json.loads(row["validated_targeting_json"])
            if row["validated_targeting_json"]
            else None,
            daily_budget=Decimal(str(row["daily_budget"])),
            currency=row["currency"],
            status=DraftStatus(row["status"]),
            created_at=datetime.fromisoformat(row["created_at"]),
            updated_at=datetime.fromisoformat(row["updated_at"]),
        )

    @staticmethod
    def _row_to_campaign(row: sqlite3.Row) -> CampaignRecord:
        keys = row.keys()
        raw_start = row["start_time"] if "start_time" in keys else None
        raw_end = row["end_time"] if "end_time" in keys else None
        return CampaignRecord(
            id=row["id"],
            draft_id=row["draft_id"],
            video_id=row["video_id"],
            idempotency_key=row["idempotency_key"],
            name=row["name"],
            objective=CampaignObjective(row["objective"]),
            destination_type=DestinationType(row["destination_type"]),
            optimization_goal=OptimizationGoal(row["optimization_goal"]),
            daily_budget=Decimal(str(row["daily_budget"])),
            currency=row["currency"],
            status=row["status"],
            meta_campaign_id=row["meta_campaign_id"],
            meta_adset_id=row["meta_adset_id"],
            meta_creative_id=row["meta_creative_id"],
            meta_ad_id=row["meta_ad_id"],
            creative_source_type=CreativeSourceType(row["creative_source_type"]),
            effective_object_story_id=row["effective_object_story_id"],
            start_time=datetime.fromisoformat(raw_start) if raw_start else None,
            end_time=datetime.fromisoformat(raw_end) if raw_end else None,
            created_at=datetime.fromisoformat(row["created_at"]),
        )

    @staticmethod
    def _row_to_metric(row: sqlite3.Row) -> MetricRecord:
        return MetricRecord(
            id=row["id"],
            campaign_id=row["campaign_id"],
            metric_date=date.fromisoformat(row["metric_date"]),
            impressions=row["impressions"],
            clicks=row["clicks"],
            spend=Decimal(str(row["spend"])),
            conversations_started=row["conversations_started"],
            cost_per_conversation=Decimal(str(row["cost_per_conversation"]))
            if row["cost_per_conversation"] is not None
            else None,
            ctr=Decimal(str(row["ctr"])) if row["ctr"] is not None else None,
            raw_json=json.loads(row["raw_json"]),
            created_at=datetime.fromisoformat(row["created_at"]),
        )

    @staticmethod
    def _row_to_winning_segment(row: sqlite3.Row) -> WinningSegmentRecord:
        return WinningSegmentRecord(
            id=row["id"],
            campaign_id=row["campaign_id"],
            niche=row["niche"],
            country_code=row["country_code"],
            objective=CampaignObjective(row["objective"]),
            targeting_json=json.loads(row["targeting_json"]),
            avg_cost_per_conversation=Decimal(str(row["avg_cost_per_conversation"])),
            total_conversations=row["total_conversations"],
            total_spend=Decimal(str(row["total_spend"])),
            score=float(row["score"]),
            created_at=datetime.fromisoformat(row["created_at"]),
        )

    # ------------------------------------------------------------------
    # Organic Snapshots (Fase 6)
    # ------------------------------------------------------------------

    def save_organic_snapshot(
        self,
        *,
        page_id: str,
        meta_video_id: str,
        snapshot_date: date,
        views: int = 0,
        post_id: str | None = None,
        effective_object_story_id: str | None = None,
        duration_sec: float | None = None,
        is_eligible_for_promotion: bool | None = None,
        suggested_angle: str | None = None,
        score: float | None = None,
        raw_json: dict[str, Any] | None = None,
    ) -> OrganicSnapshotRecord:
        now = _utc_now_iso()
        eligible_int = None if is_eligible_for_promotion is None else (1 if is_eligible_for_promotion else 0)
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO organic_snapshots (
                    page_id, meta_video_id, post_id, effective_object_story_id,
                    snapshot_date, views, duration_sec, is_eligible_for_promotion,
                    suggested_angle, score, raw_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(meta_video_id, snapshot_date) DO UPDATE SET
                    page_id = excluded.page_id,
                    post_id = excluded.post_id,
                    effective_object_story_id = excluded.effective_object_story_id,
                    views = excluded.views,
                    duration_sec = excluded.duration_sec,
                    is_eligible_for_promotion = excluded.is_eligible_for_promotion,
                    suggested_angle = excluded.suggested_angle,
                    score = excluded.score,
                    raw_json = excluded.raw_json;
                """,
                (
                    page_id,
                    meta_video_id,
                    post_id,
                    effective_object_story_id,
                    snapshot_date.isoformat(),
                    max(0, int(views)),
                    duration_sec,
                    eligible_int,
                    suggested_angle,
                    score,
                    json.dumps(raw_json or {}, ensure_ascii=False),
                    now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM organic_snapshots WHERE meta_video_id = ? AND snapshot_date = ?",
                (meta_video_id, snapshot_date.isoformat()),
            ).fetchone()
            return self._row_to_organic_snapshot(row)

    def get_previous_organic_snapshot(
        self,
        meta_video_id: str,
        *,
        before_date: date,
    ) -> OrganicSnapshotRecord | None:
        with self.connect() as conn:
            row = conn.execute(
                """
                SELECT * FROM organic_snapshots
                WHERE meta_video_id = ? AND snapshot_date < ?
                ORDER BY snapshot_date DESC
                LIMIT 1
                """,
                (meta_video_id, before_date.isoformat()),
            ).fetchone()
            return self._row_to_organic_snapshot(row) if row else None

    def list_organic_snapshots(self, limit: int = 50) -> list[OrganicSnapshotRecord]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM organic_snapshots ORDER BY snapshot_date DESC, id DESC LIMIT ?",
                (limit,),
            ).fetchall()
            return [self._row_to_organic_snapshot(row) for row in rows]

    @staticmethod
    def _row_to_organic_snapshot(row: sqlite3.Row) -> OrganicSnapshotRecord:
        eligible_raw = row["is_eligible_for_promotion"]
        return OrganicSnapshotRecord(
            id=row["id"],
            page_id=row["page_id"],
            meta_video_id=row["meta_video_id"],
            post_id=row["post_id"],
            effective_object_story_id=row["effective_object_story_id"],
            snapshot_date=date.fromisoformat(row["snapshot_date"]),
            views=int(row["views"]),
            duration_sec=float(row["duration_sec"]) if row["duration_sec"] is not None else None,
            is_eligible_for_promotion=None if eligible_raw is None else bool(eligible_raw),
            suggested_angle=row["suggested_angle"],
            score=float(row["score"]) if row["score"] is not None else None,
            raw_json=json.loads(row["raw_json"]),
            created_at=datetime.fromisoformat(row["created_at"]),
        )

    # ------------------------------------------------------------------
    # Campaign Ads (multi-anuncio) & Organic Video Catalog (v3)
    # ------------------------------------------------------------------

    def add_campaign_ad(
        self,
        *,
        campaign_id: int,
        creative_source_type: CreativeSourceType,
        ad_name: str,
        meta_creative_id: str | None = None,
        meta_ad_id: str | None = None,
        creative_source_id: str | None = None,
    ) -> CampaignAdRecord:
        now = _utc_now_iso()
        with self.connect() as conn:
            cursor = conn.execute(
                """
                INSERT INTO campaign_ads (
                    campaign_id, meta_creative_id, meta_ad_id,
                    creative_source_type, creative_source_id, ad_name, status, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, 'PAUSED', ?)
                """,
                (
                    campaign_id,
                    meta_creative_id,
                    meta_ad_id,
                    creative_source_type.value,
                    creative_source_id,
                    ad_name,
                    now,
                ),
            )
            row = conn.execute("SELECT * FROM campaign_ads WHERE id = ?", (cursor.lastrowid,)).fetchone()
            return self._row_to_campaign_ad(row)

    def list_campaign_ads(self, campaign_id: int) -> list[CampaignAdRecord]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM campaign_ads WHERE campaign_id = ? ORDER BY id ASC",
                (campaign_id,),
            ).fetchall()
            return [self._row_to_campaign_ad(row) for row in rows]

    def get_promoted_video_ids(self) -> set[str]:
        """Devuelve todos los `meta_video_id` y `story_id` ya pautados en campañas locales."""
        promoted: set[str] = set()
        with self.connect() as conn:
            for row in conn.execute(
                "SELECT creative_source_id FROM campaign_ads WHERE creative_source_id IS NOT NULL"
            ).fetchall():
                val = str(row[0]).strip()
                if val:
                    promoted.add(val)
                    if "_" in val:
                        promoted.add(val.split("_", 1)[1])
            for row in conn.execute(
                "SELECT effective_object_story_id FROM campaigns WHERE effective_object_story_id IS NOT NULL"
            ).fetchall():
                val = str(row[0]).strip()
                if val:
                    promoted.add(val)
                    if "_" in val:
                        promoted.add(val.split("_", 1)[1])
            for row in conn.execute(
                """
                SELECT v.meta_video_id, v.effective_object_story_id
                FROM videos v
                INNER JOIN campaigns c ON c.video_id = v.id
                """
            ).fetchall():
                for col in row:
                    if col:
                        promoted.add(str(col).strip())
        return promoted

    def upsert_organic_video(
        self,
        *,
        meta_video_id: str,
        page_id: str,
        post_id: str | None = None,
        effective_object_story_id: str | None = None,
        thumbnail_url: str | None = None,
        title: str | None = None,
        description: str = "",
        permalink_url: str | None = None,
        created_time: datetime | None = None,
        duration_sec: float | None = None,
        views: int = 0,
        views_per_day: float = 0.0,
        views_delta: int | None = None,
        is_eligible_for_promotion: bool | None = None,
        video_status: str = "ready",
        placement_mode: str = "facebook_instagram_stories",
        suggested_angle: str = "general",
        policy_warnings: list[str] | None = None,
        score: float = 0.0,
        score_breakdown: dict[str, float] | None = None,
        reasons: list[str] | None = None,
    ) -> OrganicVideoCatalogRecord:
        now = _utc_now_iso()
        eligible_int = None if is_eligible_for_promotion is None else (1 if is_eligible_for_promotion else 0)
        created_iso = created_time.isoformat() if created_time is not None else None
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO organic_videos (
                    meta_video_id, page_id, post_id, effective_object_story_id,
                    thumbnail_url, title, description, permalink_url, created_time,
                    duration_sec, views, views_per_day, views_delta,
                    is_eligible_for_promotion, video_status, placement_mode,
                    suggested_angle, policy_warnings_json, score,
                    score_breakdown_json, reasons_json, synced_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(meta_video_id) DO UPDATE SET
                    page_id = excluded.page_id,
                    post_id = COALESCE(excluded.post_id, organic_videos.post_id),
                    effective_object_story_id = COALESCE(excluded.effective_object_story_id, organic_videos.effective_object_story_id),
                    thumbnail_url = COALESCE(excluded.thumbnail_url, organic_videos.thumbnail_url),
                    title = COALESCE(excluded.title, organic_videos.title),
                    description = excluded.description,
                    permalink_url = COALESCE(excluded.permalink_url, organic_videos.permalink_url),
                    created_time = COALESCE(excluded.created_time, organic_videos.created_time),
                    duration_sec = COALESCE(excluded.duration_sec, organic_videos.duration_sec),
                    views = excluded.views,
                    views_per_day = excluded.views_per_day,
                    views_delta = excluded.views_delta,
                    is_eligible_for_promotion = COALESCE(excluded.is_eligible_for_promotion, organic_videos.is_eligible_for_promotion),
                    video_status = excluded.video_status,
                    placement_mode = excluded.placement_mode,
                    suggested_angle = excluded.suggested_angle,
                    policy_warnings_json = excluded.policy_warnings_json,
                    score = excluded.score,
                    score_breakdown_json = excluded.score_breakdown_json,
                    reasons_json = excluded.reasons_json,
                    synced_at = excluded.synced_at;
                """,
                (
                    meta_video_id,
                    page_id,
                    post_id,
                    effective_object_story_id,
                    thumbnail_url,
                    title,
                    description,
                    permalink_url,
                    created_iso,
                    duration_sec,
                    max(0, int(views)),
                    float(views_per_day),
                    views_delta,
                    eligible_int,
                    video_status,
                    placement_mode,
                    suggested_angle,
                    json.dumps(policy_warnings or [], ensure_ascii=False),
                    float(score),
                    json.dumps(score_breakdown or {}, ensure_ascii=False),
                    json.dumps(reasons or [], ensure_ascii=False),
                    now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM organic_videos WHERE meta_video_id = ?",
                (meta_video_id,),
            ).fetchone()
            return self._row_to_organic_video(row)

    def get_organic_video(self, meta_video_id: str) -> OrganicVideoCatalogRecord | None:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM organic_videos WHERE meta_video_id = ?",
                (meta_video_id,),
            ).fetchone()
            return self._row_to_organic_video(row) if row else None

    def list_organic_videos(
        self,
        *,
        angle: str | None = None,
        min_views: int = 0,
        only_promotable: bool = False,
        hide_promoted: bool = False,
        limit: int = 200,
    ) -> list[OrganicVideoCatalogRecord]:
        clauses: list[str] = ["views >= ?"]
        params: list[Any] = [max(0, int(min_views))]
        if angle and angle.strip():
            clauses.append("suggested_angle = ?")
            params.append(angle.strip().lower())
        if only_promotable:
            clauses.append("(is_eligible_for_promotion IS NULL OR is_eligible_for_promotion = 1)")
        sql = (
            "SELECT * FROM organic_videos WHERE "
            + " AND ".join(clauses)
            + " ORDER BY score DESC, views DESC LIMIT ?"
        )
        params.append(limit)
        with self.connect() as conn:
            rows = conn.execute(sql, tuple(params)).fetchall()
        records = [self._row_to_organic_video(row) for row in rows]
        if hide_promoted:
            promoted = self.get_promoted_video_ids()
            records = [
                rec
                for rec in records
                if rec.meta_video_id not in promoted
                and (not rec.effective_object_story_id or rec.effective_object_story_id not in promoted)
            ]
        return records

    @staticmethod
    def _row_to_campaign_ad(row: sqlite3.Row) -> CampaignAdRecord:
        return CampaignAdRecord(
            id=row["id"],
            campaign_id=row["campaign_id"],
            meta_creative_id=row["meta_creative_id"],
            meta_ad_id=row["meta_ad_id"],
            creative_source_type=CreativeSourceType(row["creative_source_type"]),
            creative_source_id=row["creative_source_id"],
            ad_name=row["ad_name"],
            status=row["status"],
            created_at=datetime.fromisoformat(row["created_at"]),
        )

    @staticmethod
    def _row_to_organic_video(row: sqlite3.Row) -> OrganicVideoCatalogRecord:
        eligible_raw = row["is_eligible_for_promotion"]
        created_raw = row["created_time"]
        return OrganicVideoCatalogRecord(
            meta_video_id=row["meta_video_id"],
            page_id=row["page_id"],
            post_id=row["post_id"],
            effective_object_story_id=row["effective_object_story_id"],
            thumbnail_url=row["thumbnail_url"],
            title=row["title"],
            description=row["description"] or "",
            permalink_url=row["permalink_url"],
            created_time=datetime.fromisoformat(created_raw) if created_raw else None,
            duration_sec=float(row["duration_sec"]) if row["duration_sec"] is not None else None,
            views=int(row["views"]),
            views_per_day=float(row["views_per_day"]),
            views_delta=int(row["views_delta"]) if row["views_delta"] is not None else None,
            is_eligible_for_promotion=None if eligible_raw is None else bool(eligible_raw),
            video_status=row["video_status"],
            placement_mode=row["placement_mode"],
            suggested_angle=row["suggested_angle"],
            policy_warnings=json.loads(row["policy_warnings_json"]),
            score=float(row["score"]),
            score_breakdown=json.loads(row["score_breakdown_json"]),
            reasons=json.loads(row["reasons_json"]),
            synced_at=datetime.fromisoformat(row["synced_at"]),
        )
