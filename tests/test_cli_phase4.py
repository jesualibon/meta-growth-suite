"""Smoke tests CLI para `cli monitor` y `cli winners` (list, save, apply)."""

from __future__ import annotations

import json
from pathlib import Path

from typer.testing import CliRunner

from cli.main import app
from shared.db import Database
from shared.models import VideoStatus

runner = CliRunner()


def test_cli_monitor_and_winners_lifecycle_mock(tmp_path: Path) -> None:
    db_path = tmp_path / "phase4_cli.db"
    env_file = tmp_path / ".env"
    env_file.write_text(
        f"DB_PATH={db_path}\n"
        "MAX_DAILY_BUDGET=20.00\n"
        "DEFAULT_CURRENCY=USD\n"
        "META_PAGE_ID=987654321\n",
        encoding="utf-8",
    )

    db = Database(db_path)
    db.initialize()
    video = db.upsert_video(
        local_path=str(tmp_path / "reel.mp4"),
        processed_path=str(tmp_path / "reel.mp4"),
        file_sha256="e" * 64,
        meta_video_id="vid_e",
        effective_object_story_id="987654321_story_e",
        status=VideoStatus.PUBLISHED,
    )
    assert video.id is not None

    plan_res = runner.invoke(
        app,
        [
            "plan",
            "Cursos de repostería artesanal en Monterrey por WhatsApp",
            "--budget",
            "12.00",
            "--video-id",
            str(video.id),
            "--mock",
            "--env-file",
            str(env_file),
            "--json-output",
        ],
    )
    assert plan_res.exit_code == 0, plan_res.output
    draft_id = json.loads(plan_res.output)["draft_id"]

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
    campaign_id = json.loads(launch_res.output)["campaign_record_id"]

    # 1. cli monitor --mock
    mon_res = runner.invoke(
        app,
        [
            "monitor",
            "--campaign-id",
            str(campaign_id),
            "--mock",
            "--env-file",
            str(env_file),
            "--json-output",
        ],
    )
    assert mon_res.exit_code == 0, mon_res.output
    mon_data = json.loads(mon_res.output)
    assert len(mon_data) == 1
    assert mon_data[0]["metrics_recorded"] == 3
    assert mon_data[0]["total_conversations"] > 0

    # 2. cli winners save
    save_res = runner.invoke(
        app,
        [
            "winners",
            "save",
            "--campaign-id",
            str(campaign_id),
            "--niche",
            "Repostería artesanal",
            "--country",
            "MX",
            "--env-file",
            str(env_file),
            "--json-output",
        ],
    )
    assert save_res.exit_code == 0, save_res.output
    winner_id = json.loads(save_res.output)["id"]

    # 3. cli winners list
    list_res = runner.invoke(
        app,
        ["winners", "list", "--env-file", str(env_file), "--json-output"],
    )
    assert list_res.exit_code == 0, list_res.output
    winners = json.loads(list_res.output)
    assert len(winners) == 1
    assert winners[0]["id"] == winner_id

    # 4. cli winners apply (válido y rechazo por presupuesto excesivo)
    apply_res = runner.invoke(
        app,
        [
            "winners",
            "apply",
            str(winner_id),
            "--budget",
            "15.00",
            "--video-id",
            str(video.id),
            "--env-file",
            str(env_file),
            "--json-output",
        ],
    )
    assert apply_res.exit_code == 0, apply_res.output
    applied = json.loads(apply_res.output)
    assert applied["status"] == "VALIDATED"
    assert applied["draft_id"] != draft_id

    bad_apply = runner.invoke(
        app,
        [
            "winners",
            "apply",
            str(winner_id),
            "--budget",
            "50.00",
            "--env-file",
            str(env_file),
        ],
    )
    assert bad_apply.exit_code == 1
    assert "BudgetLimitError" in bad_apply.output
