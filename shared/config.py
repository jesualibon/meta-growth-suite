"""Configuración central, lectura de .env y guardrails de presupuesto."""

from __future__ import annotations

import re
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from shared.models import BudgetLimitError

ZERO_DECIMAL_CURRENCIES: frozenset[str] = frozenset({"CLP", "JPY", "KRW", "PYG", "VND"})


def to_minor_units(amount: Decimal | float | str, currency: str) -> int:
    """Convierte un monto decimal a las subunidades enteras esperadas por Meta Marketing API."""
    dec_amount = Decimal(str(amount))
    code = currency.strip().upper()
    if code in ZERO_DECIMAL_CURRENCIES:
        return int(dec_amount.quantize(Decimal(1), rounding=ROUND_HALF_UP))
    return int((dec_amount * Decimal(100)).quantize(Decimal(1), rounding=ROUND_HALF_UP))


def from_minor_units(minor_units: int, currency: str) -> Decimal:
    """Convierte subunidades enteras de Meta Marketing API a monto decimal."""
    code = currency.strip().upper()
    if code in ZERO_DECIMAL_CURRENCIES:
        return Decimal(minor_units)
    return (Decimal(minor_units) / Decimal(100)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


class Settings(BaseSettings):
    """Configuración global validada con Pydantic Settings."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    # --- Meta Marketing API & Graph API ---
    meta_system_user_token: SecretStr | None = Field(default=None, alias="META_SYSTEM_USER_TOKEN")
    meta_app_id: str | None = Field(default=None, alias="META_APP_ID")
    meta_app_secret: SecretStr | None = Field(default=None, alias="META_APP_SECRET")
    meta_ad_account_id: str | None = Field(default=None, alias="META_AD_ACCOUNT_ID")
    meta_page_id: str | None = Field(default=None, alias="META_PAGE_ID")
    # Opcionales en v1.0 (no requeridas para flujo Reels + wa.me)
    meta_ig_user_id: str | None = Field(default=None, alias="META_IG_USER_ID")
    meta_whatsapp_phone_id: str | None = Field(default=None, alias="META_WHATSAPP_PHONE_ID")
    meta_ad_beneficiary: str | None = Field(default=None, alias="META_AD_BENEFICIARY")
    meta_ad_payer: str | None = Field(default=None, alias="META_AD_PAYER")
    meta_whatsapp_number: str | None = Field(default=None, alias="META_WHATSAPP_NUMBER")
    meta_api_version: str = Field(default="v27.0", alias="META_API_VERSION")

    # --- Gemini API ---
    gemini_api_key: SecretStr | None = Field(default=None, alias="GEMINI_API_KEY")
    gemini_model: str = Field(default="gemini-3.5-flash-lite", alias="GEMINI_MODEL")

    # --- Seguridad, marca y presupuesto ---
    business_name: str = Field(default="nuestro equipo", alias="BUSINESS_NAME")
    max_daily_budget: Decimal = Field(default=Decimal("20.00"), alias="MAX_DAILY_BUDGET")
    default_currency: str = Field(default="USD", alias="DEFAULT_CURRENCY")
    default_country: str = Field(default="MX", alias="DEFAULT_COUNTRY")
    default_timezone: str = Field(default="America/Mexico_City", alias="DEFAULT_TIMEZONE")
    enforce_paused_only: bool = Field(default=True, alias="ENFORCE_PAUSED_ONLY")

    # --- Panel Web (HTTP Basic Auth) ---
    web_auth_username: str = Field(default="", alias="WEB_AUTH_USERNAME")
    web_auth_password: SecretStr | None = Field(default=None, alias="WEB_AUTH_PASSWORD")

    # --- Runtime / Storage ---
    db_path: Path = Field(default=Path("./data/meta_growth.db"), alias="DB_PATH")
    ffmpeg_path: str = Field(default="ffmpeg", alias="FFMPEG_PATH")
    ffprobe_path: str = Field(default="ffprobe", alias="FFPROBE_PATH")
    log_level: str = Field(default="INFO", alias="LOG_LEVEL")

    @field_validator(
        "meta_app_id",
        "meta_ad_account_id",
        "meta_page_id",
        "meta_ig_user_id",
        "meta_whatsapp_phone_id",
        "meta_ad_beneficiary",
        "meta_ad_payer",
        "meta_whatsapp_number",
        mode="before",
    )
    @classmethod
    def _empty_str_to_none(cls, value: str | None) -> str | None:
        if isinstance(value, str):
            stripped = value.strip()
            return stripped or None
        return value

    @field_validator(
        "meta_system_user_token",
        "meta_app_secret",
        "gemini_api_key",
        "web_auth_password",
        mode="before",
    )
    @classmethod
    def _empty_secret_to_none(cls, value: SecretStr | str | None) -> SecretStr | str | None:
        if isinstance(value, str):
            stripped = value.strip()
            return stripped or None
        return value

    @field_validator("business_name", mode="before")
    @classmethod
    def _normalize_business_name(cls, value: str | None) -> str:
        if isinstance(value, str) and value.strip():
            return value.strip()
        return "nuestro equipo"

    @field_validator("web_auth_username", mode="before")
    @classmethod
    def _normalize_web_auth_username(cls, value: str | None) -> str:
        if isinstance(value, str):
            return value.strip()
        return ""

    @field_validator("meta_ad_account_id")
    @classmethod
    def _validate_ad_account_id(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if not re.fullmatch(r"act_\d+", value):
            raise ValueError("META_AD_ACCOUNT_ID debe tener formato 'act_<digitos>'.")
        return value

    @field_validator("meta_api_version")
    @classmethod
    def _validate_api_version(cls, value: str) -> str:
        cleaned = value.strip()
        if not re.fullmatch(r"v\d+\.\d+", cleaned):
            raise ValueError("META_API_VERSION debe tener formato 'vXX.Y' (ej. v21.0).")
        return cleaned

    @field_validator("default_currency")
    @classmethod
    def _normalize_currency(cls, value: str) -> str:
        cleaned = value.strip().upper()
        if not re.fullmatch(r"[A-Z]{3}", cleaned):
            raise ValueError("DEFAULT_CURRENCY debe ser un código ISO-4217 de 3 letras.")
        return cleaned

    @field_validator("default_country")
    @classmethod
    def _normalize_country(cls, value: str) -> str:
        cleaned = value.strip().upper()
        if not re.fullmatch(r"[A-Z]{2}", cleaned):
            raise ValueError("DEFAULT_COUNTRY debe ser un código ISO-3166 alfa-2.")
        return cleaned

    @field_validator("max_daily_budget")
    @classmethod
    def _validate_max_budget(cls, value: Decimal) -> Decimal:
        if value <= Decimal(0):
            raise ValueError("MAX_DAILY_BUDGET debe ser mayor que 0.")
        return value

    @field_validator("enforce_paused_only")
    @classmethod
    def _enforce_paused_rule(cls, value: bool) -> bool:
        if value is not True:
            raise ValueError("ENFORCE_PAUSED_ONLY es una regla inviolable y debe permanecer en true.")
        return value

    def validate_daily_budget(
        self,
        daily_budget: Decimal | float | str,
        currency: str | None = None,
    ) -> Decimal:
        """Valida que el presupuesto diario sea positivo y no exceda MAX_DAILY_BUDGET."""
        active_currency = (currency or self.default_currency).strip().upper()
        requested = Decimal(str(daily_budget))
        if requested <= Decimal(0) or requested > self.max_daily_budget:
            raise BudgetLimitError(
                requested=requested,
                maximum=self.max_daily_budget,
                currency=active_currency,
            )
        return requested

    def validate_daily_budget_minor_units(self, minor_units: int, currency: str | None = None) -> int:
        """Valida un presupuesto en subunidades de Meta contra MAX_DAILY_BUDGET."""
        active_currency = (currency or self.default_currency).strip().upper()
        requested = from_minor_units(minor_units, active_currency)
        self.validate_daily_budget(requested, active_currency)
        return minor_units

    def max_daily_budget_minor_units(self, currency: str | None = None) -> int:
        """Devuelve MAX_DAILY_BUDGET convertido a subunidades de Meta."""
        active_currency = (currency or self.default_currency).strip().upper()
        return to_minor_units(self.max_daily_budget, active_currency)

    def effective_whatsapp_number(self) -> str | None:
        """Retorna META_WHATSAPP_NUMBER o, si está vacío, usa META_WHATSAPP_PHONE_ID."""
        return self.meta_whatsapp_number or self.meta_whatsapp_phone_id

    def has_web_auth_credentials(self) -> bool:
        """Indica si usuario y contraseña de HTTP Basic Auth están ambos configurados."""
        return bool(
            self.web_auth_username
            and self.web_auth_password is not None
            and self.web_auth_password.get_secret_value()
        )


def get_settings(env_file: str | Path | None = None) -> Settings:
    """Carga Settings desde un `.env` explícito o desde el entorno actual."""
    if env_file is not None:
        return Settings(_env_file=env_file)
    return Settings()
