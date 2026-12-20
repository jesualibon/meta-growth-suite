"""Smoke tests CLI para perfiles de bienestar/distribución, --exclude-interest y --strict-policy."""

from __future__ import annotations

import json
from pathlib import Path

from typer.testing import CliRunner

from cli.main import app
from shared.db import Database
from shared.models import DraftStatus, VideoStatus

runner = CliRunner()


def test_cli_plan_mock_partners_and_wellness_angles_with_topic_and_exclusion(tmp_path: Path) -> None:
    db_path = tmp_path / "prod_profiles.db"
    env_file = tmp_path / ".env"
    env_file.write_text(
        f"DB_PATH={db_path}\nMAX_DAILY_BUDGET=300.00\nDEFAULT_CURRENCY=MXN\n",
        encoding="utf-8",
    )

    # 1. Ángulo socios / distribuidores (MLM bienestar)
    partners_res = runner.invoke(
        app,
        [
            "plan",
            "Busco socios y distribuidores para negocio de bienestar en Mérida por WhatsApp",
            "--budget",
            "80",
            "--exclude-interest",
            "Liderazgo",
            "--mock",
            "--env-file",
            str(env_file),
        ],
    )
    assert partners_res.exit_code == 0, partners_res.output
    normalized = " ".join(partners_res.output.replace("│", " ").replace("┃", " ").split())
    assert "business_partners" in normalized
    assert "Categoría /" in normalized
    assert "Topic" in normalized
    assert "Business and" in normalized
    assert "industry" in normalized
    assert "exclude-interest" in normalized

    # 2. Ángulo clientes salud / bienestar epigenético
    wellness_res = runner.invoke(
        app,
        [
            "plan",
            "Venta de suplementos de bienestar celular y nutrición epigenética en Mérida",
            "--budget",
            "60",
            "--mock",
            "--env-file",
            str(env_file),
            "--json-output",
        ],
    )
    assert wellness_res.exit_code == 0, wellness_res.output
    data = json.loads(wellness_res.output)
    assert data["mapped_plan"]["audience_angle"] == "wellness_clients"
    assert data["mapped_plan"]["intent"]["niche"] == "epigenetic_health"
    assert all(it["topic"] for it in data["validation"]["resolved_interests"])


def test_cli_strict_policy_blocks_risky_text_in_plan_publish_and_launch(tmp_path: Path) -> None:
    db_path = tmp_path / "policy_strict.db"
    env_file = tmp_path / ".env"
    env_file.write_text(
        f"DB_PATH={db_path}\nMAX_DAILY_BUDGET=300.00\nDEFAULT_CURRENCY=MXN\n",
        encoding="utf-8",
    )

    # cli plan --strict-policy bloquea promesas prohibidas
    bad_plan = runner.invoke(
        app,
        [
            "plan",
            "Gana dinero rápido con suplementos que curan enfermedades",
            "--budget",
            "50",
            "--strict-policy",
            "--mock",
            "--env-file",
            str(env_file),
        ],
    )
    assert bad_plan.exit_code == 1
    assert "PolicyViolationError" in bad_plan.output

    # cli publish --strict-policy bloquea caption riesgoso antes de FFmpeg
    fake_video = tmp_path / "v.mp4"
    fake_video.write_bytes(b"mp4")
    bad_pub = runner.invoke(
        app,
        [
            "publish",
            str(fake_video),
            "--caption",
            "¿Tienes diabetes? Este producto elimina el cáncer",
            "--strict-policy",
            "--mock",
            "--env-file",
            str(env_file),
        ],
    )
    assert bad_pub.exit_code == 1
    assert "PolicyViolationError" in bad_pub.output

    # cli launch --strict-policy bloquea borrador con copy riesgoso
    db = Database(db_path)
    db.initialize()
    vid = db.upsert_video(
        local_path=str(fake_video),
        processed_path=str(fake_video),
        file_sha256="f" * 64,
        effective_object_story_id="123_456",
        status=VideoStatus.PUBLISHED,
    )
    ok_plan = runner.invoke(
        app,
        [
            "plan",
            "Busco socios para negocio de bienestar en Mérida",
            "--budget",
            "50",
            "--video-id",
            str(vid.id),
            "--mock",
            "--env-file",
            str(env_file),
            "--json-output",
        ],
    )
    assert ok_plan.exit_code == 0, ok_plan.output
    draft_id = json.loads(ok_plan.output)["draft_id"]

    # Inyectar copy riesgoso en el draft guardado y confirmar bloqueo en launch --strict-policy
    draft = db.get_draft(draft_id)
    assert draft is not None
    intent_copy = dict(draft.intent_json)
    intent_copy["intent"]["buyer_intent_hooks"] = ["Ingresos garantizados sin trabajar"]
    with db.connect() as conn:
        conn.execute(
            "UPDATE drafts SET intent_json = ?, status = ? WHERE id = ?",
            (json.dumps(intent_copy, ensure_ascii=False), DraftStatus.VALIDATED.value, draft_id),
        )

    bad_launch = runner.invoke(
        app,
        [
            "launch",
            "--draft-id",
            str(draft_id),
            "--yes",
            "--strict-policy",
            "--mock",
            "--env-file",
            str(env_file),
        ],
    )
    assert bad_launch.exit_code == 1
    assert "PolicyViolationError" in bad_launch.output
