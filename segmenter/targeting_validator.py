"""Validador de segmentación contra Meta Targeting Search y Delivery Estimate."""

from __future__ import annotations

import hashlib
import re
import unicodedata
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from segmenter.dictionaries import load_dictionary
from segmenter.intent_parser import MappedIntentPlan
from shared.meta_client import MetaClient
from shared.models import (
    DeliveryEstimateSummary,
    GeoLocationSpec,
    InterestSpec,
    OptimizationGoal,
    UnvalidatedTargetingError,
    ValidatedTargeting,
)

DEFAULT_MIN_RECOMMENDED_MAU = 100_000
DEFAULT_MIN_RECOMMENDED_DAU = 2_000
DEFAULT_CITY_RADIUS_KM = 25


class TargetingValidationResult(BaseModel):
    """Resultado de validar intereses, ubicaciones y alcance contra Meta."""

    model_config = ConfigDict(extra="forbid")

    targeting: ValidatedTargeting
    resolved_locations: list[GeoLocationSpec]
    discarded_locations: list[str] = Field(default_factory=list)
    resolved_interests: list[InterestSpec] = Field(default_factory=list)
    discarded_interests: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    audience_too_small: bool = False
    suggest_advantage_plus: bool = False


class MockMetaClient(MetaClient):
    """Cliente simulado (solo lectura mock) para `cli plan --mock` sin red ni credenciales."""

    def search_interests(
        self,
        query: str,
        *,
        limit: int = 5,
        locale: str = "es_LA",
        timeout: float = 10.0,
    ) -> list[dict[str, Any]]:
        cleaned = query.strip()
        if not cleaned or "inexistente" in cleaned.lower():
            return []
        digest = int(hashlib.sha256(cleaned.lower().encode("utf-8")).hexdigest()[:10], 16)
        meta_id = str(6000000000000 + (digest % 900_000_000))
        lower_bound = 500_000 + (digest % 4_000_000)
        low_q = cleaned.lower()
        if any(k in low_q for k in ("venta", "emprend", "empres", "lider", "negocio", "marketing", "desarrollo")):
            topic = "Business and industry"
            path = ["Interests", "Business and industry", cleaned.title()]
        elif any(
            k in low_q
            for k in ("suplem", "nutri", "salud", "bienestar", "fitness", "piel", "epigen", "dieta", "vida saludable")
        ):
            topic = "Fitness and wellness"
            path = ["Interests", "Fitness and wellness", cleaned.title()]
        else:
            topic = "Shopping and fashion"
            path = ["Interests", "Shopping and fashion", cleaned.title()]
        return [
            {
                "id": meta_id,
                "name": cleaned.title(),
                "topic": topic,
                "path": path,
                "audience_size_lower_bound": lower_bound,
                "audience_size_upper_bound": lower_bound * 2,
            }
        ]

    def search_geolocations(
        self,
        query: str,
        *,
        location_types: list[str] | None = None,
        country_code: str | None = None,
        limit: int = 5,
        locale: str = "es_LA",
        timeout: float = 10.0,
    ) -> list[dict[str, Any]]:
        cleaned = query.strip()
        if not cleaned or "inexistente" in cleaned.lower():
            return []
        loc_types = location_types or ["country", "city"]
        cc = (country_code or cleaned[:2]).upper()
        if "city" in loc_types and "country" not in loc_types:
            digest = int(hashlib.sha256(f"{cc}:{cleaned.lower()}".encode()).hexdigest()[:6], 16)
            return [
                {
                    "key": str(1000000 + digest),
                    "name": cleaned,
                    "type": "city",
                    "country_code": cc,
                }
            ]
        return [
            {
                "key": cc,
                "name": cleaned,
                "type": "country",
                "country_code": cc,
            }
        ]

    def get_delivery_estimate(
        self,
        *,
        targeting_spec: dict[str, Any],
        optimization_goal: OptimizationGoal | str,
        timeout: float = 10.0,
    ) -> dict[str, Any]:
        geo = targeting_spec.get("geo_locations", {})
        has_country = bool(geo.get("countries"))
        num_cities = len(geo.get("cities", []))
        if has_country:
            mau_low, mau_high, dau = 1_200_000, 1_850_000, 48_000
        elif num_cities >= 2:
            mau_low, mau_high, dau = 420_000, 680_000, 16_500
        else:
            mau_low, mau_high, dau = 180_000, 290_000, 7_200
        return {
            "estimate_dau": dau,
            "estimate_mau_lower_bound": mau_low,
            "estimate_mau_upper_bound": mau_high,
            "estimate_ready": True,
            "daily_outcomes_curve": [{"spend": 1000, "actions": 12}],
        }


class TargetingValidator:
    """Resuelve y valida intereses, ubicaciones y Delivery Estimate antes de guardar borrador."""

    def __init__(
        self,
        meta_client: MetaClient,
        *,
        min_recommended_mau: int = DEFAULT_MIN_RECOMMENDED_MAU,
        min_recommended_dau: int = DEFAULT_MIN_RECOMMENDED_DAU,
        default_city_radius_km: int = DEFAULT_CITY_RADIUS_KM,
    ) -> None:
        self.meta_client = meta_client
        self.min_recommended_mau = min_recommended_mau
        self.min_recommended_dau = min_recommended_dau
        self.default_city_radius_km = default_city_radius_km
        self.countries_dict = load_dictionary("countries_latam").get("countries", {})
        buyer_signals = load_dictionary("buyer_signals")
        self.intent_categories: dict[str, Any] = buyer_signals.get("intent_categories", {})
        blocklist = buyer_signals.get("irrelevant_interest_blocklist", {})
        self.blocked_generic_names: frozenset[str] = frozenset(
            self._normalize(x) for x in blocklist.get("generic_names", [])
        )
        self.blocked_topics: frozenset[str] = frozenset(
            self._normalize(x) for x in blocklist.get("blocked_topics", [])
        )

    def validate(
        self,
        mapped_plan: MappedIntentPlan,
        *,
        excluded_interests: list[str] | None = None,
    ) -> TargetingValidationResult:
        """Valida ubicaciones (`adgeolocation`), intereses (`adinterest`) y `delivery_estimate`."""
        warnings: list[str] = list(mapped_plan.warnings)
        country_code = mapped_plan.intent.country_code.upper()

        resolved_locations, discarded_locations = self._resolve_locations(
            city_queries=mapped_plan.intent.city_queries,
            country_code=country_code,
            warnings=warnings,
        )
        resolved_interests, discarded_interests = self._resolve_interests(
            interest_seeds=mapped_plan.intent.interest_seeds,
            niche=mapped_plan.intent.niche,
            audience_angle=mapped_plan.audience_angle,
            excluded_interests=excluded_interests or [],
            warnings=warnings,
        )

        geo_payload = self._build_geo_payload(resolved_locations)
        provisional_spec: dict[str, Any] = {
            "age_min": mapped_plan.intent.age_min,
            "age_max": mapped_plan.intent.age_max,
            "geo_locations": geo_payload,
            "publisher_platforms": list(mapped_plan.publisher_platforms),
        }
        if mapped_plan.intent.genders:
            provisional_spec["genders"] = list(mapped_plan.intent.genders)
        if resolved_interests:
            provisional_spec["flexible_spec"] = [
                {
                    "interests": [
                        {"id": item.id, "name": item.name} for item in resolved_interests
                    ]
                }
            ]
        if "facebook" in mapped_plan.publisher_platforms and mapped_plan.facebook_positions:
            provisional_spec["facebook_positions"] = list(mapped_plan.facebook_positions)
        if "instagram" in mapped_plan.publisher_platforms and mapped_plan.instagram_positions:
            provisional_spec["instagram_positions"] = list(mapped_plan.instagram_positions)

        estimate_raw = self.meta_client.get_delivery_estimate(
            targeting_spec=provisional_spec,
            optimization_goal=mapped_plan.optimization_goal,
        )
        estimate_ready = bool(estimate_raw.get("estimate_ready", True))
        estimate_dau = int(estimate_raw.get("estimate_dau", 0) or 0)
        mau_low = int(estimate_raw.get("estimate_mau_lower_bound", 0) or 0)
        mau_high = int(estimate_raw.get("estimate_mau_upper_bound", mau_low) or mau_low)
        mau_high = max(mau_high, mau_low)

        delivery_summary = DeliveryEstimateSummary(
            estimate_dau=estimate_dau,
            estimate_mau_lower_bound=mau_low,
            estimate_mau_upper_bound=mau_high,
            estimate_ready=estimate_ready,
            daily_outcomes_curve_available=bool(estimate_raw.get("daily_outcomes_curve")),
        )

        targeting = ValidatedTargeting(
            age_min=mapped_plan.intent.age_min,
            age_max=mapped_plan.intent.age_max,
            genders=list(mapped_plan.intent.genders),
            geo_locations=resolved_locations,
            interests=resolved_interests,
            publisher_platforms=list(mapped_plan.publisher_platforms),
            facebook_positions=list(mapped_plan.facebook_positions),
            instagram_positions=list(mapped_plan.instagram_positions),
            delivery_estimate=delivery_summary,
        )

        mau_below_min = delivery_summary.estimate_mau_upper_bound < self.min_recommended_mau
        dau_below_min = (
            delivery_summary.estimate_dau > 0
            and delivery_summary.estimate_dau < self.min_recommended_dau
        )
        audience_too_small = mau_below_min or dau_below_min
        suggest_advantage_plus = audience_too_small or not resolved_interests
        if audience_too_small:
            warnings.append(
                f"Audiencia demasiado pequeña (DAU={delivery_summary.estimate_dau:,}, "
                f"MAU={delivery_summary.estimate_mau_lower_bound:,}-{delivery_summary.estimate_mau_upper_bound:,}): "
                "riesgo de CPM elevado y aprendizaje lento. Sugerencia: amplía ubicación/edad o activa "
                "señales con Advantage+ Audience."
            )

        return TargetingValidationResult(
            targeting=targeting,
            resolved_locations=resolved_locations,
            discarded_locations=discarded_locations,
            resolved_interests=resolved_interests,
            discarded_interests=discarded_interests,
            warnings=warnings,
            audience_too_small=audience_too_small,
            suggest_advantage_plus=suggest_advantage_plus,
        )

    def _resolve_locations(
        self,
        *,
        city_queries: list[str],
        country_code: str,
        warnings: list[str],
    ) -> tuple[list[GeoLocationSpec], list[str]]:
        resolved: list[GeoLocationSpec] = []
        discarded: list[str] = []
        seen_keys: set[str] = set()

        for raw_city in city_queries:
            city_query = raw_city.strip()
            if not city_query:
                continue
            candidates = self.meta_client.search_geolocations(
                city_query,
                location_types=["city"],
                country_code=country_code,
            )
            match = self._pick_best_geo(candidates, city_query, expected_type="city", country_code=country_code)
            if match is None:
                discarded.append(city_query)
                warnings.append(
                    f"Ubicación descartada: '{city_query}' no fue encontrada en Meta Targeting Search ({country_code})."
                )
                continue
            key = str(match["key"])
            if key not in seen_keys:
                seen_keys.add(key)
                resolved.append(
                    GeoLocationSpec(
                        key=key,
                        name=str(match.get("name", city_query)),
                        location_type="city",
                        radius_km=self.default_city_radius_km,
                        validated_via_meta=True,
                    )
                )

        if not resolved:
            country_info = self.countries_dict.get(country_code, {})
            country_query = str(country_info.get("name") or country_code)
            country_candidates = self.meta_client.search_geolocations(
                country_query,
                location_types=["country"],
                country_code=country_code,
            )
            country_match = self._pick_best_geo(
                country_candidates,
                country_query,
                expected_type="country",
                country_code=country_code,
            )
            if country_match is None:
                raise UnvalidatedTargetingError(
                    f"No se pudo validar ninguna ubicación ni el país '{country_code}' contra Meta Targeting Search."
                )
            if city_queries:
                warnings.append(
                    f"Ninguna ciudad candidata se validó en Meta; se aplicó el país '{country_match.get('name', country_code)}' como respaldo."
                )
            resolved.append(
                GeoLocationSpec(
                    key=str(country_match["key"]).upper(),
                    name=str(country_match.get("name", country_query)),
                    location_type="country",
                    validated_via_meta=True,
                )
            )

        return resolved, discarded

    def _resolve_interests(
        self,
        *,
        interest_seeds: list[str],
        niche: str,
        audience_angle: str,
        excluded_interests: list[str],
        warnings: list[str],
    ) -> tuple[list[InterestSpec], list[str]]:
        resolved: list[InterestSpec] = []
        discarded: list[str] = []
        seen_ids: set[str] = set()
        excluded_norm = {self._normalize(item) for item in excluded_interests if item.strip()}
        excluded_raw_ids = {item.strip() for item in excluded_interests if item.strip().isdigit()}
        allowed_topics = self._get_allowed_topics(niche, audience_angle)

        for raw_seed in interest_seeds:
            seed = raw_seed.strip()
            if not seed:
                continue
            candidates = self.meta_client.search_interests(seed)
            match, rejected_reason = self._pick_best_relevant_interest(
                candidates,
                seed,
                allowed_topics=allowed_topics,
            )
            if match is None:
                discarded.append(seed)
                if rejected_reason:
                    warnings.append(f"Interés descartado por relevancia: '{seed}' ({rejected_reason}).")
                else:
                    warnings.append(
                        f"Interés descartado: '{seed}' no existe o no está disponible en Meta Targeting Search."
                    )
                continue

            interest_id = str(match["id"])
            interest_name = str(match.get("name", seed))
            if (
                interest_id in excluded_raw_ids
                or self._normalize(interest_name) in excluded_norm
                or self._normalize(seed) in excluded_norm
            ):
                discarded.append(f"{interest_name} ({interest_id})")
                warnings.append(
                    f"Interés excluido manualmente por --exclude-interest: '{interest_name}' ({interest_id})."
                )
                continue

            if interest_id not in seen_ids:
                seen_ids.add(interest_id)
                lower = match.get("audience_size_lower_bound")
                upper = match.get("audience_size_upper_bound")
                raw_path = match.get("path")
                path_list = (
                    [str(p) for p in raw_path if p is not None]
                    if isinstance(raw_path, list)
                    else []
                )
                topic_val = str(match["topic"]).strip() if match.get("topic") else None
                resolved.append(
                    InterestSpec(
                        id=interest_id,
                        name=interest_name,
                        topic=topic_val,
                        path=path_list,
                        audience_size_lower_bound=int(lower) if lower is not None else None,
                        audience_size_upper_bound=int(upper) if upper is not None else None,
                        validated_via_meta=True,
                    )
                )

        if not resolved:
            warnings.append(
                "No se resolvió ningún interés en Meta; la segmentación quedará abierta por ubicación/edad. "
                "Recomendado activar señales con Advantage+ Audience."
            )

        return resolved, discarded

    def _get_allowed_topics(self, niche: str, audience_angle: str) -> frozenset[str]:
        topics: set[str] = set()
        niche_norm = self._normalize(niche)
        if audience_angle in ("business_partners", "hybrid") or "mlm" in niche_norm:
            cfg = self.intent_categories.get("mlm_wellness_business", {})
            topics.update(self._normalize(t) for t in cfg.get("allowed_topics", []))
        if audience_angle in ("wellness_clients", "hybrid") or "epigenet" in niche_norm:
            cfg = self.intent_categories.get("epigenetic_health", {})
            topics.update(self._normalize(t) for t in cfg.get("allowed_topics", []))
        return frozenset(topics)

    def _is_relevant_interest(
        self,
        candidate: dict[str, Any],
        query: str,
        *,
        allowed_topics: frozenset[str],
    ) -> tuple[bool, str | None]:
        query_norm = self._normalize(query)
        name_norm = self._normalize(str(candidate.get("name") or ""))
        topic_norm = self._normalize(str(candidate.get("topic") or ""))
        path_raw = candidate.get("path")
        path_norm = (
            self._normalize(" ".join(str(p) for p in path_raw))
            if isinstance(path_raw, list)
            else ""
        )

        # 1. Bloqueo de categorías/nombres genéricos irrelevantes salvo petición explícita
        explicit_generic = any(gen in query_norm for gen in self.blocked_generic_names)
        if not explicit_generic:
            if topic_norm and topic_norm in self.blocked_topics:
                return False, f"topic genérico bloqueado '{candidate.get('topic')}'"
            if any(gen in name_norm for gen in self.blocked_generic_names):
                return False, f"coincidencia genérica irrelevante '{candidate.get('name')}'"
            if any(gen in f"{name_norm} {path_norm}" for gen in ("social concept", "concepto social")) and (
                not allowed_topics or topic_norm not in allowed_topics
            ):
                return False, f"concepto social genérico '{candidate.get('name')}'"

        # 2. Match exacto o subcadena directa del término solicitado
        if query_norm and (query_norm == name_norm or query_norm in name_norm or name_norm in query_norm):
            return True, None

        # 3. Coincidencia por raíz léxica (>= 4 caracteres) entre query y name/path
        query_tokens = [tok for tok in re.findall(r"[a-z0-9]{4,}", query_norm)]
        candidate_tokens = [
            tok for tok in re.findall(r"[a-z0-9]{4,}", f"{name_norm} {path_norm}")
        ]
        if any(qt[:5] == ct[:5] or qt[:4] == ct[:4] for qt in query_tokens for ct in candidate_tokens):
            return True, None

        # 4. Si Meta entrega topic y coincide con los permitidos del nicho
        if allowed_topics and topic_norm and topic_norm in allowed_topics:
            return True, None

        # 5. Si no hay relación léxica ni topic compatible, descartar
        return False, f"sin relación con '{query}' (candidato='{candidate.get('name')}')"

    def _pick_best_relevant_interest(
        self,
        candidates: list[dict[str, Any]],
        query: str,
        *,
        allowed_topics: frozenset[str],
    ) -> tuple[dict[str, Any] | None, str | None]:
        valid = [item for item in candidates if item.get("id") and item.get("name")]
        if not valid:
            return None, None

        relevant: list[dict[str, Any]] = []
        first_reason: str | None = None
        for item in valid:
            is_ok, reason = self._is_relevant_interest(
                item,
                query,
                allowed_topics=allowed_topics,
            )
            if is_ok:
                relevant.append(item)
            elif first_reason is None:
                first_reason = reason

        if not relevant:
            return None, first_reason

        query_norm = self._normalize(query)
        for item in relevant:
            if self._normalize(str(item["name"])) == query_norm:
                return item, None
        return (
            max(relevant, key=lambda item: int(item.get("audience_size_upper_bound") or 0)),
            None,
        )

    @staticmethod
    def _normalize(text: str) -> str:
        decomposed = unicodedata.normalize("NFKD", text)
        return re.sub(r"\s+", " ", decomposed.encode("ascii", "ignore").decode("ascii").lower()).strip()

    @staticmethod
    def _pick_best_geo(
        candidates: list[dict[str, Any]],
        query: str,
        *,
        expected_type: str,
        country_code: str,
    ) -> dict[str, Any] | None:
        if not candidates:
            return None
        query_lower = query.strip().lower()
        cc_upper = country_code.upper()
        filtered = [
            item
            for item in candidates
            if item.get("key")
            and (item.get("type") in (None, expected_type))
            and (not item.get("country_code") or str(item["country_code"]).upper() == cc_upper)
        ]
        if not filtered:
            return None
        for item in filtered:
            if str(item.get("name", "")).strip().lower() == query_lower:
                return item
        return filtered[0]

    @staticmethod
    def _pick_best_interest(candidates: list[dict[str, Any]], query: str) -> dict[str, Any] | None:
        valid = [item for item in candidates if item.get("id") and item.get("name")]
        if not valid:
            return None
        query_lower = query.strip().lower()
        for item in valid:
            if str(item["name"]).strip().lower() == query_lower:
                return item
        return max(
            valid,
            key=lambda item: int(item.get("audience_size_upper_bound") or 0),
        )

    @staticmethod
    def _build_geo_payload(locations: list[GeoLocationSpec]) -> dict[str, Any]:
        payload: dict[str, Any] = {}
        countries: list[str] = []
        cities: list[dict[str, Any]] = []
        for loc in locations:
            if loc.location_type == "country":
                countries.append(loc.key.upper())
            elif loc.location_type == "city":
                entry: dict[str, Any] = {"key": loc.key}
                if loc.radius_km is not None:
                    entry["radius"] = loc.radius_km
                    entry["distance_unit"] = "kilometer"
                cities.append(entry)
        if countries:
            payload["countries"] = countries
        if cities:
            payload["cities"] = cities
        return payload
