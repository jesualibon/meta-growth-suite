"""Pruebas de SQLite WAL, migraciones, tablas y unicidad de idempotencia."""

from __future__ import annotations

import sqlite3
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import pytest

from shared.db import Database
from shared.models import (
    CampaignObjective,
    CreativeSourceType,
    DestinationType,
    DraftStatus,
    IdempotencyConflictError,
    OptimizationGoal,
    VideoStatus,
)


def test_sqlite_wal_and_required_tables(tmp_path: Path) -> None:
    db = Database(tmp_path / "wal_check.db")
    db.initialize()
    # Idempotencia de migración al llamar initialize() dos veces
    db.initialize()

    assert db.get_journal_mode() == "wal"
    tables = set(db.list_tables())
    assert {
        "schema_migrations",
        "videos",
        "drafts",
        "campaigns",
        "metrics",
        "winning_segments",
        "idempotency_keys",
        "organic_snapshots",
        "campaign_ads",
        "organic_videos",
    }.issubset(tables)
    assert db.get_applied_migrations() == [
        (1, "001_initial_schema"),
        (2, "002_organic_snapshots"),
        (3, "003_campaign_ads_and_organic_videos"),
        (4, "004_campaign_schedule_columns"),
    ]


def test_full_crud_across_five_core_tables(tmp_db: Database) -> None:
    video = tmp_db.upsert_video(
        local_path="/videos/promo.mp4",
        processed_path="/videos/promo_9x16.mp4",
        file_sha256="a" * 64,
        duration_sec=18.5,
        width=1080,
        height=1920,
        meta_video_id="vid_111",
        effective_object_story_id="page_111_story_222",
        status=VideoStatus.PUBLISHED,
    )
    assert video.id is not None
    assert tmp_db.get_published_story_id(video.id) == "page_111_story_222"

    draft = tmp_db.create_draft(
        video_id=video.id,
        prompt_text="Vender curso de repostería por WhatsApp en MX",
        objective=CampaignObjective.OUTCOME_ENGAGEMENT,
        intent_json={"niche": "Repostería", "interest_seeds": ["Repostería"]},
        validated_targeting_json={"geo_locations": {"countries": ["MX"]}},
        daily_budget=Decimal("12.00"),
        currency="USD",
        status=DraftStatus.VALIDATED,
    )
    assert draft.id is not None
    assert tmp_db.get_draft(draft.id) is not None

    campaign = tmp_db.create_campaign(
        draft_id=draft.id,
        video_id=video.id,
        idempotency_key="launch:camp_001",
        name="Repostería CTWA",
        objective=CampaignObjective.OUTCOME_ENGAGEMENT,
        destination_type=DestinationType.WHATSAPP,
        optimization_goal=OptimizationGoal.CONVERSATIONS,
        daily_budget=Decimal("12.00"),
        currency="USD",
        creative_source_type=CreativeSourceType.EXISTING_POST,
        effective_object_story_id="page_111_story_222",
        meta_campaign_id="12020001",
        meta_adset_id="12020002",
        meta_creative_id="12020003",
        meta_ad_id="12020004",
    )
    assert campaign.id is not None
    assert campaign.status == "PAUSED"
    assert tmp_db.get_campaign_by_idempotency_key("launch:camp_001") is not None

    metric = tmp_db.record_metric(
        campaign_id=campaign.id,
        metric_date=date(2026, 12, 16),
        impressions=1500,
        clicks=65,
        spend=Decimal("6.40"),
        conversations_started=8,
        cost_per_conversation=Decimal("0.80"),
        ctr=Decimal("4.33"),
        raw_json={"source": "mock"},
    )
    assert metric.conversations_started == 8
    assert len(tmp_db.list_metrics(campaign.id)) == 1

    winner = tmp_db.save_winning_segment(
        campaign_id=campaign.id,
        niche="Repostería",
        country_code="MX",
        objective=CampaignObjective.OUTCOME_ENGAGEMENT,
        targeting_json={"interests": [{"id": "1", "name": "Repostería"}]},
        avg_cost_per_conversation=Decimal("0.80"),
        total_conversations=8,
        total_spend=Decimal("6.40"),
        score=92.5,
    )
    assert winner.id is not None
    winners = tmp_db.list_winning_segments()
    assert len(winners) == 1
    assert winners[0].niche == "Repostería"


def test_idempotency_key_conflict_raises(tmp_db: Database) -> None:
    tmp_db.register_idempotency_key("op:1", "create_campaign", "hash_abc")
    with pytest.raises(IdempotencyConflictError):
        tmp_db.register_idempotency_key("op:1", "create_campaign", "hash_abc")

    tmp_db.complete_idempotency_key("op:1", {"meta_campaign_id": "999"})
    with pytest.raises(IdempotencyConflictError):
        tmp_db.register_idempotency_key("op:1", "create_campaign", "hash_abc")

    # Si una clave falló, se permite reintento controlado
    tmp_db.register_idempotency_key("op:2", "create_campaign", "hash_def")
    tmp_db.fail_idempotency_key("op:2", "timeout")
    tmp_db.register_idempotency_key("op:2", "create_campaign", "hash_def")
    rec = tmp_db.get_idempotency_record("op:2")
    assert rec is not None and rec["status"] == "IN_PROGRESS"


def test_sqlite_check_constraint_rejects_non_positive_budget(tmp_db: Database) -> None:
    with pytest.raises(sqlite3.IntegrityError), tmp_db.connect() as conn:
        conn.execute(
            """
            INSERT INTO drafts (prompt_text, objective, intent_json, daily_budget, currency, status, created_at, updated_at)
            VALUES ('test', 'OUTCOME_ENGAGEMENT', '{}', 0, 'USD', 'DRAFT', '2026-01-01', '2026-01-01')
            """
        )


def test_organic_snapshots_upsert_delta_and_latest_draft_lookup(tmp_db: Database) -> None:
    snap1 = tmp_db.save_organic_snapshot(
        page_id="100000000000000",
        meta_video_id="900000000000003",
        post_id="900000000000033",
        effective_object_story_id="100000000000000_900000000000033",
        snapshot_date=date(2026, 12, 18),
        views=250,
        duration_sec=98.7,
        is_eligible_for_promotion=True,
        suggested_angle="epigenetic_health",
        score=72.5,
    )
    assert snap1.views == 250

    # Upsert mismo día actualiza vistas sin duplicar fila
    tmp_db.save_organic_snapshot(
        page_id="100000000000000",
        meta_video_id="900000000000003",
        snapshot_date=date(2026, 12, 18),
        views=270,
        score=75.0,
    )
    assert len(tmp_db.list_organic_snapshots()) == 1

    prev = tmp_db.get_previous_organic_snapshot("900000000000003", before_date=date(2026, 12, 19))
    assert prev is not None and prev.views == 270
    assert tmp_db.get_previous_organic_snapshot("900000000000003", before_date=date(2026, 12, 18)) is None

    d_health = tmp_db.create_draft(
        prompt_text="Suplementos epigenéticos",
        objective=CampaignObjective.OUTCOME_ENGAGEMENT,
        intent_json={"audience_angle": "wellness_clients", "intent": {"niche": "epigenetic_health"}},
        daily_budget=Decimal("80.00"),
        currency="MXN",
        status=DraftStatus.VALIDATED,
    )
    d_biz = tmp_db.create_draft(
        prompt_text="Socios distribución",
        objective=CampaignObjective.OUTCOME_ENGAGEMENT,
        intent_json={"audience_angle": "business_partners", "intent": {"niche": "mlm_wellness_business"}},
        daily_budget=Decimal("80.00"),
        currency="MXN",
        status=DraftStatus.VALIDATED,
    )
    assert tmp_db.get_latest_draft_id_for_angle("epigenetic_health") == d_health.id
    assert tmp_db.get_latest_draft_id_for_angle("mlm_wellness_business") == d_biz.id


def test_campaign_ads_and_organic_video_catalog_v3(tmp_db: Database) -> None:
    camp = tmp_db.create_campaign(
        idempotency_key="launch:v3_multi",
        name="Multi Test",
        objective=CampaignObjective.OUTCOME_ENGAGEMENT,
        destination_type=DestinationType.WHATSAPP,
        optimization_goal=OptimizationGoal.CONVERSATIONS,
        daily_budget=Decimal("80.00"),
        currency="MXN",
        creative_source_type=CreativeSourceType.UPLOADED_VIDEO,
        meta_campaign_id="camp_1",
        meta_adset_id="adset_1",
        meta_creative_id="cr_1",
        meta_ad_id="ad_1",
    )
    assert camp.id is not None
    tmp_db.add_campaign_ad(
        campaign_id=camp.id,
        meta_creative_id="cr_1",
        meta_ad_id="ad_1",
        creative_source_type=CreativeSourceType.UPLOADED_VIDEO,
        creative_source_id="900000000000001",
        ad_name="Ad 1",
    )
    tmp_db.add_campaign_ad(
        campaign_id=camp.id,
        meta_creative_id="cr_2",
        meta_ad_id="ad_2",
        creative_source_type=CreativeSourceType.UPLOADED_VIDEO,
        creative_source_id="900000000000002",
        ad_name="Ad 2",
    )
    ads = tmp_db.list_campaign_ads(camp.id)
    assert len(ads) == 2
    promoted = tmp_db.get_promoted_video_ids()
    assert "900000000000001" in promoted
    assert "900000000000002" in promoted

    tmp_db.upsert_organic_video(
        meta_video_id="900000000000001",
        page_id="100000000000000",
        thumbnail_url="https://cdn.example/1.jpg",
        description="Video ya pautado",
        duration_sec=83.0,
        views=1353,
        views_per_day=20.0,
        is_eligible_for_promotion=True,
        placement_mode="facebook_only",
        suggested_angle="epigenetic_health",
        score=60.0,
        score_breakdown={"velocity_pts": 30.0, "volume_pts": 20.0, "freshness_pts": 10.0},
        reasons=["1,353 vistas"],
    )
    tmp_db.upsert_organic_video(
        meta_video_id="999000",
        page_id="100000000000000",
        thumbnail_url="https://cdn.example/2.jpg",
        description="Video nuevo disponible",
        duration_sec=45.0,
        views=500,
        views_per_day=15.0,
        is_eligible_for_promotion=True,
        placement_mode="facebook_instagram_stories",
        suggested_angle="epigenetic_health",
        score=55.0,
    )
    visible = tmp_db.list_organic_videos(hide_promoted=True)
    assert [v.meta_video_id for v in visible] == ["999000"]


def test_migration_v4_adds_campaign_schedule_columns_idempotently(tmp_db: Database) -> None:
    tmp_db.initialize()
    migrations = tmp_db.get_applied_migrations()
    assert (4, "004_campaign_schedule_columns") in migrations

    tz_local = timezone(timedelta(hours=-6))
    start_dt = datetime(2026, 12, 20, 9, 0, tzinfo=tz_local)
    end_dt = start_dt + timedelta(hours=48)
    camp = tmp_db.create_campaign(
        idempotency_key="launch:v4_sched",
        name="Campaña con fechas",
        objective=CampaignObjective.OUTCOME_ENGAGEMENT,
        destination_type=DestinationType.WHATSAPP,
        optimization_goal=OptimizationGoal.CONVERSATIONS,
        daily_budget=Decimal("80.00"),
        currency="MXN",
        creative_source_type=CreativeSourceType.UPLOADED_VIDEO,
        start_time=start_dt,
        end_time=end_dt,
    )
    assert camp.id is not None
    loaded = tmp_db.get_campaign(camp.id)
    assert loaded is not None
    assert loaded.start_time == start_dt
    assert loaded.end_time == end_dt
    assert loaded.start_time.isoformat(timespec="seconds") == "2026-12-20T09:00:00-06:00"
    assert loaded.end_time.isoformat(timespec="seconds") == "2026-12-22T09:00:00-06:00"

    # Re-ejecutar initialize() debe ser idempotente y conservar datos
    tmp_db.initialize()
    assert tmp_db.get_campaign(camp.id) is not None
