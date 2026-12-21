"""Aplicación FastAPI local marca blanca (Growth Suite) para campañas en PAUSED."""

from __future__ import annotations

import base64
import binascii
import secrets
from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Annotated, Any
from urllib.parse import quote

from fastapi import FastAPI, Form, Query, Request
from fastapi.responses import HTMLResponse, PlainTextResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from pydantic import ValidationError

from discovery.organic_ranker import MockDiscoveryMetaClient, OrganicVideoRanker
from segmenter.campaign_builder import (
    MAX_STORY_AND_IG_VIDEO_DURATION_SEC,
    CampaignBuilder,
    MockLaunchMetaClient,
    resolve_whatsapp_welcome_template,
)
from segmenter.cost_monitor import CostMonitor, MockMonitorMetaClient
from segmenter.intent_parser import MappedIntentPlan
from shared.config import Settings, get_settings
from shared.db import Database
from shared.meta_client import MetaClient
from shared.models import (
    DEFAULT_LOCAL_TIMEZONE,
    BudgetLimitError,
    CampaignObjective,
    ConfigurationError,
    MetaGrowthError,
    ValidatedTargeting,
)

TEMPLATES_DIR = Path(__file__).parent / "templates"
LOCAL_WEB_HOSTS: frozenset[str] = frozenset({"127.0.0.1", "localhost", "::1"})

_ANGLE_LABELS: dict[str, str] = {
    "epigenetic_health": "Bienestar / Epigenética",
    "wellness_clients": "Bienestar / Epigenética",
    "mlm_wellness_business": "Socios / Distribución",
    "business_partners": "Socios / Distribución",
    "hybrid": "Híbrido",
    "general": "General",
}


def _human_angle_label(value: str | None) -> str:
    """Convierte identificadores internos de nicho/ángulo a etiquetas legibles."""
    if not value:
        return "General"
    cleaned = value.strip().lower()
    if cleaned in _ANGLE_LABELS:
        return _ANGLE_LABELS[cleaned]
    if "epigenet" in cleaned or "health" in cleaned or "wellness_client" in cleaned:
        return "Bienestar / Epigenética"
    if "mlm" in cleaned or "business" in cleaned or "partner" in cleaned:
        return "Socios / Distribución"
    if "hybrid" in cleaned:
        return "Híbrido"
    return "General"


def _human_objective_label(objective: CampaignObjective) -> str:
    if objective == CampaignObjective.OUTCOME_ENGAGEMENT:
        return "Conversaciones por WhatsApp"
    return "Tráfico a WhatsApp"


def _parse_local_datetime(raw: str | None) -> datetime | None:
    """Parsea una fecha/hora de formulario (`YYYY-MM-DDTHH:MM` o ISO 8601) en `-06:00`."""
    if raw is None or not raw.strip():
        return None
    cleaned = raw.strip()
    dt = datetime.fromisoformat(cleaned)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=DEFAULT_LOCAL_TIMEZONE)
    return dt


def _format_schedule_dt(dt: datetime | None) -> str:
    if dt is None:
        return ""
    local_dt = dt.astimezone(DEFAULT_LOCAL_TIMEZONE)
    return local_dt.strftime("%Y-%m-%d %H:%M (-06:00)")


def _build_draft_summary(draft: Any, *, business_name: str | None = None) -> dict[str, Any]:
    """Extrae un resumen legible del borrador para la UI de confirmación."""
    try:
        mapped = MappedIntentPlan.model_validate(draft.intent_json)
        niche = mapped.intent.niche
        angle = mapped.audience_angle
        product = mapped.intent.product_or_service
        hook = (
            mapped.intent.buyer_intent_hooks[0]
            if mapped.intent.buyer_intent_hooks
            else draft.prompt_text
        )
        objective_enum = mapped.objective
        destination = mapped.destination_type.value
        goal = mapped.optimization_goal.value
    except (ValidationError, ValueError, KeyError):
        niche = "general"
        angle = "general"
        product = draft.prompt_text[:80]
        hook = draft.prompt_text
        objective_enum = draft.objective
        destination = "WHATSAPP"
        goal = "CONVERSATIONS"

    cities: list[str] = []
    interests: list[str] = []
    age_range = "N/D"
    platforms: list[str] = ["facebook", "instagram"]
    if draft.validated_targeting_json:
        try:
            vt = ValidatedTargeting.model_validate(draft.validated_targeting_json)
            cities = [
                f"{g.name} (+{g.radius_km} km)" if g.radius_km else g.name
                for g in vt.geo_locations
            ]
            interests = [f"{i.name}" for i in vt.interests]
            age_range = f"{vt.age_min}–{vt.age_max} años"
            platforms = list(vt.publisher_platforms)
        except (ValidationError, ValueError, KeyError):
            cities = []

    welcome_tpl = resolve_whatsapp_welcome_template(
        niche=niche,
        audience_angle=angle,
        business_name=business_name,
    )
    display_label = _human_angle_label(niche if niche != "general" else angle)
    return {
        "id": draft.id,
        "status": draft.status.value,
        "niche": niche,
        "angle": angle,
        "display_label": display_label,
        "product": product,
        "hook": hook,
        "objective": objective_enum.value,
        "objective_label": _human_objective_label(objective_enum),
        "destination": destination,
        "goal": goal,
        "daily_budget": draft.daily_budget,
        "currency": draft.currency,
        "cities": cities,
        "interests": interests,
        "age_range": age_range,
        "platforms": platforms,
        "welcome_template": welcome_tpl,
    }


def validate_web_binding_security(host: str, settings: Settings) -> None:
    """Valida política fail-closed de HTTP Basic Auth según el host de escucha."""
    has_user = bool(settings.web_auth_username)
    has_pass = settings.web_auth_password is not None and bool(
        settings.web_auth_password.get_secret_value()
    )
    if has_user != has_pass:
        raise ConfigurationError(
            "Configura tanto WEB_AUTH_USERNAME como WEB_AUTH_PASSWORD (no solo uno)."
        )
    if host.strip().lower() not in LOCAL_WEB_HOSTS and not settings.has_web_auth_credentials():
        raise ConfigurationError(
            "Acceso bloqueado (fail-closed): para escuchar fuera de 127.0.0.1/localhost "
            "debes configurar WEB_AUTH_USERNAME y WEB_AUTH_PASSWORD."
        )


def _unauthorized_response() -> PlainTextResponse:
    return PlainTextResponse(
        "Unauthorized",
        status_code=401,
        headers={"WWW-Authenticate": 'Basic realm="Growth Suite"'},
    )


def create_app(
    settings: Settings | None = None,
    *,
    db: Database | None = None,
    discovery_meta_client: MetaClient | None = None,
    launch_meta_client: MetaClient | None = None,
    monitor_meta_client: MetaClient | None = None,
    mock: bool = False,
    host: str = "127.0.0.1",
) -> FastAPI:
    """Crea la app FastAPI local garantizando `ENFORCE_PAUSED_ONLY=True`."""
    cfg = settings or get_settings()
    validate_web_binding_security(host, cfg)
    database = db or Database(cfg.db_path)
    database.initialize()

    app = FastAPI(title="Growth Suite — Panel Local", docs_url=None, redoc_url=None)
    templates = Jinja2Templates(directory=str(TEMPLATES_DIR))
    templates.env.globals["human_angle_label"] = _human_angle_label

    @app.middleware("http")
    async def http_basic_auth_middleware(request: Request, call_next: Any) -> Any:
        if not cfg.has_web_auth_credentials():
            return await call_next(request)
        auth_header = request.headers.get("authorization", "")
        if not auth_header.lower().startswith("basic "):
            return _unauthorized_response()
        encoded = auth_header[6:].strip()
        try:
            decoded = base64.b64decode(encoded, validate=True).decode("utf-8")
        except (binascii.Error, ValueError, UnicodeDecodeError):
            return _unauthorized_response()
        username, sep, password = decoded.partition(":")
        if not sep or cfg.web_auth_password is None:
            return _unauthorized_response()
        expected_password = cfg.web_auth_password.get_secret_value()
        user_ok = secrets.compare_digest(
            username.encode("utf-8"), cfg.web_auth_username.encode("utf-8")
        )
        pass_ok = secrets.compare_digest(
            password.encode("utf-8"), expected_password.encode("utf-8")
        )
        if not (user_ok and pass_ok):
            return _unauthorized_response()
        return await call_next(request)

    def _discovery_client() -> MetaClient:
        if discovery_meta_client is not None:
            return discovery_meta_client
        return MockDiscoveryMetaClient(cfg, database) if mock else MetaClient(cfg, database)

    def _launch_client() -> MetaClient:
        if launch_meta_client is not None:
            return launch_meta_client
        return MockLaunchMetaClient(cfg, database) if mock else MetaClient(cfg, database)

    def _monitor_client() -> MetaClient:
        if monitor_meta_client is not None:
            return monitor_meta_client
        return MockMonitorMetaClient(cfg, database) if mock else MetaClient(cfg, database)

    @app.get("/", response_class=HTMLResponse)
    def library_view(
        request: Request,
        angle: str = Query(default=""),
        min_views: int = Query(default=0, ge=0),
        only_promotable: bool = Query(default=False),
        hide_promoted: bool = Query(default=False),
        synced: int | None = Query(default=None),
        error: str | None = Query(default=None),
    ) -> HTMLResponse:
        videos = database.list_organic_videos(
            angle=angle or None,
            min_views=min_views,
            only_promotable=only_promotable,
            hide_promoted=hide_promoted,
            limit=200,
        )
        promoted_ids = database.get_promoted_video_ids()
        return templates.TemplateResponse(
            request=request,
            name="library.html",
            context={
                "active_tab": "library",
                "mock_mode": mock,
                "max_daily_budget": cfg.max_daily_budget,
                "currency": cfg.default_currency,
                "page_id": cfg.meta_page_id or "N/D",
                "videos": videos,
                "promoted_ids": promoted_ids,
                "filters": {
                    "angle": angle,
                    "min_views": min_views,
                    "only_promotable": only_promotable,
                    "hide_promoted": hide_promoted,
                },
                "synced": synced,
                "error": error,
            },
        )

    @app.post("/sync")
    def sync_history() -> RedirectResponse:
        try:
            ranker = OrganicVideoRanker(cfg, database, _discovery_client())
            report = ranker.discover(
                fetch_all=True,
                max_videos=200,
                top=200,
                save_snapshot=True,
                mock=mock,
            )
            return RedirectResponse(
                url=f"/?synced={report.snapshots_saved}",
                status_code=303,
            )
        except (MetaGrowthError, ValidationError, ValueError, OSError) as exc:
            msg = quote(f"Error al sincronizar historial: {exc.__class__.__name__}: {exc}")
            return RedirectResponse(url=f"/?error={msg}", status_code=303)

    def _render_campaign_builder(
        request: Request,
        *,
        video_ids: list[str],
        draft_id: int | None,
        error: str | None = None,
        primary_text: str | None = None,
        daily_budget_str: str | None = None,
        start_time_str: str = "",
        end_time_str: str = "",
    ) -> HTMLResponse:
        drafts_raw = database.list_drafts(limit=50)
        draft_summaries = [
            _build_draft_summary(d, business_name=cfg.business_name) for d in drafts_raw
        ]
        selected_draft = None
        if draft_id is not None:
            selected_draft = next((d for d in draft_summaries if d["id"] == draft_id), None)
        if selected_draft is None and draft_summaries:
            selected_draft = draft_summaries[0]

        selected_videos: list[dict[str, Any]] = []
        any_long = False
        for raw_vid in video_ids:
            vid = raw_vid.strip()
            if not vid:
                continue
            rec = database.get_organic_video(vid)
            if rec is not None:
                is_long = (
                    rec.duration_sec is not None
                    and rec.duration_sec > MAX_STORY_AND_IG_VIDEO_DURATION_SEC
                )
                if is_long:
                    any_long = True
                selected_videos.append(
                    {
                        "meta_video_id": rec.meta_video_id,
                        "thumbnail_url": rec.thumbnail_url,
                        "description": rec.description or rec.title or f"Publicación {vid}",
                        "duration_sec": rec.duration_sec,
                        "views": rec.views,
                        "suggested_angle": rec.suggested_angle,
                        "angle_label": _human_angle_label(rec.suggested_angle),
                        "placement_mode": rec.placement_mode,
                        "is_long": is_long,
                        "story_id": rec.effective_object_story_id,
                        "in_catalog": True,
                    }
                )
            else:
                selected_videos.append(
                    {
                        "meta_video_id": vid,
                        "thumbnail_url": None,
                        "description": "Publicación agregada manualmente por ID",
                        "duration_sec": None,
                        "views": None,
                        "suggested_angle": "general",
                        "angle_label": "General",
                        "placement_mode": "unknown",
                        "is_long": False,
                        "story_id": None,
                        "in_catalog": False,
                    }
                )

        if daily_budget_str is not None and daily_budget_str.strip():
            effective_budget = daily_budget_str.strip()
            try:
                weekly_budget = Decimal(effective_budget) * 7
            except InvalidOperation:
                weekly_budget = Decimal(0)
        elif selected_draft is not None:
            effective_budget = f"{selected_draft['daily_budget']:.2f}"
            weekly_budget = selected_draft["daily_budget"] * 7
        else:
            fallback_budget = min(Decimal("80.00"), cfg.max_daily_budget)
            effective_budget = f"{fallback_budget:.2f}"
            weekly_budget = fallback_budget * 7

        resolved_primary_text = (
            primary_text
            if primary_text is not None
            else (selected_draft["hook"] if selected_draft is not None else "")
        )

        return templates.TemplateResponse(
            request=request,
            name="campaign_new.html",
            context={
                "active_tab": "new",
                "mock_mode": mock,
                "max_daily_budget": cfg.max_daily_budget,
                "currency": cfg.default_currency,
                "page_id": cfg.meta_page_id or "N/D",
                "ad_account_id": cfg.meta_ad_account_id or "N/D",
                "whatsapp_number": cfg.effective_whatsapp_number() or "No configurado",
                "drafts": draft_summaries,
                "selected_draft": selected_draft,
                "selected_videos": selected_videos,
                "video_ids_csv": ",".join(v["meta_video_id"] for v in selected_videos),
                "primary_text": resolved_primary_text,
                "daily_budget": effective_budget,
                "weekly_budget": weekly_budget,
                "start_time_str": start_time_str,
                "end_time_str": end_time_str,
                "auto_fb_only": any_long,
                "error": error,
            },
        )

    @app.get("/campaigns/new", response_class=HTMLResponse)
    def campaign_new_view(
        request: Request,
        video_ids: Annotated[list[str] | None, Query()] = None,
        draft_id: Annotated[int | None, Query()] = None,
    ) -> HTMLResponse:
        expanded: list[str] = []
        for item in video_ids or []:
            for part in item.split(","):
                cleaned = part.strip()
                if cleaned and cleaned not in expanded:
                    expanded.append(cleaned)
        return _render_campaign_builder(
            request,
            video_ids=expanded,
            draft_id=draft_id,
        )

    @app.post("/campaigns/create", response_model=None)
    def campaign_create_action(
        request: Request,
        draft_id: Annotated[int, Form(...)],
        video_ids: Annotated[list[str] | None, Form()] = None,
        extra_video_id: Annotated[str, Form()] = "",
        primary_text: Annotated[str, Form()] = "",
        daily_budget: Annotated[str, Form()] = "",
        start_time: Annotated[str, Form()] = "",
        end_time: Annotated[str, Form()] = "",
        confirmed: Annotated[str, Form()] = "",
    ) -> HTMLResponse | RedirectResponse:
        all_vids: list[str] = []
        for item in video_ids or []:
            for part in item.split(","):
                cleaned = part.strip()
                if cleaned and cleaned not in all_vids:
                    all_vids.append(cleaned)
        if extra_video_id.strip() and extra_video_id.strip() not in all_vids:
            all_vids.append(extra_video_id.strip())

        if confirmed.lower() not in ("on", "true", "1", "yes"):
            return _render_campaign_builder(
                request,
                video_ids=all_vids,
                draft_id=draft_id,
                primary_text=primary_text,
                daily_budget_str=daily_budget,
                start_time_str=start_time,
                end_time_str=end_time,
                error="Debes marcar la casilla de confirmación explícita para crear la campaña en PAUSED.",
            )

        if not all_vids:
            return _render_campaign_builder(
                request,
                video_ids=[],
                draft_id=draft_id,
                primary_text=primary_text,
                daily_budget_str=daily_budget,
                start_time_str=start_time,
                end_time_str=end_time,
                error="Selecciona al menos 1 publicación o captura un ID de video.",
            )

        budget_override: Decimal | None = None
        if daily_budget.strip():
            try:
                budget_override = Decimal(daily_budget.strip())
            except InvalidOperation:
                return _render_campaign_builder(
                    request,
                    video_ids=all_vids,
                    draft_id=draft_id,
                    primary_text=primary_text,
                    daily_budget_str=daily_budget,
                    start_time_str=start_time,
                    end_time_str=end_time,
                    error=f"Presupuesto diario inválido: '{daily_budget}'.",
                )

        try:
            parsed_start = _parse_local_datetime(start_time)
            parsed_end = _parse_local_datetime(end_time)
        except ValueError:
            return _render_campaign_builder(
                request,
                video_ids=all_vids,
                draft_id=draft_id,
                primary_text=primary_text,
                daily_budget_str=daily_budget,
                start_time_str=start_time,
                end_time_str=end_time,
                error="Formato de fecha/hora inválido. Usa el selector de fecha y hora.",
            )

        try:
            builder = CampaignBuilder(cfg, database, _launch_client())
            result = builder.launch(
                draft_id,
                confirmed=True,
                meta_video_ids=all_vids,
                daily_budget_override=budget_override,
                primary_text_override=primary_text.strip() or None,
                start_time=parsed_start,
                end_time=parsed_end,
                strict_policy=True,
                mock=mock,
            )
            return RedirectResponse(
                url=f"/campaigns?created={result.campaign_record_id}",
                status_code=303,
            )
        except (BudgetLimitError, MetaGrowthError, ValidationError, ValueError) as exc:
            return _render_campaign_builder(
                request,
                video_ids=all_vids,
                draft_id=draft_id,
                primary_text=primary_text,
                daily_budget_str=daily_budget,
                start_time_str=start_time,
                end_time_str=end_time,
                error=f"{exc.__class__.__name__}: {exc}",
            )

    @app.get("/campaigns", response_class=HTMLResponse)
    def campaigns_view(
        request: Request,
        created: int | None = Query(default=None),
        monitored: int | None = Query(default=None),
        error: str | None = Query(default=None),
    ) -> HTMLResponse:
        rows: list[dict[str, Any]] = []
        for camp in database.list_campaigns(limit=50):
            assert camp.id is not None
            ads = database.list_campaign_ads(camp.id)
            metrics = database.list_metrics(camp.id)
            latest_metric = metrics[-1] if metrics else None
            rows.append(
                {
                    "campaign": camp,
                    "weekly_budget": camp.daily_budget * 7,
                    "start_display": _format_schedule_dt(camp.start_time),
                    "end_display": _format_schedule_dt(camp.end_time),
                    "ads": ads,
                    "latest_metric": latest_metric,
                }
            )
        return templates.TemplateResponse(
            request=request,
            name="campaigns.html",
            context={
                "active_tab": "campaigns",
                "mock_mode": mock,
                "max_daily_budget": cfg.max_daily_budget,
                "currency": cfg.default_currency,
                "rows": rows,
                "created": created,
                "monitored": monitored,
                "error": error,
            },
        )

    @app.post("/campaigns/monitor")
    def campaigns_monitor_action() -> RedirectResponse:
        try:
            monitor = CostMonitor(cfg, database, _monitor_client())
            reports = monitor.sync_and_evaluate()
            return RedirectResponse(url=f"/campaigns?monitored={len(reports)}", status_code=303)
        except (MetaGrowthError, ValidationError, ValueError, OSError) as exc:
            msg = quote(f"Error ejecutando monitor: {exc.__class__.__name__}: {exc}")
            return RedirectResponse(url=f"/campaigns?error={msg}", status_code=303)

    return app
