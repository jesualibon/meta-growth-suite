"""Pruebas unitarias de `segmenter/campaign_builder.py` y las 5 reglas inviolables."""

from __future__ import annotations

import json
from datetime import datetime
from decimal import Decimal
from pathlib import Path

import httpx
import pytest
from pydantic import ValidationError

from segmenter.campaign_builder import CampaignBuilder, MockLaunchMetaClient
from segmenter.intent_parser import IntentParser, MockIntentGenerator
from segmenter.targeting_validator import MockMetaClient, TargetingValidator
from shared.config import Settings
from shared.db import Database
from shared.meta_client import MetaClient
from shared.models import (
    BudgetLimitError,
    CampaignObjective,
    ConfigurationError,
    ConfirmationRequiredError,
    CreativeSourceType,
    DraftStatus,
    IdempotencyConflictError,
    MetaGrowthError,
    PausedStatusViolationError,
    UnvalidatedTargetingError,
    VideoStatus,
)


def _create_validated_draft(
    settings: Settings,
    db: Database,
    *,
    prompt: str = "Vender cursos de café en Monterrey por WhatsApp",
    daily_budget: Decimal = Decimal("15.00"),
    mode: str | None = None,
    video_id: int | None = None,
) -> int:
    parser = IntentParser(
        settings=settings,
        generator=MockIntentGenerator(default_country="MX", max_daily_budget=settings.max_daily_budget),
    )
    mapped = parser.parse(prompt, daily_budget=daily_budget, mode=mode)  # type: ignore[arg-type]
    validation = TargetingValidator(MockMetaClient(settings=settings, db=db)).validate(mapped)
    draft = db.create_draft(
        video_id=video_id,
        prompt_text=prompt,
        objective=mapped.objective,
        intent_json=mapped.model_dump(mode="json"),
        validated_targeting_json=validation.targeting.model_dump(mode="json"),
        daily_budget=mapped.daily_budget,
        currency=mapped.currency,
        status=DraftStatus.VALIDATED,
    )
    assert draft.id is not None
    return draft.id


def test_launch_prioritizes_effective_object_story_id_without_advideos_upload(
    tmp_path: Path,
    settings: Settings,
    tmp_db: Database,
) -> None:
    video_file = tmp_path / "reel_publicado.mp4"
    video_file.write_bytes(b"mp4-content")
    video = tmp_db.upsert_video(
        local_path=str(video_file),
        processed_path=str(video_file),
        file_sha256="1" * 64,
        meta_video_id="vid_org_1",
        effective_object_story_id="987654321_777000",
        status=VideoStatus.PUBLISHED,
    )
    assert video.id is not None
    draft_id = _create_validated_draft(settings, tmp_db, video_id=video.id)

    endpoints_called: list[str] = []
    captured_bodies: dict[str, dict[str, object]] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        endpoints_called.append(path)
        if path.endswith("/campaigns"):
            body = json.loads(request.content.decode("utf-8"))
            captured_bodies["campaign"] = body
            assert body["status"] == "PAUSED"
            return httpx.Response(200, json={"id": "camp_101"})
        if path.endswith("/adsets"):
            body = json.loads(request.content.decode("utf-8"))
            captured_bodies["adset"] = body
            assert body["status"] == "PAUSED"
            assert body["bid_strategy"] == "LOWEST_COST_WITHOUT_CAP"
            return httpx.Response(200, json={"id": "adset_202"})
        if path.endswith("/adcreatives"):
            body = json.loads(request.content.decode("utf-8"))
            captured_bodies["creative"] = body
            assert body["object_story_id"] == "987654321_777000"
            return httpx.Response(200, json={"id": "creative_303"})
        if path.endswith("/ads"):
            body = json.loads(request.content.decode("utf-8"))
            captured_bodies["ad"] = body
            assert body["status"] == "PAUSED"
            return httpx.Response(200, json={"id": "ad_404"})
        return httpx.Response(404)

    http = httpx.Client(transport=httpx.MockTransport(handler))
    builder = CampaignBuilder(settings=settings, db=tmp_db, meta_client=MetaClient(settings, tmp_db, http))
    result = builder.launch(draft_id, confirmed=True)

    assert not any(p.endswith("/advideos") for p in endpoints_called)
    assert result.status == "PAUSED"
    assert result.creative_source_type == CreativeSourceType.EXISTING_POST
    assert result.effective_object_story_id == "987654321_777000"
    assert result.uploaded_ad_video_id is None
    assert result.meta_campaign_id == "camp_101"
    assert result.meta_adset_id == "adset_202"
    assert result.meta_creative_id == "creative_303"
    assert result.meta_ad_id == "ad_404"

    saved_draft = tmp_db.get_draft(draft_id)
    assert saved_draft is not None and saved_draft.status == DraftStatus.LAUNCHED
    saved_campaign = tmp_db.get_campaign(result.campaign_record_id)
    assert saved_campaign is not None and saved_campaign.status == "PAUSED"


def test_launch_uploads_mp4_only_when_no_post_id_exists(
    tmp_path: Path,
    settings: Settings,
    tmp_db: Database,
) -> None:
    video_file = tmp_path / "solo_local.mp4"
    video_file.write_bytes(b"mp4-binary")
    video = tmp_db.upsert_video(
        local_path=str(video_file),
        processed_path=str(video_file),
        file_sha256="2" * 64,
        status=VideoStatus.PROCESSED,
    )
    assert video.id is not None
    draft_id = _create_validated_draft(settings, tmp_db, video_id=video.id)

    endpoints_called: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        endpoints_called.append(path)
        if path.endswith("/advideos"):
            return httpx.Response(200, json={"id": "advid_999"})
        if path.endswith("/advid_999/thumbnails"):
            return httpx.Response(
                200,
                json={"data": [{"id": "t1", "uri": "https://cdn.example/t1.jpg", "is_preferred": True}]},
            )
        if path.endswith("/campaigns"):
            return httpx.Response(200, json={"id": "camp_1"})
        if path.endswith("/adsets"):
            return httpx.Response(200, json={"id": "adset_2"})
        if path.endswith("/adcreatives"):
            body = json.loads(request.content.decode("utf-8"))
            assert body["object_story_spec"]["video_data"]["video_id"] == "advid_999"
            assert body["object_story_spec"]["video_data"]["image_url"] == "https://cdn.example/t1.jpg"
            return httpx.Response(200, json={"id": "creative_3"})
        if path.endswith("/ads"):
            return httpx.Response(200, json={"id": "ad_4"})
        return httpx.Response(404)

    http = httpx.Client(transport=httpx.MockTransport(handler))
    builder = CampaignBuilder(settings=settings, db=tmp_db, meta_client=MetaClient(settings, tmp_db, http))
    result = builder.launch(draft_id, confirmed=True)

    assert any(p.endswith("/advideos") for p in endpoints_called)
    assert result.creative_source_type == CreativeSourceType.UPLOADED_VIDEO
    assert result.uploaded_ad_video_id == "advid_999"


def test_launch_requires_confirmation_and_blocks_duplicate_idempotency(
    tmp_path: Path,
    settings: Settings,
    tmp_db: Database,
) -> None:
    video_file = tmp_path / "v.mp4"
    video_file.write_bytes(b"v")
    video = tmp_db.upsert_video(
        local_path=str(video_file),
        file_sha256="3" * 64,
        effective_object_story_id="987654321_555",
        status=VideoStatus.PUBLISHED,
    )
    assert video.id is not None
    draft_id = _create_validated_draft(settings, tmp_db, video_id=video.id)

    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if request.url.path.endswith("/campaigns"):
            return httpx.Response(200, json={"id": "c1"})
        if request.url.path.endswith("/adsets"):
            return httpx.Response(200, json={"id": "as1"})
        if request.url.path.endswith("/adcreatives"):
            return httpx.Response(200, json={"id": "cr1"})
        if request.url.path.endswith("/ads"):
            return httpx.Response(200, json={"id": "ad1"})
        return httpx.Response(404)

    http = httpx.Client(transport=httpx.MockTransport(handler))
    builder = CampaignBuilder(settings=settings, db=tmp_db, meta_client=MetaClient(settings, tmp_db, http))

    with pytest.raises(ConfirmationRequiredError):
        builder.launch(draft_id, confirmed=False)
    assert calls == 0

    builder.launch(draft_id, confirmed=True)
    assert calls == 4

    with pytest.raises(IdempotencyConflictError):
        builder.launch(draft_id, confirmed=True)
    assert calls == 4


def test_launch_rejects_unvalidated_draft_and_budget_overflow(
    tmp_path: Path,
    settings: Settings,
    tmp_db: Database,
) -> None:
    video = tmp_db.upsert_video(
        local_path=str(tmp_path / "v.mp4"),
        file_sha256="4" * 64,
        effective_object_story_id="987654321_111",
        status=VideoStatus.PUBLISHED,
    )
    assert video.id is not None

    unvalidated_draft = tmp_db.create_draft(
        video_id=video.id,
        prompt_text="Sin validar",
        objective=CampaignObjective.OUTCOME_ENGAGEMENT,
        intent_json={},
        validated_targeting_json=None,
        daily_budget=Decimal("10.00"),
        currency="USD",
        status=DraftStatus.DRAFT,
    )
    assert unvalidated_draft.id is not None

    builder = CampaignBuilder(
        settings=settings,
        db=tmp_db,
        meta_client=MockLaunchMetaClient(settings=settings, db=tmp_db),
    )
    with pytest.raises(UnvalidatedTargetingError):
        builder.launch(unvalidated_draft.id, confirmed=True)

    # Presupuesto en borrador supera MAX_DAILY_BUDGET actualizado
    over_draft_id = _create_validated_draft(settings, tmp_db, daily_budget=Decimal("19.00"), video_id=video.id)
    stricter_settings = settings.model_copy(update={"max_daily_budget": Decimal("10.00")})
    strict_builder = CampaignBuilder(
        settings=stricter_settings,
        db=tmp_db,
        meta_client=MockLaunchMetaClient(settings=stricter_settings, db=tmp_db),
    )
    with pytest.raises(BudgetLimitError):
        strict_builder.launch(over_draft_id, confirmed=True)


def test_meta_client_create_methods_enforce_paused_status(settings: Settings) -> None:
    meta = MockLaunchMetaClient(settings=settings)
    with pytest.raises(PausedStatusViolationError):
        meta.create_campaign({"name": "Bad", "status": "ACTIVE"})
    with pytest.raises(PausedStatusViolationError):
        meta.create_adset({"name": "Bad", "status": "ACTIVE", "daily_budget": 1000}, currency="USD")
    with pytest.raises(PausedStatusViolationError):
        meta.create_ad({"name": "Bad", "status": "ACTIVE"})


def test_launch_resume_existing_meta_campaign_skips_campaign_creation(
    tmp_path: Path,
    settings: Settings,
    tmp_db: Database,
) -> None:
    video_file = tmp_path / "resume.mp4"
    video_file.write_bytes(b"mp4")
    video = tmp_db.upsert_video(
        local_path=str(video_file),
        processed_path=str(video_file),
        file_sha256="9" * 64,
        effective_object_story_id="987654321_999888",
        status=VideoStatus.PUBLISHED,
    )
    assert video.id is not None
    draft_id = _create_validated_draft(settings, tmp_db, video_id=video.id)

    endpoints_called: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        endpoints_called.append(path)
        if path.endswith("/adsets"):
            body = json.loads(request.content.decode("utf-8"))
            assert body["campaign_id"] == "existing_camp_777"
            return httpx.Response(200, json={"id": "adset_r1"})
        if path.endswith("/adcreatives"):
            body = json.loads(request.content.decode("utf-8"))
            assert body["object_story_id"] == "987654321_999888"
            return httpx.Response(200, json={"id": "creative_r1"})
        if path.endswith("/ads"):
            return httpx.Response(200, json={"id": "ad_r1"})
        return httpx.Response(404)

    http = httpx.Client(transport=httpx.MockTransport(handler))
    builder = CampaignBuilder(settings=settings, db=tmp_db, meta_client=MetaClient(settings, tmp_db, http))
    result = builder.launch(
        draft_id,
        confirmed=True,
        existing_meta_campaign_id="existing_camp_777",
    )

    assert not any(p.endswith("/campaigns") for p in endpoints_called)
    assert result.meta_campaign_id == "existing_camp_777"
    assert result.meta_adset_id == "adset_r1"
    assert result.meta_creative_id == "creative_r1"
    assert result.meta_ad_id == "ad_r1"


def test_launch_outcome_traffic_reuses_meta_video_id_thumbnail_and_resumes_adset(
    tmp_path: Path,
    settings: Settings,
    tmp_db: Database,
) -> None:
    video_file = tmp_path / "traffic_reel.mp4"
    video_file.write_bytes(b"mp4-traffic")
    video = tmp_db.upsert_video(
        local_path=str(video_file),
        processed_path=str(video_file),
        file_sha256="8" * 64,
        meta_video_id="900000000000011",
        effective_object_story_id="987654321_story_traffic",
        status=VideoStatus.PUBLISHED,
    )
    assert video.id is not None
    draft_id = _create_validated_draft(
        settings,
        tmp_db,
        prompt="Vendo suplementos por WhatsApp wa.me",
        mode="wa_me",
        video_id=video.id,
    )

    endpoints_called: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        endpoints_called.append(path)
        if path.endswith("/900000000000011/thumbnails"):
            return httpx.Response(
                200,
                json={"data": [{"id": "th1", "uri": "https://cdn.example/preferred.jpg", "is_preferred": True}]},
            )
        if path.endswith("/adcreatives"):
            body = json.loads(request.content.decode("utf-8"))
            vdata = body["object_story_spec"]["video_data"]
            assert vdata["video_id"] == "900000000000011"
            assert vdata["image_url"] == "https://cdn.example/preferred.jpg"
            assert vdata["call_to_action"]["type"] == "CONTACT_US"
            assert vdata["call_to_action"]["value"]["link"].startswith("https://wa.me/")
            return httpx.Response(200, json={"id": "cr_traffic_1"})
        if path.endswith("/ads"):
            body = json.loads(request.content.decode("utf-8"))
            assert body["adset_id"] == "existing_adset_888"
            assert body["status"] == "PAUSED"
            return httpx.Response(200, json={"id": "ad_traffic_1"})
        return httpx.Response(404)

    http = httpx.Client(transport=httpx.MockTransport(handler))
    builder = CampaignBuilder(settings=settings, db=tmp_db, meta_client=MetaClient(settings, tmp_db, http))
    result = builder.launch(
        draft_id,
        confirmed=True,
        existing_meta_campaign_id="existing_camp_777",
        existing_meta_adset_id="existing_adset_888",
    )

    assert not any(p.endswith("/advideos") for p in endpoints_called)
    assert not any(p.endswith("/campaigns") for p in endpoints_called)
    assert not any(p.endswith("/adsets") for p in endpoints_called)
    assert result.creative_source_type == CreativeSourceType.UPLOADED_VIDEO
    assert result.uploaded_ad_video_id is None
    assert result.meta_creative_id == "cr_traffic_1"
    assert result.meta_ad_id == "ad_traffic_1"


def test_launch_outcome_traffic_falls_back_to_extracted_frame_adimages(
    tmp_path: Path,
    settings: Settings,
    tmp_db: Database,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    video_file = tmp_path / "no_thumb.mp4"
    video_file.write_bytes(b"mp4-traffic")
    video = tmp_db.upsert_video(
        local_path=str(video_file),
        processed_path=str(video_file),
        file_sha256="7" * 64,
        meta_video_id="vid_no_thumb",
        status=VideoStatus.PUBLISHED,
    )
    assert video.id is not None
    draft_id = _create_validated_draft(
        settings,
        tmp_db,
        prompt="Vendo suplementos por WhatsApp wa.me",
        mode="wa_me",
        video_id=video.id,
    )

    def fake_extract(v_path: Path, out_img: Path, **kwargs: object) -> Path:
        out_img.write_bytes(b"fake-jpg-bytes")
        return out_img

    monkeypatch.setattr("segmenter.campaign_builder.extract_thumbnail_frame", fake_extract)

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/vid_no_thumb/thumbnails"):
            return httpx.Response(200, json={"data": []})
        if path.endswith("/adimages"):
            return httpx.Response(200, json={"images": {"thumb.jpg": {"hash": "img_hash_abc123"}}})
        if path.endswith("/adcreatives"):
            body = json.loads(request.content.decode("utf-8"))
            vdata = body["object_story_spec"]["video_data"]
            assert vdata["image_hash"] == "img_hash_abc123"
            return httpx.Response(200, json={"id": "cr_hash_1"})
        if path.endswith("/ads"):
            return httpx.Response(200, json={"id": "ad_hash_1"})
        return httpx.Response(404)

    http = httpx.Client(transport=httpx.MockTransport(handler))
    builder = CampaignBuilder(settings=settings, db=tmp_db, meta_client=MetaClient(settings, tmp_db, http))
    result = builder.launch(
        draft_id,
        confirmed=True,
        existing_meta_campaign_id="camp_x",
        existing_meta_adset_id="adset_x",
    )
    assert result.meta_creative_id == "cr_hash_1"
    assert result.meta_ad_id == "ad_hash_1"


def test_launch_with_existing_organic_story_id_without_video_record(
    settings: Settings,
    tmp_db: Database,
) -> None:
    draft_id = _create_validated_draft(settings, tmp_db, video_id=None)
    story_id = "100000000000000_900000000000021"

    builder = CampaignBuilder(
        settings=settings,
        db=tmp_db,
        meta_client=MockLaunchMetaClient(settings=settings, db=tmp_db),
    )

    with pytest.raises(ConfigurationError):
        builder.prepare_launch(draft_id, story_id="invalid_story_id")

    result = builder.launch(draft_id, confirmed=True, story_id=story_id)
    assert result.status == "PAUSED"
    assert result.video_id is None
    assert result.creative_source_type == CreativeSourceType.EXISTING_POST
    assert result.effective_object_story_id == story_id
    saved = tmp_db.get_campaign(result.campaign_record_id)
    assert saved is not None
    assert saved.video_id is None
    assert saved.effective_object_story_id == story_id


def test_launch_ctwa_with_existing_meta_video_id_builds_video_data_whatsapp_cta(
    settings: Settings,
    tmp_db: Database,
) -> None:
    draft_id = _create_validated_draft(settings, tmp_db, video_id=None)
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        calls.append(f"{request.method} {path}")
        if path.endswith("/900000000000001/thumbnails"):
            return httpx.Response(
                200,
                json={"data": [{"id": "t1", "uri": "https://cdn.example/thumb.jpg", "is_preferred": True}]},
            )
        if path.endswith("/adcreatives"):
            body = json.loads(request.content.decode("utf-8"))
            oss = body["object_story_spec"]
            assert oss["page_id"] == settings.meta_page_id
            vdata = oss["video_data"]
            assert vdata["video_id"] == "900000000000001"
            assert vdata["image_url"] == "https://cdn.example/thumb.jpg"
            assert vdata["call_to_action"]["type"] == "WHATSAPP_MESSAGE"
            assert vdata["call_to_action"]["value"] == {"app_destination": "WHATSAPP"}
            return httpx.Response(200, json={"id": "cr_ctwa_1"})
        if path.endswith("/ads"):
            body = json.loads(request.content.decode("utf-8"))
            assert body["status"] == "PAUSED"
            assert body["adset_id"] == "adset_existing"
            assert body["creative"] == {"creative_id": "cr_ctwa_1"}
            return httpx.Response(200, json={"id": "ad_ctwa_1"})
        return httpx.Response(404)

    http = httpx.Client(transport=httpx.MockTransport(handler))
    builder = CampaignBuilder(settings=settings, db=tmp_db, meta_client=MetaClient(settings, tmp_db, http))
    result = builder.launch(
        draft_id,
        confirmed=True,
        story_id="100000000000000_900000000000021",
        meta_video_id="900000000000001",
        existing_meta_campaign_id="camp_existing",
        existing_meta_adset_id="adset_existing",
    )
    assert result.status == "PAUSED"
    assert result.meta_campaign_id == "camp_existing"
    assert result.meta_adset_id == "adset_existing"
    assert result.meta_creative_id == "cr_ctwa_1"
    assert result.meta_ad_id == "ad_ctwa_1"
    assert not any("/campaigns" in c or "/adsets" in c or "/advideos" in c for c in calls)


def test_launch_ctwa_story_id_falls_back_to_video_data_on_subcode_1487891(
    settings: Settings,
    tmp_db: Database,
) -> None:
    draft_id = _create_validated_draft(settings, tmp_db, video_id=None)
    ad_attempts = 0
    creative_attempts = 0

    story_id = f"{settings.meta_page_id}_900000000000021"

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal ad_attempts, creative_attempts
        path = request.url.path
        if path.endswith(f"/{settings.meta_page_id}") and request.method == "GET":
            return httpx.Response(200, json={"id": settings.meta_page_id, "access_token": "page_tok"})
        if path.endswith(f"/{story_id}") and request.method == "GET":
            return httpx.Response(
                200,
                json={
                    "id": story_id,
                    "message": "Texto del reel de bienestar epigenético",
                    "attachments": {"data": [{"target": {"id": "900000000000001"}}]},
                },
            )
        if path.endswith("/900000000000001/thumbnails"):
            return httpx.Response(
                200,
                json={"data": [{"id": "t1", "uri": "https://cdn.example/reel.jpg", "is_preferred": True}]},
            )
        if path.endswith("/adcreatives"):
            creative_attempts += 1
            body = json.loads(request.content.decode("utf-8"))
            if creative_attempts == 1:
                assert body["object_story_id"] == story_id
                return httpx.Response(200, json={"id": "cr_story_1"})
            vdata = body["object_story_spec"]["video_data"]
            assert vdata["video_id"] == "900000000000001"
            assert vdata["image_url"] == "https://cdn.example/reel.jpg"
            assert vdata["call_to_action"]["type"] == "WHATSAPP_MESSAGE"
            return httpx.Response(200, json={"id": "cr_video_fb"})
        if path.endswith("/ads"):
            ad_attempts += 1
            if ad_attempts == 1:
                return httpx.Response(
                    400,
                    json={
                        "error": {
                            "message": "Invalid parameter",
                            "code": 100,
                            "error_subcode": 1487891,
                            "error_user_title": "Invalid creative for objective",
                        }
                    },
                )
            body = json.loads(request.content.decode("utf-8"))
            assert body["creative"] == {"creative_id": "cr_video_fb"}
            assert body["status"] == "PAUSED"
            return httpx.Response(200, json={"id": "ad_fb_ok"})
        return httpx.Response(404)

    http = httpx.Client(transport=httpx.MockTransport(handler))
    builder = CampaignBuilder(settings=settings, db=tmp_db, meta_client=MetaClient(settings, tmp_db, http))
    result = builder.launch(
        draft_id,
        confirmed=True,
        story_id=story_id,
        existing_meta_campaign_id="camp_keep",
        existing_meta_adset_id="adset_keep",
    )
    assert creative_attempts == 2
    assert ad_attempts == 2
    assert result.meta_creative_id == "cr_video_fb"
    assert result.meta_ad_id == "ad_fb_ok"
    assert result.status == "PAUSED"


def test_launch_facebook_only_and_auto_restrict_long_videos(
    tmp_path: Path,
    settings: Settings,
    tmp_db: Database,
) -> None:
    # 1. --facebook-only manual
    draft_manual = _create_validated_draft(settings, tmp_db, video_id=None)
    builder_mock = CampaignBuilder(
        settings=settings,
        db=tmp_db,
        meta_client=MockLaunchMetaClient(settings=settings, db=tmp_db),
    )
    prev_manual = builder_mock.prepare_launch(
        draft_manual,
        story_id=f"{settings.meta_page_id}_555",
        facebook_only=True,
    )
    spec_manual = prev_manual.blueprint.targeting.to_meta_targeting_spec()
    assert spec_manual["publisher_platforms"] == ["facebook"]
    assert spec_manual["facebook_positions"] == ["feed", "facebook_reels"]
    assert "instagram_positions" not in spec_manual
    assert prev_manual.placement_note and "--facebook-only" in prev_manual.placement_note

    # 2. Auto-restricción usando duration_sec local > 60s
    vfile = tmp_path / "long_local.mp4"
    vfile.write_bytes(b"mp4")
    long_video = tmp_db.upsert_video(
        local_path=str(vfile),
        processed_path=str(vfile),
        file_sha256="a" * 64,
        duration_sec=83.0,
        effective_object_story_id=f"{settings.meta_page_id}_830",
        status=VideoStatus.PUBLISHED,
    )
    draft_long_local = _create_validated_draft(settings, tmp_db, video_id=long_video.id)
    prev_long_local = builder_mock.prepare_launch(draft_long_local)
    spec_long_local = prev_long_local.blueprint.targeting.to_meta_targeting_spec()
    assert spec_long_local["publisher_platforms"] == ["facebook"]
    assert spec_long_local["facebook_positions"] == ["feed", "facebook_reels"]
    assert "instagram_positions" not in spec_long_local
    assert prev_long_local.placement_note and "83.0s" in prev_long_local.placement_note

    # 3. Video corto (<= 60s) conserva Facebook + Instagram + Stories
    vshort = tmp_path / "short_local.mp4"
    vshort.write_bytes(b"mp4")
    short_video = tmp_db.upsert_video(
        local_path=str(vshort),
        processed_path=str(vshort),
        file_sha256="b" * 64,
        duration_sec=45.0,
        effective_object_story_id=f"{settings.meta_page_id}_450",
        status=VideoStatus.PUBLISHED,
    )
    draft_short = _create_validated_draft(settings, tmp_db, video_id=short_video.id)
    prev_short = builder_mock.prepare_launch(draft_short)
    spec_short = prev_short.blueprint.targeting.to_meta_targeting_spec()
    assert spec_short["publisher_platforms"] == ["facebook", "instagram"]
    assert "story" in spec_short["facebook_positions"]
    assert "instagram_positions" in spec_short
    assert prev_short.placement_note is None

    # 4. Auto-restricción consultando GET /{meta_video_id}?fields=length > 60s
    draft_remote = _create_validated_draft(settings, tmp_db, video_id=None)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/900000000000001") and request.method == "GET":
            return httpx.Response(200, json={"length": 83.033})
        return httpx.Response(404)

    http = httpx.Client(transport=httpx.MockTransport(handler))
    builder_remote = CampaignBuilder(
        settings=settings,
        db=tmp_db,
        meta_client=MetaClient(settings, tmp_db, http),
    )
    prev_remote = builder_remote.prepare_launch(
        draft_remote,
        meta_video_id="900000000000001",
    )
    spec_remote = prev_remote.blueprint.targeting.to_meta_targeting_spec()
    assert spec_remote["publisher_platforms"] == ["facebook"]
    assert spec_remote["facebook_positions"] == ["feed", "facebook_reels"]
    assert "instagram_positions" not in spec_remote
    assert prev_remote.placement_note and "83.0s" in prev_remote.placement_note


def test_launch_ctwa_injects_default_icebreakers_by_angle_and_supports_override(
    settings: Settings,
    tmp_db: Database,
) -> None:
    # 1. Ángulo epigenetic_health
    draft_health = _create_validated_draft(
        settings,
        tmp_db,
        prompt="Suplementos de bienestar celular y nutrición epigenética en Mérida por WhatsApp",
        video_id=None,
    )
    captured: list[dict[str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/thumbnails"):
            return httpx.Response(
                200,
                json={"data": [{"id": "t1", "uri": "https://cdn.example/t.jpg", "is_preferred": True}]},
            )
        if path.endswith("/adcreatives"):
            captured.append(json.loads(request.content.decode("utf-8")))
            return httpx.Response(200, json={"id": f"cr_{len(captured)}"})
        if path.endswith("/ads"):
            return httpx.Response(200, json={"id": f"ad_{len(captured)}"})
        return httpx.Response(404)

    http = httpx.Client(transport=httpx.MockTransport(handler))
    builder = CampaignBuilder(settings=settings, db=tmp_db, meta_client=MetaClient(settings, tmp_db, http))
    builder.launch(
        draft_health,
        confirmed=True,
        meta_video_id="900000000000001",
        existing_meta_campaign_id="camp_1",
        existing_meta_adset_id="adset_1",
    )
    health_pwm = json.loads(
        captured[0]["object_story_spec"]["video_data"]["page_welcome_message"]  # type: ignore[index]
    )
    assert health_pwm["type"] == "VISUAL_EDITOR"
    assert health_pwm["version"] == 2
    assert health_pwm["text_format"]["customer_action_type"] == "ice_breakers"
    health_qs = [q["title"] for q in health_pwm["text_format"]["message"]["ice_breakers"]]
    assert len(health_qs) == 4
    assert "¿Qué suplemento me recomiendan para mi caso específico?" in health_qs
    assert "nuestro equipo" in health_pwm["text_format"]["message"]["text"]

    # 2. Ángulo mlm_wellness_business
    draft_biz = _create_validated_draft(
        settings,
        tmp_db,
        prompt="Busco socios y distribuidores para emprendimiento de bienestar en Mérida por WhatsApp",
        video_id=None,
    )
    builder.launch(
        draft_biz,
        confirmed=True,
        meta_video_id="900000000000001",
        existing_meta_campaign_id="camp_1",
        existing_meta_adset_id="adset_1",
    )
    biz_pwm = json.loads(
        captured[1]["object_story_spec"]["video_data"]["page_welcome_message"]  # type: ignore[index]
    )
    biz_qs = [q["title"] for q in biz_pwm["text_format"]["message"]["ice_breakers"]]
    assert len(biz_qs) == 4
    assert "¿Cómo funciona el modelo de distribución en bienestar?" in biz_qs

    # 3. Sobrescritura personalizada y rechazo si excede 80 caracteres
    prev_override = builder.prepare_launch(
        draft_health,
        meta_video_id="900000000000001",
        welcome_greeting="Hola personalizado",
        ice_breakers=["Pregunta corta 1", "Pregunta corta 2"],
    )
    assert prev_override.welcome_template is not None
    assert prev_override.welcome_template.greeting == "Hola personalizado"
    assert prev_override.welcome_template.ice_breakers == ["Pregunta corta 1", "Pregunta corta 2"]

    with pytest.raises(ValidationError):
        builder.prepare_launch(
            draft_id=draft_health,
            meta_video_id="900000000000001",
            ice_breakers=["A" * 81],
        )


def test_launch_multi_ad_creates_single_adset_restricted_when_any_video_long(
    settings: Settings,
    tmp_db: Database,
) -> None:
    draft_id = _create_validated_draft(
        settings,
        tmp_db,
        prompt="Suplementos de bienestar celular y nutrición epigenética por WhatsApp",
        video_id=None,
    )
    adset_bodies: list[dict[str, object]] = []
    creative_bodies: list[dict[str, object]] = []
    ad_bodies: list[dict[str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/111111") and request.method == "GET":
            return httpx.Response(200, json={"length": 42.0})
        if path.endswith("/222222") and request.method == "GET":
            return httpx.Response(200, json={"length": 88.5})
        if path.endswith("/thumbnails"):
            vid = path.split("/")[-2]
            return httpx.Response(
                200,
                json={"data": [{"id": "t", "uri": f"https://cdn.example/{vid}.jpg", "is_preferred": True}]},
            )
        if path.endswith("/campaigns"):
            return httpx.Response(200, json={"id": "camp_multi_1"})
        if path.endswith("/adsets"):
            adset_bodies.append(json.loads(request.content.decode("utf-8")))
            return httpx.Response(200, json={"id": "adset_multi_1"})
        if path.endswith("/adcreatives"):
            creative_bodies.append(json.loads(request.content.decode("utf-8")))
            return httpx.Response(200, json={"id": f"cr_m_{len(creative_bodies)}"})
        if path.endswith("/ads"):
            ad_bodies.append(json.loads(request.content.decode("utf-8")))
            return httpx.Response(200, json={"id": f"ad_m_{len(ad_bodies)}"})
        return httpx.Response(404)

    http = httpx.Client(transport=httpx.MockTransport(handler))
    builder = CampaignBuilder(settings=settings, db=tmp_db, meta_client=MetaClient(settings, tmp_db, http))
    result = builder.launch(
        draft_id,
        confirmed=True,
        meta_video_ids=["111111", "222222"],
    )
    assert result.status == "PAUSED"
    assert len(adset_bodies) == 1
    assert adset_bodies[0]["targeting"]["publisher_platforms"] == ["facebook"]  # type: ignore[index]
    assert adset_bodies[0]["targeting"]["facebook_positions"] == ["feed", "facebook_reels"]  # type: ignore[index]
    assert len(creative_bodies) == 2
    assert len(ad_bodies) == 2
    assert all(b["status"] == "PAUSED" for b in ad_bodies)
    assert all(
        "page_welcome_message" in b["object_story_spec"]["video_data"]  # type: ignore[index]
        for b in creative_bodies
    )
    stored_ads = tmp_db.list_campaign_ads(result.campaign_record_id)
    assert len(stored_ads) == 2
    assert [a.creative_source_id for a in stored_ads] == ["111111", "222222"]
    promoted = tmp_db.get_promoted_video_ids()
    assert "111111" in promoted and "222222" in promoted


def test_launch_with_schedule_and_primary_text_override(
    settings: Settings,
    tmp_db: Database,
) -> None:
    draft_id = _create_validated_draft(
        settings,
        tmp_db,
        prompt="Suplementos de bienestar celular y nutrición epigenética por WhatsApp",
        video_id=None,
    )
    adset_bodies: list[dict[str, object]] = []
    creative_bodies: list[dict[str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/333333") and request.method == "GET":
            return httpx.Response(200, json={"length": 35.0})
        if path.endswith("/thumbnails"):
            return httpx.Response(
                200,
                json={"data": [{"id": "t", "uri": "https://cdn.example/333333.jpg", "is_preferred": True}]},
            )
        if path.endswith("/campaigns"):
            return httpx.Response(200, json={"id": "camp_sched_1"})
        if path.endswith("/adsets"):
            adset_bodies.append(json.loads(request.content.decode("utf-8")))
            return httpx.Response(200, json={"id": "adset_sched_1"})
        if path.endswith("/adcreatives"):
            creative_bodies.append(json.loads(request.content.decode("utf-8")))
            return httpx.Response(200, json={"id": "cr_sched_1"})
        if path.endswith("/ads"):
            return httpx.Response(200, json={"id": "ad_sched_1"})
        return httpx.Response(404)

    http = httpx.Client(transport=httpx.MockTransport(handler))
    builder = CampaignBuilder(settings=settings, db=tmp_db, meta_client=MetaClient(settings, tmp_db, http))

    # Copy riesgoso debe bloquearse con strict_policy=True
    with pytest.raises(MetaGrowthError):
        builder.launch(
            draft_id,
            confirmed=True,
            meta_video_id="333333",
            primary_text_override="Ingresos garantizados en 7 días, gana dinero rápido",
            strict_policy=True,
        )

    # Copy seguro + fechas válidas (>= 24h)
    result = builder.launch(
        draft_id,
        confirmed=True,
        meta_video_id="333333",
        primary_text_override="Conoce nuestras opciones de bienestar integral por WhatsApp.",
        start_time=datetime(2026, 12, 20, 9, 0),
        end_time=datetime(2026, 12, 27, 9, 0),
        strict_policy=True,
    )
    assert result.status == "PAUSED"
    assert adset_bodies[0]["start_time"] == "2026-12-20T09:00:00-06:00"
    assert adset_bodies[0]["end_time"] == "2026-12-27T09:00:00-06:00"
    msg = creative_bodies[0]["object_story_spec"]["video_data"]["message"]  # type: ignore[index]
    assert msg == "Conoce nuestras opciones de bienestar integral por WhatsApp."

    stored = tmp_db.get_campaign(result.campaign_record_id)
    assert stored is not None
    assert stored.start_time is not None and stored.end_time is not None
    assert stored.start_time.isoformat(timespec="seconds") == "2026-12-20T09:00:00-06:00"
    assert stored.end_time.isoformat(timespec="seconds") == "2026-12-27T09:00:00-06:00"
