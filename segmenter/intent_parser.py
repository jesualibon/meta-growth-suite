"""Parser de intención en texto libre (español) a JSON estructurado para Meta Ads."""

from __future__ import annotations

import json
import re
import unicodedata
from decimal import Decimal
from typing import Any, Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field

from segmenter.dictionaries import load_dictionary
from shared.config import Settings
from shared.models import (
    AudienceIntentPlan,
    CampaignObjective,
    ConfigurationError,
    DestinationType,
    MetaGrowthError,
    OptimizationGoal,
)
from shared.policy_guard import enforce_policy_compliance

CampaignMode = Literal["ctwa", "wa_me"]
AudienceAngle = Literal["business_partners", "wellness_clients", "hybrid", "general"]

_BUSINESS_PARTNER_KEYWORDS: tuple[str, ...] = (
    "socio",
    "socios",
    "distribuidor",
    "distribuidores",
    "distribucion",
    "multinivel",
    "mlm",
    "venta directa",
    "red de mercadeo",
    "emprend",
    "negocio independiente",
    "liderazgo",
    "equipo de trabajo",
    "ingresos extra",
    "desarrollo personal",
)

_WELLNESS_CLIENT_KEYWORDS: tuple[str, ...] = (
    "epigenet",
    "suplemento",
    "suplementos",
    "suplementacion",
    "nutricion",
    "bienestar celular",
    "salud integral",
    "salud",
    "bienestar",
    "antioxidante",
    "cuidado de la piel",
    "energia",
    "vitalidad",
    "fitness",
    "gimnasio",
)


def _strip_accents_lower(text: str) -> str:
    return unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii").lower()


def detect_audience_angle(prompt_text: str) -> AudienceAngle:
    """Clasifica automáticamente si el prompt busca socios, clientes de bienestar o ambos."""
    norm = _strip_accents_lower(prompt_text)
    has_business = any(kw in norm for kw in _BUSINESS_PARTNER_KEYWORDS)
    has_product_wellness = any(
        kw in norm
        for kw in _WELLNESS_CLIENT_KEYWORDS
        if kw != "bienestar"
    )
    has_generic_wellness = "bienestar" in norm

    if has_business and has_product_wellness:
        return "hybrid"
    if has_business:
        return "business_partners"
    if has_product_wellness or has_generic_wellness:
        return "wellness_clients"
    return "general"

_COUNTRY_ALIASES: dict[str, str] = {
    "mexico": "MX",
    "méxico": "MX",
    "mx": "MX",
    "colombia": "CO",
    "co": "CO",
    "argentina": "AR",
    "ar": "AR",
    "chile": "CL",
    "cl": "CL",
    "peru": "PE",
    "perú": "PE",
    "pe": "PE",
    "ecuador": "EC",
    "ec": "EC",
    "estados unidos": "US",
    "eeuu": "US",
    "usa": "US",
    "espana": "ES",
    "españa": "ES",
}

_KNOWN_CITIES: dict[str, tuple[str, str]] = {
    "cdmx": ("Ciudad de México", "MX"),
    "ciudad de mexico": ("Ciudad de México", "MX"),
    "ciudad de méxico": ("Ciudad de México", "MX"),
    "monterrey": ("Monterrey", "MX"),
    "merida": ("Mérida", "MX"),
    "mérida": ("Mérida", "MX"),
    "guadalajara": ("Guadalajara", "MX"),
    "puebla": ("Puebla", "MX"),
    "queretaro": ("Querétaro", "MX"),
    "querétaro": ("Querétaro", "MX"),
    "bogota": ("Bogotá", "CO"),
    "bogotá": ("Bogotá", "CO"),
    "medellin": ("Medellín", "CO"),
    "medellín": ("Medellín", "CO"),
    "cali": ("Cali", "CO"),
    "buenos aires": ("Buenos Aires", "AR"),
    "cordoba": ("Córdoba", "AR"),
    "córdoba": ("Córdoba", "AR"),
    "santiago": ("Santiago", "CL"),
    "lima": ("Lima", "PE"),
    "quito": ("Quito", "EC"),
    "guayaquil": ("Guayaquil", "EC"),
    "madrid": ("Madrid", "ES"),
    "barcelona": ("Barcelona", "ES"),
    "miami": ("Miami", "US"),
}

_STOPWORDS_ES: frozenset[str] = frozenset(
    {
        "para",
        "con",
        "por",
        "como",
        "quiero",
        "vender",
        "vendo",
        "promocionar",
        "anuncio",
        "anuncios",
        "campana",
        "campaña",
        "whatsapp",
        "diario",
        "presupuesto",
        "clientes",
        "reales",
        "hacia",
        "enlace",
        "trafico",
        "tráfico",
        "personas",
        "hombres",
        "mujeres",
        "años",
        "ciudad",
        "pais",
        "país",
        "desde",
        "hasta",
        "dolares",
        "dólares",
        "pesos",
        "video",
        "sobre",
    }
)


class MappedIntentPlan(BaseModel):
    """Intención estructurada mapeada a reglas y diccionarios de Meta Growth Suite."""

    model_config = ConfigDict(extra="forbid")

    intent: AudienceIntentPlan
    objective_key: Literal["click_to_whatsapp", "wa_me_traffic"]
    objective: CampaignObjective
    destination_type: DestinationType
    optimization_goal: OptimizationGoal
    call_to_action: str
    placements_preset: str
    publisher_platforms: list[Literal["facebook", "instagram", "messenger", "audience_network"]]
    facebook_positions: list[str]
    instagram_positions: list[str]
    excluded_platforms: list[str] = Field(default_factory=list)
    daily_budget: Decimal
    currency: str
    audience_angle: AudienceAngle = "general"
    policy_warnings: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)


class StructuredLLMGenerator(Protocol):
    """Contrato para generadores LLM con salida JSON estructurada."""

    def generate_json(
        self,
        *,
        model: str,
        system_instruction: str,
        user_prompt: str,
        response_schema: type[BaseModel],
    ) -> str: ...


class _GeminiAudienceIntentWire(BaseModel):
    """Esquema simplificado compatible con `google-genai` Schema (sin Decimal ni enum int)."""

    niche: str
    product_or_service: str
    recommended_objective: Literal["OUTCOME_ENGAGEMENT", "OUTCOME_TRAFFIC"]
    country_code: str
    city_queries: list[str]
    age_min: int
    age_max: int
    genders: list[int]
    interest_seeds: list[str]
    buyer_intent_hooks: list[str]
    whatsapp_prefill_message: str
    suggested_daily_budget: float


class GoogleGenAIGenerator:
    """Adaptador oficial hacia `google-genai` con salida JSON validada por esquema."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    def generate_json(
        self,
        *,
        model: str,
        system_instruction: str,
        user_prompt: str,
        response_schema: type[BaseModel],
    ) -> str:
        api_key = self.settings.gemini_api_key.get_secret_value() if self.settings.gemini_api_key else ""
        if not api_key:
            raise ConfigurationError("GEMINI_API_KEY no está configurado.")

        from google import genai
        from google.genai import types

        wire_schema: type[BaseModel] = (
            _GeminiAudienceIntentWire
            if response_schema is AudienceIntentPlan
            else response_schema
        )

        client = genai.Client(api_key=api_key)
        try:
            response = client.models.generate_content(
                model=model,
                contents=user_prompt,
                config=types.GenerateContentConfig(
                    system_instruction=system_instruction,
                    temperature=0.2,
                    response_mime_type="application/json",
                    response_schema=wire_schema,
                ),
            )
        except Exception as exc:
            raise MetaGrowthError(f"Error consultando Gemini API: {exc.__class__.__name__}: {exc}") from exc

        text = (getattr(response, "text", None) or "").strip()
        if not text:
            raise MetaGrowthError("Gemini API devolvió una respuesta JSON vacía.")
        return text


class MockIntentGenerator:
    """Generador heurístico offline en español para `cli plan --mock` (cero red)."""

    def __init__(self, default_country: str = "MX", max_daily_budget: Decimal = Decimal(20)) -> None:
        self.default_country = default_country.upper()
        self.max_daily_budget = max_daily_budget

    def generate_json(
        self,
        *,
        model: str,
        system_instruction: str,
        user_prompt: str,
        response_schema: type[BaseModel],
    ) -> str:
        lower = user_prompt.lower()
        signals = load_dictionary("buyer_signals")
        categories: dict[str, Any] = signals.get("intent_categories", {})

        is_wame = any(tok in lower for tok in ("wa.me", "enlace", "tráfico", "trafico", "link"))
        objective = (
            CampaignObjective.OUTCOME_TRAFFIC.value
            if is_wame
            else CampaignObjective.OUTCOME_ENGAGEMENT.value
        )

        country_code = self.default_country
        for alias, code in _COUNTRY_ALIASES.items():
            if re.search(rf"\b{re.escape(alias)}\b", lower):
                country_code = code
                break

        cities: list[str] = []
        for city_alias, (city_name, city_country) in _KNOWN_CITIES.items():
            if re.search(rf"\b{re.escape(city_alias)}\b", lower):
                if city_name not in cities:
                    cities.append(city_name)
                country_code = city_country

        angle = detect_audience_angle(user_prompt)
        age_min, age_max = 22, 52
        niche_label = "High Intent Ecommerce"
        prefill_message = f"Hola, vi tu video sobre {user_prompt.strip()[:60]} y quiero cotizar."
        hooks = [
            "Escríbenos por WhatsApp para cotizar y recibir disponibilidad hoy mismo.",
            "Atención directa por WhatsApp sin compromiso.",
        ]

        if angle == "business_partners":
            cat_data = categories.get("mlm_wellness_business", {})
            niche_label = "mlm_wellness_business"
            age_min = int(cat_data.get("recommended_age_min", 25))
            age_max = int(cat_data.get("recommended_age_max", 55))
            seeds = list(cat_data.get("interest_search_seeds", ["Emprendimiento", "Venta directa"]))[:5]
            prefill_message = str(
                cat_data.get("whatsapp_prefill_template")
                or "Hola, me interesa conocer el proyecto de distribución de bienestar y cómo participar como socio."
            )
            hooks = [
                "Conoce cómo iniciar tu proyecto independiente de distribución en bienestar con acompañamiento.",
                "Escríbenos por WhatsApp para recibir información del modelo de distribución.",
            ]
        elif angle == "wellness_clients":
            cat_data = categories.get("epigenetic_health", {})
            niche_label = "epigenetic_health"
            age_min = int(cat_data.get("recommended_age_min", 30))
            age_max = int(cat_data.get("recommended_age_max", 60))
            seeds = list(cat_data.get("interest_search_seeds", ["Suplementos", "Nutrición"]))[:5]
            prefill_message = str(
                cat_data.get("whatsapp_prefill_template")
                or "Hola, quiero información sobre los suplementos de bienestar celular y cómo pedirlos por WhatsApp."
            )
            hooks = [
                "Apoya tu bienestar celular y vitalidad diaria con suplementación y asesoría personalizada.",
                "Escríbenos por WhatsApp para conocer ingredientes, paquetes y envíos.",
            ]
        elif angle == "hybrid":
            biz_data = categories.get("mlm_wellness_business", {})
            well_data = categories.get("epigenetic_health", {})
            niche_label = "mlm_wellness_business + epigenetic_health"
            age_min = 25
            age_max = 58
            seeds = list(
                dict.fromkeys(
                    [
                        *biz_data.get("interest_search_seeds", ["Emprendimiento", "Venta directa"])[:3],
                        *well_data.get("interest_search_seeds", ["Suplementos", "Fitness y bienestar"])[:2],
                    ]
                )
            )[:5]
            prefill_message = (
                "Hola, me interesa conocer tanto los productos de bienestar celular como la opción "
                "de distribución independiente."
            )
            hooks = [
                "Descubre suplementación para tu bienestar diario o conoce cómo distribuir nuestra línea con acompañamiento.",
                "Escríbenos por WhatsApp indicando si buscas producto o proyecto de distribución.",
            ]
        else:
            category_key = "high_intent_ecommerce"
            if any(w in lower for w in ("mayorista", "b2b", "negocio", "empresa")):
                category_key = "b2b_wholesale"
            elif any(w in lower for w in ("clínica", "clinica", "dental", "cita", "servicio", "reparación")):
                category_key = "local_services_booking"
            elif any(w in lower for w in ("belleza", "piel", "cosmético", "cosmetico", "spa", "estética")):
                category_key = "beauty_wellness"
            cat_data = categories.get(category_key, categories.get("high_intent_ecommerce", {}))
            niche_label = category_key.replace("_", " ").title()
            seeds = list(cat_data.get("interest_search_seeds", ["Compras en línea"]))[:3]
            keywords = [
                word
                for word in re.findall(r"[a-záéíóúñ]{4,}", lower)
                if word not in _STOPWORDS_ES and word not in _COUNTRY_ALIASES and word not in _KNOWN_CITIES
            ]
            for kw in keywords[:2]:
                title_kw = kw.capitalize()
                if title_kw not in seeds:
                    seeds.insert(0, title_kw)
            seeds = seeds[:5]

        age_match = re.search(r"(\d{2})\s*(?:a|-|y)\s*(\d{2})\s*(?:años|anos)?", lower)
        if age_match:
            parsed_min = max(18, min(65, int(age_match.group(1))))
            parsed_max = max(18, min(65, int(age_match.group(2))))
            if parsed_min <= parsed_max:
                age_min, age_max = parsed_min, parsed_max

        genders: list[int] = []
        has_women = bool(re.search(r"\bmujer(?:es)?\b", lower))
        has_men = bool(re.search(r"\bhombre(?:s)?\b", lower))
        if has_women and not has_men:
            genders = [2]
        elif has_men and not has_women:
            genders = [1]

        product_summary = user_prompt.strip()[:120]
        budget_match = re.search(r"(?:\$|usd|mxn)?\s*(\d+(?:\.\d{1,2})?)\s*(?:usd|mxn|dólares|dolares|pesos)?\s*(?:al día|por día|diario)?", lower)
        suggested_budget = min(Decimal("10.00"), self.max_daily_budget)
        if budget_match and any(unit in lower for unit in ("presupuesto", "diario", "usd", "mxn", "$", "al día", "por día")):
            candidate = Decimal(budget_match.group(1))
            if Decimal(0) < candidate <= self.max_daily_budget:
                suggested_budget = candidate

        payload = {
            "niche": niche_label,
            "product_or_service": product_summary,
            "recommended_objective": objective,
            "country_code": country_code,
            "city_queries": cities,
            "age_min": age_min,
            "age_max": age_max,
            "genders": genders,
            "interest_seeds": seeds,
            "buyer_intent_hooks": hooks,
            "whatsapp_prefill_message": prefill_message,
            "suggested_daily_budget": str(suggested_budget),
        }
        return json.dumps(payload, ensure_ascii=False)


class IntentParser:
    """Convierte texto natural en español a un `MappedIntentPlan` validado contra diccionarios."""

    def __init__(
        self,
        settings: Settings,
        generator: StructuredLLMGenerator | None = None,
    ) -> None:
        self.settings = settings
        self.generator = generator or GoogleGenAIGenerator(settings)
        self.objectives_dict = load_dictionary("whatsapp_objectives")
        self.buyer_signals_dict = load_dictionary("buyer_signals")
        self.placements_dict = load_dictionary("placements")
        self.countries_dict = load_dictionary("countries_latam")

    def build_system_instruction(self) -> str:
        """Genera las instrucciones estrictas para Gemini API con salida JSON estructurada."""
        objectives = self.objectives_dict.get("objectives", {})
        categories = self.buyer_signals_dict.get("intent_categories", {})
        mlm_seeds = categories.get("mlm_wellness_business", {}).get("interest_search_seeds", [])
        epigenetic_seeds = categories.get("epigenetic_health", {}).get("interest_search_seeds", [])
        countries = ", ".join(sorted(self.countries_dict.get("countries", {}).keys()))
        return (
            "Eres un estratega senior de Meta Ads especializado en campañas Click-to-WhatsApp de bajo costo.\n"
            "Convierte la descripción del usuario en un JSON que cumpla estrictamente el esquema AudienceIntentPlan.\n"
            "Reglas obligatorias:\n"
            "1. Objetivo principal: OUTCOME_ENGAGEMENT (Click-to-WhatsApp). Solo usa OUTCOME_TRAFFIC si el usuario "
            "pide explícitamente tráfico a enlace wa.me o link.\n"
            "2. NUNCA inventes IDs numéricos de Meta ni geo_keys. Devuelve únicamente términos de búsqueda en texto "
            "natural en `interest_seeds` y nombres legibles en `city_queries`.\n"
            "3. Redacta `buyer_intent_hooks` y `whatsapp_prefill_message` en español con clara intención de compra.\n"
            f"4. Países prioritarios LATAM/ES/US soportados: {countries}. Si el usuario no menciona país, usa "
            f"{self.settings.default_country}.\n"
            f"5. Categorías de referencia de intención de compra: {list(categories.keys())}.\n"
            f"6. Definición de objetivos disponibles: {json.dumps(objectives, ensure_ascii=False)}\n"
            "7. Para `genders` usa [] (todos), [1] (hombres) o [2] (mujeres). "
            "`suggested_daily_budget` debe ser un número positivo.\n"
            "8. Perfiles prioritarios de producción (bienestar y distribución): "
            "`mlm_wellness_business` (socios/distribuidores, 25-55 años) y `epigenetic_health` "
            "(clientes de suplementación/bienestar celular, 30-60 años), o combinación cuando pidan ambos.\n"
            f"   - Semillas verificadas en Meta ES para `mlm_wellness_business`: {json.dumps(mlm_seeds, ensure_ascii=False)}. "
            "Priorízalas en `interest_seeds` en lugar de inventar frases que no existen en Meta (ej. 'Distribución independiente').\n"
            f"   - Semillas verificadas en Meta ES para `epigenetic_health`: {json.dumps(epigenetic_seeds, ensure_ascii=False)}. "
            "Priorízalas en `interest_seeds` en lugar de inventar frases que no existen en Meta (ej. 'Suplemento dietético', 'Estilo de vida saludable').\n"
            "9. Cumplimiento estricto Meta Ads y COFEPRIS:\n"
            "   - NUNCA redactes promesas de ingresos garantizados, dinero fácil ni afirmaciones médicas curativas "
            "ni preguntas sobre atributos personales en segunda persona.\n"
            "   - NUNCA menciones 'mercadeo en red' ni 'multinivel' en `buyer_intent_hooks` ni en `whatsapp_prefill_message` "
            "(solo pueden existir como señales de segmentación válidas, nunca en el copy).\n"
            "   - Para `epigenetic_health`, evita afirmaciones delicadas como 'respaldadas científicamente', "
            "'clínicamente probado' o 'comprobado científicamente' sin sustento explícito; enfoca los hooks en "
            "nutrición diaria, suplementación, hábitos saludables y atención por WhatsApp."
        )

    def parse(
        self,
        prompt_text: str,
        *,
        daily_budget: Decimal | float | str | None = None,
        currency: str | None = None,
        mode: CampaignMode | None = None,
        strict_policy: bool = False,
    ) -> MappedIntentPlan:
        """Parsea texto natural a `MappedIntentPlan` aplicando diccionarios y guardrails."""
        cleaned_prompt = prompt_text.strip()
        if not cleaned_prompt:
            raise ValueError("La descripción de la campaña no puede estar vacía.")

        effective_currency = (currency or self.settings.default_currency).strip().upper()
        if daily_budget is not None:
            # Guardrail temprano: rechaza presupuestos inválidos o > MAX_DAILY_BUDGET antes de llamar a Gemini
            self.settings.validate_daily_budget(daily_budget, effective_currency)

        raw_json = self.generator.generate_json(
            model=self.settings.gemini_model,
            system_instruction=self.build_system_instruction(),
            user_prompt=cleaned_prompt,
            response_schema=AudienceIntentPlan,
        )
        intent = AudienceIntentPlan.model_validate_json(raw_json)
        audience_angle = detect_audience_angle(cleaned_prompt)

        warnings: list[str] = []
        policy_texts = {
            "prompt": cleaned_prompt,
            "whatsapp_prefill_message": intent.whatsapp_prefill_message,
            **{f"hook_{idx + 1}": text for idx, text in enumerate(intent.buyer_intent_hooks)},
        }
        policy_report = enforce_policy_compliance(policy_texts, strict=strict_policy)
        policy_warnings = list(policy_report.warnings)
        warnings.extend(policy_warnings)

        # Protección estricta: la IA nunca puede inyectar IDs numéricos en interest_seeds
        clean_seeds: list[str] = []
        rejected_numeric: list[str] = []
        for seed in intent.interest_seeds:
            stripped = seed.strip()
            if not stripped:
                continue
            if stripped.isdigit():
                rejected_numeric.append(stripped)
                continue
            if stripped not in clean_seeds:
                clean_seeds.append(stripped)

        if rejected_numeric:
            warnings.append(
                "Se descartaron IDs numéricos generados por IA en interest_seeds "
                f"({', '.join(rejected_numeric)}); solo se permiten términos textuales para Targeting Search."
            )

        if not clean_seeds:
            fallback_seeds = (
                self.buyer_signals_dict.get("intent_categories", {})
                .get("high_intent_ecommerce", {})
                .get("interest_search_seeds", ["Compras en línea"])
            )
            clean_seeds = list(fallback_seeds[:3])
            warnings.append(
                "La IA no devolvió términos textuales válidos; se aplicaron semillas base de intención de compra."
            )

        intent = intent.model_copy(update={"interest_seeds": clean_seeds})

        # Determinar objetivo y preset de ubicaciones según modo explícito o recomendación IA
        if mode == "wa_me":
            objective_key: Literal["click_to_whatsapp", "wa_me_traffic"] = "wa_me_traffic"
        elif mode == "ctwa":
            objective_key = "click_to_whatsapp"
        elif intent.recommended_objective == CampaignObjective.OUTCOME_TRAFFIC:
            objective_key = "wa_me_traffic"
        else:
            objective_key = "click_to_whatsapp"

        obj_cfg = self.objectives_dict["objectives"][objective_key]
        preset_name = str(obj_cfg["recommended_placements_preset"])
        preset_cfg = self.placements_dict["presets"][preset_name]

        excluded_platforms = list(
            dict.fromkeys(
                [
                    *obj_cfg.get("exclude_publisher_platforms", []),
                    *preset_cfg.get("excluded_platforms", []),
                ]
            )
        )
        publisher_platforms = [
            plat
            for plat in preset_cfg.get("publisher_platforms", ["facebook", "instagram"])
            if plat not in excluded_platforms
        ]
        if objective_key == "wa_me_traffic" and "audience_network" in publisher_platforms:
            publisher_platforms = [p for p in publisher_platforms if p != "audience_network"]

        effective_budget = self.settings.validate_daily_budget(
            daily_budget if daily_budget is not None else intent.suggested_daily_budget,
            effective_currency,
        )

        min_recommended_age = int(
            self.buyer_signals_dict.get("low_quality_click_exclusions", {}).get(
                "minimum_recommended_age", 20
            )
        )
        if intent.age_min < min_recommended_age:
            warnings.append(
                f"age_min={intent.age_min} es menor al mínimo recomendado ({min_recommended_age}) para evitar clics de baja intención."
            )

        country_info = self.countries_dict.get("countries", {}).get(intent.country_code)
        if country_info and country_info.get("currency") != effective_currency:
            warnings.append(
                f"Moneda de cuenta ({effective_currency}) difiere de la moneda local de {intent.country_code} "
                f"({country_info.get('currency')}); valida que coincida con tu Ad Account."
            )

        return MappedIntentPlan(
            intent=intent,
            objective_key=objective_key,
            objective=CampaignObjective(obj_cfg["objective"]),
            destination_type=DestinationType(obj_cfg["destination_type"]),
            optimization_goal=OptimizationGoal(obj_cfg["optimization_goal"]),
            call_to_action=str(obj_cfg["call_to_action"]),
            placements_preset=preset_name,
            publisher_platforms=publisher_platforms,
            facebook_positions=list(preset_cfg.get("facebook_positions", [])),
            instagram_positions=list(preset_cfg.get("instagram_positions", [])),
            excluded_platforms=excluded_platforms,
            daily_budget=effective_budget,
            currency=effective_currency,
            audience_angle=audience_angle,
            policy_warnings=policy_warnings,
            warnings=warnings,
        )
