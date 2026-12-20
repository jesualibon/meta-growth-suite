"""Monitor de costos por conversación y gestión de segmentos ganadores (Fase 4)."""

from __future__ import annotations

import hashlib
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal
from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from segmenter.dictionaries import load_dictionary
from segmenter.intent_parser import MappedIntentPlan
from shared.config import Settings
from shared.db import Database
from shared.meta_client import MetaClient
from shared.models import (
    AudienceIntentPlan,
    CampaignObjective,
    ConfigurationError,
    DestinationType,
    DraftStatus,
    OptimizationGoal,
    ValidatedTargeting,
    WinningSegmentRecord,
)

DEFAULT_MAX_COST_PER_CONVERSATION = Decimal("2.50")
DEFAULT_MIN_CTR_PERCENT = Decimal("1.00")
DEFAULT_MIN_HOOK_RATE_3S_PERCENT = Decimal("20.00")
DEFAULT_MIN_IMPRESSIONS_FOR_ALERT = 500
DEFAULT_MIN_CONVERSATIONS_FOR_WINNER = 3

WHATSAPP_CONVERSATION_ACTIONS: tuple[str, ...] = (
    "onsite_conversion.messaging_conversation_started_7d",
    "messaging_conversation_started_7d",
    "onsite_conversion.messaging_first_reply",
)
TRAFFIC_FALLBACK_ACTIONS: tuple[str, ...] = (
    "landing_page_view",
    "link_click",
)


class AlertSeverity(StrEnum):
    INFO = "INFO"
    WARN = "WARN"
    CRITICAL = "CRITICAL"


class CostAlert(BaseModel):
    """Alerta accionable generada al evaluar desempeño diario."""

    model_config = ConfigDict(extra="forbid")

    severity: AlertSeverity
    code: str
    message: str
    recommendation: str


class CampaignPerformanceReport(BaseModel):
    """Reporte consolidado de métricas y salud de una campaña."""

    model_config = ConfigDict(extra="forbid")

    campaign_id: int
    meta_campaign_id: str | None = None
    campaign_name: str
    objective: CampaignObjective
    currency: str
    days_analyzed: int = 0
    total_impressions: int = 0
    total_clicks: int = 0
    total_spend: Decimal = Decimal(0)
    total_conversations: int = 0
    avg_cost_per_conversation: Decimal | None = None
    avg_ctr: Decimal | None = None
    total_video_3s_views: int = 0
    total_video_p25_views: int = 0
    hook_rate_3s_percent: Decimal | None = None
    hold_rate_p25_percent: Decimal | None = None
    health_status: Literal["HEALTHY", "WATCH", "ALERT", "NO_DATA"] = "NO_DATA"
    score: float = Field(default=0.0, ge=0.0, le=100.0)
    is_winner_candidate: bool = False
    alerts: list[CostAlert] = Field(default_factory=list)
    metrics_recorded: int = 0
    mock: bool = False


class AppliedWinnerDraft(BaseModel):
    """Resultado de reutilizar un segmento ganador como nuevo borrador `VALIDATED`."""

    model_config = ConfigDict(extra="forbid")

    winner_id: int
    draft_id: int
    video_id: int | None = None
    niche: str
    country_code: str
    objective: CampaignObjective
    daily_budget: Decimal
    currency: str
    status: DraftStatus


class MockMonitorMetaClient(MetaClient):
    """Cliente simulado de insights diarios para `cli monitor --mock` sin red."""

    def get_campaign_insights(
        self,
        meta_campaign_id: str,
        *,
        date_preset: str = "last_7d",
        timeout: float = 15.0,
    ) -> list[dict[str, Any]]:
        digest = int(hashlib.sha256(f"{meta_campaign_id}:{date_preset}".encode()).hexdigest()[:8], 16)
        days = 3 if date_preset != "today" else 1
        today = date.today()
        rows: list[dict[str, Any]] = []
        for offset in range(days, 0, -1):
            day_str = (today - timedelta(days=offset)).isoformat()
            impressions = 1200 + ((digest + offset * 173) % 900)
            clicks = 28 + ((digest + offset * 37) % 35)
            spend = Decimal("4.20") + Decimal((digest + offset * 11) % 350) / Decimal(100)
            conversations = 4 + ((digest + offset * 13) % 6)
            video_3s_views = round(impressions * (0.28 + ((digest + offset * 7) % 12) / 100))
            video_p25_views = round(video_3s_views * 0.48)
            ctr = (Decimal(clicks) / Decimal(impressions) * Decimal(100)).quantize(
                Decimal("0.01"), rounding=ROUND_HALF_UP
            )
            cpc_conv = (spend / Decimal(conversations)).quantize(
                Decimal("0.01"), rounding=ROUND_HALF_UP
            )
            rows.append(
                {
                    "date_start": day_str,
                    "date_stop": day_str,
                    "impressions": str(impressions),
                    "clicks": str(clicks),
                    "spend": str(spend.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)),
                    "ctr": str(ctr),
                    "actions": [
                        {
                            "action_type": "onsite_conversion.messaging_conversation_started_7d",
                            "value": str(conversations),
                        },
                        {
                            "action_type": "video_view",
                            "value": str(video_3s_views),
                        },
                    ],
                    "cost_per_action_type": [
                        {
                            "action_type": "onsite_conversion.messaging_conversation_started_7d",
                            "value": str(cpc_conv),
                        }
                    ],
                    "video_p25_watched_actions": [
                        {
                            "action_type": "video_view",
                            "value": str(video_p25_views),
                        }
                    ],
                }
            )
        return rows


def _extract_action_count(
    actions: list[dict[str, Any]] | None,
    *,
    objective: CampaignObjective,
) -> int:
    if not actions:
        return 0
    action_map: dict[str, int] = {}
    for item in actions:
        if not isinstance(item, dict):
            continue
        action_type = str(item.get("action_type") or "").strip()
        if not action_type:
            continue
        try:
            action_map[action_type] = round(float(item.get("value") or 0))
        except (TypeError, ValueError):
            continue

    for key in WHATSAPP_CONVERSATION_ACTIONS:
        if key in action_map:
            return action_map[key]

    if objective == CampaignObjective.OUTCOME_TRAFFIC:
        for key in TRAFFIC_FALLBACK_ACTIONS:
            if key in action_map:
                return action_map[key]

    return 0


def _extract_video_3s_views(raw_json: dict[str, Any]) -> tuple[int, bool]:
    """Extrae reproducciones de 3s (`video_view`) desde `actions` tolerando ausencias."""
    actions = raw_json.get("actions")
    if not isinstance(actions, list):
        return 0, False
    for item in actions:
        if not isinstance(item, dict):
            continue
        if str(item.get("action_type") or "").strip() == "video_view":
            try:
                return max(0, round(float(item.get("value") or 0))), True
            except (TypeError, ValueError):
                return 0, False
    return 0, False


def _extract_video_p25_views(raw_json: dict[str, Any]) -> tuple[int, bool]:
    """Extrae vistas al 25% desde `video_p25_watched_actions` tolerando ausencias."""
    items = raw_json.get("video_p25_watched_actions")
    if not isinstance(items, list) or not items:
        return 0, False
    fallback: dict[str, Any] | None = None
    for item in items:
        if not isinstance(item, dict):
            continue
        if str(item.get("action_type") or "").strip() == "video_view":
            try:
                return max(0, round(float(item.get("value") or 0))), True
            except (TypeError, ValueError):
                return 0, False
        if fallback is None:
            fallback = item
    if fallback is not None:
        try:
            return max(0, round(float(fallback.get("value") or 0))), True
        except (TypeError, ValueError):
            return 0, False
    return 0, False


def _compute_score(
    *,
    total_conversations: int,
    avg_cost_per_conversation: Decimal | None,
    avg_ctr: Decimal | None,
    max_cost_per_conversation: Decimal,
    has_critical_alert: bool,
) -> float:
    if total_conversations <= 0 or avg_cost_per_conversation is None:
        return 0.0

    # Componente costo (hasta 60 puntos)
    ratio = float(avg_cost_per_conversation / max_cost_per_conversation)
    cost_score = max(0.0, min(60.0, 60.0 * (1.25 - ratio)))

    # Componente volumen de conversaciones (hasta 25 puntos)
    volume_score = min(25.0, float(total_conversations) * 2.5)

    # Componente CTR (hasta 15 puntos)
    ctr_value = float(avg_ctr) if avg_ctr is not None else 0.0
    ctr_score = min(15.0, ctr_value * 6.0)

    total = cost_score + volume_score + ctr_score
    if has_critical_alert:
        total = min(total, 49.0)
    return round(max(0.0, min(100.0, total)), 2)


class CostMonitor:
    """Sincroniza insights diarios de Meta, genera alertas y administra `winning_segments`."""

    def __init__(
        self,
        settings: Settings,
        db: Database,
        meta_client: MetaClient,
        *,
        max_cost_per_conversation: Decimal = DEFAULT_MAX_COST_PER_CONVERSATION,
        min_ctr_percent: Decimal = DEFAULT_MIN_CTR_PERCENT,
        min_hook_rate_3s_percent: Decimal = DEFAULT_MIN_HOOK_RATE_3S_PERCENT,
        min_impressions_for_alert: int = DEFAULT_MIN_IMPRESSIONS_FOR_ALERT,
        min_conversations_for_winner: int = DEFAULT_MIN_CONVERSATIONS_FOR_WINNER,
    ) -> None:
        self.settings = settings
        self.db = db
        self.meta_client = meta_client
        self.max_cost_per_conversation = max_cost_per_conversation
        self.min_ctr_percent = min_ctr_percent
        self.min_hook_rate_3s_percent = min_hook_rate_3s_percent
        self.min_impressions_for_alert = min_impressions_for_alert
        self.min_conversations_for_winner = min_conversations_for_winner
        self.objectives_dict = load_dictionary("whatsapp_objectives")
        self.placements_dict = load_dictionary("placements")

    def sync_and_evaluate(
        self,
        campaign_id: int | None = None,
        *,
        date_preset: str = "last_7d",
        mock: bool = False,
    ) -> list[CampaignPerformanceReport]:
        """Consulta insights de solo lectura, persiste en `metrics` y evalúa alertas."""
        if campaign_id is not None:
            campaign = self.db.get_campaign(campaign_id)
            if campaign is None:
                raise ConfigurationError(f"No existe ninguna campaña con id={campaign_id} en SQLite.")
            campaigns = [campaign]
        else:
            campaigns = self.db.list_campaigns()

        reports: list[CampaignPerformanceReport] = []
        is_mock = mock or isinstance(self.meta_client, MockMonitorMetaClient)

        for campaign in campaigns:
            assert campaign.id is not None
            recorded_count = 0
            if campaign.meta_campaign_id:
                insight_rows = self.meta_client.get_campaign_insights(
                    campaign.meta_campaign_id,
                    date_preset=date_preset,
                )
                for row in insight_rows:
                    raw_date = str(row.get("date_start") or "").strip()
                    if not raw_date:
                        continue
                    metric_day = date.fromisoformat(raw_date)
                    impressions = int(row.get("impressions") or 0)
                    clicks = int(row.get("clicks") or 0)
                    spend = Decimal(str(row.get("spend") or "0")).quantize(
                        Decimal("0.01"), rounding=ROUND_HALF_UP
                    )
                    conversations = _extract_action_count(
                        row.get("actions"),
                        objective=campaign.objective,
                    )
                    cpc_conv = (
                        (spend / Decimal(conversations)).quantize(
                            Decimal("0.01"), rounding=ROUND_HALF_UP
                        )
                        if conversations > 0
                        else None
                    )
                    raw_ctr = row.get("ctr")
                    if raw_ctr is not None:
                        ctr_val = Decimal(str(raw_ctr)).quantize(
                            Decimal("0.01"), rounding=ROUND_HALF_UP
                        )
                    elif impressions > 0:
                        ctr_val = (
                            Decimal(clicks) / Decimal(impressions) * Decimal(100)
                        ).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
                    else:
                        ctr_val = None

                    self.db.record_metric(
                        campaign_id=campaign.id,
                        metric_date=metric_day,
                        impressions=impressions,
                        clicks=clicks,
                        spend=spend,
                        conversations_started=conversations,
                        cost_per_conversation=cpc_conv,
                        ctr=ctr_val,
                        raw_json=row,
                    )
                    recorded_count += 1

            reports.append(
                self._evaluate_campaign_from_db(
                    campaign_id=campaign.id,
                    metrics_recorded=recorded_count,
                    mock=is_mock,
                )
            )

        return reports

    def _evaluate_campaign_from_db(
        self,
        *,
        campaign_id: int,
        metrics_recorded: int,
        mock: bool,
    ) -> CampaignPerformanceReport:
        campaign = self.db.get_campaign(campaign_id)
        if campaign is None or campaign.id is None:
            raise ConfigurationError(f"No existe campaña id={campaign_id}.")

        metrics = self.db.list_metrics(campaign.id)
        if not metrics:
            return CampaignPerformanceReport(
                campaign_id=campaign.id,
                meta_campaign_id=campaign.meta_campaign_id,
                campaign_name=campaign.name,
                objective=campaign.objective,
                currency=campaign.currency,
                health_status="NO_DATA",
                metrics_recorded=metrics_recorded,
                mock=mock,
            )

        total_impressions = sum(m.impressions for m in metrics)
        total_clicks = sum(m.clicks for m in metrics)
        total_spend = sum((m.spend for m in metrics), Decimal(0)).quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP
        )
        total_conversations = sum(m.conversations_started for m in metrics)

        total_video_3s_views = 0
        total_video_p25_views = 0
        has_video_3s_data = False
        has_video_p25_data = False
        for metric in metrics:
            raw = metric.raw_json if isinstance(metric.raw_json, dict) else {}
            v3, found_v3 = _extract_video_3s_views(raw)
            vp25, found_vp25 = _extract_video_p25_views(raw)
            total_video_3s_views += v3
            total_video_p25_views += vp25
            has_video_3s_data = has_video_3s_data or found_v3
            has_video_p25_data = has_video_p25_data or found_vp25

        avg_cpc_conv = (
            (total_spend / Decimal(total_conversations)).quantize(
                Decimal("0.01"), rounding=ROUND_HALF_UP
            )
            if total_conversations > 0
            else None
        )
        avg_ctr = (
            (Decimal(total_clicks) / Decimal(total_impressions) * Decimal(100)).quantize(
                Decimal("0.01"), rounding=ROUND_HALF_UP
            )
            if total_impressions > 0
            else None
        )
        hook_rate_3s = (
            (Decimal(total_video_3s_views) / Decimal(total_impressions) * Decimal(100)).quantize(
                Decimal("0.01"), rounding=ROUND_HALF_UP
            )
            if has_video_3s_data and total_impressions > 0
            else None
        )
        hold_rate_p25 = (
            (Decimal(total_video_p25_views) / Decimal(total_video_3s_views) * Decimal(100)).quantize(
                Decimal("0.01"), rounding=ROUND_HALF_UP
            )
            if has_video_p25_data and total_video_3s_views > 0
            else None
        )

        alerts: list[CostAlert] = []
        if total_conversations == 0 and total_spend >= self.max_cost_per_conversation * Decimal(2):
            alerts.append(
                CostAlert(
                    severity=AlertSeverity.CRITICAL,
                    code="ZERO_CONVERSIONS_SPEND",
                    message=(
                        f"Gasto acumulado ({total_spend} {campaign.currency}) sin conversaciones iniciadas."
                    ),
                    recommendation=(
                        "Mantén la campaña pausada, revisa el gancho del video en los primeros 3s y "
                        "verifica que el WhatsApp Business esté correctamente vinculado."
                    ),
                )
            )
        elif avg_cpc_conv is not None and avg_cpc_conv > self.max_cost_per_conversation:
            alerts.append(
                CostAlert(
                    severity=AlertSeverity.CRITICAL,
                    code="HIGH_COST_PER_CONVERSATION",
                    message=(
                        f"Costo por conversación ({avg_cpc_conv} {campaign.currency}) supera el umbral "
                        f"({self.max_cost_per_conversation} {campaign.currency})."
                    ),
                    recommendation=(
                        "Prueba otro creativo de video o amplía intereses con Advantage+ Audience para reducir CPM."
                    ),
                )
            )

        if (
            total_impressions >= self.min_impressions_for_alert
            and avg_ctr is not None
            and avg_ctr < self.min_ctr_percent
        ):
            alerts.append(
                CostAlert(
                    severity=AlertSeverity.WARN,
                    code="LOW_CTR",
                    message=(
                        f"CTR promedio bajo ({avg_ctr}% < {self.min_ctr_percent}%) en {total_impressions:,} impresiones."
                    ),
                    recommendation="Mejora el gancho visual y el llamado a la acción hacia WhatsApp.",
                )
            )

        if (
            total_impressions >= self.min_impressions_for_alert
            and hook_rate_3s is not None
            and hook_rate_3s < self.min_hook_rate_3s_percent
        ):
            alerts.append(
                CostAlert(
                    severity=AlertSeverity.WARN,
                    code="WEAK_VIDEO_HOOK",
                    message=(
                        f"Retención de 3s baja ({hook_rate_3s}% < {self.min_hook_rate_3s_percent}%)."
                    ),
                    recommendation=(
                        "Prueba un nuevo inicio visual en los primeros 3 segundos para frenar el scroll."
                    ),
                )
            )

        has_critical = any(a.severity == AlertSeverity.CRITICAL for a in alerts)
        has_warn = any(a.severity == AlertSeverity.WARN for a in alerts)
        if has_critical:
            health_status: Literal["HEALTHY", "WATCH", "ALERT", "NO_DATA"] = "ALERT"
        elif has_warn:
            health_status = "WATCH"
        else:
            health_status = "HEALTHY"

        score = _compute_score(
            total_conversations=total_conversations,
            avg_cost_per_conversation=avg_cpc_conv,
            avg_ctr=avg_ctr,
            max_cost_per_conversation=self.max_cost_per_conversation,
            has_critical_alert=has_critical,
        )
        is_winner_candidate = (
            total_conversations >= self.min_conversations_for_winner
            and avg_cpc_conv is not None
            and avg_cpc_conv <= self.max_cost_per_conversation
            and not has_critical
        )

        return CampaignPerformanceReport(
            campaign_id=campaign.id,
            meta_campaign_id=campaign.meta_campaign_id,
            campaign_name=campaign.name,
            objective=campaign.objective,
            currency=campaign.currency,
            days_analyzed=len(metrics),
            total_impressions=total_impressions,
            total_clicks=total_clicks,
            total_spend=total_spend,
            total_conversations=total_conversations,
            avg_cost_per_conversation=avg_cpc_conv,
            avg_ctr=avg_ctr,
            total_video_3s_views=total_video_3s_views,
            total_video_p25_views=total_video_p25_views,
            hook_rate_3s_percent=hook_rate_3s,
            hold_rate_p25_percent=hold_rate_p25,
            health_status=health_status,
            score=score,
            is_winner_candidate=is_winner_candidate,
            alerts=alerts,
            metrics_recorded=metrics_recorded,
            mock=mock,
        )

    def save_winner_from_campaign(
        self,
        campaign_id: int,
        *,
        niche: str | None = None,
        country_code: str | None = None,
    ) -> WinningSegmentRecord:
        """Promueve y persiste el targeting de una campaña con métricas en `winning_segments`."""
        campaign = self.db.get_campaign(campaign_id)
        if campaign is None or campaign.id is None:
            raise ConfigurationError(f"No existe ninguna campaña con id={campaign_id}.")

        report = self._evaluate_campaign_from_db(
            campaign_id=campaign.id,
            metrics_recorded=0,
            mock=False,
        )
        if report.days_analyzed == 0:
            raise ConfigurationError(
                f"La campaña #{campaign_id} no tiene métricas registradas; ejecuta `cli monitor` primero."
            )
        if report.total_conversations <= 0 or report.avg_cost_per_conversation is None:
            raise ConfigurationError(
                f"La campaña #{campaign_id} aún no tiene conversaciones registradas para guardarse como ganadora."
            )

        draft = self.db.get_draft(campaign.draft_id) if campaign.draft_id is not None else None
        if draft is None or not draft.validated_targeting_json:
            raise ConfigurationError(
                f"La campaña #{campaign_id} no tiene un borrador con `validated_targeting_json` para guardar."
            )

        intent_data = draft.intent_json.get("intent", {}) if isinstance(draft.intent_json, dict) else {}
        resolved_niche = (niche or intent_data.get("niche") or campaign.name).strip()
        resolved_country = (
            country_code
            or intent_data.get("country_code")
            or self.settings.default_country
        ).strip().upper()

        return self.db.save_winning_segment(
            campaign_id=campaign.id,
            niche=resolved_niche,
            country_code=resolved_country,
            objective=campaign.objective,
            targeting_json=draft.validated_targeting_json,
            avg_cost_per_conversation=report.avg_cost_per_conversation,
            total_conversations=report.total_conversations,
            total_spend=report.total_spend,
            score=report.score,
        )

    def list_winners(self, limit: int = 20) -> list[WinningSegmentRecord]:
        """Lista segmentos ganadores ordenados por score descendente."""
        return self.db.list_winning_segments(limit=limit)

    def apply_winner_to_draft(
        self,
        winner_id: int,
        *,
        prompt_text: str | None = None,
        daily_budget: Decimal | None = None,
        currency: str | None = None,
        video_id: int | None = None,
    ) -> AppliedWinnerDraft:
        """Crea un borrador `VALIDATED` listo para `cli launch` a partir de un segmento ganador."""
        winner = self.db.get_winning_segment(winner_id)
        if winner is None or winner.id is None:
            raise ConfigurationError(f"No existe ningún segmento ganador con winner_id={winner_id}.")

        effective_currency = (currency or self.settings.default_currency).strip().upper()
        effective_budget = self.settings.validate_daily_budget(
            daily_budget if daily_budget is not None else min(Decimal("10.00"), self.settings.max_daily_budget),
            effective_currency,
        )

        if video_id is not None and self.db.get_video(video_id) is None:
            raise ConfigurationError(
                f"No existe ningún video registrado con video_id={video_id} en SQLite."
            )

        targeting = ValidatedTargeting.model_validate(winner.targeting_json)

        objective_key: Literal["click_to_whatsapp", "wa_me_traffic"] = (
            "wa_me_traffic"
            if winner.objective == CampaignObjective.OUTCOME_TRAFFIC
            else "click_to_whatsapp"
        )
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
            p
            for p in targeting.publisher_platforms
            if p not in excluded_platforms
        ] or [
            p
            for p in preset_cfg.get("publisher_platforms", ["facebook", "instagram"])
            if p not in excluded_platforms
        ]

        if objective_key == "wa_me_traffic" and "audience_network" in publisher_platforms:
            publisher_platforms = [p for p in publisher_platforms if p != "audience_network"]
        targeting = targeting.model_copy(update={"publisher_platforms": publisher_platforms})

        resolved_prompt = (
            prompt_text.strip()
            if prompt_text and prompt_text.strip()
            else f"Campaña basada en segmento ganador #{winner.id} ({winner.niche} - {winner.country_code})"
        )
        interest_seeds = [it.name for it in targeting.interests] or ["Compras en línea"]
        city_queries = [loc.name for loc in targeting.geo_locations if loc.location_type == "city"]

        intent = AudienceIntentPlan(
            niche=winner.niche,
            product_or_service=resolved_prompt[:180],
            recommended_objective=winner.objective,
            country_code=winner.country_code,
            city_queries=city_queries,
            age_min=targeting.age_min,
            age_max=targeting.age_max,
            genders=list(targeting.genders),
            interest_seeds=interest_seeds,
            buyer_intent_hooks=[
                f"Escríbenos por WhatsApp para cotizar {winner.niche} hoy mismo."
            ],
            whatsapp_prefill_message=f"Hola, me interesa {winner.niche}. ¿Me compartes precio y disponibilidad?",
            suggested_daily_budget=effective_budget,
        )

        mapped_plan = MappedIntentPlan(
            intent=intent,
            objective_key=objective_key,
            objective=CampaignObjective(obj_cfg["objective"]),
            destination_type=DestinationType(obj_cfg["destination_type"]),
            optimization_goal=OptimizationGoal(obj_cfg["optimization_goal"]),
            call_to_action=str(obj_cfg["call_to_action"]),
            placements_preset=preset_name,
            publisher_platforms=publisher_platforms,
            facebook_positions=list(targeting.facebook_positions),
            instagram_positions=list(targeting.instagram_positions),
            excluded_platforms=excluded_platforms,
            daily_budget=effective_budget,
            currency=effective_currency,
            warnings=[
                f"Segmento reutilizado desde winning_segments #{winner.id} (score={winner.score})."
            ],
        )

        draft = self.db.create_draft(
            video_id=video_id,
            prompt_text=resolved_prompt,
            objective=mapped_plan.objective,
            intent_json=mapped_plan.model_dump(mode="json"),
            validated_targeting_json=targeting.model_dump(mode="json"),
            daily_budget=effective_budget,
            currency=effective_currency,
            status=DraftStatus.VALIDATED,
        )
        assert draft.id is not None

        return AppliedWinnerDraft(
            winner_id=winner.id,
            draft_id=draft.id,
            video_id=video_id,
            niche=winner.niche,
            country_code=winner.country_code,
            objective=mapped_plan.objective,
            daily_budget=effective_budget,
            currency=effective_currency,
            status=draft.status,
        )
