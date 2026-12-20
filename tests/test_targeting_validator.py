"""Pruebas unitarias de `segmenter/targeting_validator.py` con Meta HTTP mockeado."""

from __future__ import annotations

import json
from decimal import Decimal

import httpx
import pytest

from segmenter.intent_parser import IntentParser, MockIntentGenerator
from segmenter.targeting_validator import TargetingValidator
from shared.config import Settings
from shared.meta_client import MetaClient
from shared.models import UnvalidatedTargetingError


def _make_mapped_plan(settings: Settings, prompt: str, mode: str | None = None):
    parser = IntentParser(
        settings=settings,
        generator=MockIntentGenerator(default_country="MX", max_daily_budget=settings.max_daily_budget),
    )
    return parser.parse(prompt, daily_budget=Decimal("10.00"), mode=mode)  # type: ignore[arg-type]


def test_validator_resolves_real_ids_discards_missing_and_only_uses_get(settings: Settings) -> None:
    methods_seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        methods_seen.append(request.method)
        if request.url.path.endswith("/search"):
            q = request.url.params.get("q", "")
            search_type = request.url.params.get("type")
            if search_type == "adgeolocation":
                if q == "Monterrey":
                    return httpx.Response(
                        200,
                        json={"data": [{"key": "1267890", "name": "Monterrey", "type": "city", "country_code": "MX"}]},
                    )
                return httpx.Response(200, json={"data": []})
            if search_type == "adinterest":
                if "inexistente" in q.lower():
                    return httpx.Response(200, json={"data": []})
                return httpx.Response(
                    200,
                    json={
                        "data": [
                            {
                                "id": "6003139266461",
                                "name": q,
                                "audience_size_lower_bound": 1_200_000,
                                "audience_size_upper_bound": 2_400_000,
                            }
                        ]
                    },
                )
        if request.url.path.endswith("/delivery_estimate"):
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "estimate_dau": 18_500,
                            "estimate_mau_lower_bound": 250_000,
                            "estimate_mau_upper_bound": 420_000,
                            "estimate_ready": True,
                            "daily_outcomes_curve": [{"spend": 1000, "actions": 10}],
                        }
                    ]
                },
            )
        return httpx.Response(404)

    http = httpx.Client(transport=httpx.MockTransport(handler))
    meta = MetaClient(settings=settings, http_client=http)
    validator = TargetingValidator(meta_client=meta)

    mapped = _make_mapped_plan(settings, "Vendo cursos en Monterrey por WhatsApp")
    mapped = mapped.model_copy(
        update={
            "intent": mapped.intent.model_copy(
                update={
                    "city_queries": ["Monterrey", "Ciudad Inexistente"],
                    "interest_seeds": ["Repostería", "Interés Inexistente"],
                }
            )
        }
    )

    result = validator.validate(mapped)
    assert set(methods_seen) == {"GET"}
    assert [loc.key for loc in result.resolved_locations] == ["1267890"]
    assert result.discarded_locations == ["Ciudad Inexistente"]
    assert [i.id for i in result.resolved_interests] == ["6003139266461"]
    assert result.discarded_interests == ["Interés Inexistente"]
    assert result.audience_too_small is False
    assert result.targeting.delivery_estimate.estimate_dau == 18_500


def test_validator_falls_back_to_country_when_cities_missing(settings: Settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/search"):
            search_type = request.url.params.get("type")
            loc_types = json.loads(request.url.params.get("location_types", "[]"))
            if search_type == "adgeolocation" and loc_types == ["city"]:
                return httpx.Response(200, json={"data": []})
            if search_type == "adgeolocation" and loc_types == ["country"]:
                return httpx.Response(
                    200,
                    json={"data": [{"key": "CO", "name": "Colombia", "type": "country", "country_code": "CO"}]},
                )
            if search_type == "adinterest":
                return httpx.Response(
                    200,
                    json={"data": [{"id": "6001", "name": "Compras en línea", "audience_size_upper_bound": 5_000_000}]},
                )
        if request.url.path.endswith("/delivery_estimate"):
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "estimate_dau": 52_000,
                            "estimate_mau_lower_bound": 1_500_000,
                            "estimate_mau_upper_bound": 2_200_000,
                            "estimate_ready": True,
                        }
                    ]
                },
            )
        return httpx.Response(404)

    http = httpx.Client(transport=httpx.MockTransport(handler))
    validator = TargetingValidator(meta_client=MetaClient(settings=settings, http_client=http))

    mapped = _make_mapped_plan(settings, "Tienda online en Colombia")
    mapped = mapped.model_copy(
        update={
            "intent": mapped.intent.model_copy(
                update={"country_code": "CO", "city_queries": ["Pueblo Fantasma"], "interest_seeds": ["Compras en línea"]}
            )
        }
    )

    result = validator.validate(mapped)
    assert result.resolved_locations[0].key == "CO"
    assert result.resolved_locations[0].location_type == "country"
    assert any("respaldo" in w.lower() for w in result.warnings)


def test_validator_warns_when_audience_too_small(settings: Settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/search"):
            if request.url.params.get("type") == "adgeolocation":
                return httpx.Response(
                    200,
                    json={"data": [{"key": "MX", "name": "México", "type": "country", "country_code": "MX"}]},
                )
            return httpx.Response(
                200,
                json={"data": [{"id": "6002", "name": "Nicho Ultra Específico", "audience_size_upper_bound": 30_000}]},
            )
        if request.url.path.endswith("/delivery_estimate"):
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "estimate_dau": 900,
                            "estimate_mau_lower_bound": 18_000,
                            "estimate_mau_upper_bound": 32_000,
                            "estimate_ready": True,
                        }
                    ]
                },
            )
        return httpx.Response(404)

    http = httpx.Client(transport=httpx.MockTransport(handler))
    validator = TargetingValidator(meta_client=MetaClient(settings=settings, http_client=http))
    mapped = _make_mapped_plan(settings, "Equipos industriales especializados en México")

    result = validator.validate(mapped)
    assert result.audience_too_small is True
    assert result.suggest_advantage_plus is True
    assert any("CPM elevado" in w and "Advantage+ Audience" in w for w in result.warnings)


def test_validator_raises_when_delivery_estimate_not_ready(settings: Settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/search"):
            if request.url.params.get("type") == "adgeolocation":
                return httpx.Response(
                    200,
                    json={"data": [{"key": "MX", "name": "México", "type": "country", "country_code": "MX"}]},
                )
            return httpx.Response(200, json={"data": [{"id": "6003", "name": "Compras en línea"}]})
        if request.url.path.endswith("/delivery_estimate"):
            return httpx.Response(
                200,
                json={"data": [{"estimate_dau": 0, "estimate_mau_lower_bound": 0, "estimate_mau_upper_bound": 0, "estimate_ready": False}]},
            )
        return httpx.Response(404)

    http = httpx.Client(transport=httpx.MockTransport(handler))
    validator = TargetingValidator(meta_client=MetaClient(settings=settings, http_client=http))
    mapped = _make_mapped_plan(settings, "Vender cursos en México")

    with pytest.raises(UnvalidatedTargetingError):
        validator.validate(mapped)


def test_validator_discards_irrelevant_education_social_concept_and_exclusions(settings: Settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/search"):
            search_type = request.url.params.get("type")
            q = request.url.params.get("q", "")
            if search_type == "adgeolocation":
                return httpx.Response(
                    200,
                    json={"data": [{"key": "1535184", "name": "Mérida", "type": "city", "country_code": "MX"}]},
                )
            if search_type == "adinterest":
                if "nutrici" in q.lower():
                    return httpx.Response(
                        200,
                        json={
                            "data": [
                                {
                                    "id": "6003327060545",
                                    "name": "Educación (concepto social)",
                                    "topic": "Education",
                                    "path": ["Interests", "Education", "Educación (concepto social)"],
                                    "audience_size_upper_bound": 850_000_000,
                                },
                                {
                                    "id": "6003384248805",
                                    "name": "Fitness y bienestar",
                                    "topic": "Fitness and wellness",
                                    "path": ["Interests", "Fitness and wellness", "Fitness y bienestar"],
                                    "audience_size_lower_bound": 10_000_000,
                                    "audience_size_upper_bound": 20_000_000,
                                },
                            ]
                        },
                    )
                if "suplem" in q.lower():
                    return httpx.Response(
                        200,
                        json={
                            "data": [
                                {
                                    "id": "600999888",
                                    "name": "Suplementos dietéticos",
                                    "topic": "Fitness and wellness",
                                    "path": ["Interests", "Fitness and wellness", "Suplementos dietéticos"],
                                    "audience_size_lower_bound": 5_000_000,
                                    "audience_size_upper_bound": 9_000_000,
                                }
                            ]
                        },
                    )
                return httpx.Response(
                    200,
                    json={
                        "data": [
                            {
                                "id": "6003327060545",
                                "name": "Educación (concepto social)",
                                "topic": "Education",
                                "path": ["Interests", "Education"],
                                "audience_size_upper_bound": 900_000_000,
                            }
                        ]
                    },
                )
        if request.url.path.endswith("/delivery_estimate"):
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "estimate_dau": 12_000,
                            "estimate_mau_lower_bound": 300_000,
                            "estimate_mau_upper_bound": 450_000,
                            "estimate_ready": True,
                        }
                    ]
                },
            )
        return httpx.Response(404)

    http = httpx.Client(transport=httpx.MockTransport(handler))
    validator = TargetingValidator(meta_client=MetaClient(settings=settings, http_client=http))
    mapped = _make_mapped_plan(settings, "Vendo suplementos de bienestar y nutrición en Mérida")

    res = validator.validate(mapped)
    ids = {item.id for item in res.resolved_interests}
    assert "6003327060545" not in ids
    assert "6003384248805" in ids
    assert "600999888" in ids
    fitness = next(item for item in res.resolved_interests if item.id == "6003384248805")
    assert fitness.topic == "Fitness and wellness"
    assert any("relevancia" in w.lower() for w in res.warnings)

    # Exclusión manual por ID y por nombre
    res_excl = validator.validate(mapped, excluded_interests=["600999888", "Fitness y bienestar"])
    assert res_excl.resolved_interests == []
    assert any("exclude-interest" in w for w in res_excl.warnings)


def test_validator_does_not_flag_small_audience_when_dau_zero_and_mau_healthy(settings: Settings) -> None:
    mau_low = 11_900_000
    mau_high = 14_000_000

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/search"):
            if request.url.params.get("type") == "adgeolocation":
                return httpx.Response(
                    200,
                    json={"data": [{"key": "MX", "name": "México", "type": "country", "country_code": "MX"}]},
                )
            return httpx.Response(
                200,
                json={"data": [{"id": "6001", "name": "Nutrición humana", "topic": "Fitness and wellness", "audience_size_upper_bound": 6_900_000}]},
            )
        if request.url.path.endswith("/delivery_estimate"):
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "estimate_dau": 0,
                            "estimate_mau_lower_bound": mau_low,
                            "estimate_mau_upper_bound": mau_high,
                            "estimate_ready": True,
                        }
                    ]
                },
            )
        return httpx.Response(404)

    http = httpx.Client(transport=httpx.MockTransport(handler))
    validator = TargetingValidator(meta_client=MetaClient(settings=settings, http_client=http))
    mapped = _make_mapped_plan(settings, "Suplementos de nutrición en México")

    res_healthy = validator.validate(mapped)
    assert res_healthy.audience_too_small is False
    assert not any("Audiencia demasiado pequeña" in w for w in res_healthy.warnings)

    # Con DAU=0 pero MAU bajo el mínimo sí debe alertar
    mau_low, mau_high = 20_000, 40_000
    res_small = validator.validate(mapped)
    assert res_small.audience_too_small is True
    assert any("Audiencia demasiado pequeña" in w for w in res_small.warnings)


def test_validator_blocks_travel_places_and_events_and_allows_business_leadership(settings: Settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/search"):
            search_type = request.url.params.get("type")
            q = request.url.params.get("q", "").lower()
            if search_type == "adgeolocation":
                return httpx.Response(
                    200,
                    json={"data": [{"key": "MX", "name": "México", "type": "country", "country_code": "MX"}]},
                )
            if search_type == "adinterest":
                if "nutri" in q:
                    return httpx.Response(
                        200,
                        json={
                            "data": [
                                {
                                    "id": "6003140254361",
                                    "name": "SALUD NUTRICION Y BIENESTAR",
                                    "topic": "Travel, places and events",
                                    "path": ["Intereses", "Intereses adicionales", "SALUD NUTRICION Y BIENESTAR"],
                                    "audience_size_upper_bound": 7_295_221,
                                },
                                {
                                    "id": "6002933862573",
                                    "name": "Nutrición humana (ciencia)",
                                    "topic": "Fitness and wellness",
                                    "path": ["Intereses", "Fitness and wellness", "Nutrición humana (ciencia)"],
                                    "audience_size_upper_bound": 6_925_310,
                                },
                            ]
                        },
                    )
                if "negocio" in q or "emprend" in q:
                    return httpx.Response(
                        200,
                        json={
                            "data": [
                                {
                                    "id": "6003114322934",
                                    "name": "Negocio Propio",
                                    "topic": "Travel, places and events",
                                    "path": ["Intereses", "Intereses adicionales", "Negocio Propio"],
                                    "audience_size_upper_bound": 1_113_964,
                                }
                            ]
                        },
                    )
                if "lider" in q:
                    return httpx.Response(
                        200,
                        json={
                            "data": [
                                {
                                    "id": "6003147505126",
                                    "name": "Liderazgo (concepto social)",
                                    "topic": "Business and industry",
                                    "path": ["Intereses", "Business and industry", "Liderazgo (concepto social)"],
                                    "audience_size_upper_bound": 138_884_500,
                                }
                            ]
                        },
                    )
                return httpx.Response(200, json={"data": []})
        if request.url.path.endswith("/delivery_estimate"):
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "estimate_dau": 0,
                            "estimate_mau_lower_bound": 10_000_000,
                            "estimate_mau_upper_bound": 12_000_000,
                            "estimate_ready": True,
                        }
                    ]
                },
            )
        return httpx.Response(404)

    http = httpx.Client(transport=httpx.MockTransport(handler))
    validator = TargetingValidator(meta_client=MetaClient(settings=settings, http_client=http))

    wellness_plan = _make_mapped_plan(settings, "Suplementos de nutrición epigenética en México")
    wellness_plan = wellness_plan.model_copy(
        update={"intent": wellness_plan.intent.model_copy(update={"interest_seeds": ["Nutrición"]})}
    )
    res_wellness = validator.validate(wellness_plan)
    assert [i.id for i in res_wellness.resolved_interests] == ["6002933862573"]
    assert all(i.topic != "Travel, places and events" for i in res_wellness.resolved_interests)

    biz_plan = _make_mapped_plan(settings, "Busco socios para proyecto de distribución y liderazgo en México")
    biz_plan = biz_plan.model_copy(
        update={"intent": biz_plan.intent.model_copy(update={"interest_seeds": ["Negocio Propio", "Liderazgo"]})}
    )
    res_biz = validator.validate(biz_plan)
    ids_biz = {i.id for i in res_biz.resolved_interests}
    assert "6003114322934" not in ids_biz
    assert "6003147505126" in ids_biz
    assert any("Travel, places and events" in w for w in res_biz.warnings)
