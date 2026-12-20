"""Modelos de dominio, excepciones y guardrails Pydantic para Meta Growth Suite."""

from __future__ import annotations

import hashlib
import json
import re
from datetime import UTC, date, datetime, timedelta, timezone
from decimal import Decimal
from enum import StrEnum
from typing import Any, Literal
from urllib.parse import quote

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

DEFAULT_LOCAL_TIMEZONE = timezone(timedelta(hours=-6))


# ---------------------------------------------------------------------------
# Excepciones de dominio
# ---------------------------------------------------------------------------


class MetaGrowthError(Exception):
    """Excepción base de Meta Growth Suite."""


class ConfigurationError(MetaGrowthError):
    """Configuración inválida o incompleta."""


class BudgetLimitError(MetaGrowthError):
    """Presupuesto inválido o superior a MAX_DAILY_BUDGET."""

    def __init__(self, requested: Decimal, maximum: Decimal, currency: str, message: str | None = None) -> None:
        self.requested = requested
        self.maximum = maximum
        self.currency = currency
        detail = message or (
            f"Presupuesto diario solicitado ({requested} {currency}) excede el máximo permitido "
            f"({maximum} {currency}) o no es válido."
        )
        super().__init__(detail)


class PausedStatusViolationError(MetaGrowthError):
    """Intento de crear una entidad en Meta Ads fuera del estado PAUSED."""


class UnvalidatedTargetingError(MetaGrowthError):
    """Intento de usar intereses, ubicaciones o targeting sin validar contra Meta."""


class ConfirmationRequiredError(MetaGrowthError):
    """Intento de ejecutar una escritura en Meta Ads sin confirmación explícita."""


class IdempotencyConflictError(MetaGrowthError):
    """Clave de idempotencia duplicada o en conflicto."""


class MetaAPIError(MetaGrowthError):
    """Error al comunicarse con la API de Meta."""


class PolicyViolationError(MetaGrowthError):
    """Texto con alto riesgo de infracción de políticas de Meta Ads (MLM/Salud)."""


# ---------------------------------------------------------------------------
# Enums
# ---------------------------------------------------------------------------


class CampaignObjective(StrEnum):
    OUTCOME_ENGAGEMENT = "OUTCOME_ENGAGEMENT"
    OUTCOME_TRAFFIC = "OUTCOME_TRAFFIC"


class DestinationType(StrEnum):
    WHATSAPP = "WHATSAPP"
    WEBSITE = "WEBSITE"


class OptimizationGoal(StrEnum):
    CONVERSATIONS = "CONVERSATIONS"
    LINK_CLICKS = "LINK_CLICKS"
    LANDING_PAGE_VIEWS = "LANDING_PAGE_VIEWS"


class EntityRemoteStatus(StrEnum):
    PAUSED = "PAUSED"
    ACTIVE = "ACTIVE"
    ARCHIVED = "ARCHIVED"
    DELETED = "DELETED"


class CreativeSourceType(StrEnum):
    EXISTING_POST = "effective_object_story_id"
    UPLOADED_VIDEO = "video_id"


class VideoStatus(StrEnum):
    PENDING = "PENDING"
    PROCESSED = "PROCESSED"
    PUBLISHED = "PUBLISHED"
    FAILED = "FAILED"


class DraftStatus(StrEnum):
    DRAFT = "DRAFT"
    VALIDATED = "VALIDATED"
    LAUNCHED = "LAUNCHED"
    REJECTED = "REJECTED"


class CheckStatus(StrEnum):
    OK = "OK"
    WARN = "WARN"
    FAIL = "FAIL"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def compute_idempotency_key(namespace: str, payload: dict[str, Any]) -> str:
    """Genera una clave de idempotencia SHA-256 determinística."""
    canonical = json.dumps(
        {"namespace": namespace, "payload": payload},
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    return f"{namespace}:{digest[:32]}"


# ---------------------------------------------------------------------------
# Modelos de segmentación y creativos
# ---------------------------------------------------------------------------


class InterestSpec(BaseModel):
    """Interés validado (o candidato) para Meta Targeting."""

    model_config = ConfigDict(extra="forbid")

    id: str = Field(..., min_length=1)
    name: str = Field(..., min_length=1)
    topic: str | None = None
    path: list[str] = Field(default_factory=list)
    audience_size_lower_bound: int | None = Field(default=None, ge=0)
    audience_size_upper_bound: int | None = Field(default=None, ge=0)
    validated_via_meta: bool = False


class GeoLocationSpec(BaseModel):
    """Ubicación geográfica validada (o candidata) para Meta Targeting."""

    model_config = ConfigDict(extra="forbid")

    key: str = Field(..., min_length=1)
    name: str = Field(..., min_length=1)
    location_type: Literal["country", "region", "city", "zip"]
    radius_km: int | None = Field(default=None, ge=17, le=80)
    validated_via_meta: bool = False

    @model_validator(mode="after")
    def _validate_radius_for_type(self) -> GeoLocationSpec:
        if self.radius_km is not None and self.location_type != "city":
            raise ValueError("radius_km solo aplica cuando location_type es 'city'.")
        return self


class DeliveryEstimateSummary(BaseModel):
    """Resumen de alcance estimado devuelto por Meta Delivery Estimate."""

    model_config = ConfigDict(extra="forbid")

    estimate_dau: int = Field(..., ge=0)
    estimate_mau_lower_bound: int = Field(..., ge=0)
    estimate_mau_upper_bound: int = Field(..., ge=0)
    estimate_ready: bool = True
    daily_outcomes_curve_available: bool = False
    checked_at: datetime = Field(default_factory=lambda: datetime.now(UTC))

    @model_validator(mode="after")
    def _validate_bounds(self) -> DeliveryEstimateSummary:
        if self.estimate_mau_upper_bound < self.estimate_mau_lower_bound:
            raise ValueError("estimate_mau_upper_bound no puede ser menor que estimate_mau_lower_bound.")
        return self


class ValidatedTargeting(BaseModel):
    """Segmentación obligatoriamente validada contra Targeting Search y Delivery Estimate."""

    model_config = ConfigDict(extra="forbid")

    age_min: int = Field(default=21, ge=18, le=65)
    age_max: int = Field(default=55, ge=18, le=65)
    genders: list[Literal[1, 2]] = Field(default_factory=list)
    geo_locations: list[GeoLocationSpec] = Field(..., min_length=1)
    interests: list[InterestSpec] = Field(default_factory=list)
    publisher_platforms: list[Literal["facebook", "instagram", "messenger", "audience_network"]] = Field(
        default_factory=lambda: ["facebook", "instagram"]
    )
    facebook_positions: list[str] = Field(default_factory=lambda: ["feed", "facebook_reels", "story"])
    instagram_positions: list[str] = Field(default_factory=lambda: ["stream", "reels", "story"])
    delivery_estimate: DeliveryEstimateSummary

    @model_validator(mode="after")
    def _enforce_validation_and_ages(self) -> ValidatedTargeting:
        if self.age_min > self.age_max:
            raise ValueError("age_min no puede ser mayor que age_max.")

        if not self.delivery_estimate.estimate_ready:
            raise UnvalidatedTargetingError(
                "Delivery Estimate aún no está listo (estimate_ready=False); no se puede usar este targeting."
            )

        unvalidated_geos = [geo.name for geo in self.geo_locations if not geo.validated_via_meta]
        if unvalidated_geos:
            raise UnvalidatedTargetingError(
                f"Ubicaciones sin validar contra Meta Targeting Search: {', '.join(unvalidated_geos)}"
            )

        unvalidated_interests = [interest.name for interest in self.interests if not interest.validated_via_meta]
        if unvalidated_interests:
            raise UnvalidatedTargetingError(
                f"Intereses sin validar contra Meta Targeting Search: {', '.join(unvalidated_interests)}"
            )

        if not self.publisher_platforms:
            raise ValueError("publisher_platforms no puede estar vacío.")

        return self

    def to_meta_targeting_spec(self) -> dict[str, Any]:
        """Serializa el targeting al formato esperado por Meta Marketing API."""
        geo_payload: dict[str, Any] = {}
        countries: list[str] = []
        regions: list[dict[str, str]] = []
        cities: list[dict[str, Any]] = []
        zips: list[dict[str, str]] = []

        for geo in self.geo_locations:
            if geo.location_type == "country":
                countries.append(geo.key.upper())
            elif geo.location_type == "region":
                regions.append({"key": geo.key})
            elif geo.location_type == "city":
                city_entry: dict[str, Any] = {"key": geo.key}
                if geo.radius_km is not None:
                    city_entry["radius"] = geo.radius_km
                    city_entry["distance_unit"] = "kilometer"
                cities.append(city_entry)
            elif geo.location_type == "zip":
                zips.append({"key": geo.key})

        if countries:
            geo_payload["countries"] = countries
        if regions:
            geo_payload["regions"] = regions
        if cities:
            geo_payload["cities"] = cities
        if zips:
            geo_payload["zips"] = zips

        spec: dict[str, Any] = {
            "age_min": self.age_min,
            "age_max": self.age_max,
            "geo_locations": geo_payload,
            "publisher_platforms": list(self.publisher_platforms),
            "targeting_automation": {"advantage_audience": 0},
        }
        if self.genders:
            spec["genders"] = list(self.genders)
        if self.interests:
            spec["flexible_spec"] = [
                {"interests": [{"id": item.id, "name": item.name} for item in self.interests]}
            ]
        if "facebook" in self.publisher_platforms and self.facebook_positions:
            spec["facebook_positions"] = list(self.facebook_positions)
        if "instagram" in self.publisher_platforms and self.instagram_positions:
            spec["instagram_positions"] = list(self.instagram_positions)
        return spec


class WhatsAppWelcomeTemplate(BaseModel):
    """Plantilla de bienvenida e icebreakers (<= 80 caracteres c/u) para Click-to-WhatsApp."""

    model_config = ConfigDict(extra="forbid")

    greeting: str = Field(..., min_length=1, max_length=500)
    ice_breakers: list[str] = Field(..., min_length=1, max_length=4)

    @field_validator("greeting")
    @classmethod
    def _clean_greeting(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("El saludo de bienvenida no puede estar vacío.")
        return cleaned

    @field_validator("ice_breakers")
    @classmethod
    def _validate_ice_breakers(cls, values: list[str]) -> list[str]:
        if not (1 <= len(values) <= 4):
            raise ValueError("ice_breakers debe contener entre 1 y 4 preguntas.")
        cleaned_list: list[str] = []
        for idx, raw in enumerate(values, start=1):
            cleaned = raw.strip()
            if not cleaned:
                raise ValueError(f"La pregunta #{idx} de ice_breakers no puede estar vacía.")
            if len(cleaned) > 80:
                raise ValueError(
                    f"La pregunta #{idx} excede 80 caracteres ({len(cleaned)}): '{cleaned}'."
                )
            cleaned_list.append(cleaned)
        return cleaned_list

    def to_meta_page_welcome_message_dict(self) -> dict[str, Any]:
        """Serializa al formato `VISUAL_EDITOR` v2 exigido por Meta Marketing API."""
        return {
            "type": "VISUAL_EDITOR",
            "version": 2,
            "landing_screen_type": "welcome_message",
            "media_type": "text",
            "text_format": {
                "customer_action_type": "ice_breakers",
                "message": {
                    "text": self.greeting,
                    "ice_breakers": [{"title": q} for q in self.ice_breakers],
                },
            },
        }

    def to_meta_page_welcome_message_json(self) -> str:
        """Devuelve el JSON serializado como string para `page_welcome_message`."""
        return json.dumps(self.to_meta_page_welcome_message_dict(), ensure_ascii=False)


class CreativeAssetSpec(BaseModel):
    """Especificación creativa priorizando effective_object_story_id (Regla 5)."""

    model_config = ConfigDict(extra="forbid")

    video_record_id: int | None = Field(default=None, ge=1)
    effective_object_story_id: str | None = None
    meta_video_id: str | None = None
    local_video_path: str | None = None
    primary_text: str = Field(..., min_length=1, max_length=2200)
    headline: str = Field(..., min_length=1, max_length=255)
    whatsapp_prefill_message: str | None = Field(default=None, max_length=500)
    whatsapp_phone: str | None = Field(default=None, max_length=32)
    welcome_template: WhatsAppWelcomeTemplate | None = None

    @model_validator(mode="after")
    def _validate_at_least_one_source(self) -> CreativeAssetSpec:
        if not (self.effective_object_story_id or self.meta_video_id or self.local_video_path):
            raise ValueError(
                "El creativo debe incluir al menos effective_object_story_id, meta_video_id o local_video_path."
            )
        return self

    @property
    def preferred_source_type(self) -> CreativeSourceType:
        """Prioriza siempre el post ya publicado para reutilizar prueba social."""
        if self.effective_object_story_id:
            return CreativeSourceType.EXISTING_POST
        return CreativeSourceType.UPLOADED_VIDEO

    def build_wa_me_url(self) -> str:
        """Construye un enlace https://wa.me/<digits>?text=... válido."""
        if not self.whatsapp_phone:
            raise ValueError("whatsapp_phone es obligatorio para generar una URL wa.me.")
        digits = re.sub(r"\D", "", self.whatsapp_phone)
        if len(digits) < 8:
            raise ValueError("whatsapp_phone debe contener al menos 8 dígitos incluyendo código de país.")
        base = f"https://wa.me/{digits}"
        if self.whatsapp_prefill_message and self.whatsapp_prefill_message.strip():
            return f"{base}?text={quote(self.whatsapp_prefill_message.strip())}"
        return base


class CampaignBlueprint(BaseModel):
    """Plano completo y validado para crear campaña, conjunto y anuncio en Meta."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(..., min_length=3, max_length=180)
    objective: CampaignObjective
    destination_type: DestinationType
    optimization_goal: OptimizationGoal
    status: Literal["PAUSED"] = "PAUSED"
    adset_status: Literal["PAUSED"] = "PAUSED"
    ad_status: Literal["PAUSED"] = "PAUSED"
    daily_budget: Decimal = Field(..., gt=Decimal(0))
    currency: str = Field(default="USD", min_length=3, max_length=3)
    targeting: ValidatedTargeting
    creative: CreativeAssetSpec
    idempotency_key: str = Field(..., min_length=8, max_length=128)
    draft_id: int | None = Field(default=None, ge=1)
    start_time: datetime | None = None
    end_time: datetime | None = None

    @field_validator("currency")
    @classmethod
    def _normalize_currency(cls, value: str) -> str:
        cleaned = value.strip().upper()
        if not re.fullmatch(r"[A-Z]{3}", cleaned):
            raise ValueError("currency debe ser un código ISO-4217 de 3 letras (ej. USD, MXN).")
        return cleaned

    @field_validator("start_time", "end_time")
    @classmethod
    def _normalize_schedule_dt(cls, value: datetime | None) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None:
            return value.replace(tzinfo=DEFAULT_LOCAL_TIMEZONE)
        return value

    @model_validator(mode="after")
    def _validate_objective_rules(self) -> CampaignBlueprint:
        if (
            self.start_time is not None
            and self.end_time is not None
            and self.end_time < self.start_time + timedelta(hours=24)
        ):
            raise ValueError("end_time debe ser al menos 24 horas posterior a start_time.")
        if self.objective == CampaignObjective.OUTCOME_ENGAGEMENT:
            if self.destination_type != DestinationType.WHATSAPP:
                raise ValueError("OUTCOME_ENGAGEMENT requiere destination_type='WHATSAPP'.")
            if self.optimization_goal != OptimizationGoal.CONVERSATIONS:
                raise ValueError("OUTCOME_ENGAGEMENT Click-to-WhatsApp requiere optimization_goal='CONVERSATIONS'.")

        elif self.objective == CampaignObjective.OUTCOME_TRAFFIC:
            if self.destination_type != DestinationType.WEBSITE:
                raise ValueError("OUTCOME_TRAFFIC hacia wa.me requiere destination_type='WEBSITE'.")
            if "audience_network" in self.targeting.publisher_platforms:
                raise ValueError(
                    "OUTCOME_TRAFFIC hacia wa.me prohíbe 'audience_network' para evitar clics de baja calidad."
                )
            if not (self.creative.whatsapp_phone and self.creative.whatsapp_phone.strip()):
                raise ValueError("OUTCOME_TRAFFIC hacia wa.me requiere creative.whatsapp_phone.")
            if not (self.creative.whatsapp_prefill_message and self.creative.whatsapp_prefill_message.strip()):
                raise ValueError("OUTCOME_TRAFFIC hacia wa.me requiere creative.whatsapp_prefill_message.")
            # Verifica que el número sea válido para wa.me
            self.creative.build_wa_me_url()

        return self

    def enforce_budget_limit(self, max_daily_budget: Decimal) -> None:
        """Lanza BudgetLimitError si daily_budget excede el tope configurado."""
        if self.daily_budget <= Decimal(0) or self.daily_budget > max_daily_budget:
            raise BudgetLimitError(
                requested=self.daily_budget,
                maximum=max_daily_budget,
                currency=self.currency,
            )


class AudienceIntentPlan(BaseModel):
    """Esquema JSON estructurado esperado desde Gemini API (sin IDs de Meta aún)."""

    model_config = ConfigDict(extra="forbid")

    niche: str = Field(..., min_length=2, max_length=120)
    product_or_service: str = Field(..., min_length=2, max_length=180)
    recommended_objective: CampaignObjective = CampaignObjective.OUTCOME_ENGAGEMENT
    country_code: str = Field(..., min_length=2, max_length=2)
    city_queries: list[str] = Field(default_factory=list, max_length=10)
    age_min: int = Field(default=21, ge=18, le=65)
    age_max: int = Field(default=55, ge=18, le=65)
    genders: list[Literal[1, 2]] = Field(default_factory=list)
    interest_seeds: list[str] = Field(..., min_length=1, max_length=15)
    buyer_intent_hooks: list[str] = Field(..., min_length=1, max_length=5)
    whatsapp_prefill_message: str = Field(..., min_length=5, max_length=300)
    suggested_daily_budget: Decimal = Field(..., gt=Decimal(0))

    @field_validator("country_code")
    @classmethod
    def _normalize_country_code(cls, value: str) -> str:
        cleaned = value.strip().upper()
        if not re.fullmatch(r"[A-Z]{2}", cleaned):
            raise ValueError("country_code debe ser ISO-3166 alfa-2 (ej. MX, CO).")
        return cleaned

    @model_validator(mode="after")
    def _validate_ages(self) -> AudienceIntentPlan:
        if self.age_min > self.age_max:
            raise ValueError("age_min no puede ser mayor que age_max.")
        return self


# ---------------------------------------------------------------------------
# Modelos de persistencia y diagnóstico
# ---------------------------------------------------------------------------


class VideoRecord(BaseModel):
    id: int | None = None
    local_path: str
    processed_path: str | None = None
    file_sha256: str
    duration_sec: float | None = None
    width: int | None = None
    height: int | None = None
    meta_video_id: str | None = None
    effective_object_story_id: str | None = None
    status: VideoStatus = VideoStatus.PENDING
    created_at: datetime | None = None
    updated_at: datetime | None = None


class DraftRecord(BaseModel):
    id: int | None = None
    video_id: int | None = None
    prompt_text: str
    objective: CampaignObjective
    intent_json: dict[str, Any]
    validated_targeting_json: dict[str, Any] | None = None
    daily_budget: Decimal
    currency: str
    status: DraftStatus = DraftStatus.DRAFT
    created_at: datetime | None = None
    updated_at: datetime | None = None


class CampaignRecord(BaseModel):
    id: int | None = None
    draft_id: int | None = None
    video_id: int | None = None
    idempotency_key: str
    name: str
    objective: CampaignObjective
    destination_type: DestinationType
    optimization_goal: OptimizationGoal
    daily_budget: Decimal
    currency: str
    status: Literal["PAUSED"] = "PAUSED"
    meta_campaign_id: str | None = None
    meta_adset_id: str | None = None
    meta_creative_id: str | None = None
    meta_ad_id: str | None = None
    creative_source_type: CreativeSourceType
    effective_object_story_id: str | None = None
    start_time: datetime | None = None
    end_time: datetime | None = None
    created_at: datetime | None = None


class MetricRecord(BaseModel):
    id: int | None = None
    campaign_id: int
    metric_date: date
    impressions: int = Field(default=0, ge=0)
    clicks: int = Field(default=0, ge=0)
    spend: Decimal = Field(default=Decimal(0), ge=Decimal(0))
    conversations_started: int = Field(default=0, ge=0)
    cost_per_conversation: Decimal | None = Field(default=None, ge=Decimal(0))
    ctr: Decimal | None = Field(default=None, ge=Decimal(0))
    raw_json: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime | None = None


class WinningSegmentRecord(BaseModel):
    id: int | None = None
    campaign_id: int | None = None
    niche: str
    country_code: str
    objective: CampaignObjective
    targeting_json: dict[str, Any]
    avg_cost_per_conversation: Decimal = Field(..., ge=Decimal(0))
    total_conversations: int = Field(default=0, ge=0)
    total_spend: Decimal = Field(default=Decimal(0), ge=Decimal(0))
    score: float = Field(default=0.0, ge=0.0)
    created_at: datetime | None = None


class OrganicSnapshotRecord(BaseModel):
    """Snapshot diario de un video/Reel orgánico para calcular `views_delta`."""

    id: int | None = None
    page_id: str
    meta_video_id: str
    post_id: str | None = None
    effective_object_story_id: str | None = None
    snapshot_date: date
    views: int = Field(default=0, ge=0)
    duration_sec: float | None = None
    is_eligible_for_promotion: bool | None = None
    suggested_angle: str | None = None
    score: float | None = None
    raw_json: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime | None = None


class CampaignAdRecord(BaseModel):
    """Anuncio individual asociado a una campaña multi-anuncio (siempre `PAUSED`)."""

    id: int | None = None
    campaign_id: int
    meta_creative_id: str | None = None
    meta_ad_id: str | None = None
    creative_source_type: CreativeSourceType
    creative_source_id: str | None = None
    ad_name: str
    status: Literal["PAUSED"] = "PAUSED"
    created_at: datetime | None = None


class OrganicVideoCatalogRecord(BaseModel):
    """Catálogo histórico completo de videos/Reels orgánicos para el panel web."""

    meta_video_id: str
    page_id: str
    post_id: str | None = None
    effective_object_story_id: str | None = None
    thumbnail_url: str | None = None
    title: str | None = None
    description: str = ""
    permalink_url: str | None = None
    created_time: datetime | None = None
    duration_sec: float | None = None
    views: int = Field(default=0, ge=0)
    views_per_day: float = Field(default=0.0, ge=0.0)
    views_delta: int | None = None
    is_eligible_for_promotion: bool | None = None
    video_status: str = "ready"
    placement_mode: str = "facebook_instagram_stories"
    suggested_angle: str = "general"
    policy_warnings: list[str] = Field(default_factory=list)
    score: float = Field(default=0.0, ge=0.0)
    score_breakdown: dict[str, float] = Field(default_factory=dict)
    reasons: list[str] = Field(default_factory=list)
    synced_at: datetime | None = None


class DiagnosticResult(BaseModel):
    """Resultado estandarizado de una verificación de `cli check`."""

    model_config = ConfigDict(extra="forbid")

    component: str
    status: CheckStatus
    detail: str
