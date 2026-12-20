"""Constructor seguro de campañas Meta Ads en estado PAUSED con idempotencia."""

from __future__ import annotations

import hashlib
import tempfile
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict

from publisher.video_processor import extract_thumbnail_frame
from segmenter.dictionaries import load_dictionary
from segmenter.intent_parser import MappedIntentPlan
from shared.config import Settings
from shared.db import Database
from shared.meta_client import MetaClient
from shared.models import (
    DEFAULT_LOCAL_TIMEZONE,
    CampaignBlueprint,
    CampaignObjective,
    ConfigurationError,
    CreativeAssetSpec,
    CreativeSourceType,
    DestinationType,
    DraftStatus,
    MetaAPIError,
    UnvalidatedTargetingError,
    ValidatedTargeting,
    WhatsAppWelcomeTemplate,
    compute_idempotency_key,
)
from shared.policy_guard import enforce_policy_compliance

MAX_STORY_AND_IG_VIDEO_DURATION_SEC = 60.0
FACEBOOK_LONG_VIDEO_POSITIONS: tuple[str, ...] = ("feed", "facebook_reels")


def resolve_whatsapp_welcome_template(
    *,
    niche: str,
    audience_angle: str = "general",
    draft_template: dict[str, Any] | None = None,
    custom_greeting: str | None = None,
    custom_ice_breakers: list[str] | None = None,
    business_name: str | None = None,
) -> WhatsAppWelcomeTemplate:
    """Resuelve la plantilla de bienvenida + icebreakers según ángulo y sobrescrituras opcionales."""
    templates = load_dictionary("whatsapp_objectives").get("welcome_message_templates", {})
    niche_low = niche.lower()
    if audience_angle == "wellness_clients" or "epigenet" in niche_low:
        key = "epigenetic_health"
    elif audience_angle == "business_partners" or "mlm" in niche_low:
        key = "mlm_wellness_business"
    else:
        key = "default"
    base = templates.get(key) or templates.get("default") or {}
    if draft_template and isinstance(draft_template, dict):
        base = {
            "greeting": draft_template.get("greeting") or base.get("greeting", ""),
            "ice_breakers": draft_template.get("ice_breakers") or base.get("ice_breakers", []),
        }
    resolved_business = (business_name or "nuestro equipo").strip() or "nuestro equipo"
    greeting = custom_greeting if custom_greeting is not None else str(base.get("greeting", ""))
    if "{business_name}" in greeting:
        greeting = greeting.replace("{business_name}", resolved_business)
    ice_breakers = (
        custom_ice_breakers
        if custom_ice_breakers is not None and len(custom_ice_breakers) > 0
        else list(base.get("ice_breakers", []))
    )
    return WhatsAppWelcomeTemplate(greeting=greeting, ice_breakers=ice_breakers)


class AdCreativeEntry(BaseModel):
    """Entrada individual de anuncio dentro de una campaña (1 o más por AdSet)."""

    model_config = ConfigDict(extra="forbid")

    label: str
    story_id: str | None = None
    meta_video_id: str | None = None
    duration_sec: float | None = None
    creative_source_type: CreativeSourceType


class CreatedAdSummary(BaseModel):
    """Resumen de un anuncio creado en Meta Ads y guardado en `campaign_ads`."""

    model_config = ConfigDict(extra="forbid")

    ad_name: str
    meta_creative_id: str
    meta_ad_id: str
    creative_source_type: CreativeSourceType
    creative_source_id: str | None = None
    status: Literal["PAUSED"] = "PAUSED"


class LaunchPreview(BaseModel):
    """Vista previa validada antes de confirmar el lanzamiento en Meta Ads."""

    model_config = ConfigDict(extra="forbid")

    draft_id: int
    video_id: int | None = None
    blueprint: CampaignBlueprint
    creative_source: dict[str, str]
    idempotency_key: str
    uses_social_proof: bool
    wa_me_url: str | None = None
    placement_note: str | None = None
    welcome_template: WhatsAppWelcomeTemplate | None = None
    ads: list[AdCreativeEntry] = []
    policy_warnings: list[str] = []


class LaunchResult(BaseModel):
    """Resultado de creación segura en Meta Ads y registro local en SQLite."""

    model_config = ConfigDict(extra="forbid")

    campaign_record_id: int
    draft_id: int
    video_id: int | None = None
    idempotency_key: str
    status: Literal["PAUSED"] = "PAUSED"
    meta_campaign_id: str
    meta_adset_id: str
    meta_creative_id: str
    meta_ad_id: str
    creative_source_type: CreativeSourceType
    effective_object_story_id: str | None = None
    uploaded_ad_video_id: str | None = None
    created_ads: list[CreatedAdSummary] = []
    daily_budget: Decimal
    currency: str
    mock: bool = False


class MockLaunchMetaClient(MetaClient):
    """Cliente simulado para `cli launch --mock` manteniendo activos todos los guardrails."""

    @staticmethod
    def _mock_id(prefix: str, seed_obj: Any) -> str:
        digest = hashlib.sha256(repr(seed_obj).encode("utf-8")).hexdigest()[:12]
        return f"{prefix}_{digest}"

    def upload_ad_video(self, *, video_path: Path, timeout: float = 120.0) -> str:
        return self._mock_id("mock_advid", str(video_path))

    def get_story_video_info(self, story_id: str, *, timeout: float = 10.0) -> dict[str, str | None]:
        return {"video_id": None, "message": None}

    def get_video_duration_sec(self, meta_video_id: str, *, timeout: float = 10.0) -> float | None:
        return None

    def get_video_thumbnail_url(self, meta_video_id: str, *, timeout: float = 10.0) -> str | None:
        return f"https://example.invalid/thumbs/{meta_video_id}.jpg"

    def upload_ad_image(self, *, image_path: Path, timeout: float = 30.0) -> str:
        return self._mock_id("mock_imghash", str(image_path))

    def create_campaign(self, payload: dict[str, Any], *, timeout: float = 30.0) -> str:
        self.assert_paused_status(str(payload.get("status", "")))
        return self._mock_id("mock_camp", payload)

    def create_adset(
        self,
        payload: dict[str, Any],
        *,
        currency: str | None = None,
        timeout: float = 30.0,
    ) -> str:
        self.assert_paused_status(str(payload.get("status", "")))
        if "daily_budget" not in payload:
            raise ConfigurationError("El payload de AdSet debe incluir `daily_budget`.")
        self.settings.validate_daily_budget_minor_units(int(payload["daily_budget"]), currency)
        return self._mock_id("mock_adset", payload)

    def create_ad_creative(self, payload: dict[str, Any], *, timeout: float = 30.0) -> str:
        return self._mock_id("mock_creative", payload)

    def create_ad(self, payload: dict[str, Any], *, timeout: float = 30.0) -> str:
        self.assert_paused_status(str(payload.get("status", "")))
        return self._mock_id("mock_ad", payload)


class CampaignBuilder:
    """Construye Campaign, AdSet, AdCreative y Ad en `PAUSED` aplicando las 5 reglas."""

    def __init__(
        self,
        settings: Settings,
        db: Database,
        meta_client: MetaClient,
    ) -> None:
        self.settings = settings
        self.db = db
        self.meta_client = meta_client

    def prepare_launch(
        self,
        draft_id: int,
        *,
        video_id: int | None = None,
        story_id: str | None = None,
        meta_video_id: str | None = None,
        story_ids: list[str] | None = None,
        meta_video_ids: list[str] | None = None,
        campaign_name: str | None = None,
        daily_budget_override: Decimal | None = None,
        facebook_only: bool = False,
        welcome_greeting: str | None = None,
        ice_breakers: list[str] | None = None,
        primary_text_override: str | None = None,
        start_time: datetime | None = None,
        end_time: datetime | None = None,
        strict_policy: bool = False,
    ) -> LaunchPreview:
        """Valida borrador, 1 o N videos/`story_id`, presupuesto, targeting y plantilla WhatsApp."""
        draft = self.db.get_draft(draft_id)
        if draft is None:
            raise ConfigurationError(f"No existe ningún borrador con draft_id={draft_id} en SQLite.")
        if draft.status == DraftStatus.REJECTED:
            raise ConfigurationError(f"El borrador #{draft_id} está marcado como REJECTED.")

        if not draft.validated_targeting_json:
            raise UnvalidatedTargetingError(
                f"El borrador #{draft_id} no tiene segmentación validada (`validated_targeting_json`)."
            )
        targeting = ValidatedTargeting.model_validate(draft.validated_targeting_json)

        effective_budget = (
            daily_budget_override if daily_budget_override is not None else draft.daily_budget
        )
        # Regla 2: validar presupuesto antes de cualquier operación hacia Meta
        self.settings.validate_daily_budget(effective_budget, draft.currency)

        mapped_plan = MappedIntentPlan.model_validate(draft.intent_json)

        raw_stories: list[str] = []
        if story_id and story_id.strip():
            raw_stories.append(story_id.strip())
        for s in story_ids or []:
            if s and s.strip() and s.strip() not in raw_stories:
                raw_stories.append(s.strip())
        for s in raw_stories:
            parts = s.split("_")
            if len(parts) != 2 or not all(p.isdigit() for p in parts):
                raise ConfigurationError(
                    f"story_id inválido '{s}': debe tener formato '<page_id>_<post_id>'."
                )

        raw_meta_vids: list[str] = []
        if meta_video_id and meta_video_id.strip():
            raw_meta_vids.append(meta_video_id.strip())
        for mv in meta_video_ids or []:
            if mv and mv.strip() and mv.strip() not in raw_meta_vids:
                raw_meta_vids.append(mv.strip())
        for mv in raw_meta_vids:
            if not mv.isdigit():
                raise ConfigurationError(f"meta_video_id inválido '{mv}': debe ser numérico.")

        normalized_story_id = raw_stories[0] if raw_stories else None
        normalized_meta_video_id = raw_meta_vids[0] if raw_meta_vids else None

        effective_video_id = video_id if video_id is not None else draft.video_id
        video = None
        if effective_video_id is not None:
            video = self.db.get_video(effective_video_id)
            if video is None:
                raise ConfigurationError(
                    f"No existe ningún video registrado con video_id={effective_video_id} en SQLite."
                )
        elif not raw_stories and not raw_meta_vids:
            raise ConfigurationError(
                f"El borrador #{draft_id} no tiene `video_id` asociado; pasa `--video-id <id>`, "
                "`--story-id <page_id>_<post_id>` o `--meta-video-id <id>`."
            )

        wa_phone = self.settings.effective_whatsapp_number()
        if mapped_plan.objective == CampaignObjective.OUTCOME_TRAFFIC and not wa_phone:
            raise ConfigurationError(
                "META_WHATSAPP_NUMBER (o META_WHATSAPP_PHONE_ID) es obligatorio en .env "
                "para campañas OUTCOME_TRAFFIC hacia wa.me."
            )

        cleaned_primary_override = (
            primary_text_override.strip()
            if primary_text_override is not None and primary_text_override.strip()
            else None
        )
        primary_text = (
            cleaned_primary_override
            if cleaned_primary_override is not None
            else (
                mapped_plan.intent.buyer_intent_hooks[0]
                if mapped_plan.intent.buyer_intent_hooks
                else draft.prompt_text[:200]
            )
        )
        headline = mapped_plan.intent.product_or_service[:80]

        welcome_template: WhatsAppWelcomeTemplate | None = None
        if (
            mapped_plan.objective == CampaignObjective.OUTCOME_ENGAGEMENT
            and mapped_plan.destination_type == DestinationType.WHATSAPP
        ):
            raw_draft_tpl = (
                draft.intent_json.get("welcome_template")
                if isinstance(draft.intent_json, dict)
                else None
            )
            welcome_template = resolve_whatsapp_welcome_template(
                niche=mapped_plan.intent.niche,
                audience_angle=mapped_plan.audience_angle,
                draft_template=raw_draft_tpl if isinstance(raw_draft_tpl, dict) else None,
                custom_greeting=welcome_greeting,
                custom_ice_breakers=ice_breakers,
                business_name=self.settings.business_name,
            )

        use_direct_ctwa_video = (
            normalized_meta_video_id is not None
            and mapped_plan.objective == CampaignObjective.OUTCOME_ENGAGEMENT
            and mapped_plan.destination_type == DestinationType.WHATSAPP
        )
        creative = CreativeAssetSpec(
            video_record_id=video.id if video is not None else None,
            effective_object_story_id=(
                None
                if use_direct_ctwa_video
                else (normalized_story_id or (video.effective_object_story_id if video is not None else None))
            ),
            meta_video_id=normalized_meta_video_id
            or (video.meta_video_id if video is not None else None),
            local_video_path=(video.processed_path or video.local_path) if video is not None else None,
            primary_text=primary_text,
            headline=headline,
            whatsapp_prefill_message=mapped_plan.intent.whatsapp_prefill_message,
            whatsapp_phone=wa_phone,
            welcome_template=welcome_template,
        )

        # Construir lista de N anuncios a crear (compatible con 1 solo video o multi-anuncio)
        ad_entries: list[AdCreativeEntry] = []
        if raw_meta_vids:
            for idx, mv in enumerate(raw_meta_vids, start=1):
                cat_rec = self.db.get_organic_video(mv)
                dur = cat_rec.duration_sec if cat_rec is not None else None
                if dur is None:
                    dur = self.meta_client.get_video_duration_sec(mv)
                st_id = (
                    raw_stories[idx - 1]
                    if idx - 1 < len(raw_stories)
                    else (cat_rec.effective_object_story_id if cat_rec else None)
                )
                ad_entries.append(
                    AdCreativeEntry(
                        label=f"Video {mv}",
                        story_id=st_id,
                        meta_video_id=mv,
                        duration_sec=dur,
                        creative_source_type=CreativeSourceType.UPLOADED_VIDEO,
                    )
                )
        elif raw_stories:
            for st_id in raw_stories:
                ad_entries.append(
                    AdCreativeEntry(
                        label=f"Post {st_id}",
                        story_id=st_id,
                        meta_video_id=None,
                        duration_sec=None,
                        creative_source_type=CreativeSourceType.EXISTING_POST,
                    )
                )
        elif video is not None:
            dur = video.duration_sec
            if dur is None and video.meta_video_id:
                dur = self.meta_client.get_video_duration_sec(video.meta_video_id)
            src_type = (
                CreativeSourceType.EXISTING_POST
                if (video.effective_object_story_id and mapped_plan.objective != CampaignObjective.OUTCOME_TRAFFIC)
                else CreativeSourceType.UPLOADED_VIDEO
            )
            ad_entries.append(
                AdCreativeEntry(
                    label=f"Video #{video.id}",
                    story_id=video.effective_object_story_id,
                    meta_video_id=video.meta_video_id,
                    duration_sec=dur,
                    creative_source_type=src_type,
                )
            )

        max_duration_sec = max(
            (e.duration_sec for e in ad_entries if e.duration_sec is not None),
            default=None,
        )
        placement_note: str | None = None
        is_long_video = (
            max_duration_sec is not None
            and max_duration_sec > MAX_STORY_AND_IG_VIDEO_DURATION_SEC
        )
        if facebook_only or is_long_video:
            targeting = targeting.model_copy(
                update={
                    "publisher_platforms": ["facebook"],
                    "facebook_positions": list(FACEBOOK_LONG_VIDEO_POSITIONS),
                    "instagram_positions": [],
                }
            )
            if is_long_video:
                placement_note = (
                    f"Restringido automáticamente a solo Facebook (feed, facebook_reels) "
                    f"por video de {max_duration_sec:.1f}s (> 60s)."
                )
            else:
                placement_note = "Restringido a solo Facebook (feed, facebook_reels) por --facebook-only."

        wa_me_url: str | None = None
        if mapped_plan.objective == CampaignObjective.OUTCOME_TRAFFIC:
            wa_me_url = creative.build_wa_me_url()

        resolved_name = (
            campaign_name.strip()
            if campaign_name and campaign_name.strip()
            else f"[{mapped_plan.intent.country_code}] {mapped_plan.intent.niche} - {mapped_plan.objective.value}"
        )[:180]

        idempotency_payload: dict[str, Any] = {
            "draft_id": draft_id,
            "video_id": effective_video_id,
            "objective": mapped_plan.objective.value,
            "daily_budget": str(effective_budget),
            "currency": draft.currency,
            "name": resolved_name,
        }
        if len(raw_stories) == 1:
            idempotency_payload["story_id"] = raw_stories[0]
        elif len(raw_stories) > 1:
            idempotency_payload["story_ids"] = list(raw_stories)
        if len(raw_meta_vids) == 1:
            idempotency_payload["meta_video_id"] = raw_meta_vids[0]
        elif len(raw_meta_vids) > 1:
            idempotency_payload["meta_video_ids"] = list(raw_meta_vids)
        if facebook_only:
            idempotency_payload["facebook_only"] = True
        if welcome_greeting is not None:
            idempotency_payload["welcome_greeting"] = welcome_greeting
        if ice_breakers:
            idempotency_payload["ice_breakers"] = list(ice_breakers)
        if cleaned_primary_override is not None:
            idempotency_payload["primary_text"] = cleaned_primary_override
        norm_start = (
            start_time.replace(tzinfo=DEFAULT_LOCAL_TIMEZONE)
            if start_time is not None and start_time.tzinfo is None
            else start_time
        )
        norm_end = (
            end_time.replace(tzinfo=DEFAULT_LOCAL_TIMEZONE)
            if end_time is not None and end_time.tzinfo is None
            else end_time
        )
        if norm_start is not None:
            idempotency_payload["start_time"] = norm_start.isoformat(timespec="seconds")
        if norm_end is not None:
            idempotency_payload["end_time"] = norm_end.isoformat(timespec="seconds")
        idempotency_key = compute_idempotency_key("launch", idempotency_payload)

        blueprint = CampaignBlueprint(
            name=resolved_name,
            objective=mapped_plan.objective,
            destination_type=mapped_plan.destination_type,
            optimization_goal=mapped_plan.optimization_goal,
            status="PAUSED",
            adset_status="PAUSED",
            ad_status="PAUSED",
            daily_budget=effective_budget,
            currency=draft.currency,
            targeting=targeting,
            creative=creative,
            idempotency_key=idempotency_key,
            draft_id=draft_id,
            start_time=norm_start,
            end_time=norm_end,
        )

        payloads = self.meta_client.build_campaign_creation_payloads(blueprint)
        creative_source = payloads["creative_source"]
        uses_social_proof = (
            creative_source["source_type"] == CreativeSourceType.EXISTING_POST.value
        )

        policy_report = enforce_policy_compliance(
            {
                "primary_text": creative.primary_text,
                "headline": creative.headline,
                "whatsapp_prefill_message": creative.whatsapp_prefill_message or "",
            },
            strict=strict_policy,
        )

        return LaunchPreview(
            draft_id=draft_id,
            video_id=effective_video_id,
            blueprint=blueprint,
            creative_source=creative_source,
            idempotency_key=idempotency_key,
            uses_social_proof=uses_social_proof,
            wa_me_url=wa_me_url,
            placement_note=placement_note,
            welcome_template=welcome_template,
            ads=ad_entries,
            policy_warnings=list(policy_report.warnings),
        )

    def launch(
        self,
        draft_id: int,
        *,
        confirmed: bool,
        video_id: int | None = None,
        story_id: str | None = None,
        meta_video_id: str | None = None,
        story_ids: list[str] | None = None,
        meta_video_ids: list[str] | None = None,
        campaign_name: str | None = None,
        daily_budget_override: Decimal | None = None,
        existing_meta_campaign_id: str | None = None,
        existing_meta_adset_id: str | None = None,
        facebook_only: bool = False,
        welcome_greeting: str | None = None,
        ice_breakers: list[str] | None = None,
        primary_text_override: str | None = None,
        start_time: datetime | None = None,
        end_time: datetime | None = None,
        strict_policy: bool = False,
        mock: bool = False,
    ) -> LaunchResult:
        """Ejecuta el lanzamiento seguro (1 o N anuncios) en `PAUSED` con idempotencia."""
        preview = self.prepare_launch(
            draft_id,
            video_id=video_id,
            story_id=story_id,
            meta_video_id=meta_video_id,
            story_ids=story_ids,
            meta_video_ids=meta_video_ids,
            campaign_name=campaign_name,
            daily_budget_override=daily_budget_override,
            facebook_only=facebook_only,
            welcome_greeting=welcome_greeting,
            ice_breakers=ice_breakers,
            primary_text_override=primary_text_override,
            start_time=start_time,
            end_time=end_time,
            strict_policy=strict_policy,
        )
        payloads = self.meta_client.build_campaign_creation_payloads(preview.blueprint)

        # Regla 4: confirmación explícita + bloqueo por idempotency_key antes de contactar Meta
        self.meta_client.guard_write_operation(
            idempotency_key=preview.idempotency_key,
            operation="launch_campaign",
            payload=payloads,
            confirmed=confirmed,
        )

        uploaded_ad_video_id: str | None = None
        first_effective_story_id: str | None = None
        first_source_type = CreativeSourceType(payloads["creative_source"]["source_type"])
        created_ads: list[CreatedAdSummary] = []

        try:
            campaign_payload = dict(payloads["campaign"])
            adset_payload = dict(payloads["adset"])

            resume_campaign_id = (existing_meta_campaign_id or "").strip()
            meta_campaign_id = (
                resume_campaign_id
                if resume_campaign_id
                else self.meta_client.create_campaign(campaign_payload)
            )
            adset_payload["campaign_id"] = meta_campaign_id
            resume_adset_id = (existing_meta_adset_id or "").strip()
            meta_adset_id = (
                resume_adset_id
                if resume_adset_id
                else self.meta_client.create_adset(
                    adset_payload,
                    currency=preview.blueprint.currency,
                )
            )

            total_ads = len(preview.ads)
            for idx, entry in enumerate(preview.ads, start=1):
                suffix = f" - Ad {idx}" if total_ads > 1 else " - Ad"
                ad_name = f"{preview.blueprint.name}{suffix}"[:180]
                src_type = entry.creative_source_type
                story_for_ad: str | None = entry.story_id if src_type == CreativeSourceType.EXISTING_POST else None
                source_id_for_db: str | None = None

                if idx == 1 and total_ads == 1:
                    creative_payload = dict(payloads["creative"])
                    creative_source = payloads["creative_source"]
                    src_type = CreativeSourceType(creative_source["source_type"])
                    if src_type == CreativeSourceType.EXISTING_POST:
                        story_for_ad = creative_source["effective_object_story_id"]
                        source_id_for_db = story_for_ad
                    else:
                        video_data = creative_payload["object_story_spec"]["video_data"]
                        if creative_source.get("video_id"):
                            ad_video_id = creative_source["video_id"]
                        else:
                            local_path = Path(creative_source.get("local_video_path", ""))
                            ad_video_id = self.meta_client.upload_ad_video(video_path=local_path)
                            uploaded_ad_video_id = ad_video_id
                        video_data["video_id"] = ad_video_id
                        source_id_for_db = ad_video_id
                        if not video_data.get("image_url") and not video_data.get("image_hash"):
                            thumb_url = self.meta_client.get_video_thumbnail_url(ad_video_id)
                            if thumb_url:
                                video_data["image_url"] = thumb_url
                            else:
                                local_str = creative_source.get("local_video_path", "")
                                if local_str and Path(local_str).is_file():
                                    with tempfile.TemporaryDirectory() as tmp_dir:
                                        thumb_path = Path(tmp_dir) / "thumb.jpg"
                                        extract_thumbnail_frame(
                                            Path(local_str),
                                            thumb_path,
                                            ffmpeg_path=self.settings.ffmpeg_path,
                                        )
                                        video_data["image_hash"] = self.meta_client.upload_ad_image(
                                            image_path=thumb_path
                                        )
                else:
                    if entry.meta_video_id:
                        src_type = CreativeSourceType.UPLOADED_VIDEO
                        source_id_for_db = entry.meta_video_id
                        creative_payload = self.meta_client.build_video_data_creative_payload(
                            preview.blueprint,
                            meta_video_id=entry.meta_video_id,
                        )
                        creative_payload["name"] = f"{preview.blueprint.name} - Creative {idx}"[:180]
                        thumb_url = self.meta_client.get_video_thumbnail_url(entry.meta_video_id)
                        if thumb_url:
                            creative_payload["object_story_spec"]["video_data"]["image_url"] = thumb_url
                    elif entry.story_id:
                        src_type = CreativeSourceType.EXISTING_POST
                        story_for_ad = entry.story_id
                        source_id_for_db = entry.story_id
                        creative_payload = {
                            "name": f"{preview.blueprint.name} - Creative {idx} (Social Proof)"[:180],
                            "object_story_id": entry.story_id,
                        }
                    else:
                        raise ConfigurationError(f"El anuncio #{idx} no tiene `meta_video_id` ni `story_id`.")

                meta_creative_id = self.meta_client.create_ad_creative(creative_payload)
                ad_payload: dict[str, Any] = {
                    "name": ad_name,
                    "status": "PAUSED",
                    "adset_id": meta_adset_id,
                    "creative": {"creative_id": meta_creative_id},
                }
                try:
                    meta_ad_id = self.meta_client.create_ad(ad_payload)
                except MetaAPIError as exc:
                    is_incompatible_story = (
                        "subcode=1487891" in str(exc)
                        and src_type == CreativeSourceType.EXISTING_POST
                        and story_for_ad is not None
                        and preview.blueprint.objective == CampaignObjective.OUTCOME_ENGAGEMENT
                        and preview.blueprint.destination_type == DestinationType.WHATSAPP
                    )
                    if not is_incompatible_story:
                        raise
                    info = self.meta_client.get_story_video_info(story_for_ad)
                    resolved_vid = info.get("video_id")
                    if not resolved_vid:
                        raise
                    fallback_creative = self.meta_client.build_video_data_creative_payload(
                        preview.blueprint,
                        meta_video_id=resolved_vid,
                        message=info.get("message") or preview.blueprint.creative.primary_text,
                    )
                    thumb_url = self.meta_client.get_video_thumbnail_url(resolved_vid)
                    if thumb_url:
                        fallback_creative["object_story_spec"]["video_data"]["image_url"] = thumb_url
                    meta_creative_id = self.meta_client.create_ad_creative(fallback_creative)
                    ad_payload["creative"] = {"creative_id": meta_creative_id}
                    meta_ad_id = self.meta_client.create_ad(ad_payload)
                    src_type = CreativeSourceType.UPLOADED_VIDEO
                    source_id_for_db = resolved_vid

                if idx == 1:
                    first_source_type = src_type
                    first_effective_story_id = story_for_ad

                created_ads.append(
                    CreatedAdSummary(
                        ad_name=ad_name,
                        meta_creative_id=meta_creative_id,
                        meta_ad_id=meta_ad_id,
                        creative_source_type=src_type,
                        creative_source_id=source_id_for_db,
                        status="PAUSED",
                    )
                )

            primary_ad = created_ads[0]
            record = self.db.create_campaign(
                draft_id=draft_id,
                video_id=preview.video_id,
                idempotency_key=preview.idempotency_key,
                name=preview.blueprint.name,
                objective=preview.blueprint.objective,
                destination_type=preview.blueprint.destination_type,
                optimization_goal=preview.blueprint.optimization_goal,
                daily_budget=preview.blueprint.daily_budget,
                currency=preview.blueprint.currency,
                creative_source_type=first_source_type,
                effective_object_story_id=first_effective_story_id,
                meta_campaign_id=meta_campaign_id,
                meta_adset_id=meta_adset_id,
                meta_creative_id=primary_ad.meta_creative_id,
                meta_ad_id=primary_ad.meta_ad_id,
                start_time=preview.blueprint.start_time,
                end_time=preview.blueprint.end_time,
            )
            assert record.id is not None

            for ad_summary in created_ads:
                self.db.add_campaign_ad(
                    campaign_id=record.id,
                    meta_creative_id=ad_summary.meta_creative_id,
                    meta_ad_id=ad_summary.meta_ad_id,
                    creative_source_type=ad_summary.creative_source_type,
                    creative_source_id=ad_summary.creative_source_id,
                    ad_name=ad_summary.ad_name,
                )

            self.db.update_draft_status(
                draft_id,
                DraftStatus.LAUNCHED,
                video_id=preview.video_id,
            )
            self.db.complete_idempotency_key(
                preview.idempotency_key,
                {
                    "campaign_record_id": record.id,
                    "meta_campaign_id": meta_campaign_id,
                    "meta_adset_id": meta_adset_id,
                    "meta_creative_id": primary_ad.meta_creative_id,
                    "meta_ad_id": primary_ad.meta_ad_id,
                    "ads_count": len(created_ads),
                },
            )
        except Exception as exc:
            self.db.fail_idempotency_key(preview.idempotency_key, str(exc))
            raise

        return LaunchResult(
            campaign_record_id=record.id,
            draft_id=draft_id,
            video_id=preview.video_id,
            idempotency_key=preview.idempotency_key,
            status="PAUSED",
            meta_campaign_id=meta_campaign_id,
            meta_adset_id=meta_adset_id,
            meta_creative_id=primary_ad.meta_creative_id,
            meta_ad_id=primary_ad.meta_ad_id,
            creative_source_type=first_source_type,
            effective_object_story_id=first_effective_story_id,
            uploaded_ad_video_id=uploaded_ad_video_id,
            created_ads=created_ads,
            daily_budget=preview.blueprint.daily_budget,
            currency=preview.blueprint.currency,
            mock=mock or isinstance(self.meta_client, MockLaunchMetaClient),
        )
