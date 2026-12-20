"""Publicación automatizada de Reels en Página de Facebook y registro en SQLite."""

from __future__ import annotations

import hashlib
from pathlib import Path

from pydantic import BaseModel, ConfigDict

from publisher.video_processor import VideoProcessor
from shared.config import Settings
from shared.db import Database
from shared.meta_client import MetaClient
from shared.models import VideoStatus
from shared.policy_guard import enforce_policy_compliance


class ReelPublishResult(BaseModel):
    """Resultado estructurado de publicación y registro en tabla `videos`."""

    model_config = ConfigDict(extra="forbid")

    video_id: int
    meta_video_id: str
    post_id: str
    effective_object_story_id: str
    local_path: str
    processed_path: str
    sanitized_filename: str
    duration_sec: float
    width: int
    height: int
    size_bytes: int
    reused_existing: bool = False
    policy_warnings: list[str] = []
    mock: bool = False


class MockPublishMetaClient(MetaClient):
    """Cliente simulado de publicación de Reels para `cli publish --mock` sin red."""

    def publish_page_reel(
        self,
        *,
        video_path: Path,
        caption: str,
        page_id: str | None = None,
        timeout: float = 120.0,
    ) -> dict[str, str]:
        target_page = (page_id or self.settings.meta_page_id or "100000000000000").strip()
        seed = f"{target_page}:{video_path.name}:{caption}".encode()
        digits = str(int(hashlib.sha256(seed).hexdigest()[:12], 16))
        meta_video_id = f"90{digits[:10]}"
        post_suffix = f"10{digits[:10]}"
        effective_story_id = f"{target_page}_{post_suffix}"
        return {
            "meta_video_id": meta_video_id,
            "post_id": effective_story_id,
            "effective_object_story_id": effective_story_id,
        }


class ReelPublisher:
    """Orquesta procesamiento FFmpeg, subida Reel a Meta y persistencia en SQLite."""

    def __init__(
        self,
        settings: Settings,
        db: Database,
        meta_client: MetaClient,
        processor: VideoProcessor | None = None,
    ) -> None:
        self.settings = settings
        self.db = db
        self.meta_client = meta_client
        self.processor = processor or VideoProcessor(
            ffmpeg_path=settings.ffmpeg_path,
            ffprobe_path=settings.ffprobe_path,
        )

    def publish(
        self,
        video_path: Path | str,
        *,
        caption: str,
        skip_encode: bool = False,
        output_dir: Path | None = None,
        strict_policy: bool = False,
        mock: bool = False,
    ) -> ReelPublishResult:
        """Procesa el video, lo publica como Reel en Meta y guarda `effective_object_story_id`."""
        cleaned_caption = caption.strip()
        if not cleaned_caption:
            raise ValueError("El texto/caption del Reel no puede estar vacío.")

        policy_report = enforce_policy_compliance(
            {"caption": cleaned_caption},
            strict=strict_policy,
        )

        metadata = self.processor.process(
            video_path,
            skip_encode=skip_encode,
            output_dir=output_dir,
        )

        existing = self.db.get_video_by_sha256(metadata.file_sha256)
        if (
            existing is not None
            and existing.id is not None
            and existing.status == VideoStatus.PUBLISHED
            and existing.effective_object_story_id
        ):
            return ReelPublishResult(
                video_id=existing.id,
                meta_video_id=existing.meta_video_id or "",
                post_id=existing.effective_object_story_id,
                effective_object_story_id=existing.effective_object_story_id,
                local_path=existing.local_path,
                processed_path=existing.processed_path or str(metadata.processed_path),
                sanitized_filename=metadata.sanitized_filename,
                duration_sec=existing.duration_sec or metadata.duration_sec,
                width=existing.width or metadata.width,
                height=existing.height or metadata.height,
                size_bytes=metadata.size_bytes,
                reused_existing=True,
                policy_warnings=list(policy_report.warnings),
                mock=mock or isinstance(self.meta_client, MockPublishMetaClient),
            )

        self.db.upsert_video(
            local_path=str(metadata.source_path),
            processed_path=str(metadata.processed_path),
            file_sha256=metadata.file_sha256,
            duration_sec=metadata.duration_sec,
            width=metadata.width,
            height=metadata.height,
            status=VideoStatus.PROCESSED,
        )

        try:
            publish_info = self.meta_client.publish_page_reel(
                video_path=metadata.processed_path,
                caption=cleaned_caption,
            )
        except Exception:
            self.db.upsert_video(
                local_path=str(metadata.source_path),
                processed_path=str(metadata.processed_path),
                file_sha256=metadata.file_sha256,
                duration_sec=metadata.duration_sec,
                width=metadata.width,
                height=metadata.height,
                status=VideoStatus.FAILED,
            )
            raise

        saved = self.db.upsert_video(
            local_path=str(metadata.source_path),
            processed_path=str(metadata.processed_path),
            file_sha256=metadata.file_sha256,
            duration_sec=metadata.duration_sec,
            width=metadata.width,
            height=metadata.height,
            meta_video_id=publish_info["meta_video_id"],
            effective_object_story_id=publish_info["effective_object_story_id"],
            status=VideoStatus.PUBLISHED,
        )
        assert saved.id is not None

        return ReelPublishResult(
            video_id=saved.id,
            meta_video_id=publish_info["meta_video_id"],
            post_id=publish_info["post_id"],
            effective_object_story_id=publish_info["effective_object_story_id"],
            local_path=saved.local_path,
            processed_path=saved.processed_path or str(metadata.processed_path),
            sanitized_filename=metadata.sanitized_filename,
            duration_sec=metadata.duration_sec,
            width=metadata.width,
            height=metadata.height,
            size_bytes=metadata.size_bytes,
            reused_existing=False,
            policy_warnings=list(policy_report.warnings),
            mock=mock or isinstance(self.meta_client, MockPublishMetaClient),
        )
