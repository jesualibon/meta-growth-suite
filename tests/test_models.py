"""Pruebas de esquemas Pydantic y reglas inviolables en `shared/models.py`."""

from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal

import pytest
from pydantic import ValidationError

from shared.models import (
    AudienceIntentPlan,
    BudgetLimitError,
    CampaignBlueprint,
    CampaignObjective,
    CreativeAssetSpec,
    CreativeSourceType,
    DeliveryEstimateSummary,
    DestinationType,
    GeoLocationSpec,
    InterestSpec,
    OptimizationGoal,
    UnvalidatedTargetingError,
    ValidatedTargeting,
)


def test_campaign_blueprint_rejects_non_paused_status(
    valid_targeting: ValidatedTargeting,
    valid_creative: CreativeAssetSpec,
) -> None:
    with pytest.raises(ValidationError):
        CampaignBlueprint(
            name="Invalid Active Campaign",
            objective=CampaignObjective.OUTCOME_ENGAGEMENT,
            destination_type=DestinationType.WHATSAPP,
            optimization_goal=OptimizationGoal.CONVERSATIONS,
            status="ACTIVE",  # type: ignore[arg-type]
            daily_budget=Decimal("10.00"),
            currency="USD",
            targeting=valid_targeting,
            creative=valid_creative,
            idempotency_key="launch:12345678",
        )


def test_targeting_rejects_unvalidated_interest_or_location() -> None:
    delivery = DeliveryEstimateSummary(
        estimate_dau=10000,
        estimate_mau_lower_bound=300000,
        estimate_mau_upper_bound=500000,
        estimate_ready=True,
    )
    valid_geo = GeoLocationSpec(key="MX", name="México", location_type="country", validated_via_meta=True)
    unvalidated_interest = InterestSpec(id="123", name="AI Guess", validated_via_meta=False)

    with pytest.raises(UnvalidatedTargetingError):
        ValidatedTargeting(
            geo_locations=[valid_geo],
            interests=[unvalidated_interest],
            delivery_estimate=delivery,
        )

    unvalidated_geo = GeoLocationSpec(key="MX", name="México", location_type="country", validated_via_meta=False)
    with pytest.raises(UnvalidatedTargetingError):
        ValidatedTargeting(
            geo_locations=[unvalidated_geo],
            interests=[],
            delivery_estimate=delivery,
        )


def test_targeting_rejects_unready_delivery_estimate() -> None:
    with pytest.raises(UnvalidatedTargetingError):
        ValidatedTargeting(
            geo_locations=[
                GeoLocationSpec(key="MX", name="México", location_type="country", validated_via_meta=True)
            ],
            delivery_estimate=DeliveryEstimateSummary(
                estimate_dau=0,
                estimate_mau_lower_bound=0,
                estimate_mau_upper_bound=0,
                estimate_ready=False,
            ),
        )


def test_ctwa_and_wame_objective_rules(
    valid_ctwa_blueprint: CampaignBlueprint,
    valid_wame_blueprint: CampaignBlueprint,
    valid_targeting: ValidatedTargeting,
    valid_creative: CreativeAssetSpec,
) -> None:
    assert valid_ctwa_blueprint.status == "PAUSED"
    assert valid_ctwa_blueprint.destination_type == DestinationType.WHATSAPP
    assert valid_ctwa_blueprint.optimization_goal == OptimizationGoal.CONVERSATIONS

    # wa.me URL generation
    wa_url = valid_wame_blueprint.creative.build_wa_me_url()
    assert wa_url.startswith("https://wa.me/525512345678?text=")

    # OUTCOME_TRAFFIC must forbid audience_network
    targeting_with_an = valid_targeting.model_copy(
        update={"publisher_platforms": ["facebook", "audience_network"]}
    )
    with pytest.raises(ValidationError):
        CampaignBlueprint(
            name="Bad Traffic AN",
            objective=CampaignObjective.OUTCOME_TRAFFIC,
            destination_type=DestinationType.WEBSITE,
            optimization_goal=OptimizationGoal.LANDING_PAGE_VIEWS,
            daily_budget=Decimal("10.00"),
            currency="USD",
            targeting=targeting_with_an,
            creative=valid_creative,
            idempotency_key="launch:bad_an_01",
        )


def test_creative_prioritizes_effective_object_story_id() -> None:
    creative = CreativeAssetSpec(
        effective_object_story_id="12345_67890",
        local_video_path="/tmp/video.mp4",
        primary_text="Cotiza por WhatsApp",
        headline="Oferta",
    )
    assert creative.preferred_source_type == CreativeSourceType.EXISTING_POST

    fallback_creative = CreativeAssetSpec(
        local_video_path="/tmp/video.mp4",
        primary_text="Cotiza por WhatsApp",
        headline="Oferta",
    )
    assert fallback_creative.preferred_source_type == CreativeSourceType.UPLOADED_VIDEO


def test_blueprint_enforce_budget_limit(valid_ctwa_blueprint: CampaignBlueprint) -> None:
    valid_ctwa_blueprint.enforce_budget_limit(Decimal("15.00"))
    with pytest.raises(BudgetLimitError):
        valid_ctwa_blueprint.enforce_budget_limit(Decimal("10.00"))


def test_audience_intent_plan_json_schema_validation() -> None:
    raw = """
    {
      "niche": "Clínica dental estética",
      "product_or_service": "Blanqueamiento dental láser",
      "recommended_objective": "OUTCOME_ENGAGEMENT",
      "country_code": "mx",
      "city_queries": ["Ciudad de México", "Monterrey"],
      "age_min": 24,
      "age_max": 50,
      "genders": [1, 2],
      "interest_seeds": ["Odontología estética", "Cuidado personal"],
      "buyer_intent_hooks": ["Agenda tu valoración por WhatsApp hoy"],
      "whatsapp_prefill_message": "Hola, quiero agendar valoración de blanqueamiento.",
      "suggested_daily_budget": "12.50"
    }
    """
    parsed = AudienceIntentPlan.model_validate_json(raw)
    assert parsed.country_code == "MX"
    assert parsed.recommended_objective == CampaignObjective.OUTCOME_ENGAGEMENT
    assert parsed.suggested_daily_budget == Decimal("12.50")


def test_validated_targeting_spec_includes_targeting_automation(
    valid_targeting: ValidatedTargeting,
) -> None:
    spec = valid_targeting.to_meta_targeting_spec()
    assert spec["targeting_automation"] == {"advantage_audience": 0}


def test_campaign_blueprint_schedule_normalization_and_24h_rule(
    valid_targeting: ValidatedTargeting,
    valid_creative: CreativeAssetSpec,
) -> None:
    bp = CampaignBlueprint(
        name="Campaña Programada",
        objective=CampaignObjective.OUTCOME_ENGAGEMENT,
        destination_type=DestinationType.WHATSAPP,
        optimization_goal=OptimizationGoal.CONVERSATIONS,
        daily_budget=Decimal("10.00"),
        currency="MXN",
        targeting=valid_targeting,
        creative=valid_creative,
        idempotency_key="launch:sched_ok_01",
        start_time=datetime(2026, 12, 20, 9, 0),
        end_time=datetime(2026, 12, 21, 9, 0),
    )
    assert bp.start_time is not None and bp.start_time.utcoffset() == timedelta(hours=-6)
    assert bp.end_time is not None and bp.end_time.utcoffset() == timedelta(hours=-6)

    with pytest.raises(ValidationError, match="24 horas"):
        CampaignBlueprint(
            name="Campaña Corta",
            objective=CampaignObjective.OUTCOME_ENGAGEMENT,
            destination_type=DestinationType.WHATSAPP,
            optimization_goal=OptimizationGoal.CONVERSATIONS,
            daily_budget=Decimal("10.00"),
            currency="MXN",
            targeting=valid_targeting,
            creative=valid_creative,
            idempotency_key="launch:sched_bad_01",
            start_time=datetime(2026, 12, 20, 9, 0),
            end_time=datetime(2026, 12, 21, 8, 59),
        )
