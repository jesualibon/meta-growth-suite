"""Discovery y ranking de Reels/videos orgánicos ganadores (solo lectura Graph API v27.0)."""

from __future__ import annotations

import math
from datetime import UTC, date, datetime, timedelta
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from segmenter.campaign_builder import MAX_STORY_AND_IG_VIDEO_DURATION_SEC
from segmenter.intent_parser import detect_audience_angle
from shared.config import Settings
from shared.db import Database
from shared.meta_client import MetaClient
from shared.policy_guard import evaluate_policy_compliance

DiscoveryAngle = Literal["epigenetic_health", "mlm_wellness_business", "hybrid", "general"]
PlacementMode = Literal["facebook_only", "facebook_instagram_stories"]

_ANGLE_MAP: dict[str, DiscoveryAngle] = {
    "wellness_clients": "epigenetic_health",
    "business_partners": "mlm_wellness_business",
    "hybrid": "hybrid",
    "general": "general",
}


class OrganicVideoCandidate(BaseModel):
    """Candidato orgánico evaluado y rankeado para promoción controlada en `PAUSED`."""

    model_config = ConfigDict(extra="forbid")

    rank: int = Field(default=0, ge=0)
    meta_video_id: str
    post_id: str | None = None
    effective_object_story_id: str | None = None
    thumbnail_url: str | None = None
    title: str | None = None
    description: str = ""
    permalink_url: str | None = None
    created_time: datetime | None = None
    age_days: float = Field(default=0.0, ge=0.0)
    duration_sec: float | None = Field(default=None, ge=0.0)
    views: int = Field(default=0, ge=0)
    views_per_day: float = Field(default=0.0, ge=0.0)
    views_delta: int | None = None
    is_eligible_for_promotion: bool | None = None
    already_promoted: bool = False
    video_status: str = "ready"
    placement_mode: PlacementMode = "facebook_instagram_stories"
    suggested_angle: DiscoveryAngle = "general"
    policy_warnings: list[str] = Field(default_factory=list)
    retention_metrics: dict[str, Any] | None = None
    score: float = Field(default=0.0, ge=0.0, le=100.0)
    score_breakdown: dict[str, float] = Field(default_factory=dict)
    reasons: list[str] = Field(default_factory=list)
    suggested_draft_id: int | None = None
    suggested_launch_command: str = ""


class OrganicDiscoveryReport(BaseModel):
    """Resultado consolidado de `cli discover`."""

    model_config = ConfigDict(extra="forbid")

    page_id: str
    scanned_count: int = Field(default=0, ge=0)
    filtered_count: int = Field(default=0, ge=0)
    top_n: int = Field(default=5, ge=1)
    insights_available: bool = False
    snapshots_saved: int = Field(default=0, ge=0)
    candidates: list[OrganicVideoCandidate] = Field(default_factory=list)
    mock: bool = False


class MockDiscoveryMetaClient(MetaClient):
    """Cliente simulado de solo lectura para `cli discover --mock`."""

    def list_page_videos(
        self,
        *,
        limit: int = 25,
        page_id: str | None = None,
        fetch_all: bool = False,
        max_videos: int = 200,
        timeout: float = 15.0,
    ) -> list[dict[str, Any]]:
        now = datetime.now(UTC)
        items = [
            {
                "id": "900001",
                "post_id": "800001",
                "picture": "https://cdn.example/thumbs/900001.jpg",
                "description": "¿Sabías qué hay detrás de la nutrición epigenética y el bienestar celular?",
                "length": 98.7,
                "created_time": (now - timedelta(days=10)).isoformat(),
                "views": 420,
                "permalink_url": "/reel/900001/",
                "status": {"video_status": "ready"},
            },
            {
                "id": "900002",
                "post_id": "800002",
                "picture": "https://cdn.example/thumbs/900002.jpg",
                "description": "Emprende tu proyecto de distribución en bienestar con capacitación y liderazgo.",
                "length": 48.0,
                "created_time": (now - timedelta(days=6)).isoformat(),
                "views": 310,
                "permalink_url": "/reel/900002/",
                "status": {"video_status": "ready"},
            },
            {
                "id": "900003",
                "post_id": "800003",
                "picture": "https://cdn.example/thumbs/900003.jpg",
                "description": "Testimonio de bienestar celular en suplementos epigenéticos para uso diario.",
                "length": 140.5,
                "created_time": (now - timedelta(days=95)).isoformat(),
                "views": 1350,
                "permalink_url": "/reel/900003/",
                "status": {"video_status": "ready"},
            },
            {
                "id": "900004",
                "post_id": "800004",
                "picture": "https://cdn.example/thumbs/900004.jpg",
                "description": "Video recién publicado de salud y bienestar integral.",
                "length": 55.0,
                "created_time": (now - timedelta(hours=4)).isoformat(),
                "views": 18,
                "permalink_url": "/reel/900004/",
                "status": {"video_status": "ready"},
            },
            {
                "id": "900005",
                "post_id": "800005",
                "picture": "https://cdn.example/thumbs/900005.jpg",
                "description": "Publicación de suplementos con bloqueo promocional simulado.",
                "length": 42.0,
                "created_time": (now - timedelta(days=15)).isoformat(),
                "views": 260,
                "permalink_url": "/reel/900005/",
                "status": {"video_status": "ready"},
            },
        ]
        return items[: (max_videos if fetch_all else limit)]

    def list_published_posts(
        self,
        *,
        limit: int = 40,
        page_id: str | None = None,
        fetch_all: bool = False,
        max_posts: int = 400,
        timeout: float = 15.0,
    ) -> list[dict[str, Any]]:
        pid = (page_id or self.settings.meta_page_id or "100000000000000").strip()
        # 900003 deliberadamente fuera del lote reciente para ejercitar fallback puntual
        return [
            {
                "id": f"{pid}_800001",
                "is_eligible_for_promotion": True,
                "attachments": {"data": [{"target": {"id": "900001"}}]},
            },
            {
                "id": f"{pid}_800002",
                "is_eligible_for_promotion": True,
                "attachments": {"data": [{"target": {"id": "900002"}}]},
            },
            {
                "id": f"{pid}_800004",
                "is_eligible_for_promotion": True,
                "attachments": {"data": [{"target": {"id": "900004"}}]},
            },
            {
                "id": f"{pid}_800005",
                "is_eligible_for_promotion": False,
                "attachments": {"data": [{"target": {"id": "900005"}}]},
            },
        ][: (max_posts if fetch_all else limit)]

    def get_post_promotion_eligibility(
        self,
        story_id: str,
        *,
        timeout: float = 10.0,
    ) -> bool | None:
        if story_id.endswith("_800003"):
            return True
        if story_id.endswith("_800005"):
            return False
        return None

    def get_video_insights_optional(
        self,
        meta_video_id: str,
        *,
        timeout: float = 10.0,
    ) -> dict[str, Any] | None:
        return None


def _parse_iso_datetime(raw: str | None) -> datetime | None:
    if not raw or not isinstance(raw, str):
        return None
    normalized = raw.strip()
    if normalized.endswith("+0000"):
        normalized = normalized[:-5] + "+00:00"
    elif normalized.endswith("Z"):
        normalized = normalized[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(normalized)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _format_story_id(page_id: str, raw_post_id: str | None) -> str | None:
    if not raw_post_id:
        return None
    cleaned = raw_post_id.strip()
    if not cleaned:
        return None
    if "_" in cleaned:
        return cleaned
    return f"{page_id}_{cleaned}"


def _build_launch_command(
    *,
    draft_id: int | None,
    story_id: str | None,
    meta_video_id: str,
    placement_mode: PlacementMode,
) -> str:
    parts = [
        ".venv/bin/cli launch",
        f"--draft-id {draft_id if draft_id is not None else '<DRAFT_ID>'}",
    ]
    if story_id:
        parts.append(f"--story-id {story_id}")
    parts.append(f"--meta-video-id {meta_video_id}")
    if placement_mode == "facebook_only":
        parts.append("--facebook-only")
    parts.append("--strict-policy")
    return " ".join(parts)


class OrganicVideoRanker:
    """Evalúa, puntúa y sugiere comandos de promoción para videos orgánicos de la Página."""

    def __init__(
        self,
        settings: Settings,
        db: Database,
        meta_client: MetaClient,
        *,
        now_utc: datetime | None = None,
    ) -> None:
        self.settings = settings
        self.db = db
        self.meta_client = meta_client
        self._now_utc = now_utc

    def discover(
        self,
        *,
        limit: int = 20,
        top: int = 5,
        angle: str | None = None,
        min_views: int = 0,
        max_duration: float | None = None,
        only_promotable: bool = False,
        save_snapshot: bool = False,
        fetch_all: bool = False,
        max_videos: int = 200,
        mock: bool = False,
    ) -> OrganicDiscoveryReport:
        """Lista, rankea y opcionalmente guarda snapshots diarios sin escribir en Meta."""
        page_id = (self.settings.meta_page_id or "").strip()
        if not page_id and mock:
            page_id = "100000000000000"
        now = self._now_utc or datetime.now(UTC)
        today: date = now.date()

        videos = self.meta_client.list_page_videos(
            limit=limit,
            page_id=page_id,
            fetch_all=fetch_all,
            max_videos=max_videos,
        )
        posts = self.meta_client.list_published_posts(
            limit=max(limit * 2, 40),
            page_id=page_id,
            fetch_all=fetch_all,
            max_posts=max(max_videos * 2, 400),
        )
        promoted_ids = self.db.get_promoted_video_ids()

        # Mapa rápido de elegibilidad promocional por video_id y story_id
        eligibility_by_video: dict[str, bool] = {}
        eligibility_by_story: dict[str, bool] = {}
        story_by_video: dict[str, str] = {}
        for post in posts:
            post_story_id = str(post.get("id") or "").strip()
            elig_raw = post.get("is_eligible_for_promotion")
            if post_story_id and isinstance(elig_raw, bool):
                eligibility_by_story[post_story_id] = elig_raw
            attachments = post.get("attachments", {})
            if isinstance(attachments, dict):
                att_data = attachments.get("data", [])
                if isinstance(att_data, list):
                    for att in att_data:
                        target = att.get("target", {}) if isinstance(att, dict) else {}
                        tid = str(target.get("id") or "").strip() if isinstance(target, dict) else ""
                        if tid and tid.isdigit():
                            if post_story_id:
                                story_by_video[tid] = post_story_id
                            if isinstance(elig_raw, bool):
                                eligibility_by_video[tid] = elig_raw

        draft_cache: dict[str, int | None] = {}
        angle_filter = angle.strip().lower() if angle and angle.strip() else None

        prepared: list[tuple[OrganicVideoCandidate, float, float]] = []
        for raw in videos:
            vid = str(raw.get("id") or "").strip()
            if not vid:
                continue
            status_obj = raw.get("status")
            video_status = (
                str(status_obj.get("video_status") or "ready")
                if isinstance(status_obj, dict)
                else str(status_obj or "ready")
            )
            if video_status.lower() != "ready":
                continue

            views = max(0, int(raw.get("views") or 0))
            if views < min_views:
                continue

            raw_len = raw.get("length")
            duration_sec = float(raw_len) if raw_len is not None else None
            if max_duration is not None and duration_sec is not None and duration_sec > max_duration:
                continue

            description = str(raw.get("description") or "").strip()
            title = str(raw.get("title")).strip() if raw.get("title") else None
            raw_angle = detect_audience_angle(f"{title or ''} {description}")
            suggested_angle: DiscoveryAngle = _ANGLE_MAP.get(raw_angle, "general")
            if angle_filter and suggested_angle != angle_filter:
                continue

            raw_post_id = str(raw.get("post_id")).strip() if raw.get("post_id") else None
            story_id = _format_story_id(page_id, raw_post_id) or story_by_video.get(vid)
            is_eligible: bool | None = eligibility_by_video.get(vid)
            if is_eligible is None and story_id is not None:
                is_eligible = eligibility_by_story.get(story_id)

            created_dt = _parse_iso_datetime(raw.get("created_time"))
            age_days = max((now - created_dt).total_seconds() / 86400.0, 0.0) if created_dt else 90.0
            # Velocidad suavizada: evita que videos recién publicados con pocas vistas lideren
            views_per_day = round(views / (age_days + 7.0), 4)
            log_views = math.log10(views + 1)
            freshness = 1.0 if age_days <= 30.0 else (0.6 if age_days <= 90.0 else 0.3)

            prev_snap = self.db.get_previous_organic_snapshot(vid, before_date=today)
            views_delta = (views - prev_snap.views) if prev_snap is not None else None

            placement_mode: PlacementMode = (
                "facebook_only"
                if (duration_sec is not None and duration_sec > MAX_STORY_AND_IG_VIDEO_DURATION_SEC)
                else "facebook_instagram_stories"
            )

            # Policy guard estrictamente informativo (nunca excluye testimonios del ranking)
            policy_report = evaluate_policy_compliance(
                {"description": description, "title": title or ""}
            )

            if suggested_angle not in draft_cache:
                draft_cache[suggested_angle] = self.db.get_latest_draft_id_for_angle(suggested_angle)
            draft_id = draft_cache[suggested_angle]

            permalink_raw = raw.get("permalink_url")
            permalink_url: str | None = None
            if isinstance(permalink_raw, str) and permalink_raw.strip():
                p = permalink_raw.strip()
                permalink_url = p if p.startswith("http") else f"https://www.facebook.com{p}"

            thumb_raw = raw.get("picture")
            thumbnail_url = str(thumb_raw).strip() if isinstance(thumb_raw, str) and thumb_raw.strip() else None
            already_promoted = (
                vid in promoted_ids
                or (story_id is not None and story_id in promoted_ids)
                or (raw_post_id is not None and raw_post_id in promoted_ids)
            )

            candidate = OrganicVideoCandidate(
                meta_video_id=vid,
                post_id=raw_post_id,
                effective_object_story_id=story_id,
                thumbnail_url=thumbnail_url,
                title=title,
                description=description,
                permalink_url=permalink_url,
                created_time=created_dt,
                age_days=round(age_days, 2),
                duration_sec=round(duration_sec, 2) if duration_sec is not None else None,
                views=views,
                views_per_day=views_per_day,
                views_delta=views_delta,
                is_eligible_for_promotion=is_eligible,
                already_promoted=already_promoted,
                video_status=video_status,
                placement_mode=placement_mode,
                suggested_angle=suggested_angle,
                policy_warnings=list(policy_report.warnings),
                suggested_draft_id=draft_id,
                suggested_launch_command=_build_launch_command(
                    draft_id=draft_id,
                    story_id=story_id,
                    meta_video_id=vid,
                    placement_mode=placement_mode,
                ),
            )
            prepared.append((candidate, log_views, freshness))

        max_vel = max((item[0].views_per_day for item in prepared), default=0.0)
        max_log = max((item[1] for item in prepared), default=0.0)

        scored: list[OrganicVideoCandidate] = []
        for candidate, log_views, freshness in prepared:
            norm_vel = (candidate.views_per_day / max_vel) if max_vel > 0 else 0.0
            norm_vol = (log_views / max_log) if max_log > 0 else 0.0
            vel_pts = round(55.0 * norm_vel, 2)
            vol_pts = round(35.0 * norm_vol, 2)
            fresh_pts = round(10.0 * freshness, 2)
            delta_pts = (
                round(min(5.0, candidate.views_delta / 20.0), 2)
                if candidate.views_delta is not None and candidate.views_delta > 0
                else 0.0
            )
            total_score = round(min(100.0, vel_pts + vol_pts + fresh_pts + delta_pts), 2)
            breakdown = {
                "velocity_pts": vel_pts,
                "volume_pts": vol_pts,
                "freshness_pts": fresh_pts,
                "delta_bonus_pts": delta_pts,
            }
            scored.append(
                candidate.model_copy(
                    update={"score": total_score, "score_breakdown": breakdown}
                )
            )

        scored.sort(key=lambda c: (c.score, c.views), reverse=True)

        # Ajuste 2: consultar elegibilidad puntual solo para el pool preseleccionado del Top
        preselect_count = max(top * 2, top + 3)
        enriched: list[OrganicVideoCandidate] = []
        for idx, candidate in enumerate(scored):
            if (
                idx < preselect_count
                and candidate.is_eligible_for_promotion is None
                and candidate.effective_object_story_id is not None
            ):
                fetched_elig = self.meta_client.get_post_promotion_eligibility(
                    candidate.effective_object_story_id
                )
                if fetched_elig is not None:
                    candidate = candidate.model_copy(
                        update={"is_eligible_for_promotion": fetched_elig}
                    )
            reasons: list[str] = [
                f"Tracción: {candidate.views:,} vistas ({candidate.views_per_day:.1f} v/día suavizada)",
            ]
            if candidate.views_delta is not None and candidate.views_delta > 0:
                reasons.append(f"Crecimiento reciente: +{candidate.views_delta:,} vistas vs snapshot previo")
            if candidate.is_eligible_for_promotion is True:
                reasons.append("Elegible para promoción en Meta")
            elif candidate.is_eligible_for_promotion is False:
                reasons.append("No elegible para promoción en Meta")
            else:
                reasons.append("Listo (elegibilidad se valida al crear el anuncio)")
            if candidate.placement_mode == "facebook_only":
                reasons.append(f"Solo Facebook (feed y Reels) por durar {candidate.duration_sec:.0f}s (>60s)")
            else:
                reasons.append("Apto para Facebook, Instagram y Stories (≤60s)")
            reasons.append("Ya pautado anteriormente" if candidate.already_promoted else "Disponible (sin pauta previa)")
            enriched.append(candidate.model_copy(update={"reasons": reasons}))

        if only_promotable:
            filtered = [c for c in enriched if c.is_eligible_for_promotion is not False]
        else:
            filtered = enriched

        # Sondear /video_insights solo una vez en el candidato #1 (evita gastar cuota si falta read_insights)
        insights_available = False
        if filtered:
            top1_insights = self.meta_client.get_video_insights_optional(filtered[0].meta_video_id)
            if top1_insights:
                insights_available = True
                filtered[0] = filtered[0].model_copy(update={"retention_metrics": top1_insights})

        snapshots_saved = 0
        if save_snapshot:
            for cand in filtered:
                self.db.save_organic_snapshot(
                    page_id=page_id,
                    meta_video_id=cand.meta_video_id,
                    post_id=cand.post_id,
                    effective_object_story_id=cand.effective_object_story_id,
                    snapshot_date=today,
                    views=cand.views,
                    duration_sec=cand.duration_sec,
                    is_eligible_for_promotion=cand.is_eligible_for_promotion,
                    suggested_angle=cand.suggested_angle,
                    score=cand.score,
                    raw_json={
                        "views_per_day": cand.views_per_day,
                        "age_days": cand.age_days,
                        "placement_mode": cand.placement_mode,
                        "policy_warning_count": len(cand.policy_warnings),
                    },
                )
                self.db.upsert_organic_video(
                    meta_video_id=cand.meta_video_id,
                    page_id=page_id,
                    post_id=cand.post_id,
                    effective_object_story_id=cand.effective_object_story_id,
                    thumbnail_url=cand.thumbnail_url,
                    title=cand.title,
                    description=cand.description,
                    permalink_url=cand.permalink_url,
                    created_time=cand.created_time,
                    duration_sec=cand.duration_sec,
                    views=cand.views,
                    views_per_day=cand.views_per_day,
                    views_delta=cand.views_delta,
                    is_eligible_for_promotion=cand.is_eligible_for_promotion,
                    video_status=cand.video_status,
                    placement_mode=cand.placement_mode,
                    suggested_angle=cand.suggested_angle,
                    policy_warnings=cand.policy_warnings,
                    score=cand.score,
                    score_breakdown=cand.score_breakdown,
                    reasons=cand.reasons,
                )
                snapshots_saved += 1

        top_candidates = [
            cand.model_copy(update={"rank": idx})
            for idx, cand in enumerate(filtered[:top], start=1)
        ]

        return OrganicDiscoveryReport(
            page_id=page_id,
            scanned_count=len(videos),
            filtered_count=len(filtered),
            top_n=top,
            insights_available=insights_available,
            snapshots_saved=snapshots_saved,
            candidates=top_candidates,
            mock=mock or isinstance(self.meta_client, MockDiscoveryMetaClient),
        )
