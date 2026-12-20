"""Pruebas del comando `cli plan` en modo simulación y persistencia en `drafts`."""

from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path

import httpx
import pytest
from typer.testing import CliRunner

from cli.main import app, execute_plan_simulation
from shared.config import Settings
from shared.db import Database
from shared.meta_client import MetaClient
from shared.models import CampaignObjective, DraftStatus, VideoStatus

runner = CliRunner()


@pytest.mark.parametrize(
    ("prompt", "mode", "expected_objective", "expected_country"),
    [
        (
            "Clínica dental en Monterrey buscando pacientes por WhatsApp para blanqueamiento",
            "ctwa",
            CampaignObjective.OUTCOME_ENGAGEMENT,
            "MX",
        ),
        (
            "Tienda de ropa deportiva en Bogotá enviando tráfico a enlace wa.me",
            "wa_me",
            CampaignObjective.OUTCOME_TRAFFIC,
            "CO",
        ),
        (
            "Distribuidora mayorista B2B en Santiago de Chile vendiendo insumos por WhatsApp",
            "ctwa",
            CampaignObjective.OUTCOME_ENGAGEMENT,
            "CL",
        ),
    ],
)
def test_cli_plan_mock_three_real_prompts_persists_drafts(
    tmp_path: Path,
    prompt: str,
    mode: str,
    expected_objective: CampaignObjective,
    expected_country: str,
) -> None:
    db_path = tmp_path / "plan_cases.db"
    env_file = tmp_path / ".env"
    env_file.write_text(
        f"DB_PATH={db_path}\nMAX_DAILY_BUDGET=20.00\nDEFAULT_CURRENCY=USD\n",
        encoding="utf-8",
    )

    result = runner.invoke(
        app,
        [
            "plan",
            prompt,
            "--budget",
            "12.00",
            "--mode",
            mode,
            "--mock",
            "--env-file",
            str(env_file),
            "--json-output",
        ],
    )
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["simulation_only"] is True
    draft_id = payload["draft_id"]
    assert isinstance(draft_id, int) and draft_id >= 1
    assert payload["mapped_plan"]["objective"] == expected_objective.value
    assert payload["mapped_plan"]["intent"]["country_code"] == expected_country
    if mode == "wa_me":
        assert "audience_network" not in payload["validation"]["targeting"]["publisher_platforms"]

    db = Database(db_path)
    saved = db.get_draft(draft_id)
    assert saved is not None
    assert saved.status == DraftStatus.VALIDATED
    assert saved.objective == expected_objective
    assert saved.daily_budget == Decimal("12.00")
    assert saved.validated_targeting_json is not None


def test_cli_plan_rich_output_shows_small_audience_warning(
    tmp_path: Path,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_path = tmp_path / "small_audience.db"
    env_file = tmp_path / ".env"
    env_file.write_text(
        f"DB_PATH={db_path}\n"
        "META_SYSTEM_USER_TOKEN=EAAtest\n"
        "META_AD_ACCOUNT_ID=act_123456\n"
        "MAX_DAILY_BUDGET=20.00\n",
        encoding="utf-8",
    )

    def small_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/search"):
            if request.url.params.get("type") == "adgeolocation":
                return httpx.Response(200, json={"data": [{"key": "MX", "name": "México", "type": "country", "country_code": "MX"}]})
            return httpx.Response(200, json={"data": [{"id": "60099", "name": "Maquinaria CNC"}]})
        if request.url.path.endswith("/delivery_estimate"):
            return httpx.Response(
                200,
                json={"data": [{"estimate_dau": 850, "estimate_mau_lower_bound": 12000, "estimate_mau_upper_bound": 25000, "estimate_ready": True}]},
            )
        return httpx.Response(404)

    mock_http = httpx.Client(transport=httpx.MockTransport(small_handler))

    def fake_execute(loaded_settings: Settings, **kwargs):
        return execute_plan_simulation(
            loaded_settings,
            prompt_text=kwargs["prompt_text"],
            daily_budget=kwargs["daily_budget"],
            currency=kwargs["currency"],
            mode=kwargs["mode"],
            video_id=kwargs["video_id"],
            mock=True,
            meta_client=MetaClient(settings=loaded_settings, http_client=mock_http),
        )

    monkeypatch.setattr("cli.main.execute_plan_simulation", fake_execute)

    result = runner.invoke(
        app,
        [
            "plan",
            "--prompt",
            "Maquinaria CNC industrial en México por WhatsApp",
            "--budget",
            "15",
            "--env-file",
            str(env_file),
        ],
    )
    assert result.exit_code == 0, result.output
    normalized = " ".join(result.output.replace("│", " ").split())
    assert "CPM elevado" in normalized
    assert "Advantage+ Audience" in normalized
    assert "60099" in normalized


def test_cli_plan_rejects_excessive_budget_without_saving_draft(tmp_path: Path) -> None:
    db_path = tmp_path / "budget_reject.db"
    env_file = tmp_path / ".env"
    env_file.write_text(f"DB_PATH={db_path}\nMAX_DAILY_BUDGET=20.00\n", encoding="utf-8")

    result = runner.invoke(
        app,
        [
            "plan",
            "Vender muebles en México por WhatsApp",
            "--budget",
            "35.00",
            "--mock",
            "--env-file",
            str(env_file),
        ],
    )
    assert result.exit_code == 1
    assert "BudgetLimitError" in result.output

    if db_path.exists():
        db = Database(db_path)
        assert db.get_draft(1) is None


def test_cli_plan_links_valid_video_id_and_rejects_missing_video_id(tmp_path: Path) -> None:
    db_path = tmp_path / "video_link.db"
    db = Database(db_path)
    db.initialize()
    video = db.upsert_video(
        local_path="/tmp/demo.mp4",
        file_sha256="c" * 64,
        effective_object_story_id="111_222",
        status=VideoStatus.PUBLISHED,
    )
    env_file = tmp_path / ".env"
    env_file.write_text(f"DB_PATH={db_path}\nMAX_DAILY_BUDGET=20.00\n", encoding="utf-8")

    ok_res = runner.invoke(
        app,
        [
            "plan",
            "Vender café de especialidad en CDMX por WhatsApp",
            "--video-id",
            str(video.id),
            "--mock",
            "--env-file",
            str(env_file),
            "--json-output",
        ],
    )
    assert ok_res.exit_code == 0, ok_res.output
    data = json.loads(ok_res.output)
    assert data["video_id"] == video.id
    saved_draft = db.get_draft(data["draft_id"])
    assert saved_draft is not None and saved_draft.video_id == video.id

    bad_res = runner.invoke(
        app,
        [
            "plan",
            "Vender café de especialidad en CDMX por WhatsApp",
            "--video-id",
            "9999",
            "--mock",
            "--env-file",
            str(env_file),
        ],
    )
    assert bad_res.exit_code == 1
