"""Pruebas de configuración `.env`, guardrails de presupuesto y subunidades Meta."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path

import pytest
from pydantic import ValidationError

from shared.config import Settings, from_minor_units, get_settings, to_minor_units
from shared.models import BudgetLimitError


def test_env_file_loading_and_defaults(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MAX_DAILY_BUDGET", raising=False)
    monkeypatch.delenv("DEFAULT_CURRENCY", raising=False)
    env_file = tmp_path / ".env"
    env_file.write_text(
        "META_AD_ACCOUNT_ID=act_555666777\n"
        "MAX_DAILY_BUDGET=35.50\n"
        "DEFAULT_CURRENCY=mxn\n"
        "DEFAULT_COUNTRY=co\n"
        "ENFORCE_PAUSED_ONLY=true\n",
        encoding="utf-8",
    )
    loaded = get_settings(env_file=env_file)
    assert loaded.meta_ad_account_id == "act_555666777"
    assert loaded.max_daily_budget == Decimal("35.50")
    assert loaded.default_currency == "MXN"
    assert loaded.default_country == "CO"
    assert loaded.enforce_paused_only is True


def test_budget_limit_exact_and_exceeded(settings: Settings) -> None:
    assert settings.validate_daily_budget(Decimal("20.00")) == Decimal("20.00")
    assert settings.validate_daily_budget("19.99") == Decimal("19.99")

    with pytest.raises(BudgetLimitError) as exc_info:
        settings.validate_daily_budget(Decimal("20.01"))
    assert exc_info.value.requested == Decimal("20.01")
    assert exc_info.value.maximum == Decimal("20.00")
    assert exc_info.value.currency == "USD"


@pytest.mark.parametrize("bad_budget", [Decimal(0), Decimal("-5.00")])
def test_budget_non_positive_rejected(settings: Settings, bad_budget: Decimal) -> None:
    with pytest.raises(BudgetLimitError):
        settings.validate_daily_budget(bad_budget)


def test_minor_units_conversion_and_validation(settings: Settings) -> None:
    assert to_minor_units(Decimal("15.25"), "USD") == 1525
    assert from_minor_units(1525, "USD") == Decimal("15.25")
    assert to_minor_units(Decimal(1500), "CLP") == 1500
    assert from_minor_units(1500, "CLP") == Decimal(1500)

    assert settings.max_daily_budget_minor_units("USD") == 2000
    assert settings.validate_daily_budget_minor_units(2000, "USD") == 2000

    with pytest.raises(BudgetLimitError):
        settings.validate_daily_budget_minor_units(2001, "USD")


def test_enforce_paused_only_cannot_be_disabled() -> None:
    with pytest.raises(ValidationError):
        Settings(_env_file=None, ENFORCE_PAUSED_ONLY=False)


def test_invalid_ad_account_id_rejected() -> None:
    with pytest.raises(ValidationError):
        Settings(_env_file=None, META_AD_ACCOUNT_ID="123456789")
