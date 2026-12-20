"""Pruebas de guardrails en `MetaClient` y validación offline/mockeada."""

from __future__ import annotations

from decimal import Decimal

import httpx
import pytest

from shared.config import Settings
from shared.db import Database
from shared.meta_client import MetaClient
from shared.models import (
    BudgetLimitError,
    CampaignBlueprint,
    CampaignObjective,
    CheckStatus,
    ConfirmationRequiredError,
    CreativeSourceType,
    DestinationType,
    IdempotencyConflictError,
    OptimizationGoal,
    PausedStatusViolationError,
    VideoStatus,
)


def test_budget_blocked_before_contacting_meta(
    settings: Settings,
    tmp_db: Database,
    valid_ctwa_blueprint: CampaignBlueprint,
) -> None:
    calls = 0

    def fail_if_called(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(500)

    client = httpx.Client(transport=httpx.MockTransport(fail_if_called))
    meta = MetaClient(settings=settings, db=tmp_db, http_client=client)

    over_budget = valid_ctwa_blueprint.model_copy(update={"daily_budget": Decimal("25.00")})
    with pytest.raises(BudgetLimitError):
        meta.build_campaign_creation_payloads(over_budget)

    assert calls == 0


def test_active_status_blocked(settings: Settings, tmp_db: Database) -> None:
    meta = MetaClient(settings=settings, db=tmp_db)
    with pytest.raises(PausedStatusViolationError):
        meta.assert_paused_status("ACTIVE")


def test_write_requires_explicit_confirmation_and_idempotency(
    settings: Settings,
    tmp_db: Database,
) -> None:
    meta = MetaClient(settings=settings, db=tmp_db)
    payload = {"name": "Campaña 1", "daily_budget": 1500}

    with pytest.raises(ConfirmationRequiredError):
        meta.guard_write_operation(
            idempotency_key="launch:key_001",
            operation="create_campaign",
            payload=payload,
            confirmed=False,
        )

    req_hash = meta.guard_write_operation(
        idempotency_key="launch:key_001",
        operation="create_campaign",
        payload=payload,
        confirmed=True,
    )
    assert len(req_hash) == 64

    with pytest.raises(IdempotencyConflictError):
        meta.guard_write_operation(
            idempotency_key="launch:key_001",
            operation="create_campaign",
            payload=payload,
            confirmed=True,
        )


def test_creative_prioritizes_published_story_id_from_db(
    settings: Settings,
    tmp_db: Database,
    valid_targeting,
) -> None:
    video = tmp_db.upsert_video(
        local_path="/tmp/reel.mp4",
        file_sha256="b" * 64,
        meta_video_id="vid_900",
        effective_object_story_id="page_1_story_900",
        status=VideoStatus.PUBLISHED,
    )
    blueprint = CampaignBlueprint(
        name="Social Proof Priority",
        objective=CampaignObjective.OUTCOME_ENGAGEMENT,
        destination_type=DestinationType.WHATSAPP,
        optimization_goal=OptimizationGoal.CONVERSATIONS,
        daily_budget=Decimal("10.00"),
        currency="USD",
        targeting=valid_targeting,
        creative={
            "video_record_id": video.id,
            "local_video_path": "/tmp/reel.mp4",
            "primary_text": "Escríbenos por WhatsApp",
            "headline": "Oferta",
        },
        idempotency_key="launch:social_proof_1",
    )
    meta = MetaClient(settings=settings, db=tmp_db)
    payloads = meta.build_campaign_creation_payloads(blueprint)

    assert payloads["creative_source"]["source_type"] == CreativeSourceType.EXISTING_POST.value
    assert payloads["creative"]["object_story_id"] == "page_1_story_900"
    assert payloads["campaign"]["status"] == "PAUSED"
    assert payloads["campaign"]["is_adset_budget_sharing_enabled"] is False
    assert payloads["adset"]["status"] == "PAUSED"
    assert payloads["adset"]["bid_strategy"] == "LOWEST_COST_WITHOUT_CAP"
    assert payloads["ad"]["status"] == "PAUSED"


def test_check_credentials_online_mocked(settings: Settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert "/v27.0/" in request.url.path
        if request.url.path.endswith("/me"):
            return httpx.Response(200, json={"id": "999", "name": "System User Bot"})
        if request.url.path.endswith("/act_1234567890"):
            return httpx.Response(
                200,
                json={"id": "act_1234567890", "name": "Cuenta Test", "account_status": 1, "currency": "USD"},
            )
        if request.url.path.endswith("/987654321"):
            assert "access_token" in request.url.params.get("fields", "")
            return httpx.Response(
                200,
                json={"id": "987654321", "name": "Tienda MX", "access_token": "EAApageTokenXYZ"},
            )
        return httpx.Response(404)

    http = httpx.Client(transport=httpx.MockTransport(handler))
    meta = MetaClient(settings=settings, http_client=http)
    results = meta.check_credentials(offline=False)
    assert len(results) == 3
    assert all(r.status == CheckStatus.OK for r in results)
    assert any("Page Access Token" in r.detail for r in results)


def test_check_credentials_placeholder_ad_account_probes_me_and_page() -> None:
    partial_settings = Settings(
        _env_file=None,
        META_SYSTEM_USER_TOKEN="EAAtest",
        META_AD_ACCOUNT_ID="act_000000000000000",
        META_PAGE_ID="987654321",
        META_API_VERSION="v27.0",
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/me"):
            return httpx.Response(200, json={"id": "999", "name": "meta-growth-bot"})
        if request.url.path.endswith("/987654321"):
            return httpx.Response(
                200,
                json={"id": "987654321", "name": "Pagina Demo", "access_token": "EAApageTok"},
            )
        if request.url.path.endswith("/me/adaccounts"):
            return httpx.Response(200, json={"data": []})
        return httpx.Response(404)

    http = httpx.Client(transport=httpx.MockTransport(handler))
    meta = MetaClient(settings=partial_settings, http_client=http)
    results = meta.check_credentials(offline=False)
    by_name = {r.component: r for r in results}
    assert by_name["Meta System User Token"].status == CheckStatus.OK
    assert by_name["Meta Page"].status == CheckStatus.OK
    assert by_name["Meta Ad Account"].status == CheckStatus.FAIL
    assert "/me/adaccounts" in by_name["Meta Ad Account"].detail


def test_get_page_access_token_and_campaign_insights(settings: Settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/987654321"):
            return httpx.Response(
                200,
                json={"id": "987654321", "name": "Pagina Demo", "access_token": "EAApageSecret"},
            )
        if request.url.path.endswith("/camp_123/insights"):
            assert request.method == "GET"
            assert request.url.params.get("time_increment") == "1"
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "date_start": "2026-12-18",
                            "impressions": "1500",
                            "clicks": "45",
                            "spend": "6.00",
                            "ctr": "3.00",
                            "actions": [
                                {
                                    "action_type": "onsite_conversion.messaging_conversation_started_7d",
                                    "value": "5",
                                }
                            ],
                        }
                    ]
                },
            )
        return httpx.Response(404)

    http = httpx.Client(transport=httpx.MockTransport(handler))
    meta = MetaClient(settings=settings, http_client=http)
    assert meta.get_page_access_token() == "EAApageSecret"
    rows = meta.get_campaign_insights("camp_123", date_preset="last_7d")
    assert len(rows) == 1
    assert rows[0]["spend"] == "6.00"


def test_check_credentials_missing_token_fails() -> None:
    empty_settings = Settings(_env_file=None)
    meta = MetaClient(settings=empty_settings)
    results = meta.check_credentials(offline=True)
    assert len(results) == 1
    assert results[0].status == CheckStatus.FAIL


def test_create_ad_creative_fallback_without_cta_on_code_100(settings: Settings) -> None:
    seen_payloads: list[dict[str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        import json

        body = json.loads(request.content.decode("utf-8"))
        seen_payloads.append(body)
        if "call_to_action" in body:
            return httpx.Response(
                400,
                json={"error": {"code": 100, "message": "Invalid call_to_action for existing story"}},
            )
        return httpx.Response(200, json={"id": "cr_fallback_1"})

    http = httpx.Client(transport=httpx.MockTransport(handler))
    meta = MetaClient(settings=settings, http_client=http)
    creative_id = meta.create_ad_creative(
        {
            "name": "Creative Test",
            "object_story_id": "987654321_12345",
            "call_to_action": {"type": "SEND_WHATSAPP_MESSAGE", "value": {"link": "https://wa.me/5215500000001"}},
        }
    )
    assert creative_id == "cr_fallback_1"
    assert len(seen_payloads) == 2
    assert "call_to_action" in seen_payloads[0]
    assert "call_to_action" not in seen_payloads[1]
    assert seen_payloads[1]["object_story_id"] == "987654321_12345"


def test_create_ad_creative_video_data_fallback_contact_us_to_learn_more(settings: Settings) -> None:
    seen_ctas: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        import json

        body = json.loads(request.content.decode("utf-8"))
        cta_type = body["object_story_spec"]["video_data"]["call_to_action"]["type"]
        seen_ctas.append(cta_type)
        if cta_type == "CONTACT_US":
            return httpx.Response(
                400,
                json={"error": {"code": 100, "message": "CONTACT_US not supported"}},
            )
        return httpx.Response(200, json={"id": "cr_learn_more_1"})

    http = httpx.Client(transport=httpx.MockTransport(handler))
    meta = MetaClient(settings=settings, http_client=http)
    creative_id = meta.create_ad_creative(
        {
            "name": "Video Traffic Creative",
            "object_story_spec": {
                "page_id": "987654321",
                "video_data": {
                    "video_id": "123456",
                    "image_url": "https://cdn.example/t.jpg",
                    "call_to_action": {
                        "type": "CONTACT_US",
                        "value": {"link": "https://wa.me/5215500000001"},
                    },
                },
            },
        }
    )
    assert creative_id == "cr_learn_more_1"
    assert seen_ctas == ["CONTACT_US", "LEARN_MORE"]


def test_regulatory_beneficiary_and_payer_included_only_when_set(
    settings: Settings,
    tmp_db: Database,
    valid_ctwa_blueprint: CampaignBlueprint,
) -> None:
    meta_default = MetaClient(settings=settings, db=tmp_db)
    p_default = meta_default.build_campaign_creation_payloads(valid_ctwa_blueprint)
    assert "dsa_beneficiary" not in p_default["adset"]
    assert "dsa_payor" not in p_default["adset"]

    reg_settings = settings.model_copy(
        update={
            "meta_ad_beneficiary": "Distribuciones Bienestar SA",
            "meta_ad_payer": "Distribuciones Bienestar SA",
        }
    )
    meta_reg = MetaClient(settings=reg_settings, db=tmp_db)
    p_reg = meta_reg.build_campaign_creation_payloads(valid_ctwa_blueprint)
    assert p_reg["adset"]["dsa_beneficiary"] == "Distribuciones Bienestar SA"
    assert p_reg["adset"]["dsa_payor"] == "Distribuciones Bienestar SA"
