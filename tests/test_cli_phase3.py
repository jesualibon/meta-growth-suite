"""Smoke tests CLI para `cli publish` y `cli launch` en modo `--mock`."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

from typer.testing import CliRunner

from cli.main import app
from shared.db import Database
from shared.models import DraftStatus, VideoStatus

runner = CliRunner()


def _create_tiny_mp4(path: Path) -> None:
    proc = subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "color=c=blue:s=360x640:d=1",
            "-f",
            "lavfi",
            "-i",
            "anullsrc=r=44100:cl=mono",
            "-t",
            "1",
            "-c:v",
            "libx264",
            "-c:a",
            "aac",
            str(path),
        ],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr


def test_cli_publish_and_launch_end_to_end_mock(tmp_path: Path) -> None:
    db_path = tmp_path / "phase3_e2e.db"
    env_file = tmp_path / ".env"
    env_file.write_text(
        f"DB_PATH={db_path}\n"
        "MAX_DAILY_BUDGET=20.00\n"
        "DEFAULT_CURRENCY=USD\n"
        "META_PAGE_ID=987654321\n"
        "META_WHATSAPP_NUMBER=+5215512345678\n",
        encoding="utf-8",
    )

    video_src = tmp_path / "Promoción Café Especial!.mp4"
    _create_tiny_mp4(video_src)

    # 1. cli publish --mock (procesamiento real con ffmpeg + subida mockeada)
    pub_res = runner.invoke(
        app,
        [
            "publish",
            str(video_src),
            "--caption",
            "Escríbenos por WhatsApp para pedir tu café de especialidad",
            "--output-dir",
            str(tmp_path / "processed"),
            "--mock",
            "--env-file",
            str(env_file),
            "--json-output",
        ],
    )
    assert pub_res.exit_code == 0, pub_res.output
    pub_data = json.loads(pub_res.output)
    video_id = pub_data["video_id"]
    assert pub_data["sanitized_filename"] == "promocion_cafe_especial_reel_9x16.mp4"
    assert pub_data["width"] == 1080
    assert pub_data["height"] == 1920
    assert pub_data["effective_object_story_id"].startswith("987654321_")

    # 2. cli plan --mock vinculado al video publicado
    plan_res = runner.invoke(
        app,
        [
            "plan",
            "Café de especialidad en Monterrey por WhatsApp",
            "--budget",
            "12.00",
            "--video-id",
            str(video_id),
            "--mock",
            "--env-file",
            str(env_file),
            "--json-output",
        ],
    )
    assert plan_res.exit_code == 0, plan_res.output
    draft_id = json.loads(plan_res.output)["draft_id"]

    # 3. Cancelación interactiva sin --yes no escribe campaña
    cancel_res = runner.invoke(
        app,
        [
            "launch",
            "--draft-id",
            str(draft_id),
            "--mock",
            "--env-file",
            str(env_file),
        ],
        input="n\n",
    )
    assert cancel_res.exit_code == 1
    assert "cancelado" in cancel_res.output.lower()

    # 4. cli launch --yes --mock crea campaña PAUSED reutilizando prueba social
    launch_res = runner.invoke(
        app,
        [
            "launch",
            "--draft-id",
            str(draft_id),
            "--yes",
            "--mock",
            "--env-file",
            str(env_file),
            "--json-output",
        ],
    )
    assert launch_res.exit_code == 0, launch_res.output
    launch_data = json.loads(launch_res.output)
    assert launch_data["status"] == "PAUSED"
    assert launch_data["creative_source_type"] == "effective_object_story_id"
    assert launch_data["effective_object_story_id"] == pub_data["effective_object_story_id"]
    assert launch_data["uploaded_ad_video_id"] is None

    db = Database(db_path)
    video_rec = db.get_video(video_id)
    draft_rec = db.get_draft(draft_id)
    assert video_rec is not None and video_rec.status == VideoStatus.PUBLISHED
    assert draft_rec is not None and draft_rec.status == DraftStatus.LAUNCHED

    # 5. Reintento con mismo draft_id es bloqueado por idempotencia
    dup_res = runner.invoke(
        app,
        [
            "launch",
            "--draft-id",
            str(draft_id),
            "--yes",
            "--mock",
            "--env-file",
            str(env_file),
        ],
    )
    assert dup_res.exit_code == 1
    assert "IdempotencyConflictError" in dup_res.output


def test_cli_launch_with_existing_story_id_mock(tmp_path: Path) -> None:
    db_path = tmp_path / "story_id_launch.db"
    env_file = tmp_path / ".env"
    env_file.write_text(
        f"DB_PATH={db_path}\n"
        "MAX_DAILY_BUDGET=300.00\n"
        "DEFAULT_CURRENCY=MXN\n"
        "META_PAGE_ID=100000000000000\n",
        encoding="utf-8",
    )
    plan_res = runner.invoke(
        app,
        [
            "plan",
            "Suplementos de bienestar celular en Mérida por WhatsApp",
            "--budget",
            "80",
            "--mode",
            "whatsapp",
            "--mock",
            "--env-file",
            str(env_file),
            "--json-output",
        ],
    )
    assert plan_res.exit_code == 0, plan_res.output
    draft_id = json.loads(plan_res.output)["draft_id"]

    story_id = "100000000000000_900000000000021"
    launch_res = runner.invoke(
        app,
        [
            "launch",
            "--draft-id",
            str(draft_id),
            "--story-id",
            story_id,
            "--yes",
            "--mock",
            "--env-file",
            str(env_file),
            "--json-output",
        ],
    )
    assert launch_res.exit_code == 0, launch_res.output
    launch_data = json.loads(launch_res.output)
    assert launch_data["status"] == "PAUSED"
    assert launch_data["video_id"] is None
    assert launch_data["effective_object_story_id"] == story_id
    assert launch_data["creative_source_type"] == "effective_object_story_id"
