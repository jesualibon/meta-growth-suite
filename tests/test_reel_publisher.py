"""Pruebas unitarias de `publisher/reel_publisher.py`."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import httpx
import pytest

from publisher.reel_publisher import MockPublishMetaClient, ReelPublisher
from publisher.video_processor import VideoProcessor
from shared.config import Settings
from shared.db import Database
from shared.meta_client import MetaClient
from shared.models import VideoStatus


def _mock_probe_and_encode(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        exe = Path(cmd[0]).name
        if exe == "ffmpeg":
            output_file = Path(cmd[-1])
            output_file.parent.mkdir(parents=True, exist_ok=True)
            output_file.write_bytes(b"reel-video-binary")
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if exe == "ffprobe":
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout=json.dumps(
                    {
                        "streams": [
                            {"codec_type": "video", "codec_name": "h264", "width": 1080, "height": 1920},
                            {"codec_type": "audio", "codec_name": "aac"},
                        ],
                        "format": {"duration": "12.5", "size": "17"},
                    }
                ),
                stderr="",
            )
        raise AssertionError(f"Comando inesperado: {cmd}")

    monkeypatch.setattr("publisher.video_processor.subprocess.run", fake_run)


def test_reel_publisher_three_step_upload_and_sqlite_persistence(
    tmp_path: Path,
    settings: Settings,
    tmp_db: Database,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _mock_probe_and_encode(monkeypatch)
    src = tmp_path / "Oferta Café.mp4"
    src.write_bytes(b"raw-video")

    steps: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path.endswith("/987654321"):
            assert "access_token" in request.url.params.get("fields", "")
            steps.append("page_token")
            return httpx.Response(
                200,
                json={"id": "987654321", "name": "Tienda MX", "access_token": "EAApageToken123"},
            )
        if request.url.host == "graph.facebook.com" and request.url.path.endswith("/987654321/video_reels"):
            assert request.headers.get("Authorization") == "Bearer EAApageToken123"
            body = request.content.decode("utf-8")
            if "upload_phase=start" in body:
                steps.append("start")
                return httpx.Response(
                    200,
                    json={
                        "video_id": "555000111",
                        "upload_url": "https://rupload.facebook.com/video-upload/v27.0/555000111",
                    },
                )
            if "upload_phase=finish" in body:
                steps.append("finish")
                return httpx.Response(200, json={"success": True, "post_id": "888777666"})
        if request.url.host == "rupload.facebook.com":
            assert request.headers.get("Authorization") == "OAuth EAApageToken123"
            steps.append("upload")
            assert request.headers.get("offset") == "0"
            assert request.headers.get("file_size") == str(len(b"reel-video-binary"))
            return httpx.Response(200, json={"success": True})
        return httpx.Response(404)

    http = httpx.Client(transport=httpx.MockTransport(handler))
    meta = MetaClient(settings=settings, db=tmp_db, http_client=http)
    publisher = ReelPublisher(
        settings=settings,
        db=tmp_db,
        meta_client=meta,
        processor=VideoProcessor(output_dir=tmp_path / "processed"),
    )

    result = publisher.publish(src, caption="Cotiza tu pedido por WhatsApp hoy")
    assert steps == ["page_token", "start", "upload", "finish"]
    assert result.meta_video_id == "555000111"
    assert result.effective_object_story_id == "987654321_888777666"
    assert result.reused_existing is False

    saved = tmp_db.get_video(result.video_id)
    assert saved is not None
    assert saved.status == VideoStatus.PUBLISHED
    assert saved.effective_object_story_id == "987654321_888777666"

    # Re-publicar el mismo archivo reutiliza el registro sin re-subir
    reused = publisher.publish(src, caption="Otro caption")
    assert reused.reused_existing is True
    assert reused.video_id == result.video_id
    assert steps == ["page_token", "start", "upload", "finish"]


def test_mock_publish_meta_client_offline(
    tmp_path: Path,
    settings: Settings,
    tmp_db: Database,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _mock_probe_and_encode(monkeypatch)
    src = tmp_path / "demo.mp4"
    src.write_bytes(b"raw")

    publisher = ReelPublisher(
        settings=settings,
        db=tmp_db,
        meta_client=MockPublishMetaClient(settings=settings, db=tmp_db),
        processor=VideoProcessor(output_dir=tmp_path / "processed"),
    )
    result = publisher.publish(src, caption="Reel de prueba", mock=True)
    assert result.mock is True
    assert result.effective_object_story_id.startswith("987654321_")
