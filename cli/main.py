"""CLI unificada de Meta Growth Suite (Typer + Rich)."""

from __future__ import annotations

import json
import shutil
import subprocess
from decimal import Decimal
from enum import StrEnum
from pathlib import Path
from typing import Annotated

import httpx
import typer
from pydantic import BaseModel, ConfigDict, ValidationError
from rich.console import Console
from rich.panel import Panel
from rich.table import Table

from discovery.organic_ranker import (
    MockDiscoveryMetaClient,
    OrganicDiscoveryReport,
    OrganicVideoRanker,
)
from publisher.reel_publisher import (
    MockPublishMetaClient,
    ReelPublisher,
    ReelPublishResult,
)
from publisher.video_processor import VideoProcessor
from segmenter.campaign_builder import (
    CampaignBuilder,
    LaunchPreview,
    LaunchResult,
    MockLaunchMetaClient,
)
from segmenter.cost_monitor import (
    DEFAULT_MAX_COST_PER_CONVERSATION,
    DEFAULT_MIN_CTR_PERCENT,
    AlertSeverity,
    AppliedWinnerDraft,
    CampaignPerformanceReport,
    CostMonitor,
    MockMonitorMetaClient,
)
from segmenter.dictionaries import list_dictionaries, load_dictionary
from segmenter.intent_parser import (
    CampaignMode,
    IntentParser,
    MappedIntentPlan,
    MockIntentGenerator,
    StructuredLLMGenerator,
)
from segmenter.targeting_validator import (
    MockMetaClient,
    TargetingValidationResult,
    TargetingValidator,
)
from shared.config import Settings, get_settings
from shared.db import Database
from shared.meta_client import MetaClient
from shared.models import (
    BudgetLimitError,
    CampaignObjective,
    CheckStatus,
    ConfigurationError,
    DiagnosticResult,
    DraftStatus,
    MetaGrowthError,
)

app = typer.Typer(
    name="meta-growth",
    help="Meta Growth Suite CLI: publicación de videos y campañas Click-to-WhatsApp seguras.",
    no_args_is_help=True,
)
console = Console()


@app.callback()
def main_callback() -> None:
    """Suite CLI unificada para publicación de videos y segmentación Meta Ads."""


def check_ffmpeg(ffmpeg_path: str = "ffmpeg", ffprobe_path: str = "ffprobe") -> DiagnosticResult:
    """Verifica la disponibilidad y versión de FFmpeg (y ffprobe opcional)."""
    resolved_ffmpeg = shutil.which(ffmpeg_path) or (ffmpeg_path if Path(ffmpeg_path).is_file() else None)
    if not resolved_ffmpeg:
        return DiagnosticResult(
            component="FFmpeg",
            status=CheckStatus.FAIL,
            detail=f"No se encontró ejecutable '{ffmpeg_path}' en PATH.",
        )

    try:
        proc = subprocess.run(
            [resolved_ffmpeg, "-version"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except OSError as exc:
        return DiagnosticResult(
            component="FFmpeg",
            status=CheckStatus.FAIL,
            detail=f"Error ejecutando FFmpeg: {exc}",
        )

    if proc.returncode != 0:
        return DiagnosticResult(
            component="FFmpeg",
            status=CheckStatus.FAIL,
            detail=f"FFmpeg devolvió código {proc.returncode}.",
        )

    first_line = (proc.stdout or "").splitlines()[0] if proc.stdout else resolved_ffmpeg
    resolved_ffprobe = shutil.which(ffprobe_path) or (ffprobe_path if Path(ffprobe_path).is_file() else None)
    if not resolved_ffprobe:
        return DiagnosticResult(
            component="FFmpeg",
            status=CheckStatus.WARN,
            detail=f"{first_line} (ffprobe '{ffprobe_path}' no detectado).",
        )

    return DiagnosticResult(
        component="FFmpeg",
        status=CheckStatus.OK,
        detail=f"{first_line} + ffprobe listo.",
    )


def check_database(db_path: Path) -> DiagnosticResult:
    """Inicializa la base SQLite y valida modo WAL + tablas requeridas."""
    required_tables = {"videos", "drafts", "campaigns", "metrics", "winning_segments"}
    try:
        db = Database(db_path)
        db.initialize()
        journal_mode = db.get_journal_mode()
        tables = set(db.list_tables())
        missing = sorted(required_tables - tables)
        if missing:
            return DiagnosticResult(
                component="SQLite WAL",
                status=CheckStatus.FAIL,
                detail=f"Faltan tablas requeridas en {db_path}: {', '.join(missing)}.",
            )
        if journal_mode != "wal":
            return DiagnosticResult(
                component="SQLite WAL",
                status=CheckStatus.WARN,
                detail=f"Base inicializada en {db_path}, pero journal_mode={journal_mode} (esperado wal).",
            )
        return DiagnosticResult(
            component="SQLite WAL",
            status=CheckStatus.OK,
            detail=f"WAL activo en {db_path} ({len(tables)} tablas listas).",
        )
    except Exception as exc:  # noqa: BLE001
        return DiagnosticResult(
            component="SQLite WAL",
            status=CheckStatus.FAIL,
            detail=f"Error inicializando SQLite en {db_path}: {exc}",
        )


def check_dictionaries() -> DiagnosticResult:
    """Verifica que los diccionarios JSON de segmentación carguen correctamente."""
    required = {"whatsapp_objectives", "buyer_signals", "placements", "countries_latam"}
    try:
        names = set(list_dictionaries())
        missing = sorted(required - names)
        if missing:
            return DiagnosticResult(
                component="Segmenter Dictionaries",
                status=CheckStatus.FAIL,
                detail=f"Faltan diccionarios JSON: {', '.join(missing)}.",
            )
        for name in sorted(required):
            load_dictionary(name)
        return DiagnosticResult(
            component="Segmenter Dictionaries",
            status=CheckStatus.OK,
            detail=f"{len(names)} diccionarios JSON cargados ({', '.join(sorted(names))}).",
        )
    except Exception as exc:  # noqa: BLE001
        return DiagnosticResult(
            component="Segmenter Dictionaries",
            status=CheckStatus.FAIL,
            detail=f"Error leyendo diccionarios JSON: {exc}",
        )


def check_gemini(
    settings: Settings,
    *,
    offline: bool = False,
    http_client: httpx.Client | None = None,
    timeout: float = 10.0,
) -> DiagnosticResult:
    """Valida la clave de Gemini API y, en modo online, consulta metadatos del modelo."""
    api_key = settings.gemini_api_key.get_secret_value() if settings.gemini_api_key else ""
    if not api_key:
        return DiagnosticResult(
            component="Gemini API",
            status=CheckStatus.FAIL,
            detail="Falta GEMINI_API_KEY en .env o entorno.",
        )

    if offline:
        return DiagnosticResult(
            component="Gemini API (Offline)",
            status=CheckStatus.OK,
            detail=f"API key configurada (modelo={settings.gemini_model}, modo offline).",
        )

    url = f"https://generativelanguage.googleapis.com/v1beta/models/{settings.gemini_model}"
    headers = {"x-goog-api-key": api_key}
    owns_client = http_client is None
    client = http_client or httpx.Client(timeout=timeout)
    try:
        resp = client.get(url, headers=headers)
        if resp.status_code == 200:
            data = resp.json()
            display_name = data.get("displayName") or data.get("name") or settings.gemini_model
            return DiagnosticResult(
                component="Gemini API",
                status=CheckStatus.OK,
                detail=f"Acceso válido al modelo '{display_name}'.",
            )
        return DiagnosticResult(
            component="Gemini API",
            status=CheckStatus.FAIL,
            detail=f"Gemini API respondió HTTP {resp.status_code} para modelo '{settings.gemini_model}'.",
        )
    except httpx.HTTPError as exc:
        return DiagnosticResult(
            component="Gemini API",
            status=CheckStatus.FAIL,
            detail=f"Error de red al consultar Gemini API: {exc.__class__.__name__}.",
        )
    finally:
        if owns_client:
            client.close()


def run_diagnostics(
    settings: Settings,
    *,
    offline: bool = False,
    meta_http_client: httpx.Client | None = None,
    gemini_http_client: httpx.Client | None = None,
) -> list[DiagnosticResult]:
    """Ejecuta todos los chequeos de Fase 0/1 y devuelve la lista de resultados."""
    results: list[DiagnosticResult] = [
        DiagnosticResult(
            component="Guardrails & Config",
            status=CheckStatus.OK,
            detail=(
                f"MAX_DAILY_BUDGET={settings.max_daily_budget} {settings.default_currency}, "
                f"ENFORCE_PAUSED_ONLY={settings.enforce_paused_only}, país={settings.default_country}."
            ),
        ),
        check_ffmpeg(settings.ffmpeg_path, settings.ffprobe_path),
        check_database(settings.db_path),
        check_dictionaries(),
    ]

    meta_client = MetaClient(settings=settings, http_client=meta_http_client)
    results.extend(meta_client.check_credentials(offline=offline))
    results.append(check_gemini(settings, offline=offline, http_client=gemini_http_client))
    return results


def _render_results_table(results: list[DiagnosticResult]) -> None:
    table = Table(title="Meta Growth Suite — Diagnóstico del sistema", show_lines=False)
    table.add_column("Componente", style="bold cyan", no_wrap=True)
    table.add_column("Estado", no_wrap=True)
    table.add_column("Detalle")

    styles = {
        CheckStatus.OK: "bold green",
        CheckStatus.WARN: "bold yellow",
        CheckStatus.FAIL: "bold red",
    }
    for item in results:
        table.add_row(
            item.component,
            f"[{styles[item.status]}]{item.status.value}[/]",
            item.detail,
        )
    console.print(table)


@app.command("check")
def check_command(
    offline: Annotated[
        bool,
        typer.Option(
            "--offline/--online",
            help="En modo --offline valida formato y entorno local sin llamadas HTTP externas.",
        ),
    ] = False,
    env_file: Annotated[
        Path | None,
        typer.Option(
            "--env-file",
            help="Ruta alternativa de archivo .env a validar.",
        ),
    ] = None,
    json_output: Annotated[
        bool,
        typer.Option(
            "--json-output",
            help="Imprime el diagnóstico en formato JSON.",
        ),
    ] = False,
) -> None:
    """Valida credenciales de Meta, Gemini, SQLite WAL, diccionarios y presencia de FFmpeg."""
    try:
        settings = get_settings(env_file=env_file)
    except ValidationError as exc:
        error_result = [
            DiagnosticResult(
                component="Guardrails & Config",
                status=CheckStatus.FAIL,
                detail=f"Configuración inválida en .env/entorno: {exc.errors()[0].get('msg', str(exc))}",
            )
        ]
        if json_output:
            typer.echo(json.dumps([r.model_dump() for r in error_result], ensure_ascii=False, indent=2))
        else:
            _render_results_table(error_result)
        raise typer.Exit(code=1) from exc

    results = run_diagnostics(settings, offline=offline)
    if json_output:
        typer.echo(json.dumps([r.model_dump() for r in results], ensure_ascii=False, indent=2))
    else:
        _render_results_table(results)

    if any(r.status == CheckStatus.FAIL for r in results):
        raise typer.Exit(code=1)


# ---------------------------------------------------------------------------
# Fase 2: Simulación (`cli plan`) sin escritura en Ads Manager
# ---------------------------------------------------------------------------


class PlanModeOption(StrEnum):
    CTWA = "ctwa"
    WHATSAPP = "whatsapp"
    WA_ME = "wa_me"
    TRAFFIC = "traffic"


_PLAN_MODE_MAP: dict[PlanModeOption, CampaignMode] = {
    PlanModeOption.CTWA: "ctwa",
    PlanModeOption.WHATSAPP: "ctwa",
    PlanModeOption.WA_ME: "wa_me",
    PlanModeOption.TRAFFIC: "wa_me",
}


class PlanSimulationResult(BaseModel):
    """Resultado completo de una simulación de campaña guardada en `drafts`."""

    model_config = ConfigDict(extra="forbid")

    simulation_only: bool = True
    draft_id: int
    video_id: int | None = None
    mapped_plan: MappedIntentPlan
    validation: TargetingValidationResult


def execute_plan_simulation(
    settings: Settings,
    *,
    prompt_text: str,
    daily_budget: Decimal | None = None,
    currency: str | None = None,
    mode: CampaignMode | None = None,
    video_id: int | None = None,
    exclude_interests: list[str] | None = None,
    strict_policy: bool = False,
    mock: bool = False,
    db: Database | None = None,
    llm_generator: StructuredLLMGenerator | None = None,
    meta_client: MetaClient | None = None,
) -> PlanSimulationResult:
    """Ejecuta parser de intención + validación contra Meta (solo lectura) y guarda borrador."""
    effective_currency = (currency or settings.default_currency).strip().upper()
    if daily_budget is not None:
        settings.validate_daily_budget(daily_budget, effective_currency)

    database = db or Database(settings.db_path)
    database.initialize()

    if video_id is not None and database.get_video(video_id) is None:
        raise ConfigurationError(
            f"No existe ningún video registrado con id={video_id} en la tabla `videos`."
        )

    active_generator = llm_generator
    if active_generator is None and mock:
        active_generator = MockIntentGenerator(
            default_country=settings.default_country,
            max_daily_budget=settings.max_daily_budget,
        )

    parser = IntentParser(settings=settings, generator=active_generator)
    mapped_plan = parser.parse(
        prompt_text,
        daily_budget=daily_budget,
        currency=effective_currency,
        mode=mode,
        strict_policy=strict_policy,
    )

    active_meta = meta_client
    if active_meta is None:
        active_meta = (
            MockMetaClient(settings=settings, db=database)
            if mock
            else MetaClient(settings=settings, db=database)
        )

    validator = TargetingValidator(meta_client=active_meta)
    validation = validator.validate(mapped_plan, excluded_interests=exclude_interests)

    draft = database.create_draft(
        video_id=video_id,
        prompt_text=prompt_text.strip(),
        objective=mapped_plan.objective,
        intent_json=mapped_plan.model_dump(mode="json"),
        validated_targeting_json=validation.targeting.model_dump(mode="json"),
        daily_budget=mapped_plan.daily_budget,
        currency=mapped_plan.currency,
        status=DraftStatus.VALIDATED,
    )
    assert draft.id is not None

    return PlanSimulationResult(
        simulation_only=True,
        draft_id=draft.id,
        video_id=video_id,
        mapped_plan=mapped_plan,
        validation=validation,
    )


def _render_plan_simulation(result: PlanSimulationResult, *, mock: bool) -> None:
    plan = result.mapped_plan
    val = result.validation
    est = val.targeting.delivery_estimate
    mode_tag = "SIMULACIÓN MOCK (offline)" if mock else "SIMULACIÓN (solo lectura Meta)"

    summary = Table(
        title=f"Meta Growth Suite — Plan de campaña [{mode_tag}]",
        show_header=False,
    )
    summary.add_column("Campo", style="bold cyan", no_wrap=True)
    summary.add_column("Valor")
    summary.add_row("Draft ID (SQLite)", f"#{result.draft_id} (estado=VALIDATED, 0 escrituras en Meta)")
    if result.video_id is not None:
        summary.add_row("Video vinculado", f"video_id=#{result.video_id}")
    summary.add_row("Nicho / Producto", f"{plan.intent.niche} — {plan.intent.product_or_service}")
    summary.add_row("Enfoque", plan.audience_angle)
    summary.add_row(
        "Objetivo Meta",
        f"{plan.objective.value} | dest={plan.destination_type.value} | goal={plan.optimization_goal.value}",
    )
    summary.add_row("Presupuesto diario", f"{plan.daily_budget} {plan.currency} (dentro de MAX_DAILY_BUDGET)")
    summary.add_row(
        "Edad / Género",
        f"{val.targeting.age_min}-{val.targeting.age_max} años | géneros={val.targeting.genders or 'todos'}",
    )
    excluded = ", ".join(plan.excluded_platforms) if plan.excluded_platforms else "ninguna"
    summary.add_row(
        "Plataformas",
        f"{', '.join(val.targeting.publisher_platforms)} (excluidas: {excluded})",
    )
    summary.add_row("Mensaje WhatsApp", plan.intent.whatsapp_prefill_message)
    console.print(summary)

    targets_table = Table(title="Segmentación validada con IDs reales")
    targets_table.add_column("Tipo", style="bold magenta", no_wrap=True)
    targets_table.add_column("ID / Key", style="bold green", no_wrap=True)
    targets_table.add_column("Nombre")
    targets_table.add_column("Categoría / Topic")
    targets_table.add_column("Detalle")

    for loc in val.resolved_locations:
        extra = f"tipo={loc.location_type}"
        if loc.radius_km is not None:
            extra += f", radio={loc.radius_km}km"
        targets_table.add_row("Ubicación", loc.key, loc.name, "Geolocalización", extra)

    for interest in val.resolved_interests:
        size = "N/D"
        if interest.audience_size_lower_bound is not None and interest.audience_size_upper_bound is not None:
            size = f"{interest.audience_size_lower_bound:,} - {interest.audience_size_upper_bound:,}"
        topic_txt = interest.topic or (" > ".join(interest.path[:2]) if interest.path else "N/D")
        targets_table.add_row("Interés", interest.id, interest.name, topic_txt, f"audiencia={size}")

    console.print(targets_table)

    reach_table = Table(title="Delivery Estimate (alcance estimado)")
    reach_table.add_column("DAU estimado", style="bold cyan")
    reach_table.add_column("MAU mínimo")
    reach_table.add_column("MAU máximo")
    reach_table.add_column("Estado")
    reach_table.add_row(
        f"{est.estimate_dau:,}",
        f"{est.estimate_mau_lower_bound:,}",
        f"{est.estimate_mau_upper_bound:,}",
        "LISTO" if est.estimate_ready else "NO LISTO",
    )
    console.print(reach_table)

    if val.warnings:
        warning_text = "\n".join(f"- {item}" for item in val.warnings)
        console.print(Panel(warning_text, title="Advertencias de segmentación", border_style="yellow"))


@app.command("plan")
def plan_command(
    prompt: Annotated[
        str | None,
        typer.Argument(help="Descripción en texto libre en español de tu producto, público y objetivo."),
    ] = None,
    prompt_opt: Annotated[
        str | None,
        typer.Option("--prompt", "-p", help="Alternativa por flag para la descripción en español."),
    ] = None,
    budget: Annotated[
        Decimal | None,
        typer.Option("--budget", "-b", help="Presupuesto diario a validar contra MAX_DAILY_BUDGET."),
    ] = None,
    mode: Annotated[
        PlanModeOption | None,
        typer.Option("--mode", "-m", help="Modo de objetivo: ctwa (conversaciones) o wa_me (tráfico)."),
    ] = None,
    video_id: Annotated[
        int | None,
        typer.Option("--video-id", help="ID opcional de video registrado en SQLite."),
    ] = None,
    currency: Annotated[
        str | None,
        typer.Option("--currency", help="Moneda ISO-4217 (ej. USD, MXN)."),
    ] = None,
    exclude_interest: Annotated[
        list[str] | None,
        typer.Option(
            "--exclude-interest",
            help="Excluye un interés por nombre o ID antes de guardar el borrador (repetible).",
        ),
    ] = None,
    facebook_only: Annotated[
        bool,
        typer.Option(
            "--facebook-only",
            help="Restringe ubicaciones a solo Facebook (feed y facebook_reels), omitiendo Instagram y Stories.",
        ),
    ] = False,
    welcome_greeting: Annotated[
        str | None,
        typer.Option(
            "--welcome-greeting",
            help="Sobrescribe el saludo inicial de la plantilla WhatsApp (icebreakers).",
        ),
    ] = None,
    ice_breaker: Annotated[
        list[str] | None,
        typer.Option(
            "--ice-breaker",
            help="Pregunta frecuente para la plantilla WhatsApp (repetible, máx. 4 de <= 80 caracteres).",
        ),
    ] = None,
    strict_policy: Annotated[
        bool,
        typer.Option(
            "--strict-policy",
            help="Bloquea el borrador si detecta frases de riesgo MLM/salud/atributos personales.",
        ),
    ] = False,
    mock: Annotated[
        bool,
        typer.Option("--mock", help="Simulación local sin llamadas a Gemini ni Meta API."),
    ] = False,
    env_file: Annotated[
        Path | None,
        typer.Option("--env-file", help="Ruta alternativa de archivo .env."),
    ] = None,
    json_output: Annotated[
        bool,
        typer.Option("--json-output", help="Imprime el borrador simulado en formato JSON."),
    ] = False,
) -> None:
    """Genera y valida un plan de campaña en modo simulación y lo guarda en SQLite `drafts`."""
    resolved_prompt = (prompt_opt if prompt_opt is not None else prompt) or ""
    if not resolved_prompt.strip():
        console.print("[bold red]Error:[/] Debes proporcionar una descripción de campaña (argumento o `--prompt`).")
        raise typer.Exit(code=2)

    try:
        settings = get_settings(env_file=env_file)
        mode_value: CampaignMode | None = _PLAN_MODE_MAP[mode] if mode is not None else None
        result = execute_plan_simulation(
            settings,
            prompt_text=resolved_prompt,
            daily_budget=budget,
            currency=currency,
            mode=mode_value,
            video_id=video_id,
            exclude_interests=exclude_interest,
            strict_policy=strict_policy,
            mock=mock,
        )
    except (BudgetLimitError, MetaGrowthError, ValidationError, ValueError) as exc:
        if json_output:
            typer.echo(json.dumps({"error": str(exc), "type": exc.__class__.__name__}, ensure_ascii=False))
        else:
            console.print(f"[bold red]Error ({exc.__class__.__name__}):[/] {exc}")
        raise typer.Exit(code=1) from exc

    if json_output:
        typer.echo(result.model_dump_json(indent=2))
    else:
        _render_plan_simulation(result, mock=mock)


# ---------------------------------------------------------------------------
# Fase 3: Publicación (`cli publish`) y lanzamiento seguro (`cli launch`)
# ---------------------------------------------------------------------------


def execute_publish_video(
    settings: Settings,
    *,
    video_path: Path,
    caption: str,
    skip_encode: bool = False,
    output_dir: Path | None = None,
    strict_policy: bool = False,
    mock: bool = False,
    db: Database | None = None,
    meta_client: MetaClient | None = None,
    processor: VideoProcessor | None = None,
) -> ReelPublishResult:
    """Procesa un video, lo publica como Reel en la Página y lo registra en SQLite."""
    database = db or Database(settings.db_path)
    database.initialize()

    active_meta = meta_client
    if active_meta is None:
        active_meta = (
            MockPublishMetaClient(settings=settings, db=database)
            if mock
            else MetaClient(settings=settings, db=database)
        )

    publisher = ReelPublisher(
        settings=settings,
        db=database,
        meta_client=active_meta,
        processor=processor,
    )
    return publisher.publish(
        video_path,
        caption=caption,
        skip_encode=skip_encode,
        output_dir=output_dir,
        strict_policy=strict_policy,
        mock=mock,
    )


def _render_publish_result(result: ReelPublishResult) -> None:
    mode_tag = "MOCK" if result.mock else "META GRAPH API"
    table = Table(
        title=f"Meta Growth Suite — Video publicado [{mode_tag}]",
        show_header=False,
    )
    table.add_column("Campo", style="bold cyan", no_wrap=True)
    table.add_column("Valor")
    table.add_row("video_id (SQLite)", f"#{result.video_id}")
    table.add_row("meta_video_id", result.meta_video_id)
    table.add_row("post_id (story_id)", result.effective_object_story_id)
    table.add_row("Archivo sanitizado", result.sanitized_filename)
    table.add_row("Ruta procesada", result.processed_path)
    table.add_row(
        "Metadatos",
        f"{result.width}x{result.height} | {result.duration_sec:.2f}s | {result.size_bytes:,} bytes",
    )
    table.add_row(
        "Prueba social",
        "Reutilizado por SHA-256" if result.reused_existing else "Nuevo Reel publicado",
    )
    console.print(table)
    if result.policy_warnings:
        console.print(
            Panel(
                "\n".join(f"- {item}" for item in result.policy_warnings),
                title="Advertencias de cumplimiento Meta Ads",
                border_style="yellow",
            )
        )


@app.command("publish")
def publish_command(
    video_path: Annotated[
        Path,
        typer.Argument(help="Ruta del archivo de video local a procesar y publicar."),
    ],
    caption: Annotated[
        str,
        typer.Option("--caption", "-c", help="Descripción/copy del Reel al publicarse en la Página."),
    ],
    skip_encode: Annotated[
        bool,
        typer.Option("--skip-encode", help="Omite recodificación FFmpeg (solo valida y sanitiza nombre)."),
    ] = False,
    output_dir: Annotated[
        Path | None,
        typer.Option("--output-dir", help="Directorio destino para el video procesado."),
    ] = None,
    facebook_only: Annotated[
        bool,
        typer.Option(
            "--facebook-only",
            help="Restringe ubicaciones a solo Facebook (feed y facebook_reels), omitiendo Instagram y Stories.",
        ),
    ] = False,
    welcome_greeting: Annotated[
        str | None,
        typer.Option(
            "--welcome-greeting",
            help="Sobrescribe el saludo inicial de la plantilla WhatsApp (icebreakers).",
        ),
    ] = None,
    ice_breaker: Annotated[
        list[str] | None,
        typer.Option(
            "--ice-breaker",
            help="Pregunta frecuente para la plantilla WhatsApp (repetible, máx. 4 de <= 80 caracteres).",
        ),
    ] = None,
    strict_policy: Annotated[
        bool,
        typer.Option(
            "--strict-policy",
            help="Bloquea la publicación si el caption contiene frases de riesgo MLM/salud.",
        ),
    ] = False,
    mock: Annotated[
        bool,
        typer.Option("--mock", help="Simula la subida a Meta sin credenciales ni llamadas HTTP."),
    ] = False,
    env_file: Annotated[
        Path | None,
        typer.Option("--env-file", help="Ruta alternativa de archivo .env."),
    ] = None,
    json_output: Annotated[
        bool,
        typer.Option("--json-output", help="Imprime el resultado en formato JSON."),
    ] = False,
) -> None:
    """Procesa un video con FFmpeg, lo publica como Reel y guarda su `post_id` en SQLite."""
    try:
        settings = get_settings(env_file=env_file)
        result = execute_publish_video(
            settings,
            video_path=video_path,
            caption=caption,
            skip_encode=skip_encode,
            output_dir=output_dir,
            strict_policy=strict_policy,
            mock=mock,
        )
    except (BudgetLimitError, MetaGrowthError, ValidationError, ValueError, FileNotFoundError) as exc:
        if json_output:
            typer.echo(json.dumps({"error": str(exc), "type": exc.__class__.__name__}, ensure_ascii=False))
        else:
            console.print(f"[bold red]Error ({exc.__class__.__name__}):[/] {exc}")
        raise typer.Exit(code=1) from exc

    if json_output:
        typer.echo(result.model_dump_json(indent=2))
    else:
        _render_publish_result(result)


def prepare_launch_preview(
    settings: Settings,
    *,
    draft_id: int,
    video_id: int | None = None,
    story_id: str | None = None,
    meta_video_id: str | None = None,
    story_ids: list[str] | None = None,
    meta_video_ids: list[str] | None = None,
    campaign_name: str | None = None,
    daily_budget_override: Decimal | None = None,
    facebook_only: bool = False,
    welcome_greeting: str | None = None,
    ice_breakers: list[str] | None = None,
    strict_policy: bool = False,
    mock: bool = False,
    db: Database | None = None,
    meta_client: MetaClient | None = None,
) -> LaunchPreview:
    """Prepara y valida el resumen previo al lanzamiento sin escribir en Meta."""
    database = db or Database(settings.db_path)
    database.initialize()

    active_meta = meta_client
    if active_meta is None:
        active_meta = (
            MockLaunchMetaClient(settings=settings, db=database)
            if mock
            else MetaClient(settings=settings, db=database)
        )

    builder = CampaignBuilder(settings=settings, db=database, meta_client=active_meta)
    return builder.prepare_launch(
        draft_id,
        video_id=video_id,
        story_id=story_id,
        meta_video_id=meta_video_id,
        story_ids=story_ids,
        meta_video_ids=meta_video_ids,
        campaign_name=campaign_name,
        daily_budget_override=daily_budget_override,
        facebook_only=facebook_only,
        welcome_greeting=welcome_greeting,
        ice_breakers=ice_breakers,
        strict_policy=strict_policy,
    )


def execute_campaign_launch(
    settings: Settings,
    *,
    draft_id: int,
    confirmed: bool,
    video_id: int | None = None,
    story_id: str | None = None,
    meta_video_id: str | None = None,
    story_ids: list[str] | None = None,
    meta_video_ids: list[str] | None = None,
    campaign_name: str | None = None,
    daily_budget_override: Decimal | None = None,
    existing_meta_campaign_id: str | None = None,
    existing_meta_adset_id: str | None = None,
    facebook_only: bool = False,
    welcome_greeting: str | None = None,
    ice_breakers: list[str] | None = None,
    strict_policy: bool = False,
    mock: bool = False,
    db: Database | None = None,
    meta_client: MetaClient | None = None,
) -> LaunchResult:
    """Ejecuta la creación segura de Campaign, AdSet y 1..N Ads en estado `PAUSED`."""
    database = db or Database(settings.db_path)
    database.initialize()

    active_meta = meta_client
    if active_meta is None:
        active_meta = (
            MockLaunchMetaClient(settings=settings, db=database)
            if mock
            else MetaClient(settings=settings, db=database)
        )

    builder = CampaignBuilder(settings=settings, db=database, meta_client=active_meta)
    return builder.launch(
        draft_id,
        confirmed=confirmed,
        video_id=video_id,
        story_id=story_id,
        meta_video_id=meta_video_id,
        story_ids=story_ids,
        meta_video_ids=meta_video_ids,
        campaign_name=campaign_name,
        daily_budget_override=daily_budget_override,
        existing_meta_campaign_id=existing_meta_campaign_id,
        existing_meta_adset_id=existing_meta_adset_id,
        facebook_only=facebook_only,
        welcome_greeting=welcome_greeting,
        ice_breakers=ice_breakers,
        strict_policy=strict_policy,
        mock=mock,
    )


def _render_launch_preview(preview: LaunchPreview, *, mock: bool) -> None:
    bp = preview.blueprint
    mode_tag = "MOCK" if mock else "META ADS API"
    table = Table(
        title=f"Meta Growth Suite — Resumen previo al lanzamiento [{mode_tag}]",
        show_header=False,
    )
    table.add_column("Campo", style="bold cyan", no_wrap=True)
    table.add_column("Valor")
    video_label = f"#{preview.video_id}" if preview.video_id is not None else "N/A (post orgánico)"
    table.add_row("Draft ID / Video ID", f"draft=#{preview.draft_id} | video={video_label}")
    table.add_row("Nombre campaña", bp.name)
    table.add_row(
        "Objetivo / Modo WhatsApp",
        f"{bp.objective.value} | dest={bp.destination_type.value} | goal={bp.optimization_goal.value}",
    )
    if preview.wa_me_url:
        table.add_row("Enlace wa.me", preview.wa_me_url)
    table.add_row("Presupuesto diario", f"{bp.daily_budget} {bp.currency} (<= MAX_DAILY_BUDGET)")
    table.add_row(
        "Estado obligatorio",
        f"Campaign={bp.status} | AdSet={bp.adset_status} | Ad={bp.ad_status}",
    )
    locs = ", ".join(f"{loc.name} ({loc.key})" for loc in bp.targeting.geo_locations)
    interests = ", ".join(f"{it.name} ({it.id})" for it in bp.targeting.interests) or "Abierto"
    table.add_row("Targeting validado", f"Ubicaciones: {locs}\nIntereses: {interests}")
    if preview.placement_note:
        table.add_row("Ubicaciones", preview.placement_note)
    if preview.uses_social_proof:
        creative_desc = (
            f"Reutiliza prueba social: effective_object_story_id="
            f"{preview.creative_source['effective_object_story_id']}"
        )
    elif preview.creative_source.get("video_id"):
        cta_label = (
            "CTA wa.me"
            if bp.objective == CampaignObjective.OUTCOME_TRAFFIC
            else "CTA WHATSAPP_MESSAGE"
        )
        creative_desc = (
            f"Reutiliza video_id={preview.creative_source['video_id']} "
            f"en object_story_spec.video_data (+ {cta_label})"
        )
    else:
        creative_desc = "Sin post_id/video_id previo: subirá archivo .mp4 a /advideos"
    table.add_row("Creativo", creative_desc)
    if len(preview.ads) > 1:
        labels = ", ".join(entry.label for entry in preview.ads)
        table.add_row("Anuncios (multi-ad)", f"{len(preview.ads)} anuncios en PAUSED: {labels}")
    if preview.welcome_template is not None:
        qs = "\n".join(
            f"  {idx}. {q}" for idx, q in enumerate(preview.welcome_template.ice_breakers, start=1)
        )
        table.add_row(
            "Plantilla WhatsApp",
            f"{preview.welcome_template.greeting}\n{qs}",
        )
    table.add_row("Idempotency Key", preview.idempotency_key)
    console.print(table)
    if preview.policy_warnings:
        console.print(
            Panel(
                "\n".join(f"- {item}" for item in preview.policy_warnings),
                title="Advertencias de cumplimiento Meta Ads",
                border_style="yellow",
            )
        )


def _render_launch_result(result: LaunchResult) -> None:
    mode_tag = "MOCK" if result.mock else "META ADS API"
    table = Table(
        title=f"Meta Growth Suite — Campaña creada en PAUSED [{mode_tag}]",
        show_header=False,
    )
    table.add_column("Entidad", style="bold green", no_wrap=True)
    table.add_column("ID / Valor")
    table.add_row("Registro SQLite (campaigns)", f"#{result.campaign_record_id}")
    table.add_row("Estado en Meta", result.status)
    table.add_row("meta_campaign_id", result.meta_campaign_id)
    table.add_row("meta_adset_id", result.meta_adset_id)
    table.add_row("meta_creative_id", result.meta_creative_id)
    table.add_row("meta_ad_id", result.meta_ad_id)
    table.add_row("Fuente creativa", result.creative_source_type.value)
    if result.effective_object_story_id:
        table.add_row("effective_object_story_id", result.effective_object_story_id)
    if result.uploaded_ad_video_id:
        table.add_row("uploaded_ad_video_id", result.uploaded_ad_video_id)
    if len(result.created_ads) > 1:
        ads_lines = "\n".join(
            f"  - {a.ad_name}: ad_id={a.meta_ad_id}, creative_id={a.meta_creative_id} ({a.status})"
            for a in result.created_ads
        )
        table.add_row("Anuncios creados", ads_lines)
    table.add_row("Idempotency Key", result.idempotency_key)
    console.print(table)


@app.command("launch")
def launch_command(
    draft_id: Annotated[
        int,
        typer.Option("--draft-id", help="ID del borrador validado en la tabla `drafts`."),
    ],
    video_id: Annotated[
        int | None,
        typer.Option("--video-id", help="ID de video en `videos` (si no estaba vinculado al borrador)."),
    ] = None,
    story_id: Annotated[
        list[str] | None,
        typer.Option(
            "--story-id",
            help="effective_object_story_id de post/Reel orgánico (<page_id>_<post_id>, repetible para multi-anuncio).",
        ),
    ] = None,
    meta_video_id: Annotated[
        list[str] | None,
        typer.Option(
            "--meta-video-id",
            help="ID numérico de video/Reel existente en Meta (repetible para campañas multi-anuncio).",
        ),
    ] = None,
    name: Annotated[
        str | None,
        typer.Option("--name", help="Nombre personalizado para la campaña."),
    ] = None,
    resume_campaign_id: Annotated[
        str | None,
        typer.Option(
            "--resume-campaign-id",
            help="Reutiliza una campaña PAUSED ya creada en Meta para evitar duplicarla.",
        ),
    ] = None,
    resume_adset_id: Annotated[
        str | None,
        typer.Option(
            "--resume-adset-id",
            help="Reutiliza un AdSet PAUSED ya creado en Meta para evitar duplicarlo.",
        ),
    ] = None,
    facebook_only: Annotated[
        bool,
        typer.Option(
            "--facebook-only",
            help="Restringe ubicaciones a solo Facebook (feed y facebook_reels), omitiendo Instagram y Stories.",
        ),
    ] = False,
    welcome_greeting: Annotated[
        str | None,
        typer.Option(
            "--welcome-greeting",
            help="Sobrescribe el saludo inicial de la plantilla WhatsApp (icebreakers).",
        ),
    ] = None,
    ice_breaker: Annotated[
        list[str] | None,
        typer.Option(
            "--ice-breaker",
            help="Pregunta frecuente para la plantilla WhatsApp (repetible, máx. 4 de <= 80 caracteres).",
        ),
    ] = None,
    strict_policy: Annotated[
        bool,
        typer.Option(
            "--strict-policy",
            help="Bloquea el lanzamiento si el copy contiene frases de riesgo MLM/salud.",
        ),
    ] = False,
    yes: Annotated[
        bool,
        typer.Option("--yes", "-y", help="Confirma explícitamente la escritura en Meta sin prompt interactivo."),
    ] = False,
    mock: Annotated[
        bool,
        typer.Option("--mock", help="Simula la creación en Meta Ads sin llamadas HTTP reales."),
    ] = False,
    env_file: Annotated[
        Path | None,
        typer.Option("--env-file", help="Ruta alternativa de archivo .env."),
    ] = None,
    json_output: Annotated[
        bool,
        typer.Option("--json-output", help="Imprime el resultado final en formato JSON."),
    ] = False,
) -> None:
    """Crea Campaign, AdSet, AdCreative y Ad en estado `PAUSED` desde un borrador validado."""
    try:
        settings = get_settings(env_file=env_file)
        preview = prepare_launch_preview(
            settings,
            draft_id=draft_id,
            video_id=video_id,
            story_ids=story_id,
            meta_video_ids=meta_video_id,
            campaign_name=name,
            facebook_only=facebook_only,
            welcome_greeting=welcome_greeting,
            ice_breakers=ice_breaker,
            strict_policy=strict_policy,
            mock=mock,
        )
        if not json_output:
            _render_launch_preview(preview, mock=mock)

        confirmed = yes
        if not confirmed:
            confirmed = typer.confirm(
                "¿Confirmas crear Campaign, AdSet, AdCreative y Ad en Meta Ads en estado PAUSED?",
                default=False,
            )
            if not confirmed:
                if json_output:
                    typer.echo(json.dumps({"cancelled": True, "draft_id": draft_id}, ensure_ascii=False))
                else:
                    console.print("[bold yellow]Lanzamiento cancelado por el usuario (0 escrituras en Meta).[/]")
                raise typer.Exit(code=1)

        result = execute_campaign_launch(
            settings,
            draft_id=draft_id,
            confirmed=confirmed,
            video_id=video_id,
            story_ids=story_id,
            meta_video_ids=meta_video_id,
            campaign_name=name,
            existing_meta_campaign_id=resume_campaign_id,
            existing_meta_adset_id=resume_adset_id,
            facebook_only=facebook_only,
            welcome_greeting=welcome_greeting,
            ice_breakers=ice_breaker,
            strict_policy=strict_policy,
            mock=mock,
        )
    except typer.Exit:
        raise
    except (BudgetLimitError, MetaGrowthError, ValidationError, ValueError, FileNotFoundError) as exc:
        if json_output:
            typer.echo(json.dumps({"error": str(exc), "type": exc.__class__.__name__}, ensure_ascii=False))
        else:
            console.print(f"[bold red]Error ({exc.__class__.__name__}):[/] {exc}")
        raise typer.Exit(code=1) from exc

    if json_output:
        typer.echo(result.model_dump_json(indent=2))
    else:
        _render_launch_result(result)


# ---------------------------------------------------------------------------
# Fase 4: Monitor de costos (`cli monitor`) y ganadores (`cli winners`)
# ---------------------------------------------------------------------------

winners_app = typer.Typer(
    name="winners",
    help="Gestiona segmentos ganadores guardados en SQLite (`list`, `save`, `apply`).",
    no_args_is_help=True,
)
app.add_typer(winners_app, name="winners")


def execute_cost_monitor(
    settings: Settings,
    *,
    campaign_id: int | None = None,
    date_preset: str = "last_7d",
    max_cost: Decimal = DEFAULT_MAX_COST_PER_CONVERSATION,
    min_ctr: Decimal = DEFAULT_MIN_CTR_PERCENT,
    mock: bool = False,
    db: Database | None = None,
    meta_client: MetaClient | None = None,
) -> list[CampaignPerformanceReport]:
    """Sincroniza insights diarios (solo GET) y evalúa alertas de costo/CTR."""
    database = db or Database(settings.db_path)
    database.initialize()

    active_meta = meta_client
    if active_meta is None:
        active_meta = (
            MockMonitorMetaClient(settings=settings, db=database)
            if mock
            else MetaClient(settings=settings, db=database)
        )

    monitor = CostMonitor(
        settings=settings,
        db=database,
        meta_client=active_meta,
        max_cost_per_conversation=max_cost,
        min_ctr_percent=min_ctr,
    )
    return monitor.sync_and_evaluate(
        campaign_id=campaign_id,
        date_preset=date_preset,
        mock=mock,
    )


def _render_monitor_reports(reports: list[CampaignPerformanceReport], *, mock: bool) -> None:
    if not reports:
        console.print("[yellow]No hay campañas registradas en SQLite para monitorear.[/]")
        return

    mode_tag = "MOCK" if mock else "META INSIGHTS API"
    table = Table(title=f"Meta Growth Suite — Monitor de costos [{mode_tag}]")
    table.add_column("ID", style="bold cyan", no_wrap=True)
    table.add_column("Campaña")
    table.add_column("Estado", no_wrap=True)
    table.add_column("Gasto", justify="right")
    table.add_column("Conv.", justify="right")
    table.add_column("Costo/Conv.", justify="right")
    table.add_column("CTR", justify="right")
    table.add_column("Hook 3s", justify="right")
    table.add_column("Ret. 25%", justify="right")
    table.add_column("Score", justify="right")

    status_styles = {
        "HEALTHY": "bold green",
        "WATCH": "bold yellow",
        "ALERT": "bold red",
        "NO_DATA": "dim",
    }
    for rep in reports:
        cost_txt = f"{rep.avg_cost_per_conversation} {rep.currency}" if rep.avg_cost_per_conversation is not None else "N/D"
        ctr_txt = f"{rep.avg_ctr}%" if rep.avg_ctr is not None else "N/D"
        hook_txt = f"{rep.hook_rate_3s_percent}%" if rep.hook_rate_3s_percent is not None else "N/D"
        hold_txt = f"{rep.hold_rate_p25_percent}%" if rep.hold_rate_p25_percent is not None else "N/D"
        winner_badge = " ★" if rep.is_winner_candidate else ""
        table.add_row(
            f"#{rep.campaign_id}",
            f"{rep.campaign_name}{winner_badge}",
            f"[{status_styles[rep.health_status]}]{rep.health_status}[/]",
            f"{rep.total_spend} {rep.currency}",
            str(rep.total_conversations),
            cost_txt,
            ctr_txt,
            hook_txt,
            hold_txt,
            f"{rep.score:.1f}",
        )
    console.print(table)

    alert_lines: list[str] = []
    for rep in reports:
        for alert in rep.alerts:
            prefix = "CRÍTICO" if alert.severity == AlertSeverity.CRITICAL else alert.severity.value
            alert_lines.append(
                f"- [#{rep.campaign_id}] ({prefix}) {alert.message} Acción: {alert.recommendation}"
            )
    if alert_lines:
        console.print(Panel("\n".join(alert_lines), title="Alertas y recomendaciones", border_style="yellow"))


@app.command("monitor")
def monitor_command(
    campaign_id: Annotated[
        int | None,
        typer.Option("--campaign-id", help="Filtra por ID local de campaña en SQLite."),
    ] = None,
    date_preset: Annotated[
        str,
        typer.Option("--date-preset", help="Ventana de insights Meta (ej. today, last_7d, last_30d)."),
    ] = "last_7d",
    max_cost: Annotated[
        Decimal,
        typer.Option("--max-cost", help="Umbral máximo de costo por conversación."),
    ] = DEFAULT_MAX_COST_PER_CONVERSATION,
    min_ctr: Annotated[
        Decimal,
        typer.Option("--min-ctr", help="Umbral mínimo de CTR (%) antes de alertar."),
    ] = DEFAULT_MIN_CTR_PERCENT,
    mock: Annotated[
        bool,
        typer.Option("--mock", help="Usa insights simulados sin llamadas HTTP ni credenciales."),
    ] = False,
    env_file: Annotated[
        Path | None,
        typer.Option("--env-file", help="Ruta alternativa de archivo .env."),
    ] = None,
    json_output: Annotated[
        bool,
        typer.Option("--json-output", help="Imprime el reporte de monitoreo en JSON."),
    ] = False,
) -> None:
    """Sincroniza métricas diarias de Meta Insights (solo lectura) y evalúa alertas de costo."""
    try:
        settings = get_settings(env_file=env_file)
        reports = execute_cost_monitor(
            settings,
            campaign_id=campaign_id,
            date_preset=date_preset,
            max_cost=max_cost,
            min_ctr=min_ctr,
            mock=mock,
        )
    except (BudgetLimitError, MetaGrowthError, ValidationError, ValueError) as exc:
        if json_output:
            typer.echo(json.dumps({"error": str(exc), "type": exc.__class__.__name__}, ensure_ascii=False))
        else:
            console.print(f"[bold red]Error ({exc.__class__.__name__}):[/] {exc}")
        raise typer.Exit(code=1) from exc

    if json_output:
        typer.echo(json.dumps([r.model_dump(mode="json") for r in reports], ensure_ascii=False, indent=2))
    else:
        _render_monitor_reports(reports, mock=mock)


@winners_app.command("list")
def winners_list_command(
    limit: Annotated[
        int,
        typer.Option("--limit", help="Número máximo de segmentos ganadores a mostrar."),
    ] = 20,
    env_file: Annotated[
        Path | None,
        typer.Option("--env-file", help="Ruta alternativa de archivo .env."),
    ] = None,
    json_output: Annotated[
        bool,
        typer.Option("--json-output", help="Imprime la lista en formato JSON."),
    ] = False,
) -> None:
    """Lista los segmentos ganadores guardados en SQLite ordenados por score."""
    try:
        settings = get_settings(env_file=env_file)
        db = Database(settings.db_path)
        db.initialize()
        monitor = CostMonitor(settings=settings, db=db, meta_client=MetaClient(settings=settings, db=db))
        winners = monitor.list_winners(limit=limit)
    except (MetaGrowthError, ValidationError, ValueError) as exc:
        if json_output:
            typer.echo(json.dumps({"error": str(exc), "type": exc.__class__.__name__}, ensure_ascii=False))
        else:
            console.print(f"[bold red]Error ({exc.__class__.__name__}):[/] {exc}")
        raise typer.Exit(code=1) from exc

    if json_output:
        typer.echo(json.dumps([w.model_dump(mode="json") for w in winners], ensure_ascii=False, indent=2))
        return

    if not winners:
        console.print("[yellow]No hay segmentos ganadores guardados todavía.[/]")
        return

    table = Table(title="Meta Growth Suite — Segmentos ganadores")
    table.add_column("ID", style="bold cyan", no_wrap=True)
    table.add_column("Nicho")
    table.add_column("País", no_wrap=True)
    table.add_column("Objetivo")
    table.add_column("Conv.", justify="right")
    table.add_column("Costo/Conv.", justify="right")
    table.add_column("Gasto", justify="right")
    table.add_column("Score", justify="right", style="bold green")
    for w in winners:
        table.add_row(
            f"#{w.id}",
            w.niche,
            w.country_code,
            w.objective.value,
            str(w.total_conversations),
            str(w.avg_cost_per_conversation),
            str(w.total_spend),
            f"{w.score:.1f}",
        )
    console.print(table)


@winners_app.command("save")
def winners_save_command(
    campaign_id: Annotated[
        int,
        typer.Option("--campaign-id", help="ID local de campaña en SQLite cuyas métricas se promoverán."),
    ],
    niche: Annotated[
        str | None,
        typer.Option("--niche", help="Etiqueta opcional de nicho para el segmento ganador."),
    ] = None,
    country: Annotated[
        str | None,
        typer.Option("--country", help="Código de país ISO-2 opcional (ej. MX, CO)."),
    ] = None,
    env_file: Annotated[
        Path | None,
        typer.Option("--env-file", help="Ruta alternativa de archivo .env."),
    ] = None,
    json_output: Annotated[
        bool,
        typer.Option("--json-output", help="Imprime el segmento guardado en JSON."),
    ] = False,
) -> None:
    """Guarda el targeting de una campaña con métricas en la tabla `winning_segments`."""
    try:
        settings = get_settings(env_file=env_file)
        db = Database(settings.db_path)
        db.initialize()
        monitor = CostMonitor(settings=settings, db=db, meta_client=MetaClient(settings=settings, db=db))
        saved = monitor.save_winner_from_campaign(campaign_id, niche=niche, country_code=country)
    except (MetaGrowthError, ValidationError, ValueError) as exc:
        if json_output:
            typer.echo(json.dumps({"error": str(exc), "type": exc.__class__.__name__}, ensure_ascii=False))
        else:
            console.print(f"[bold red]Error ({exc.__class__.__name__}):[/] {exc}")
        raise typer.Exit(code=1) from exc

    if json_output:
        typer.echo(saved.model_dump_json(indent=2))
        return

    table = Table(title="Segmento ganador guardado", show_header=False)
    table.add_column("Campo", style="bold cyan", no_wrap=True)
    table.add_column("Valor")
    table.add_row("winner_id", f"#{saved.id}")
    table.add_row("campaign_id", f"#{saved.campaign_id}")
    table.add_row("Nicho / País", f"{saved.niche} ({saved.country_code})")
    table.add_row("Objetivo", saved.objective.value)
    table.add_row("Conversaciones", str(saved.total_conversations))
    table.add_row("Costo/Conv. promedio", str(saved.avg_cost_per_conversation))
    table.add_row("Score", f"{saved.score:.1f}")
    console.print(table)


@winners_app.command("apply")
def winners_apply_command(
    winner_id: Annotated[
        int,
        typer.Argument(help="ID del segmento ganador a reutilizar como borrador."),
    ],
    budget: Annotated[
        Decimal | None,
        typer.Option("--budget", "-b", help="Presupuesto diario a validar contra MAX_DAILY_BUDGET."),
    ] = None,
    currency: Annotated[
        str | None,
        typer.Option("--currency", help="Moneda ISO-4217 (ej. USD, MXN)."),
    ] = None,
    video_id: Annotated[
        int | None,
        typer.Option("--video-id", help="ID opcional de video registrado en SQLite."),
    ] = None,
    prompt: Annotated[
        str | None,
        typer.Option("--prompt", "-p", help="Descripción opcional del nuevo anuncio."),
    ] = None,
    env_file: Annotated[
        Path | None,
        typer.Option("--env-file", help="Ruta alternativa de archivo .env."),
    ] = None,
    json_output: Annotated[
        bool,
        typer.Option("--json-output", help="Imprime el borrador creado en JSON."),
    ] = False,
) -> None:
    """Crea un nuevo borrador `VALIDATED` listo para `cli launch` desde un segmento ganador."""
    try:
        settings = get_settings(env_file=env_file)
        db = Database(settings.db_path)
        db.initialize()
        monitor = CostMonitor(settings=settings, db=db, meta_client=MetaClient(settings=settings, db=db))
        applied: AppliedWinnerDraft = monitor.apply_winner_to_draft(
            winner_id,
            prompt_text=prompt,
            daily_budget=budget,
            currency=currency,
            video_id=video_id,
        )
    except (BudgetLimitError, MetaGrowthError, ValidationError, ValueError) as exc:
        if json_output:
            typer.echo(json.dumps({"error": str(exc), "type": exc.__class__.__name__}, ensure_ascii=False))
        else:
            console.print(f"[bold red]Error ({exc.__class__.__name__}):[/] {exc}")
        raise typer.Exit(code=1) from exc

    if json_output:
        typer.echo(applied.model_dump_json(indent=2))
        return

    table = Table(title="Borrador creado desde segmento ganador", show_header=False)
    table.add_column("Campo", style="bold cyan", no_wrap=True)
    table.add_column("Valor")
    table.add_row("winner_id", f"#{applied.winner_id}")
    table.add_row("draft_id (SQLite)", f"#{applied.draft_id} (estado={applied.status.value})")
    if applied.video_id is not None:
        table.add_row("video_id vinculado", f"#{applied.video_id}")
    table.add_row("Nicho / País", f"{applied.niche} ({applied.country_code})")
    table.add_row("Objetivo", applied.objective.value)
    table.add_row("Presupuesto diario", f"{applied.daily_budget} {applied.currency}")
    console.print(table)


# ---------------------------------------------------------------------------
# Fase 6: Discovery y ranking de Reels/videos orgánicos (`cli discover`)
# ---------------------------------------------------------------------------


def execute_organic_discovery(
    settings: Settings,
    *,
    limit: int = 20,
    top: int = 5,
    angle: str | None = None,
    min_views: int = 0,
    max_duration: float | None = None,
    only_promotable: bool = False,
    save_snapshot: bool = False,
    fetch_all: bool = False,
    max_videos: int = 200,
    mock: bool = False,
    db: Database | None = None,
    meta_client: MetaClient | None = None,
) -> OrganicDiscoveryReport:
    """Lista y rankea videos/Reels orgánicos de la Página (solo lectura)."""
    database = db or Database(settings.db_path)
    database.initialize()

    active_meta = meta_client
    if active_meta is None:
        active_meta = (
            MockDiscoveryMetaClient(settings=settings, db=database)
            if mock
            else MetaClient(settings=settings, db=database)
        )

    ranker = OrganicVideoRanker(settings=settings, db=database, meta_client=active_meta)
    return ranker.discover(
        limit=limit,
        top=top,
        angle=angle,
        min_views=min_views,
        max_duration=max_duration,
        only_promotable=only_promotable,
        save_snapshot=save_snapshot,
        fetch_all=fetch_all,
        max_videos=max_videos,
        mock=mock,
    )


def _render_discovery_report(report: OrganicDiscoveryReport) -> None:
    mode_tag = "MOCK" if report.mock else "META GRAPH API (solo lectura)"
    table = Table(
        title=f"Meta Growth Suite — Top {len(report.candidates)} videos orgánicos [{mode_tag}]",
        show_header=True,
    )
    table.add_column("#", style="bold cyan", justify="right", no_wrap=True)
    table.add_column("Video ID", style="bold", no_wrap=True)
    table.add_column("Vistas", justify="right", no_wrap=True)
    table.add_column("V/día", justify="right", no_wrap=True)
    table.add_column("Duración / Ubicación", no_wrap=True)
    table.add_column("Ángulo", no_wrap=True)
    table.add_column("Elegible", justify="center", no_wrap=True)
    table.add_column("Policy", justify="center", no_wrap=True)
    table.add_column("Score", style="bold green", justify="right", no_wrap=True)

    for c in report.candidates:
        dur_str = f"{c.duration_sec:.1f}s" if c.duration_sec is not None else "N/A"
        loc_str = "solo FB" if c.placement_mode == "facebook_only" else "FB+IG+Stories"
        elig_str = (
            "[green]SÍ[/]"
            if c.is_eligible_for_promotion is True
            else ("[red]NO[/]" if c.is_eligible_for_promotion is False else "[yellow]N/D[/]")
        )
        policy_str = (
            f"[yellow]{len(c.policy_warnings)} aviso(s)[/]" if c.policy_warnings else "[green]OK[/]"
        )
        table.add_row(
            str(c.rank),
            c.meta_video_id,
            f"{c.views:,}",
            f"{c.views_per_day:.2f}",
            f"{dur_str} ({loc_str})",
            c.suggested_angle,
            elig_str,
            policy_str,
            f"{c.score:.2f}",
        )
    console.print(table)

    meta_line = (
        f"Página={report.page_id} | escaneados={report.scanned_count} | "
        f"filtrados={report.filtered_count} | "
        f"insights={'OK' if report.insights_available else 'N/D (falta read_insights)'}"
    )
    if report.snapshots_saved:
        meta_line += f" | snapshots_guardados={report.snapshots_saved}"
    console.print(f"[dim]{meta_line}[/]")

    if report.candidates:
        cmds = "\n".join(
            f"#{c.rank} ({c.suggested_angle}):\n  {c.suggested_launch_command}"
            for c in report.candidates
        )
        console.print(
            Panel(
                cmds,
                title="Comandos `cli launch` sugeridos (en PAUSED)",
                border_style="cyan",
            )
        )


@app.command("discover")
def discover_command(
    limit: Annotated[
        int,
        typer.Option("--limit", min=1, max=100, help="Cantidad de videos/Reels recientes a escanear."),
    ] = 20,
    top: Annotated[
        int,
        typer.Option("--top", min=1, max=50, help="Número de ganadores a mostrar en el ranking."),
    ] = 5,
    angle: Annotated[
        str | None,
        typer.Option(
            "--angle",
            help="Filtra por ángulo: epigenetic_health, mlm_wellness_business, hybrid o general.",
        ),
    ] = None,
    min_views: Annotated[
        int,
        typer.Option("--min-views", min=0, help="Mínimo de vistas orgánicas para incluir en el ranking."),
    ] = 0,
    max_duration: Annotated[
        float | None,
        typer.Option("--max-duration", help="Duración máxima en segundos (opcional)."),
    ] = None,
    only_promotable: Annotated[
        bool,
        typer.Option(
            "--only-promotable",
            help="Excluye videos marcados explícitamente como no elegibles para promoción.",
        ),
    ] = False,
    save_snapshot: Annotated[
        bool,
        typer.Option(
            "--save-snapshot",
            help="Guarda snapshots diarios en SQLite (`organic_snapshots` y catálogo `organic_videos`).",
        ),
    ] = False,
    fetch_all: Annotated[
        bool,
        typer.Option(
            "--all",
            help="Pagina el historial completo de videos/Reels siguiendo `paging.next` hasta --max-videos.",
        ),
    ] = False,
    max_videos: Annotated[
        int,
        typer.Option(
            "--max-videos",
            min=1,
            max=500,
            help="Tope seguro de videos al usar --all.",
        ),
    ] = 200,
    mock: Annotated[
        bool,
        typer.Option("--mock", help="Usa datos simulados locales sin llamadas HTTP reales."),
    ] = False,
    env_file: Annotated[
        Path | None,
        typer.Option("--env-file", help="Ruta alternativa de archivo .env."),
    ] = None,
    json_output: Annotated[
        bool,
        typer.Option("--json-output", help="Imprime el ranking en formato JSON."),
    ] = False,
) -> None:
    """Descubre y rankea los Reels/videos orgánicos ganadores de la Página (solo lectura)."""
    try:
        settings = get_settings(env_file=env_file)
        report = execute_organic_discovery(
            settings,
            limit=limit,
            top=top,
            angle=angle,
            min_views=min_views,
            max_duration=max_duration,
            only_promotable=only_promotable,
            save_snapshot=save_snapshot,
            fetch_all=fetch_all,
            max_videos=max_videos,
            mock=mock,
        )
    except (MetaGrowthError, ValidationError, ValueError) as exc:
        if json_output:
            typer.echo(json.dumps({"error": str(exc), "type": exc.__class__.__name__}, ensure_ascii=False))
        else:
            console.print(f"[bold red]Error ({exc.__class__.__name__}):[/] {exc}")
        raise typer.Exit(code=1) from exc

    if json_output:
        typer.echo(report.model_dump_json(indent=2))
    else:
        _render_discovery_report(report)


# ---------------------------------------------------------------------------
# Panel Web Local (`cli web`) — vinculado exclusivamente a 127.0.0.1
# ---------------------------------------------------------------------------


@app.command("web")
def web_command(
    host: Annotated[
        str,
        typer.Option("--host", help="Host de escucha (por defecto 127.0.0.1 solo local)."),
    ] = "127.0.0.1",
    port: Annotated[
        int,
        typer.Option("--port", min=1, max=65535, help="Puerto HTTP local."),
    ] = 8000,
    mock: Annotated[
        bool,
        typer.Option("--mock", help="Ejecuta el panel web en modo simulación sin llamadas a Meta."),
    ] = False,
    env_file: Annotated[
        Path | None,
        typer.Option("--env-file", help="Ruta alternativa de archivo .env."),
    ] = None,
) -> None:
    """Inicia el panel web local de `meta-growth-suite` (FastAPI + Jinja2)."""
    import uvicorn

    from web.app import create_app, validate_web_binding_security

    settings = get_settings(env_file=env_file)
    try:
        validate_web_binding_security(host, settings)
        web_app = create_app(settings=settings, mock=mock, host=host)
    except ConfigurationError as exc:
        console.print(f"[bold red]Error ({exc.__class__.__name__}):[/] {exc}")
        raise typer.Exit(code=1) from exc
    auth_mode = "BASIC" if settings.has_web_auth_credentials() else "LOCAL_ONLY"
    console.print(
        f"[bold green]Panel web listo en[/] http://{host}:{port} "
        f"(modo={'MOCK' if mock else 'LIVE'}, auth={auth_mode}, ENFORCE_PAUSED_ONLY=True)"
    )
    uvicorn.run(web_app, host=host, port=port)
