"""Pruebas del comando `cli check` usando Typer CliRunner."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest
from typer.testing import CliRunner

from cli.main import app, run_diagnostics
from shared.config import Settings
from shared.models import CheckStatus

runner = CliRunner()


def test_cli_check_offline_passes_with_valid_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env_file = tmp_path / ".env"
    db_file = tmp_path / "cli_check.db"
    env_file.write_text(
        "\n".join(
            [
                "META_SYSTEM_USER_TOKEN=EAAvalidtoken",
                "META_AD_ACCOUNT_ID=act_99887766",
                "GEMINI_API_KEY=AIzaValidKey",
                f"DB_PATH={db_file}",
                "MAX_DAILY_BUDGET=20.00",
            ]
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr("cli.main.shutil.which", lambda name: f"/usr/bin/{name}")

    class FakeProc:
        returncode = 0
        stdout = "ffmpeg version 6.1.1"

    monkeypatch.setattr("cli.main.subprocess.run", lambda *args, **kwargs: FakeProc())

    result = runner.invoke(app, ["check", "--offline", "--env-file", str(env_file), "--json-output"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert all(item["status"] in ("OK", "WARN") for item in payload)


def test_cli_check_fails_when_credentials_missing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env_file = tmp_path / ".env"
    db_file = tmp_path / "cli_fail.db"
    env_file.write_text(f"DB_PATH={db_file}\n", encoding="utf-8")
    monkeypatch.delenv("META_SYSTEM_USER_TOKEN", raising=False)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)

    result = runner.invoke(app, ["check", "--offline", "--env-file", str(env_file)])
    assert result.exit_code == 1


def test_run_diagnostics_online_mocked(settings: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("cli.main.shutil.which", lambda name: f"/usr/bin/{name}")

    class FakeProc:
        returncode = 0
        stdout = "ffmpeg version 6.1.1"

    monkeypatch.setattr("cli.main.subprocess.run", lambda *args, **kwargs: FakeProc())

    def meta_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/me"):
            return httpx.Response(200, json={"id": "1", "name": "SysUser"})
        if request.url.path.endswith("/act_1234567890"):
            return httpx.Response(200, json={"id": "act_1234567890", "name": "Acct", "account_status": 1, "currency": "USD"})
        if request.url.path.endswith("/987654321"):
            return httpx.Response(
                200,
                json={"id": "987654321", "name": "Page", "access_token": "EAApageToken"},
            )
        return httpx.Response(404)

    def gemini_handler(request: httpx.Request) -> httpx.Response:
        assert request.headers.get("x-goog-api-key") == "AIzaTestKey123"
        return httpx.Response(200, json={"name": "models/gemini-2.5-flash", "displayName": "Gemini 2.5 Flash"})

    results = run_diagnostics(
        settings,
        offline=False,
        meta_http_client=httpx.Client(transport=httpx.MockTransport(meta_handler)),
        gemini_http_client=httpx.Client(transport=httpx.MockTransport(gemini_handler)),
    )
    assert all(r.status == CheckStatus.OK for r in results)
