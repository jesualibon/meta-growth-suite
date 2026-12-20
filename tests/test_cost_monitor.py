"""Pruebas unitarias de `segmenter/cost_monitor.py` (Fase 4)."""

from __future__ import annotations

from decimal import Decimal

import httpx
import pytest

from segmenter.campaign_builder import CampaignBuilder, MockLaunchMetaClient
from segmenter.cost_monitor import CostMonitor, MockMonitorMetaClient
from segmenter.intent_parser import IntentParser, MockIntentGenerator
from segmenter.targeting_validator import MockMetaClient, TargetingValidator
from shared.config import Settings
from shared.db import Database
from shared.meta_client import MetaClient
from shared.models import BudgetLimitError, DraftStatus, VideoStatus


def _seed_launched_campaign(settings: Settings, db: Database, *, suffix: str = "1") -> int:
    video = db.upsert_video(
        local_path=f"/tmp/video_{suffix}.mp4",
        processed_path=f"/tmp/video_{suffix}.mp4",
        file_sha256=(suffix * 64)[:64],
        meta_video_id=f"vid_{suffix}",
        effective_object_story_id=f"987654321_story_{suffix}",
        status=VideoStatus.PUBLISHED,
    )
    assert video.id is not None

    parser = IntentParser(
        settings=settings,
        generator=MockIntentGenerator(default_country="MX", max_daily_budget=settings.max_daily_budget),
    )
    mapped = parser.parse(
        f"Vender café artesanal en Monterrey por WhatsApp lote {suffix}",
        daily_budget=Decimal("12.00"),
    )
    validation = TargetingValidator(MockMetaClient(settings=settings, db=db)).validate(mapped)
    draft = db.create_draft(
        video_id=video.id,
        prompt_text=f"Promo café {suffix}",
        objective=mapped.objective,
        intent_json=mapped.model_dump(mode="json"),
        validated_targeting_json=validation.targeting.model_dump(mode="json"),
        daily_budget=mapped.daily_budget,
        currency=mapped.currency,
        status=DraftStatus.VALIDATED,
    )
    assert draft.id is not None

    builder = CampaignBuilder(
        settings=settings,
        db=db,
        meta_client=MockLaunchMetaClient(settings=settings, db=db),
    )
    launched = builder.launch(draft.id, confirmed=True, campaign_name=f"Campaña Café {suffix}")
    return launched.campaign_record_id


def test_sync_and_evaluate_healthy_winner_lifecycle(
    settings: Settings,
    tmp_db: Database,
) -> None:
    campaign_id = _seed_launched_campaign(settings, tmp_db, suffix="a")
    campaign = tmp_db.get_campaign(campaign_id)
    assert campaign is not None and campaign.meta_campaign_id is not None

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        if request.url.path.endswith(f"/{campaign.meta_campaign_id}/insights"):
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "date_start": "2026-12-16",
                            "impressions": "1500",
                            "clicks": "50",
                            "spend": "5.00",
                            "ctr": "3.33",
                            "actions": [
                                {
                                    "action_type": "onsite_conversion.messaging_conversation_started_7d",
                                    "value": "5",
                                }
                            ],
                        },
                        {
                            "date_start": "2026-12-17",
                            "impressions": "1800",
                            "clicks": "60",
                            "spend": "6.00",
                            "ctr": "3.33",
                            "actions": [
                                {
                                    "action_type": "onsite_conversion.messaging_conversation_started_7d",
                                    "value": "6",
                                }
                            ],
                        },
                    ]
                },
            )
        return httpx.Response(404)

    http = httpx.Client(transport=httpx.MockTransport(handler))
    monitor = CostMonitor(
        settings=settings,
        db=tmp_db,
        meta_client=MetaClient(settings=settings, db=tmp_db, http_client=http),
        max_cost_per_conversation=Decimal("2.50"),
    )

    reports = monitor.sync_and_evaluate(campaign_id=campaign_id)
    assert len(reports) == 1
    rep = reports[0]
    assert rep.health_status == "HEALTHY"
    assert rep.total_conversations == 11
    assert rep.total_spend == Decimal("11.00")
    assert rep.avg_cost_per_conversation == Decimal("1.00")
    assert rep.is_winner_candidate is True
    assert len(tmp_db.list_metrics(campaign_id)) == 2

    # Guardar como ganador, listar y aplicar a un nuevo borrador compatible con CampaignBuilder
    winner = monitor.save_winner_from_campaign(campaign_id, niche="Café artesanal", country_code="MX")
    assert winner.id is not None
    listed = monitor.list_winners()
    assert len(listed) == 1 and listed[0].id == winner.id

    applied = monitor.apply_winner_to_draft(
        winner.id,
        daily_budget=Decimal("14.00"),
        video_id=campaign.video_id,
    )
    assert applied.status == DraftStatus.VALIDATED
    assert applied.daily_budget == Decimal("14.00")

    preview = CampaignBuilder(
        settings=settings,
        db=tmp_db,
        meta_client=MockLaunchMetaClient(settings=settings, db=tmp_db),
    ).prepare_launch(applied.draft_id)
    assert preview.blueprint.status == "PAUSED"
    assert preview.uses_social_proof is True

    # Validar bloqueo de presupuesto al aplicar ganador
    with pytest.raises(BudgetLimitError):
        monitor.apply_winner_to_draft(winner.id, daily_budget=Decimal("99.00"))


def test_alerts_high_cost_zero_conversions_and_low_ctr(
    settings: Settings,
    tmp_db: Database,
) -> None:
    camp_high = _seed_launched_campaign(settings, tmp_db, suffix="b")
    camp_zero = _seed_launched_campaign(settings, tmp_db, suffix="c")

    c_high = tmp_db.get_campaign(camp_high)
    c_zero = tmp_db.get_campaign(camp_zero)
    assert c_high and c_high.meta_campaign_id
    assert c_zero and c_zero.meta_campaign_id

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith(f"/{c_high.meta_campaign_id}/insights"):
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "date_start": "2026-12-18",
                            "impressions": "1000",
                            "clicks": "5",
                            "spend": "12.00",
                            "ctr": "0.50",
                            "actions": [
                                {
                                    "action_type": "onsite_conversion.messaging_conversation_started_7d",
                                    "value": "2",
                                }
                            ],
                        }
                    ]
                },
            )
        if request.url.path.endswith(f"/{c_zero.meta_campaign_id}/insights"):
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "date_start": "2026-12-18",
                            "impressions": "900",
                            "clicks": "12",
                            "spend": "8.00",
                            "ctr": "1.33",
                            "actions": [],
                        }
                    ]
                },
            )
        return httpx.Response(404)

    http = httpx.Client(transport=httpx.MockTransport(handler))
    monitor = CostMonitor(
        settings=settings,
        db=tmp_db,
        meta_client=MetaClient(settings=settings, db=tmp_db, http_client=http),
        max_cost_per_conversation=Decimal("2.50"),
        min_ctr_percent=Decimal("1.00"),
    )

    rep_high = monitor.sync_and_evaluate(campaign_id=camp_high)[0]
    codes_high = {a.code for a in rep_high.alerts}
    assert rep_high.health_status == "ALERT"
    assert rep_high.is_winner_candidate is False
    assert "HIGH_COST_PER_CONVERSATION" in codes_high
    assert "LOW_CTR" in codes_high

    rep_zero = monitor.sync_and_evaluate(campaign_id=camp_zero)[0]
    codes_zero = {a.code for a in rep_zero.alerts}
    assert rep_zero.health_status == "ALERT"
    assert "ZERO_CONVERSIONS_SPEND" in codes_zero


def test_mock_monitor_meta_client_deterministic(
    settings: Settings,
    tmp_db: Database,
) -> None:
    campaign_id = _seed_launched_campaign(settings, tmp_db, suffix="d")
    monitor = CostMonitor(
        settings=settings,
        db=tmp_db,
        meta_client=MockMonitorMetaClient(settings=settings, db=tmp_db),
    )
    reports = monitor.sync_and_evaluate(campaign_id=campaign_id, mock=True)
    assert len(reports) == 1
    assert reports[0].mock is True
    assert reports[0].metrics_recorded == 3
    assert reports[0].total_conversations > 0
    assert reports[0].total_video_3s_views > 0
    assert reports[0].total_video_p25_views > 0
    assert reports[0].hook_rate_3s_percent is not None
    assert reports[0].hold_rate_p25_percent is not None


def test_video_retention_metrics_and_weak_hook_alert(
    settings: Settings,
    tmp_db: Database,
) -> None:
    campaign_id = _seed_launched_campaign(settings, tmp_db, suffix="e")
    campaign = tmp_db.get_campaign(campaign_id)
    assert campaign is not None and campaign.meta_campaign_id is not None

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith(f"/{campaign.meta_campaign_id}/insights"):
            assert "video_p25_watched_actions" in request.url.params.get("fields", "")
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "date_start": "2026-12-18",
                            "impressions": "1000",
                            "clicks": "25",
                            "spend": "5.00",
                            "ctr": "2.50",
                            "actions": [
                                {
                                    "action_type": "onsite_conversion.messaging_conversation_started_7d",
                                    "value": "4",
                                },
                                {"action_type": "video_view", "value": "120"},
                            ],
                            "video_p25_watched_actions": [
                                {"action_type": "video_view", "value": "60"}
                            ],
                        }
                    ]
                },
            )
        return httpx.Response(404)

    http = httpx.Client(transport=httpx.MockTransport(handler))
    monitor = CostMonitor(
        settings=settings,
        db=tmp_db,
        meta_client=MetaClient(settings=settings, db=tmp_db, http_client=http),
    )
    rep = monitor.sync_and_evaluate(campaign_id=campaign_id)[0]
    assert rep.total_video_3s_views == 120
    assert rep.total_video_p25_views == 60
    assert rep.hook_rate_3s_percent == Decimal("12.00")
    assert rep.hold_rate_p25_percent == Decimal("50.00")
    assert any(a.code == "WEAK_VIDEO_HOOK" for a in rep.alerts)


def test_video_retention_tolerates_missing_fields_and_zero_division(
    settings: Settings,
    tmp_db: Database,
) -> None:
    campaign_id = _seed_launched_campaign(settings, tmp_db, suffix="f")
    campaign = tmp_db.get_campaign(campaign_id)
    assert campaign is not None and campaign.meta_campaign_id is not None

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith(f"/{campaign.meta_campaign_id}/insights"):
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "date_start": "2026-12-18",
                            "impressions": "0",
                            "clicks": "0",
                            "spend": "0.00",
                            "actions": [{"action_type": "video_view", "value": "not-a-number"}],
                        }
                    ]
                },
            )
        return httpx.Response(404)

    http = httpx.Client(transport=httpx.MockTransport(handler))
    monitor = CostMonitor(
        settings=settings,
        db=tmp_db,
        meta_client=MetaClient(settings=settings, db=tmp_db, http_client=http),
    )
    rep = monitor.sync_and_evaluate(campaign_id=campaign_id)[0]
    assert rep.total_video_3s_views == 0
    assert rep.total_video_p25_views == 0
    assert rep.hook_rate_3s_percent is None
    assert rep.hold_rate_p25_percent is None
    assert rep.avg_ctr is None
