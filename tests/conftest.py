"""Fixtures compartidas para las pruebas de Fase 0 y Fase 1."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path

import pytest

from shared.config import Settings
from shared.db import Database
from shared.models import (
    CampaignBlueprint,
    CampaignObjective,
    CreativeAssetSpec,
    DeliveryEstimateSummary,
    DestinationType,
    GeoLocationSpec,
    InterestSpec,
    OptimizationGoal,
    ValidatedTargeting,
    compute_idempotency_key,
)


@pytest.fixture()
def tmp_db(tmp_path: Path) -> Database:
    db = Database(tmp_path / "test_meta_growth.db")
    db.initialize()
    return db


@pytest.fixture()
def settings(tmp_path: Path) -> Settings:
    return Settings(
        _env_file=None,
        META_SYSTEM_USER_TOKEN="EAAtesttoken123456",
        META_AD_ACCOUNT_ID="act_1234567890",
        META_PAGE_ID="987654321",
        META_WHATSAPP_PHONE_ID="1122334455",
        META_WHATSAPP_NUMBER="+5215512345678",
        GEMINI_API_KEY="AIzaTestKey123",
        MAX_DAILY_BUDGET=Decimal("20.00"),
        DEFAULT_CURRENCY="USD",
        DEFAULT_COUNTRY="MX",
        DB_PATH=tmp_path / "settings_test.db",
    )


@pytest.fixture()
def valid_targeting() -> ValidatedTargeting:
    return ValidatedTargeting(
        age_min=22,
        age_max=48,
        genders=[1, 2],
        geo_locations=[
            GeoLocationSpec(
                key="MX",
                name="México",
                location_type="country",
                validated_via_meta=True,
            )
        ],
        interests=[
            InterestSpec(
                id="6003139266461",
                name="Compras en línea",
                audience_size_lower_bound=10_000_000,
                audience_size_upper_bound=25_000_000,
                validated_via_meta=True,
            )
        ],
        publisher_platforms=["facebook", "instagram"],
        delivery_estimate=DeliveryEstimateSummary(
            estimate_dau=45000,
            estimate_mau_lower_bound=1_200_000,
            estimate_mau_upper_bound=1_600_000,
            estimate_ready=True,
        ),
    )


@pytest.fixture()
def valid_creative() -> CreativeAssetSpec:
    return CreativeAssetSpec(
        effective_object_story_id="987654321_1234567890123",
        meta_video_id="777888999",
        primary_text="Escríbenos por WhatsApp para cotizar hoy con envío inmediato.",
        headline="Cotiza directo por WhatsApp",
        whatsapp_prefill_message="Hola, vi el video y quiero cotizar.",
        whatsapp_phone="+52 55 1234 5678",
    )


@pytest.fixture()
def valid_ctwa_blueprint(
    valid_targeting: ValidatedTargeting,
    valid_creative: CreativeAssetSpec,
) -> CampaignBlueprint:
    payload = {"name": "CTWA Test", "budget": "15.00"}
    return CampaignBlueprint(
        name="CTWA Test",
        objective=CampaignObjective.OUTCOME_ENGAGEMENT,
        destination_type=DestinationType.WHATSAPP,
        optimization_goal=OptimizationGoal.CONVERSATIONS,
        daily_budget=Decimal("15.00"),
        currency="USD",
        targeting=valid_targeting,
        creative=valid_creative,
        idempotency_key=compute_idempotency_key("launch", payload),
    )


@pytest.fixture()
def valid_wame_blueprint(
    valid_targeting: ValidatedTargeting,
    valid_creative: CreativeAssetSpec,
) -> CampaignBlueprint:
    payload = {"name": "WA.ME Test", "budget": "10.00"}
    return CampaignBlueprint(
        name="WA.ME Test",
        objective=CampaignObjective.OUTCOME_TRAFFIC,
        destination_type=DestinationType.WEBSITE,
        optimization_goal=OptimizationGoal.LANDING_PAGE_VIEWS,
        daily_budget=Decimal("10.00"),
        currency="USD",
        targeting=valid_targeting,
        creative=valid_creative,
        idempotency_key=compute_idempotency_key("launch", payload),
    )
