"""Pruebas unitarias de `segmenter/intent_parser.py` con 3 casos reales distintos."""

from __future__ import annotations

import json
from decimal import Decimal

import pytest
from pydantic import BaseModel

from segmenter.intent_parser import IntentParser, MockIntentGenerator
from shared.config import Settings
from shared.models import (
    BudgetLimitError,
    CampaignObjective,
    DestinationType,
    OptimizationGoal,
)


class _StubLLMGenerator:
    def __init__(self, payload: dict[str, object]) -> None:
        self.payload = payload
        self.calls = 0

    def generate_json(
        self,
        *,
        model: str,
        system_instruction: str,
        user_prompt: str,
        response_schema: type[BaseModel],
    ) -> str:
        self.calls += 1
        return json.dumps(self.payload, ensure_ascii=False)


def test_parse_dental_clinic_ctwa_mx(settings: Settings) -> None:
    stub = _StubLLMGenerator(
        {
            "niche": "Clínica dental estética",
            "product_or_service": "Blanqueamiento dental láser en Monterrey",
            "recommended_objective": "OUTCOME_ENGAGEMENT",
            "country_code": "MX",
            "city_queries": ["Monterrey"],
            "age_min": 24,
            "age_max": 48,
            "genders": [1, 2],
            "interest_seeds": ["Odontología estética", "Cuidado personal"],
            "buyer_intent_hooks": ["Agenda tu valoración por WhatsApp hoy"],
            "whatsapp_prefill_message": "Hola, quiero agendar valoración de blanqueamiento en Monterrey.",
            "suggested_daily_budget": "14.00",
        }
    )
    parser = IntentParser(settings=settings, generator=stub)
    mapped = parser.parse(
        "Promocionar blanqueamiento dental en Monterrey por WhatsApp con $14 diarios"
    )

    assert mapped.objective_key == "click_to_whatsapp"
    assert mapped.objective == CampaignObjective.OUTCOME_ENGAGEMENT
    assert mapped.destination_type == DestinationType.WHATSAPP
    assert mapped.optimization_goal == OptimizationGoal.CONVERSATIONS
    assert mapped.daily_budget == Decimal("14.00")
    assert mapped.intent.city_queries == ["Monterrey"]
    assert "audience_network" not in mapped.publisher_platforms


def test_parse_sportswear_wame_co_excludes_audience_network(settings: Settings) -> None:
    stub = _StubLLMGenerator(
        {
            "niche": "Ropa deportiva femenina",
            "product_or_service": "Conjuntos deportivos seamless con envío nacional",
            "recommended_objective": "OUTCOME_TRAFFIC",
            "country_code": "CO",
            "city_queries": ["Bogotá", "Medellín"],
            "age_min": 20,
            "age_max": 40,
            "genders": [2],
            "interest_seeds": ["Ropa deportiva", "Compras en línea"],
            "buyer_intent_hooks": ["Pide catálogo y precios por WhatsApp"],
            "whatsapp_prefill_message": "Hola, quiero ver el catálogo de ropa deportiva.",
            "suggested_daily_budget": "12.00",
        }
    )
    parser = IntentParser(settings=settings, generator=stub)
    mapped = parser.parse(
        "Tráfico a enlace wa.me para vender ropa deportiva a mujeres en Bogotá y Medellín",
        mode="wa_me",
    )

    assert mapped.objective_key == "wa_me_traffic"
    assert mapped.objective == CampaignObjective.OUTCOME_TRAFFIC
    assert mapped.destination_type == DestinationType.WEBSITE
    assert "audience_network" in mapped.excluded_platforms
    assert "audience_network" not in mapped.publisher_platforms


def test_parse_b2b_wholesale_cl_strips_numeric_ai_ids(settings: Settings) -> None:
    stub = _StubLLMGenerator(
        {
            "niche": "Distribuidora mayorista B2B",
            "product_or_service": "Insumos de cafetería al por mayor en Santiago",
            "recommended_objective": "OUTCOME_ENGAGEMENT",
            "country_code": "CL",
            "city_queries": ["Santiago"],
            "age_min": 26,
            "age_max": 58,
            "genders": [],
            "interest_seeds": ["6003139266461", "Cafeterías", "Emprendedores"],
            "buyer_intent_hooks": ["Cotiza precios mayoristas directo por WhatsApp"],
            "whatsapp_prefill_message": "Hola, busco cotización mayorista de insumos para cafetería.",
            "suggested_daily_budget": "18.00",
        }
    )
    parser = IntentParser(settings=settings, generator=stub)
    mapped = parser.parse("Busco dueños de cafeterías en Santiago de Chile para vender insumos por mayor")

    assert "6003139266461" not in mapped.intent.interest_seeds
    assert mapped.intent.interest_seeds == ["Cafeterías", "Emprendedores"]
    assert any("IDs numéricos" in w for w in mapped.warnings)


def test_parse_blocks_excess_budget_before_calling_llm(settings: Settings) -> None:
    stub = _StubLLMGenerator({})
    parser = IntentParser(settings=settings, generator=stub)

    with pytest.raises(BudgetLimitError):
        parser.parse("Vender zapatos por WhatsApp", daily_budget=Decimal("50.00"))

    assert stub.calls == 0


def test_mock_intent_generator_offline_smoke(settings: Settings) -> None:
    mock_gen = MockIntentGenerator(default_country="MX", max_daily_budget=settings.max_daily_budget)
    parser = IntentParser(settings=settings, generator=mock_gen)
    mapped = parser.parse("Vendo cursos de repostería en Monterrey para mujeres de 25 a 45 años por WhatsApp")

    assert mapped.intent.country_code == "MX"
    assert "Monterrey" in mapped.intent.city_queries
    assert mapped.intent.genders == [2]
    assert mapped.intent.age_min == 25
    assert mapped.intent.age_max == 45


def test_intent_parser_classifies_mlm_wellness_and_hybrid_angles(settings: Settings) -> None:
    from shared.models import PolicyViolationError

    mock_gen = MockIntentGenerator(default_country="MX", max_daily_budget=settings.max_daily_budget)
    parser = IntentParser(settings=settings, generator=mock_gen)

    partners = parser.parse("Busco socios y distribuidores para negocio de venta directa en Mérida por WhatsApp")
    assert partners.audience_angle == "business_partners"
    assert partners.intent.niche == "mlm_wellness_business"
    assert partners.intent.age_min == 25
    assert partners.intent.age_max == 55
    assert "socio" in partners.intent.whatsapp_prefill_message.lower()
    assert "Mérida" in partners.intent.city_queries

    wellness = parser.parse("Vendo suplementos de bienestar celular y nutrición epigenética en Mérida")
    assert wellness.audience_angle == "wellness_clients"
    assert wellness.intent.niche == "epigenetic_health"
    assert wellness.intent.age_min == 30
    assert wellness.intent.age_max == 60
    assert "suplementos" in wellness.intent.whatsapp_prefill_message.lower()

    hybrid = parser.parse("Campaña de bienestar en Mérida: busco socios distribuidores y clientes de salud y suplementos")
    assert hybrid.audience_angle == "hybrid"
    assert "mlm_wellness_business" in hybrid.intent.niche
    assert "epigenetic_health" in hybrid.intent.niche

    with pytest.raises(PolicyViolationError):
        parser.parse("Gana dinero rápido vendiendo suplementos que curan enfermedades", strict_policy=True)
