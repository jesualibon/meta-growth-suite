"""Smoke tests CLI para `cli discover` en modo `--mock` (Fase 6)."""

from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path

from typer.testing import CliRunner

from cli.main import app
from shared.db import Database
from shared.models import CampaignObjective, DraftStatus

runner = CliRunner()


def test_cli_discover_mock_json_and_rich_with_snapshot(tmp_path: Path) -> None:
    db_path = tmp_path / "discover_cli.db"
    env_file = tmp_path / ".env"
    env_file.write_text(
        f"DB_PATH={db_path}\nMETA_PAGE_ID=100000000000000\nDEFAULT_CURRENCY=MXN\nMAX_DAILY_BUDGET=150.00\n",
        encoding="utf-8",
    )

    db = Database(db_path)
    db.initialize()
    draft_health = db.create_draft(
        prompt_text="Suplementos de bienestar celular y nutrición epigenética",
        objective=CampaignObjective.OUTCOME_ENGAGEMENT,
        intent_json={"audience_angle": "wellness_clients", "intent": {"niche": "epigenetic_health"}},
        daily_budget=Decimal("80.00"),
        currency="MXN",
        status=DraftStatus.VALIDATED,
    )

    res_json = runner.invoke(
        app,
        [
            "discover",
            "--limit",
            "10",
            "--top",
            "3",
            "--min-views",
            "50",
            "--only-promotable",
            "--save-snapshot",
            "--mock",
            "--env-file",
            str(env_file),
            "--json-output",
        ],
    )
    assert res_json.exit_code == 0, res_json.output
    data = json.loads(res_json.output)
    assert data["mock"] is True
    assert len(data["candidates"]) == 3
    assert data["snapshots_saved"] == 3
    assert len(db.list_organic_snapshots()) == 3
    assert all(c["is_eligible_for_promotion"] is not False for c in data["candidates"])
    health_cands = [c for c in data["candidates"] if c["suggested_angle"] == "epigenetic_health"]
    assert health_cands
    assert f"--draft-id {draft_health.id}" in health_cands[0]["suggested_launch_command"]

    res_rich = runner.invoke(
        app,
        [
            "discover",
            "--limit",
            "10",
            "--top",
            "3",
            "--mock",
            "--env-file",
            str(env_file),
        ],
    )
    assert res_rich.exit_code == 0, res_rich.output
    assert "cli launch" in res_rich.output
    assert "epigenetic_health" in res_rich.output
