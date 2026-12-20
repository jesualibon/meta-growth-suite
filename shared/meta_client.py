"""Cliente compartido para Meta Marketing API / Graph API con guardrails inviolables."""

from __future__ import annotations

import hashlib
import json
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx

from shared.config import Settings, to_minor_units
from shared.db import Database
from shared.models import (
    CampaignBlueprint,
    CampaignObjective,
    CheckStatus,
    ConfigurationError,
    ConfirmationRequiredError,
    CreativeSourceType,
    DestinationType,
    DiagnosticResult,
    MetaAPIError,
    OptimizationGoal,
    PausedStatusViolationError,
    UnvalidatedTargetingError,
    ValidatedTargeting,
)


class MetaClient:
    """Fachada segura hacia Meta Marketing API y Graph API."""

    def __init__(
        self,
        settings: Settings,
        db: Database | None = None,
        http_client: httpx.Client | None = None,
    ) -> None:
        self.settings = settings
        self.db = db
        self.http_client = http_client

    @property
    def graph_base_url(self) -> str:
        return f"https://graph.facebook.com/{self.settings.meta_api_version}"

    # ------------------------------------------------------------------
    # Guardrails previos a cualquier llamada de escritura hacia Meta
    # ------------------------------------------------------------------

    def assert_budget_allowed(
        self,
        daily_budget: Decimal | float | str,
        currency: str | None = None,
    ) -> Decimal:
        """Regla 2: bloquea cualquier presupuesto > MAX_DAILY_BUDGET antes de contactar Meta."""
        return self.settings.validate_daily_budget(daily_budget, currency)

    def assert_paused_status(self, status: str) -> None:
        """Regla 1: toda entidad creada en Meta debe ser PAUSED."""
        if status.strip().upper() != "PAUSED":
            raise PausedStatusViolationError(
                f"Estado '{status}' rechazado: todas las entidades deben crearse en estado 'PAUSED'."
            )

    def assert_targeting_validated(self, targeting: ValidatedTargeting) -> None:
        """Regla 3: exige validación en Targeting Search y Delivery Estimate listo."""
        if not targeting.delivery_estimate.estimate_ready:
            raise UnvalidatedTargetingError("Delivery Estimate no está listo.")
        if any(not geo.validated_via_meta for geo in targeting.geo_locations):
            raise UnvalidatedTargetingError("Existen ubicaciones no validadas contra Targeting Search.")
        if any(not interest.validated_via_meta for interest in targeting.interests):
            raise UnvalidatedTargetingError("Existen intereses no validados contra Targeting Search.")

    def guard_write_operation(
        self,
        *,
        idempotency_key: str,
        operation: str,
        payload: dict[str, Any],
        confirmed: bool,
    ) -> str:
        """Regla 4: exige confirmación explícita del usuario y registra idempotency_key en SQLite."""
        if not confirmed:
            raise ConfirmationRequiredError(
                f"La operación '{operation}' requiere confirmación explícita del usuario antes de escribir en Meta."
            )
        if self.db is None:
            raise ConfigurationError(
                "Se requiere una instancia inicializada de Database para registrar idempotency_key."
            )
        canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
        request_hash = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
        self.db.register_idempotency_key(
            key=idempotency_key,
            operation=operation,
            request_hash=request_hash,
        )
        return request_hash

    def resolve_creative_source(self, blueprint: CampaignBlueprint) -> dict[str, str]:
        """Regla 5: prioriza `object_story_id` en `OUTCOME_ENGAGEMENT` y `meta_video_id` en `OUTCOME_TRAFFIC`."""
        meta_video_id = blueprint.creative.meta_video_id
        story_id = blueprint.creative.effective_object_story_id
        if blueprint.creative.video_record_id is not None and self.db is not None:
            video_rec = self.db.get_video(blueprint.creative.video_record_id)
            if video_rec is not None:
                if not story_id:
                    story_id = video_rec.effective_object_story_id
                if not meta_video_id:
                    meta_video_id = video_rec.meta_video_id

        if blueprint.objective == CampaignObjective.OUTCOME_TRAFFIC:
            if meta_video_id:
                result = {
                    "source_type": CreativeSourceType.UPLOADED_VIDEO.value,
                    "video_id": meta_video_id,
                }
                if blueprint.creative.local_video_path:
                    result["local_video_path"] = blueprint.creative.local_video_path
                return result
            return {
                "source_type": CreativeSourceType.UPLOADED_VIDEO.value,
                "local_video_path": blueprint.creative.local_video_path or "",
            }

        if story_id:
            return {
                "source_type": CreativeSourceType.EXISTING_POST.value,
                "effective_object_story_id": story_id,
            }
        if meta_video_id:
            return {
                "source_type": CreativeSourceType.UPLOADED_VIDEO.value,
                "video_id": meta_video_id,
            }
        return {
            "source_type": CreativeSourceType.UPLOADED_VIDEO.value,
            "local_video_path": blueprint.creative.local_video_path or "",
        }

    def build_video_data_creative_payload(
        self,
        blueprint: CampaignBlueprint,
        *,
        meta_video_id: str | None = None,
        message: str | None = None,
    ) -> dict[str, Any]:
        """Construye un payload `object_story_spec.video_data` para tráfico `wa.me` o CTWA."""
        video_data: dict[str, Any] = {
            "message": message or blueprint.creative.primary_text,
            "title": blueprint.creative.headline,
        }
        if meta_video_id:
            video_data["video_id"] = meta_video_id
        if blueprint.objective == CampaignObjective.OUTCOME_TRAFFIC:
            video_data["call_to_action"] = {
                "type": "CONTACT_US",
                "value": {"link": blueprint.creative.build_wa_me_url()},
            }
        elif blueprint.destination_type == DestinationType.WHATSAPP:
            video_data["call_to_action"] = {
                "type": "WHATSAPP_MESSAGE",
                "value": {"app_destination": "WHATSAPP"},
            }
            if blueprint.creative.welcome_template is not None:
                video_data["page_welcome_message"] = (
                    blueprint.creative.welcome_template.to_meta_page_welcome_message_json()
                )
        else:
            video_data["call_to_action"] = {"type": "WHATSAPP_MESSAGE"}
        return {
            "name": f"{blueprint.name} - Creative",
            "object_story_spec": {
                "page_id": self.settings.meta_page_id or "",
                "video_data": video_data,
            },
        }

    def build_campaign_creation_payloads(self, blueprint: CampaignBlueprint) -> dict[str, dict[str, Any]]:
        """Construye y valida todos los payloads de creación antes de contactar a Meta."""
        # Regla 1 y 2: validaciones estrictas antes de armar payloads
        self.assert_paused_status(blueprint.status)
        self.assert_paused_status(blueprint.adset_status)
        self.assert_paused_status(blueprint.ad_status)
        self.assert_budget_allowed(blueprint.daily_budget, blueprint.currency)
        self.assert_targeting_validated(blueprint.targeting)

        daily_budget_minor = to_minor_units(blueprint.daily_budget, blueprint.currency)
        self.settings.validate_daily_budget_minor_units(daily_budget_minor, blueprint.currency)

        creative_source = self.resolve_creative_source(blueprint)

        campaign_payload: dict[str, Any] = {
            "name": blueprint.name,
            "objective": blueprint.objective.value,
            "status": "PAUSED",
            "special_ad_categories": [],
            "is_adset_budget_sharing_enabled": False,
        }

        effective_optimization_goal = blueprint.optimization_goal.value
        if (
            blueprint.objective == CampaignObjective.OUTCOME_TRAFFIC
            and blueprint.optimization_goal == OptimizationGoal.LANDING_PAGE_VIEWS
        ):
            # Enlaces wa.me no alojan Meta Pixel; usar LINK_CLICKS como meta compatible.
            effective_optimization_goal = OptimizationGoal.LINK_CLICKS.value

        adset_payload: dict[str, Any] = {
            "name": f"{blueprint.name} - AdSet",
            "daily_budget": daily_budget_minor,
            "billing_event": "IMPRESSIONS",
            "bid_strategy": "LOWEST_COST_WITHOUT_CAP",
            "optimization_goal": effective_optimization_goal,
            "destination_type": blueprint.destination_type.value,
            "targeting": blueprint.targeting.to_meta_targeting_spec(),
            "status": "PAUSED",
        }
        if blueprint.start_time is not None:
            adset_payload["start_time"] = blueprint.start_time.isoformat(timespec="seconds")
        if blueprint.end_time is not None:
            adset_payload["end_time"] = blueprint.end_time.isoformat(timespec="seconds")
        if blueprint.objective == CampaignObjective.OUTCOME_ENGAGEMENT and self.settings.meta_page_id:
            promoted: dict[str, Any] = {"page_id": self.settings.meta_page_id}
            if self.settings.meta_whatsapp_phone_id:
                promoted["whatsapp_phone_number"] = self.settings.meta_whatsapp_phone_id
            adset_payload["promoted_object"] = promoted
        if self.settings.meta_ad_beneficiary:
            adset_payload["dsa_beneficiary"] = self.settings.meta_ad_beneficiary
        if self.settings.meta_ad_payer:
            adset_payload["dsa_payor"] = self.settings.meta_ad_payer

        if creative_source["source_type"] == CreativeSourceType.EXISTING_POST.value:
            creative_payload: dict[str, Any] = {
                "name": f"{blueprint.name} - Creative (Social Proof)",
                "object_story_id": creative_source["effective_object_story_id"],
            }
            if blueprint.objective == CampaignObjective.OUTCOME_TRAFFIC:
                creative_payload["call_to_action"] = {
                    "type": "SEND_WHATSAPP_MESSAGE",
                    "value": {"link": blueprint.creative.build_wa_me_url()},
                }
        else:
            creative_payload = self.build_video_data_creative_payload(
                blueprint,
                meta_video_id=creative_source.get("video_id"),
            )

        ad_payload: dict[str, Any] = {
            "name": f"{blueprint.name} - Ad",
            "status": "PAUSED",
        }

        return {
            "campaign": campaign_payload,
            "adset": adset_payload,
            "creative": creative_payload,
            "ad": ad_payload,
            "creative_source": creative_source,
        }

    # ------------------------------------------------------------------
    # Inicialización del SDK oficial y verificación de credenciales
    # ------------------------------------------------------------------

    def init_marketing_sdk(self) -> Any:
        """Inicializa `facebook_business.api.FacebookAdsApi` con el System User Token."""
        if not self.settings.meta_system_user_token:
            raise ConfigurationError("META_SYSTEM_USER_TOKEN no está configurado.")
        from facebook_business.api import FacebookAdsApi

        token = self.settings.meta_system_user_token.get_secret_value()
        app_secret = (
            self.settings.meta_app_secret.get_secret_value() if self.settings.meta_app_secret else None
        )
        return FacebookAdsApi.init(
            app_id=self.settings.meta_app_id,
            app_secret=app_secret,
            access_token=token,
            api_version=self.settings.meta_api_version,
        )

    def check_credentials(self, offline: bool = False, timeout: float = 10.0) -> list[DiagnosticResult]:
        """Valida credenciales de Meta en modo offline (formato) o online (GET solo lectura)."""
        results: list[DiagnosticResult] = []
        token = (
            self.settings.meta_system_user_token.get_secret_value()
            if self.settings.meta_system_user_token
            else ""
        )
        ad_account_id = self.settings.meta_ad_account_id

        if not token:
            results.append(
                DiagnosticResult(
                    component="Meta System User Token",
                    status=CheckStatus.FAIL,
                    detail="Falta META_SYSTEM_USER_TOKEN en .env o entorno.",
                )
            )
            return results

        if offline:
            if not ad_account_id or ad_account_id == "act_000000000000000":
                results.append(
                    DiagnosticResult(
                        component="Meta Ad Account",
                        status=CheckStatus.FAIL,
                        detail="META_AD_ACCOUNT_ID faltante o aún con valor de ejemplo (act_000000000000000).",
                    )
                )
            else:
                results.append(
                    DiagnosticResult(
                        component="Meta Credentials (Offline)",
                        status=CheckStatus.OK,
                        detail=f"Token presente y Ad Account {ad_account_id} con formato válido ({self.settings.meta_api_version}).",
                    )
                )
            return results

        headers = {"Authorization": f"Bearer {token}"}
        owns_client = self.http_client is None
        client = self.http_client or httpx.Client(timeout=timeout)
        try:
            me_resp = client.get(f"{self.graph_base_url}/me", params={"fields": "id,name"}, headers=headers)
            if me_resp.status_code != 200:
                results.append(
                    DiagnosticResult(
                        component="Meta System User Token",
                        status=CheckStatus.FAIL,
                        detail=f"Graph API {self.settings.meta_api_version} /me respondió HTTP {me_resp.status_code}. Verifica token o permisos.",
                    )
                )
                return results

            me_data = me_resp.json()
            results.append(
                DiagnosticResult(
                    component="Meta System User Token",
                    status=CheckStatus.OK,
                    detail=(
                        f"Autenticado en {self.settings.meta_api_version} como "
                        f"'{me_data.get('name', 'N/A')}' (id={me_data.get('id', 'N/A')})."
                    ),
                )
            )

            if self.settings.meta_page_id:
                page_resp = client.get(
                    f"{self.graph_base_url}/{self.settings.meta_page_id}",
                    params={"fields": "id,name,access_token"},
                    headers=headers,
                )
                if page_resp.status_code == 200:
                    page = page_resp.json()
                    has_page_token = bool(page.get("access_token"))
                    if has_page_token:
                        results.append(
                            DiagnosticResult(
                                component="Meta Page",
                                status=CheckStatus.OK,
                                detail=(
                                    f"Página '{page.get('name', 'N/A')}' (id={page.get('id')}) "
                                    "accesible + Page Access Token resuelto."
                                ),
                            )
                        )
                    else:
                        results.append(
                            DiagnosticResult(
                                component="Meta Page",
                                status=CheckStatus.WARN,
                                detail=(
                                    f"Página '{page.get('name', 'N/A')}' (id={page.get('id')}) "
                                    "accesible, pero no devolvió Page Access Token."
                                ),
                            )
                        )
                else:
                    results.append(
                        DiagnosticResult(
                            component="Meta Page",
                            status=CheckStatus.FAIL,
                            detail=(
                                f"No se pudo verificar META_PAGE_ID={self.settings.meta_page_id} "
                                f"(HTTP {page_resp.status_code})."
                            ),
                        )
                    )

            if not ad_account_id or ad_account_id == "act_000000000000000":
                accts_resp = client.get(
                    f"{self.graph_base_url}/me/adaccounts",
                    params={"fields": "id,name,account_status,currency"},
                    headers=headers,
                )
                if accts_resp.status_code == 200:
                    available = accts_resp.json().get("data", [])
                    if available:
                        ids_text = ", ".join(
                            f"{a.get('id')} ({a.get('name', 'sin nombre')})" for a in available[:5]
                        )
                        detail = (
                            "META_AD_ACCOUNT_ID aún tiene valor de ejemplo; "
                            f"cuentas disponibles para este token: {ids_text}."
                        )
                    else:
                        detail = (
                            "META_AD_ACCOUNT_ID aún tiene valor de ejemplo y /me/adaccounts devolvió vacío. "
                            "Asigna una cuenta publicitaria al System User en Business Manager y actualiza .env."
                        )
                else:
                    detail = (
                        "META_AD_ACCOUNT_ID faltante o con valor de ejemplo "
                        f"(act_000000000000000); /me/adaccounts respondió HTTP {accts_resp.status_code}."
                    )
                results.append(
                    DiagnosticResult(
                        component="Meta Ad Account",
                        status=CheckStatus.FAIL,
                        detail=detail,
                    )
                )
            else:
                acct_resp = client.get(
                    f"{self.graph_base_url}/{ad_account_id}",
                    params={"fields": "id,name,account_status,currency"},
                    headers=headers,
                )
                if acct_resp.status_code != 200:
                    results.append(
                        DiagnosticResult(
                            component="Meta Ad Account",
                            status=CheckStatus.FAIL,
                            detail=f"No se pudo leer {ad_account_id} (HTTP {acct_resp.status_code}).",
                        )
                    )
                else:
                    acct = acct_resp.json()
                    results.append(
                        DiagnosticResult(
                            component="Meta Ad Account",
                            status=CheckStatus.OK,
                            detail=(
                                f"{acct.get('id')} ({acct.get('name', 'sin nombre')}), "
                                f"moneda={acct.get('currency', '?')}, status={acct.get('account_status', '?')}."
                            ),
                        )
                    )
        except httpx.HTTPError as exc:
            results.append(
                DiagnosticResult(
                    component="Meta Graph API",
                    status=CheckStatus.FAIL,
                    detail=f"Error de red al consultar Meta Graph API: {exc.__class__.__name__}.",
                )
            )
        finally:
            if owns_client:
                client.close()

        return results

    # ------------------------------------------------------------------
    # Lectura de Targeting Search y Delivery Estimate (solo GET)
    # ------------------------------------------------------------------

    def _require_token(self) -> str:
        token = (
            self.settings.meta_system_user_token.get_secret_value()
            if self.settings.meta_system_user_token
            else ""
        )
        if not token:
            raise ConfigurationError("META_SYSTEM_USER_TOKEN no está configurado.")
        return token

    def _require_ad_account_id(self) -> str:
        ad_account_id = self.settings.meta_ad_account_id
        if not ad_account_id or ad_account_id == "act_000000000000000":
            raise ConfigurationError(
                "META_AD_ACCOUNT_ID faltante o aún con valor de ejemplo (act_000000000000000)."
            )
        return ad_account_id

    @staticmethod
    def _format_meta_error(resp: httpx.Response) -> str:
        """Formatea el detalle de error de Meta Graph API sin exponer tokens."""
        parts = [f"HTTP {resp.status_code}"]
        try:
            body = resp.json()
            err = body.get("error") if isinstance(body, dict) else None
            if isinstance(err, dict):
                if err.get("code") is not None:
                    parts.append(f"code={err['code']}")
                if err.get("error_subcode") is not None:
                    parts.append(f"subcode={err['error_subcode']}")
                if err.get("message"):
                    parts.append(str(err["message"]))
                if err.get("error_user_title"):
                    parts.append(f"title={err['error_user_title']}")
                if err.get("error_user_msg"):
                    parts.append(f"detail={err['error_user_msg']}")
        except ValueError:
            pass
        return " | ".join(parts)

    def _graph_get(
        self,
        path: str,
        *,
        params: dict[str, Any],
        timeout: float = 10.0,
        token_override: str | None = None,
    ) -> dict[str, Any]:
        """Ejecuta una llamada GET de solo lectura contra Meta Graph API sin exponer el token."""
        token = token_override if token_override else self._require_token()
        clean_path = path.lstrip("/")
        url = f"{self.graph_base_url}/{clean_path}"
        headers = {"Authorization": f"Bearer {token}"}
        owns_client = self.http_client is None
        client = self.http_client or httpx.Client(timeout=timeout)
        try:
            resp = client.get(url, params=params, headers=headers)
        except httpx.HTTPError as exc:
            raise MetaAPIError(
                f"Error de red al consultar Meta Graph API ({clean_path}): {exc.__class__.__name__}."
            ) from exc
        finally:
            if owns_client:
                client.close()

        if resp.status_code != 200:
            error_detail = self._format_meta_error(resp)
            raise MetaAPIError(f"Error consultando Meta Graph API ({clean_path}): {error_detail}.")

        data = resp.json()
        if not isinstance(data, dict):
            raise MetaAPIError(f"Respuesta inesperada de Meta Graph API ({clean_path}).")
        return data

    def search_interests(
        self,
        query: str,
        *,
        limit: int = 5,
        locale: str = "es_LA",
        timeout: float = 10.0,
    ) -> list[dict[str, Any]]:
        """Consulta Meta Targeting Search (`type=adinterest`) en modo solo lectura."""
        payload = self._graph_get(
            "search",
            params={
                "type": "adinterest",
                "q": query,
                "limit": limit,
                "locale": locale,
            },
            timeout=timeout,
        )
        items = payload.get("data", [])
        return [item for item in items if isinstance(item, dict)]

    def search_geolocations(
        self,
        query: str,
        *,
        location_types: list[str] | None = None,
        country_code: str | None = None,
        limit: int = 5,
        locale: str = "es_LA",
        timeout: float = 10.0,
    ) -> list[dict[str, Any]]:
        """Consulta Meta Targeting Search (`type=adgeolocation`) en modo solo lectura."""
        params: dict[str, Any] = {
            "type": "adgeolocation",
            "q": query,
            "location_types": json.dumps(location_types or ["country", "city"]),
            "limit": limit,
            "locale": locale,
        }
        if country_code:
            params["country_code"] = country_code.strip().upper()
        payload = self._graph_get("search", params=params, timeout=timeout)
        items = payload.get("data", [])
        return [item for item in items if isinstance(item, dict)]

    def get_delivery_estimate(
        self,
        *,
        targeting_spec: dict[str, Any],
        optimization_goal: OptimizationGoal | str,
        timeout: float = 10.0,
    ) -> dict[str, Any]:
        """Consulta `/{ad_account_id}/delivery_estimate` en modo solo lectura."""
        ad_account_id = self._require_ad_account_id()
        goal_value = (
            optimization_goal.value
            if isinstance(optimization_goal, OptimizationGoal)
            else str(optimization_goal)
        )
        payload = self._graph_get(
            f"{ad_account_id}/delivery_estimate",
            params={
                "optimization_goal": goal_value,
                "targeting_spec": json.dumps(targeting_spec, ensure_ascii=False),
            },
            timeout=timeout,
        )
        items = payload.get("data", [])
        if not items or not isinstance(items[0], dict):
            raise MetaAPIError("Meta Delivery Estimate devolvió una lista vacía.")
        return items[0]

    def get_page_access_token(
        self,
        page_id: str | None = None,
        *,
        timeout: float = 10.0,
    ) -> str:
        """Resuelve el Page Access Token vía `GET /{page_id}?fields=id,name,access_token`."""
        target_page_id = (page_id or self.settings.meta_page_id or "").strip()
        if not target_page_id:
            raise ConfigurationError("META_PAGE_ID es obligatorio para resolver el Page Access Token.")
        payload = self._graph_get(
            target_page_id,
            params={"fields": "id,name,access_token"},
            timeout=timeout,
        )
        page_token = str(payload.get("access_token") or "").strip()
        if not page_token:
            raise MetaAPIError(
                f"Meta Graph API no devolvió `access_token` para la Página {target_page_id}."
            )
        return page_token

    def get_campaign_insights(
        self,
        meta_campaign_id: str,
        *,
        date_preset: str = "last_7d",
        timeout: float = 15.0,
    ) -> list[dict[str, Any]]:
        """Consulta métricas diarias de una campaña (`/{campaign_id}/insights`, solo GET)."""
        cleaned_id = meta_campaign_id.strip()
        if not cleaned_id:
            raise ConfigurationError("meta_campaign_id es obligatorio para consultar insights.")
        payload = self._graph_get(
            f"{cleaned_id}/insights",
            params={
                "fields": (
                    "date_start,date_stop,impressions,clicks,spend,ctr,cpc,"
                    "actions,cost_per_action_type,video_p25_watched_actions"
                ),
                "time_increment": 1,
                "date_preset": date_preset,
            },
            timeout=timeout,
        )
        items = payload.get("data", [])
        return [item for item in items if isinstance(item, dict)]

    # ------------------------------------------------------------------
    # Escritura en Graph API / Marketing API (Fase 3)
    # ------------------------------------------------------------------

    def _graph_post(
        self,
        path: str,
        *,
        data: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        files: dict[str, Any] | None = None,
        content: bytes | None = None,
        base_url: str | None = None,
        headers_extra: dict[str, str] | None = None,
        timeout: float = 60.0,
    ) -> dict[str, Any]:
        """Ejecuta una llamada POST hacia Meta Graph API sin exponer tokens en errores."""
        token = self._require_token()
        if base_url is not None and not path:
            url = base_url
            label = base_url.split("//", 1)[-1]
        else:
            clean_path = path.lstrip("/")
            root = (base_url or self.graph_base_url).rstrip("/")
            url = f"{root}/{clean_path}" if clean_path else root
            label = clean_path or root

        headers: dict[str, str] = {"Authorization": f"Bearer {token}"}
        if headers_extra:
            headers.update(headers_extra)

        owns_client = self.http_client is None
        client = self.http_client or httpx.Client(timeout=timeout)
        try:
            resp = client.post(
                url,
                data=data,
                json=json_body,
                files=files,
                content=content,
                headers=headers,
            )
        except httpx.HTTPError as exc:
            raise MetaAPIError(
                f"Error de red en POST Meta Graph API ({label}): {exc.__class__.__name__}."
            ) from exc
        finally:
            if owns_client:
                client.close()

        if resp.status_code not in (200, 201):
            error_detail = self._format_meta_error(resp)
            raise MetaAPIError(f"Error en POST Meta Graph API ({label}): {error_detail}.")

        parsed = resp.json()
        if not isinstance(parsed, dict):
            raise MetaAPIError(f"Respuesta inesperada en POST Meta Graph API ({label}).")
        return parsed

    def publish_page_reel(
        self,
        *,
        video_path: Path,
        caption: str,
        page_id: str | None = None,
        timeout: float = 120.0,
    ) -> dict[str, str]:
        """Publica un Reel en la Página de Facebook en 3 fases (start -> upload -> finish)."""
        target_page_id = (page_id or self.settings.meta_page_id or "").strip()
        if not target_page_id:
            raise ConfigurationError("META_PAGE_ID es obligatorio para publicar Reels en Facebook.")
        if not video_path.is_file():
            raise FileNotFoundError(f"Archivo de video no encontrado: {video_path}")

        page_token = self.get_page_access_token(target_page_id, timeout=timeout)
        file_bytes = video_path.read_bytes()
        file_size = len(file_bytes)

        start_resp = self._graph_post(
            f"{target_page_id}/video_reels",
            data={"upload_phase": "start"},
            headers_extra={"Authorization": f"Bearer {page_token}"},
            timeout=timeout,
        )
        video_id = str(start_resp.get("video_id") or "").strip()
        if not video_id:
            raise MetaAPIError("Meta Reels start no devolvió `video_id`.")

        upload_url = str(
            start_resp.get("upload_url")
            or f"https://rupload.facebook.com/video-upload/{self.settings.meta_api_version}/{video_id}"
        )
        self._graph_post(
            "",
            base_url=upload_url,
            content=file_bytes,
            headers_extra={
                "Authorization": f"OAuth {page_token}",
                "offset": "0",
                "file_size": str(file_size),
            },
            timeout=timeout,
        )

        finish_resp = self._graph_post(
            f"{target_page_id}/video_reels",
            data={
                "upload_phase": "finish",
                "video_id": video_id,
                "video_state": "PUBLISHED",
                "description": caption,
            },
            headers_extra={"Authorization": f"Bearer {page_token}"},
            timeout=timeout,
        )

        raw_post_id = str(finish_resp.get("post_id") or video_id).strip()
        if "_" in raw_post_id:
            effective_story_id = raw_post_id
        else:
            effective_story_id = f"{target_page_id}_{raw_post_id}"

        return {
            "meta_video_id": video_id,
            "post_id": raw_post_id,
            "effective_object_story_id": effective_story_id,
        }

    def upload_ad_video(self, *, video_path: Path, timeout: float = 120.0) -> str:
        """Sube un `.mp4` a `/{ad_account_id}/advideos` solo cuando no existe `video_id` reutilizable."""
        ad_account_id = self._require_ad_account_id()
        if not video_path.is_file():
            raise FileNotFoundError(f"Archivo de video no encontrado: {video_path}")
        with video_path.open("rb") as fh:
            resp = self._graph_post(
                f"{ad_account_id}/advideos",
                files={"source": (video_path.name, fh, "video/mp4")},
                timeout=timeout,
            )
        video_id = str(resp.get("id") or "").strip()
        if not video_id:
            raise MetaAPIError("Meta `/advideos` no devolvió `id`.")
        return video_id

    def get_story_video_info(
        self,
        story_id: str,
        *,
        timeout: float = 10.0,
    ) -> dict[str, str | None]:
        """Obtiene `video_id` y `message` de un post/Reel orgánico de la Página (solo lectura)."""
        cleaned = story_id.strip()
        if not cleaned:
            return {"video_id": None, "message": None}
        page_id = cleaned.split("_", 1)[0] if "_" in cleaned else self.settings.meta_page_id
        try:
            page_token = self.get_page_access_token(page_id, timeout=timeout)
            payload = self._graph_get(
                cleaned,
                params={
                    "fields": "id,message,attachments{target}",
                    "access_token": page_token,
                },
                timeout=timeout,
            )
        except (MetaAPIError, ConfigurationError):
            return {"video_id": None, "message": None}

        video_id: str | None = None
        attachments = payload.get("attachments", {})
        if isinstance(attachments, dict):
            data = attachments.get("data", [])
            if isinstance(data, list) and data and isinstance(data[0], dict):
                target = data[0].get("target", {})
                if isinstance(target, dict) and target.get("id"):
                    cand = str(target["id"]).strip()
                    if cand.isdigit():
                        video_id = cand
        raw_msg = payload.get("message")
        message = str(raw_msg).strip() if isinstance(raw_msg, str) and raw_msg.strip() else None
        return {"video_id": video_id, "message": message}

    def get_video_duration_sec(self, meta_video_id: str, *, timeout: float = 10.0) -> float | None:
        """Consulta `GET /{video_id}?fields=length` y devuelve la duración en segundos."""
        cleaned = meta_video_id.strip()
        if not cleaned or not cleaned.isdigit():
            return None
        payload: dict[str, Any] | None = None
        try:
            payload = self._graph_get(cleaned, params={"fields": "length"}, timeout=timeout)
        except MetaAPIError:
            if self.settings.meta_page_id:
                try:
                    page_token = self.get_page_access_token(self.settings.meta_page_id, timeout=timeout)
                    payload = self._graph_get(
                        cleaned,
                        params={"fields": "length", "access_token": page_token},
                        timeout=timeout,
                    )
                except (MetaAPIError, ConfigurationError):
                    return None
        if not isinstance(payload, dict):
            return None
        raw_len = payload.get("length")
        if raw_len is None:
            return None
        try:
            duration = float(raw_len)
        except (TypeError, ValueError):
            return None
        return duration if duration > 0 else None

    def _graph_get_url(self, full_url: str, *, timeout: float = 15.0) -> dict[str, Any]:
        """Sigue una URL de paginación `paging.next` de Meta sin exponer el token en errores."""
        safe_label = full_url.split("?", 1)[0].split("//", 1)[-1]
        owns_client = self.http_client is None
        client = self.http_client or httpx.Client(timeout=timeout)
        try:
            resp = client.get(full_url)
        except httpx.HTTPError as exc:
            raise MetaAPIError(
                f"Error de red paginando Meta Graph API ({safe_label}): {exc.__class__.__name__}."
            ) from exc
        finally:
            if owns_client:
                client.close()
        if resp.status_code != 200:
            raise MetaAPIError(
                f"Error paginando Meta Graph API ({safe_label}): HTTP {resp.status_code}."
            )
        parsed = resp.json()
        if not isinstance(parsed, dict):
            raise MetaAPIError(f"Respuesta inesperada paginando Meta Graph API ({safe_label}).")
        return parsed

    def list_page_videos(
        self,
        *,
        limit: int = 25,
        page_id: str | None = None,
        fetch_all: bool = False,
        max_videos: int = 200,
        timeout: float = 15.0,
    ) -> list[dict[str, Any]]:
        """Lista videos y Reels de la Página en solo lectura (`GET /{page_id}/videos`)."""
        target_page_id = (page_id or self.settings.meta_page_id or "").strip()
        if not target_page_id:
            raise ConfigurationError("META_PAGE_ID es obligatorio para listar videos de la Página.")
        page_token = self.get_page_access_token(target_page_id, timeout=timeout)
        per_page = 50 if fetch_all else max(1, min(int(limit), 100))
        cap = max(1, int(max_videos)) if fetch_all else per_page
        payload = self._graph_get(
            f"{target_page_id}/videos",
            params={
                "fields": "id,picture,title,description,length,created_time,views,permalink_url,status,post_id",
                "limit": per_page,
            },
            timeout=timeout,
            token_override=page_token,
        )
        collected: list[dict[str, Any]] = [
            item for item in payload.get("data", []) if isinstance(item, dict)
        ]
        pages = 1
        while fetch_all and len(collected) < cap and pages < 20:
            next_url = (payload.get("paging") or {}).get("next")
            if not isinstance(next_url, str) or not next_url.strip():
                break
            payload = self._graph_get_url(next_url.strip(), timeout=timeout)
            batch = [item for item in payload.get("data", []) if isinstance(item, dict)]
            if not batch:
                break
            collected.extend(batch)
            pages += 1
        return collected[:cap]

    def list_published_posts(
        self,
        *,
        limit: int = 40,
        page_id: str | None = None,
        fetch_all: bool = False,
        max_posts: int = 400,
        timeout: float = 15.0,
    ) -> list[dict[str, Any]]:
        """Lista publicaciones de la Página en solo lectura (`GET /{page_id}/published_posts`)."""
        target_page_id = (page_id or self.settings.meta_page_id or "").strip()
        if not target_page_id:
            raise ConfigurationError("META_PAGE_ID es obligatorio para listar posts de la Página.")
        page_token = self.get_page_access_token(target_page_id, timeout=timeout)
        per_page = 50 if fetch_all else max(1, min(int(limit), 100))
        cap = max(1, int(max_posts)) if fetch_all else per_page
        payload = self._graph_get(
            f"{target_page_id}/published_posts",
            params={
                "fields": (
                    "id,message,created_time,permalink_url,is_eligible_for_promotion,"
                    "promotable_id,status_type,attachments{type,media_type,target{id,url}}"
                ),
                "limit": per_page,
            },
            timeout=timeout,
            token_override=page_token,
        )
        collected: list[dict[str, Any]] = [
            item for item in payload.get("data", []) if isinstance(item, dict)
        ]
        pages = 1
        while fetch_all and len(collected) < cap and pages < 20:
            next_url = (payload.get("paging") or {}).get("next")
            if not isinstance(next_url, str) or not next_url.strip():
                break
            payload = self._graph_get_url(next_url.strip(), timeout=timeout)
            batch = [item for item in payload.get("data", []) if isinstance(item, dict)]
            if not batch:
                break
            collected.extend(batch)
            pages += 1
        return collected[:cap]

    def get_post_promotion_eligibility(
        self,
        story_id: str,
        *,
        timeout: float = 10.0,
    ) -> bool | None:
        """Consulta `is_eligible_for_promotion` de un post puntual (solo lectura)."""
        cleaned = story_id.strip()
        if not cleaned:
            return None
        page_id = cleaned.split("_", 1)[0] if "_" in cleaned else self.settings.meta_page_id
        try:
            page_token = self.get_page_access_token(page_id, timeout=timeout)
            payload = self._graph_get(
                cleaned,
                params={
                    "fields": "id,is_eligible_for_promotion,promotable_id",
                },
                timeout=timeout,
                token_override=page_token,
            )
        except (MetaAPIError, ConfigurationError):
            return None
        raw = payload.get("is_eligible_for_promotion")
        return bool(raw) if isinstance(raw, bool) else None

    def get_video_insights_optional(
        self,
        meta_video_id: str,
        *,
        timeout: float = 10.0,
    ) -> dict[str, Any] | None:
        """Consulta métricas vigentes `v27.0` de `/video_insights`; tolera `403 #200` (`read_insights`)."""
        cleaned = meta_video_id.strip()
        if not cleaned or not cleaned.isdigit():
            return None
        try:
            page_token = self.get_page_access_token(self.settings.meta_page_id, timeout=timeout)
            payload = self._graph_get(
                f"{cleaned}/video_insights",
                params={
                    "metric": (
                        "post_video_avg_time_watched,total_video_10s_views,"
                        "total_video_complete_views,fb_reels_replay_count"
                    ),
                    "access_token": page_token,
                },
                timeout=timeout,
            )
        except (MetaAPIError, ConfigurationError):
            return None
        items = payload.get("data", [])
        if not isinstance(items, list):
            return None
        parsed: dict[str, Any] = {}
        for item in items:
            if not isinstance(item, dict) or not item.get("name"):
                continue
            values = item.get("values")
            if isinstance(values, list) and values and isinstance(values[0], dict):
                parsed[str(item["name"])] = values[0].get("value")
        return parsed or None

    def get_video_thumbnail_url(self, meta_video_id: str, *, timeout: float = 10.0) -> str | None:
        """Consulta `GET /{video_id}/thumbnails` y devuelve la URL preferida o primera disponible."""
        cleaned = meta_video_id.strip()
        if not cleaned:
            return None
        try:
            payload = self._graph_get(
                f"{cleaned}/thumbnails",
                params={"fields": "id,uri,is_preferred"},
                timeout=timeout,
            )
        except MetaAPIError:
            return None
        items = payload.get("data", [])
        if not isinstance(items, list) or not items:
            return None
        for item in items:
            if isinstance(item, dict) and item.get("is_preferred") and item.get("uri"):
                return str(item["uri"])
        for item in items:
            if isinstance(item, dict) and item.get("uri"):
                return str(item["uri"])
        return None

    def upload_ad_image(self, *, image_path: Path, timeout: float = 30.0) -> str:
        """Sube una imagen de miniatura a `/{ad_account_id}/adimages` y retorna su `hash`."""
        ad_account_id = self._require_ad_account_id()
        if not image_path.is_file():
            raise FileNotFoundError(f"Imagen no encontrada: {image_path}")
        with image_path.open("rb") as fh:
            resp = self._graph_post(
                f"{ad_account_id}/adimages",
                files={"filename": (image_path.name, fh, "image/jpeg")},
                timeout=timeout,
            )
        images = resp.get("images")
        if isinstance(images, dict):
            for entry in images.values():
                if isinstance(entry, dict) and entry.get("hash"):
                    return str(entry["hash"])
        raise MetaAPIError("Meta `/adimages` no devolvió `hash` de imagen.")

    def create_campaign(self, payload: dict[str, Any], *, timeout: float = 30.0) -> str:
        """Crea una Campaign en Meta exigiendo `status=PAUSED`."""
        ad_account_id = self._require_ad_account_id()
        self.assert_paused_status(str(payload.get("status", "")))
        resp = self._graph_post(f"{ad_account_id}/campaigns", json_body=payload, timeout=timeout)
        campaign_id = str(resp.get("id") or "").strip()
        if not campaign_id:
            raise MetaAPIError("Meta `/campaigns` no devolvió `id`.")
        return campaign_id

    def create_adset(
        self,
        payload: dict[str, Any],
        *,
        currency: str | None = None,
        timeout: float = 30.0,
    ) -> str:
        """Crea un AdSet en Meta exigiendo `status=PAUSED` y presupuesto `<= MAX_DAILY_BUDGET`."""
        ad_account_id = self._require_ad_account_id()
        self.assert_paused_status(str(payload.get("status", "")))
        if "daily_budget" not in payload:
            raise ConfigurationError("El payload de AdSet debe incluir `daily_budget`.")
        self.settings.validate_daily_budget_minor_units(int(payload["daily_budget"]), currency)
        resp = self._graph_post(f"{ad_account_id}/adsets", json_body=payload, timeout=timeout)
        adset_id = str(resp.get("id") or "").strip()
        if not adset_id:
            raise MetaAPIError("Meta `/adsets` no devolvió `id`.")
        return adset_id

    def update_adset_targeting(
        self,
        adset_id: str,
        *,
        targeting: dict[str, Any],
        timeout: float = 30.0,
    ) -> dict[str, Any]:
        """Actualiza el `targeting` de un AdSet existente manteniéndolo obligatoriamente en `PAUSED`."""
        cleaned_id = adset_id.strip()
        if not cleaned_id:
            raise ConfigurationError("adset_id no puede estar vacío.")
        self.assert_paused_status("PAUSED")
        return self._graph_post(
            cleaned_id,
            json_body={"targeting": targeting, "status": "PAUSED"},
            timeout=timeout,
        )

    def create_ad_creative(self, payload: dict[str, Any], *, timeout: float = 30.0) -> str:
        """Crea un AdCreative en Meta con respaldos seguros ante `HTTP 400 code=100`."""
        ad_account_id = self._require_ad_account_id()
        try:
            resp = self._graph_post(f"{ad_account_id}/adcreatives", json_body=payload, timeout=timeout)
        except MetaAPIError as exc:
            err_msg = str(exc)
            is_code_100 = "HTTP 400" in err_msg and "code=100" in err_msg
            video_cta = (
                payload.get("object_story_spec", {}).get("video_data", {}).get("call_to_action")
                if isinstance(payload.get("object_story_spec"), dict)
                else None
            )
            if (
                is_code_100
                and isinstance(video_cta, dict)
                and video_cta.get("type") == "CONTACT_US"
            ):
                fallback_payload = json.loads(json.dumps(payload))
                fallback_payload["object_story_spec"]["video_data"]["call_to_action"]["type"] = (
                    "LEARN_MORE"
                )
                resp = self._graph_post(
                    f"{ad_account_id}/adcreatives",
                    json_body=fallback_payload,
                    timeout=timeout,
                )
            elif (
                is_code_100
                and isinstance(video_cta, dict)
                and video_cta.get("type") == "WHATSAPP_MESSAGE"
                and "value" in video_cta
                and "app_destination" in err_msg.lower()
            ):
                fallback_payload = json.loads(json.dumps(payload))
                fallback_payload["object_story_spec"]["video_data"]["call_to_action"] = {
                    "type": "WHATSAPP_MESSAGE"
                }
                resp = self._graph_post(
                    f"{ad_account_id}/adcreatives",
                    json_body=fallback_payload,
                    timeout=timeout,
                )
            elif is_code_100 and "object_story_id" in payload and "call_to_action" in payload:
                fallback_payload = {
                    "name": payload["name"],
                    "object_story_id": payload["object_story_id"],
                }
                resp = self._graph_post(
                    f"{ad_account_id}/adcreatives",
                    json_body=fallback_payload,
                    timeout=timeout,
                )
            else:
                raise
        creative_id = str(resp.get("id") or "").strip()
        if not creative_id:
            raise MetaAPIError("Meta `/adcreatives` no devolvió `id`.")
        return creative_id

    def update_ad_creative(
        self,
        ad_id: str,
        *,
        creative_id: str,
        timeout: float = 30.0,
    ) -> dict[str, Any]:
        """Actualiza el creativo de un Ad existente manteniéndolo obligatoriamente en `PAUSED`."""
        cleaned_ad = ad_id.strip()
        cleaned_creative = creative_id.strip()
        if not cleaned_ad or not cleaned_creative:
            raise ConfigurationError("ad_id y creative_id no pueden estar vacíos.")
        self.assert_paused_status("PAUSED")
        return self._graph_post(
            cleaned_ad,
            json_body={"creative": {"creative_id": cleaned_creative}, "status": "PAUSED"},
            timeout=timeout,
        )

    def create_ad(self, payload: dict[str, Any], *, timeout: float = 30.0) -> str:
        """Crea un Ad en Meta exigiendo `status=PAUSED`."""
        ad_account_id = self._require_ad_account_id()
        self.assert_paused_status(str(payload.get("status", "")))
        resp = self._graph_post(f"{ad_account_id}/ads", json_body=payload, timeout=timeout)
        ad_id = str(resp.get("id") or "").strip()
        if not ad_id:
            raise MetaAPIError("Meta `/ads` no devolvió `id`.")
        return ad_id
