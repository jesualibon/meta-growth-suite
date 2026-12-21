"""Pruebas de endpoints del panel web local marca blanca (100% mockeado, 0 escrituras en Meta)."""

from __future__ import annotations

import base64
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from typer.testing import CliRunner

from cli.main import app as cli_app
from segmenter.intent_parser import IntentParser, MockIntentGenerator
from segmenter.targeting_validator import MockMetaClient, TargetingValidator
from shared.config import Settings
from shared.db import Database
from shared.models import CampaignObjective, ConfigurationError, DraftStatus
from web.app import create_app


def _seed_draft(settings: Settings, db: Database) -> int:
    parser = IntentParser(
        settings=settings,
        generator=MockIntentGenerator(default_country="MX", max_daily_budget=settings.max_daily_budget),
    )
    mapped = parser.parse(
        "Suplementos de bienestar celular y nutrición epigenética en Mérida por WhatsApp",
        daily_budget=Decimal("80.00"),
        currency="MXN",
        mode="ctwa",
    )
    validated = TargetingValidator(MockMetaClient(settings=settings, db=db)).validate(mapped)
    draft = db.create_draft(
        prompt_text="Suplementos de bienestar celular y nutrición epigenética en Mérida por WhatsApp",
        objective=CampaignObjective.OUTCOME_ENGAGEMENT,
        intent_json=mapped.model_dump(mode="json"),
        validated_targeting_json=validated.targeting.model_dump(mode="json"),
        daily_budget=Decimal("80.00"),
        currency="MXN",
        status=DraftStatus.VALIDATED,
    )
    assert draft.id is not None
    return draft.id


def test_web_ui_white_label_schedule_copy_multi_ad_and_monitor(tmp_path: Path) -> None:
    db = Database(tmp_path / "web_test.db")
    db.initialize()
    settings = Settings(
        db_path=tmp_path / "web_test.db",
        max_daily_budget=Decimal("150.00"),
        default_currency="MXN",
        meta_page_id="100000000000000",
        meta_ad_account_id="act_000000000000001",
        meta_whatsapp_number="5215500000001",
    )
    draft_id = _seed_draft(settings, db)
    app = create_app(settings=settings, db=db, mock=True)
    client = TestClient(app)

    # 1. Biblioteca inicial marca blanca
    r_home = client.get("/")
    assert r_home.status_code == 200
    assert "Growth Suite" in r_home.text
    assert "Meta Growth Suite" not in r_home.text
    assert "Biblioteca de Publicaciones" in r_home.text
    assert "Creación en PAUSED" in r_home.text

    # 2. Sincronizar historial (mock, solo lectura)
    r_sync = client.post("/sync", follow_redirects=True)
    assert r_sync.status_code == 200
    assert "Sincronización completada" in r_sync.text
    assert "Por qué conviene" in r_sync.text
    assert "Abrir publicación" in r_sync.text
    assert "Ver en Facebook" not in r_sync.text
    assert "900001" in r_sync.text

    # 3. Constructor limpio con 2 videos (900001 dura 98.7s -> auto Solo Facebook)
    r_new = client.get(f"/campaigns/new?video_ids=900001&video_ids=900002&draft_id={draft_id}")
    assert r_new.status_code == 200
    assert "Solo Facebook" in r_new.text
    assert "Preguntas automáticas de WhatsApp" in r_new.text
    assert 'name="primary_text"' in r_new.text
    assert 'name="daily_budget"' in r_new.text
    assert 'name="start_time"' in r_new.text
    assert 'name="end_time"' in r_new.text
    # Campos redundantes eliminados
    assert 'name="welcome_greeting"' not in r_new.text
    assert 'name="ice_breaker_1"' not in r_new.text
    assert 'name="campaign_name"' not in r_new.text
    assert 'name="facebook_only"' not in r_new.text
    assert "Recargar resumen" not in r_new.text
    assert "Meta Growth Suite" not in r_new.text
    assert "900001" in r_new.text and "900002" in r_new.text

    # 4. Rechazo sin confirmación explícita
    r_unconf = client.post(
        "/campaigns/create",
        data={"draft_id": str(draft_id), "video_ids": ["900001", "900002"], "daily_budget": "80.00"},
    )
    assert r_unconf.status_code == 200
    assert "confirmación explícita" in r_unconf.text

    # 5. Rechazo por presupuesto > MAX_DAILY_BUDGET
    r_over = client.post(
        "/campaigns/create",
        data={
            "draft_id": str(draft_id),
            "video_ids": ["900001", "900002"],
            "daily_budget": "500.00",
            "confirmed": "on",
        },
    )
    assert r_over.status_code == 200
    assert "BudgetLimitError" in r_over.text

    # 6. Rechazo por rango de fechas < 24h
    r_short = client.post(
        "/campaigns/create",
        data={
            "draft_id": str(draft_id),
            "video_ids": ["900001", "900002"],
            "daily_budget": "80.00",
            "start_time": "2026-12-20T09:00",
            "end_time": "2026-12-21T08:00",
            "confirmed": "on",
        },
    )
    assert r_short.status_code == 200
    assert "24 horas" in r_short.text

    # 7. Rechazo por copy riesgoso con strict_policy=True
    r_risky = client.post(
        "/campaigns/create",
        data={
            "draft_id": str(draft_id),
            "video_ids": ["900001", "900002"],
            "daily_budget": "80.00",
            "primary_text": "Gana dinero rápido con ingresos garantizados",
            "confirmed": "on",
        },
    )
    assert r_risky.status_code == 200
    assert "Revisa los datos" in r_risky.text

    # 8. Creación válida multi-anuncio (2 videos) con copy editado y fechas (>= 24h) en PAUSED
    r_create = client.post(
        "/campaigns/create",
        data={
            "draft_id": str(draft_id),
            "video_ids": ["900001", "900002"],
            "primary_text": "Conoce nuestra línea de bienestar integral y recibe atención por WhatsApp.",
            "daily_budget": "80.00",
            "start_time": "2026-12-20T09:00",
            "end_time": "2026-12-27T09:00",
            "confirmed": "on",
        },
        follow_redirects=True,
    )
    assert r_create.status_code == 200
    assert "PAUSED" in r_create.text
    assert "560.00 MXN" in r_create.text
    assert "2026-12-20 09:00 (-06:00)" in r_create.text
    assert "2026-12-27 09:00 (-06:00)" in r_create.text
    camps = db.list_campaigns()
    assert len(camps) == 1
    assert camps[0].id is not None
    assert camps[0].start_time is not None
    assert camps[0].end_time is not None
    assert camps[0].start_time.isoformat(timespec="seconds") == "2026-12-20T09:00:00-06:00"
    assert camps[0].end_time.isoformat(timespec="seconds") == "2026-12-27T09:00:00-06:00"
    assert len(db.list_campaign_ads(camps[0].id)) == 2

    # 9. Monitor en solo lectura desde el panel
    r_mon = client.post("/campaigns/monitor", follow_redirects=True)
    assert r_mon.status_code == 200
    assert "Monitor ejecutado" in r_mon.text


def _basic_header(user: str, password: str) -> dict[str, str]:
    token = base64.b64encode(f"{user}:{password}".encode()).decode("ascii")
    return {"Authorization": f"Basic {token}"}


def test_web_ui_basic_auth_enforced_when_configured(tmp_path: Path) -> None:
    db = Database(tmp_path / "web_auth.db")
    db.initialize()
    settings = Settings(
        _env_file=None,
        db_path=tmp_path / "web_auth.db",
        max_daily_budget=Decimal("150.00"),
        default_currency="MXN",
        meta_page_id="100000000000000",
        meta_ad_account_id="act_000000000000001",
        meta_whatsapp_number="5215500000001",
        web_auth_username="admin_test",
        web_auth_password=SecretStr("s3cr3t-pass-value"),
    )
    app = create_app(settings=settings, db=db, mock=True, host="127.0.0.1")
    client = TestClient(app)

    # Sin cabecera Authorization -> 401 en GET y POST sin filtrar secretos/rutas
    for method, url in (
        ("GET", "/"),
        ("GET", "/campaigns"),
        ("POST", "/sync"),
        ("POST", "/campaigns/create"),
        ("POST", "/campaigns/monitor"),
    ):
        resp = client.request(method, url)
        assert resp.status_code == 401, f"{method} {url} debe devolver 401"
        assert resp.headers.get("www-authenticate") == 'Basic realm="Growth Suite"'
        assert ".env" not in resp.text
        assert "WEB_AUTH_" not in resp.text
        assert str(tmp_path) not in resp.text

    # Credenciales incorrectas o cabecera malformada -> 401
    for headers in (
        _basic_header("wrong_user", "s3cr3t-pass-value"),
        _basic_header("admin_test", "wrong-pass"),
        {"Authorization": "Basic not-valid-base64!!!"},
        {"Authorization": "Bearer fake-token"},
    ):
        resp = client.get("/", headers=headers)
        assert resp.status_code == 401
        assert resp.headers.get("www-authenticate") == 'Basic realm="Growth Suite"'

    # Credenciales válidas -> 200 (incluso en 127.0.0.1)
    valid_headers = _basic_header("admin_test", "s3cr3t-pass-value")
    r_ok = client.get("/", headers=valid_headers)
    assert r_ok.status_code == 200
    assert "Growth Suite" in r_ok.text

    r_sync = client.post("/sync", headers=valid_headers, follow_redirects=True)
    assert r_sync.status_code == 200
    assert "Sincronización completada" in r_sync.text


def test_web_ui_fail_closed_and_partial_auth_guards(tmp_path: Path) -> None:
    db = Database(tmp_path / "web_guard.db")
    db.initialize()

    # Solo usuario (falta contraseña) -> ConfigurationError
    partial_user = Settings(
        _env_file=None,
        db_path=tmp_path / "web_guard.db",
        web_auth_username="only_user",
        web_auth_password=None,
    )
    with pytest.raises(ConfigurationError, match="WEB_AUTH_USERNAME"):
        create_app(settings=partial_user, db=db, mock=True, host="127.0.0.1")

    # Solo contraseña (falta usuario) -> ConfigurationError
    partial_pass = Settings(
        _env_file=None,
        db_path=tmp_path / "web_guard.db",
        web_auth_username="",
        web_auth_password=SecretStr("only-pass"),
    )
    with pytest.raises(ConfigurationError, match="WEB_AUTH_PASSWORD"):
        create_app(settings=partial_pass, db=db, mock=True, host="127.0.0.1")

    # Sin credenciales en 0.0.0.0 -> fail-closed
    no_auth = Settings(_env_file=None, db_path=tmp_path / "web_guard.db")
    with pytest.raises(ConfigurationError, match="fail-closed"):
        create_app(settings=no_auth, db=db, mock=True, host="0.0.0.0")

    # Sin credenciales en 127.0.0.1 -> acceso local permitido
    local_app = create_app(settings=no_auth, db=db, mock=True, host="127.0.0.1")
    local_client = TestClient(local_app)
    assert local_client.get("/").status_code == 200

    # CLI `cli web --host 0.0.0.0` sin credenciales -> exit 1 y nunca arranca uvicorn
    env_file = tmp_path / ".env"
    env_file.write_text(f"DB_PATH={tmp_path / 'web_guard.db'}\n", encoding="utf-8")
    runner = CliRunner()
    with patch("uvicorn.run") as mock_uvicorn:
        res = runner.invoke(
            cli_app,
            ["web", "--host", "0.0.0.0", "--mock", "--env-file", str(env_file)],
        )
    assert res.exit_code == 1
    assert "WEB_AUTH_USERNAME" in res.output
    assert "WEB_AUTH_PASSWORD" in res.output
    mock_uvicorn.assert_not_called()
