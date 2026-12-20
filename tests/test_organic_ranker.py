"""Pruebas unitarias de `discovery/organic_ranker.py` (Fase 6, solo GET)."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import httpx

from discovery.organic_ranker import OrganicVideoRanker
from shared.config import Settings
from shared.db import Database
from shared.meta_client import MetaClient
from shared.models import (
    CampaignObjective,
    CreativeSourceType,
    DestinationType,
    DraftStatus,
    OptimizationGoal,
)


def test_organic_ranker_smoothed_velocity_only_get_and_403_degradation(
    settings: Settings,
    tmp_db: Database,
) -> None:
    now = datetime(2026, 12, 19, 18, 0, tzinfo=UTC)
    methods_seen: list[str] = []
    eligibility_lookups: list[str] = []

    d_health = tmp_db.create_draft(
        prompt_text="Suplementos de nutrición epigenética",
        objective=CampaignObjective.OUTCOME_ENGAGEMENT,
        intent_json={"audience_angle": "wellness_clients", "intent": {"niche": "epigenetic_health"}},
        daily_budget=Decimal("80.00"),
        currency="MXN",
        status=DraftStatus.VALIDATED,
    )
    d_biz = tmp_db.create_draft(
        prompt_text="Socios para emprendimiento de bienestar",
        objective=CampaignObjective.OUTCOME_ENGAGEMENT,
        intent_json={"audience_angle": "business_partners", "intent": {"niche": "mlm_wellness_business"}},
        daily_budget=Decimal("80.00"),
        currency="MXN",
        status=DraftStatus.VALIDATED,
    )

    # Snapshot previo para verificar views_delta
    tmp_db.save_organic_snapshot(
        page_id=settings.meta_page_id or "987654321",
        meta_video_id="101",
        snapshot_date=date(2026, 12, 18),
        views=260,
    )

    page_id = settings.meta_page_id or "987654321"

    def handler(request: httpx.Request) -> httpx.Response:
        methods_seen.append(request.method)
        path = request.url.path
        if path.endswith(f"/{page_id}") and request.method == "GET":
            return httpx.Response(200, json={"id": page_id, "access_token": "page_tok"})
        if path.endswith(f"/{page_id}/videos"):
            assert request.headers.get("Authorization") == "Bearer page_tok"
            assert "access_token" not in request.url.params
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "id": "101",
                            "post_id": "501",
                            "description": "Nutrición epigenética y bienestar celular respaldado científicamente",
                            "length": 98.7,
                            "created_time": (now - timedelta(days=10)).isoformat(),
                            "views": 300,
                            "permalink_url": "/reel/101/",
                            "status": {"video_status": "ready"},
                        },
                        {
                            "id": "102",
                            "post_id": "502",
                            "description": "Video recién subido de suplementos",
                            "length": 35.0,
                            "created_time": (now - timedelta(hours=2)).isoformat(),
                            "views": 10,
                            "permalink_url": "/reel/102/",
                            "status": {"video_status": "ready"},
                        },
                        {
                            "id": "103",
                            "post_id": "503",
                            "description": "Proyecto de distribución y emprendimiento en bienestar",
                            "length": 50.0,
                            "created_time": (now - timedelta(days=80)).isoformat(),
                            "views": 950,
                            "permalink_url": "/reel/103/",
                            "status": {"video_status": "ready"},
                        },
                        {
                            "id": "104",
                            "post_id": None,
                            "description": "Suplementos sin post_id",
                            "length": 45.0,
                            "created_time": (now - timedelta(days=20)).isoformat(),
                            "views": 120,
                            "permalink_url": "/reel/104/",
                            "status": {"video_status": "ready"},
                        },
                    ]
                },
            )
        if path.endswith(f"/{page_id}/published_posts"):
            assert request.headers.get("Authorization") == "Bearer page_tok"
            assert "access_token" not in request.url.params
            # 103 no aparece en el lote reciente para validar lookup puntual
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "id": f"{page_id}_501",
                            "is_eligible_for_promotion": True,
                            "attachments": {"data": [{"target": {"id": "101"}}]},
                        },
                        {
                            "id": f"{page_id}_502",
                            "is_eligible_for_promotion": True,
                            "attachments": {"data": [{"target": {"id": "102"}}]},
                        },
                    ]
                },
            )
        if path.endswith(f"/{page_id}_503"):
            eligibility_lookups.append(path)
            return httpx.Response(200, json={"id": f"{page_id}_503", "is_eligible_for_promotion": True})
        if path.endswith("/video_insights"):
            return httpx.Response(
                403,
                json={"error": {"code": 200, "message": "read_insights permission missing"}},
            )
        return httpx.Response(404)

    http = httpx.Client(transport=httpx.MockTransport(handler))
    ranker = OrganicVideoRanker(
        settings=settings,
        db=tmp_db,
        meta_client=MetaClient(settings=settings, db=tmp_db, http_client=http),
        now_utc=now,
    )
    report = ranker.discover(limit=10, top=4, save_snapshot=True)

    assert set(methods_seen) == {"GET"}
    assert report.insights_available is False
    assert report.snapshots_saved == 4
    assert len(eligibility_lookups) == 1

    # El video recién subido (102, 10 vistas) NO debe superar a 101 ni a 103 gracias al suavizado +7
    order = [c.meta_video_id for c in report.candidates]
    assert order.index("101") < order.index("102")
    assert order.index("103") < order.index("102")

    c101 = next(c for c in report.candidates if c.meta_video_id == "101")
    assert c101.views_delta == 40
    assert c101.placement_mode == "facebook_only"
    assert c101.suggested_angle == "epigenetic_health"
    assert c101.suggested_draft_id == d_health.id
    assert f"--draft-id {d_health.id}" in c101.suggested_launch_command
    assert "--facebook-only" in c101.suggested_launch_command
    # Alerta de policy_guard estrictamente informativa (no excluye el video)
    assert len(c101.policy_warnings) >= 1

    c103 = next(c for c in report.candidates if c.meta_video_id == "103")
    assert c103.is_eligible_for_promotion is True
    assert c103.placement_mode == "facebook_instagram_stories"
    assert c103.suggested_angle == "mlm_wellness_business"
    assert c103.suggested_draft_id == d_biz.id
    assert "--facebook-only" not in c103.suggested_launch_command

    c104 = next(c for c in report.candidates if c.meta_video_id == "104")
    assert c104.is_eligible_for_promotion is None
    assert c104.video_status == "ready"


def test_organic_ranker_filters_min_views_duration_angle_and_promotable(
    settings: Settings,
    tmp_db: Database,
) -> None:
    from discovery.organic_ranker import MockDiscoveryMetaClient

    ranker = OrganicVideoRanker(
        settings=settings,
        db=tmp_db,
        meta_client=MockDiscoveryMetaClient(settings=settings, db=tmp_db),
    )
    report = ranker.discover(
        limit=10,
        top=5,
        angle="epigenetic_health",
        min_views=100,
        max_duration=120.0,
        only_promotable=True,
    )
    ids = [c.meta_video_id for c in report.candidates]
    assert "900001" in ids
    assert "900002" not in ids  # angle=mlm_wellness_business
    assert "900003" not in ids  # duration > 120
    assert "900004" not in ids  # views < 100
    assert "900005" not in ids  # is_eligible_for_promotion=False


def test_organic_ranker_paginates_history_and_populates_visual_reasons(
    settings: Settings,
    tmp_db: Database,
) -> None:
    now = datetime(2026, 12, 19, 18, 0, tzinfo=UTC)
    page_id = settings.meta_page_id or "987654321"
    camp = tmp_db.create_campaign(
        idempotency_key="launch:already_used",
        name="Prev",
        objective=CampaignObjective.OUTCOME_ENGAGEMENT,
        destination_type=DestinationType.WHATSAPP,
        optimization_goal=OptimizationGoal.CONVERSATIONS,
        daily_budget=Decimal("80.00"),
        currency="MXN",
        creative_source_type=CreativeSourceType.UPLOADED_VIDEO,
    )
    assert camp.id is not None
    tmp_db.add_campaign_ad(
        campaign_id=camp.id,
        creative_source_type=CreativeSourceType.UPLOADED_VIDEO,
        creative_source_id="201",
        ad_name="Prev Ad",
    )

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        page_param = request.url.params.get("page_num", "1")
        if path.endswith(f"/{page_id}") and request.method == "GET":
            return httpx.Response(200, json={"id": page_id, "access_token": "tok"})
        if path.endswith(f"/{page_id}/videos"):
            if page_param == "1":
                return httpx.Response(
                    200,
                    json={
                        "data": [
                            {
                                "id": "201",
                                "picture": "https://cdn.example/201.jpg",
                                "post_id": "601",
                                "description": "Nutrición epigenética",
                                "length": 83.0,
                                "created_time": (now - timedelta(days=5)).isoformat(),
                                "views": 800,
                                "status": {"video_status": "ready"},
                            }
                        ],
                        "paging": {
                            "next": f"https://graph.facebook.com/v27.0/{page_id}/videos?page_num=2&access_token=tok"
                        },
                    },
                )
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "id": "202",
                            "picture": "https://cdn.example/202.jpg",
                            "post_id": "602",
                            "description": "Emprendimiento de bienestar",
                            "length": 45.0,
                            "created_time": (now - timedelta(days=3)).isoformat(),
                            "views": 600,
                            "status": {"video_status": "ready"},
                        }
                    ],
                },
            )
        if path.endswith(f"/{page_id}/published_posts"):
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "id": f"{page_id}_601",
                            "is_eligible_for_promotion": True,
                            "attachments": {"data": [{"target": {"id": "201"}}]},
                        },
                        {
                            "id": f"{page_id}_602",
                            "is_eligible_for_promotion": True,
                            "attachments": {"data": [{"target": {"id": "202"}}]},
                        },
                    ]
                },
            )
        if path.endswith("/video_insights"):
            return httpx.Response(403, json={"error": {"code": 200, "message": "read_insights missing"}})
        return httpx.Response(404)

    http = httpx.Client(transport=httpx.MockTransport(handler))
    ranker = OrganicVideoRanker(
        settings=settings,
        db=tmp_db,
        meta_client=MetaClient(settings=settings, db=tmp_db, http_client=http),
        now_utc=now,
    )
    report = ranker.discover(fetch_all=True, max_videos=50, top=10, save_snapshot=True)
    assert report.scanned_count == 2
    assert len(tmp_db.list_organic_videos()) == 2
    c201 = next(c for c in report.candidates if c.meta_video_id == "201")
    assert c201.thumbnail_url == "https://cdn.example/201.jpg"
    assert c201.already_promoted is True
    assert set(c201.score_breakdown.keys()) == {"velocity_pts", "volume_pts", "freshness_pts", "delta_bonus_pts"}
    assert any("Solo Facebook" in r for r in c201.reasons)
    c202 = next(c for c in report.candidates if c.meta_video_id == "202")
    assert c202.already_promoted is False
