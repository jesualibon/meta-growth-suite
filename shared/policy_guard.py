"""Guardrail de cumplimiento de políticas de Meta Ads (anti-baneo para MLM y Salud)."""

from __future__ import annotations

import re
import unicodedata
from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field

from shared.models import PolicyViolationError


class PolicySeverity(StrEnum):
    WARN = "WARN"
    HIGH_RISK = "HIGH_RISK"


class PolicyCategory(StrEnum):
    MLM_INCOME_CLAIM = "MLM_INCOME_CLAIM"
    HEALTH_MEDICAL_CLAIM = "HEALTH_MEDICAL_CLAIM"
    PERSONAL_ATTRIBUTES = "PERSONAL_ATTRIBUTES"


class PolicyFinding(BaseModel):
    """Hallazgo individual detectado por el validador de cumplimiento."""

    model_config = ConfigDict(extra="forbid")

    field: str
    category: PolicyCategory
    severity: PolicySeverity
    matched_text: str
    reason: str
    safe_suggestion: str


class PolicyReport(BaseModel):
    """Resultado consolidado de evaluar uno o varios textos contra políticas Meta."""

    model_config = ConfigDict(extra="forbid")

    passed: bool = True
    findings: list[PolicyFinding] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)


def _normalize_text(text: str) -> str:
    """Normaliza a minúsculas ASCII sin acentos para matching robusto."""
    decomposed = unicodedata.normalize("NFKD", text)
    ascii_only = decomposed.encode("ascii", "ignore").decode("ascii")
    return re.sub(r"\s+", " ", ascii_only.lower()).strip()


_POLICY_RULES: tuple[tuple[PolicyCategory, PolicySeverity, re.Pattern[str], str, str], ...] = (
    # --- MLM / Promesas de ingresos o dinero fácil ---
    (
        PolicyCategory.MLM_INCOME_CLAIM,
        PolicySeverity.HIGH_RISK,
        re.compile(r"\b(?:gana(?:r)?\s+dinero\s+(?:rapido|facil)|dinero\s+facil|dinero\s+rapido)\b"),
        "Promesa de dinero fácil o rápido prohibida por políticas de oportunidades de negocio en Meta Ads.",
        "Enfoca el copy en un proyecto independiente de distribución con capacitación y acompañamiento.",
    ),
    (
        PolicyCategory.MLM_INCOME_CLAIM,
        PolicySeverity.HIGH_RISK,
        re.compile(r"\b(?:ingresos?\s+garantizados?|ganancias?\s+garantizadas?|retorno\s+garantizado)\b"),
        "Los ingresos garantizados incumplen la política de prácticas comerciales aceptables de Meta.",
        "Usa: 'Conoce el modelo de distribución y evalúa si se adapta a tus metas personales.'",
    ),
    (
        PolicyCategory.MLM_INCOME_CLAIM,
        PolicySeverity.HIGH_RISK,
        re.compile(r"\b(?:recupera\s+tu\s+inversion|hazte\s+rico|millonario\s+en|libertad\s+financiera\s+garantizada|sin\s+trabajar|ingresos?\s+pasivos?\s+garantizados?)\b"),
        "Afirmación financiera exagerada o esquema de enriquecimiento rápido.",
        "Habla de construir una cartera de clientes de bienestar de forma progresiva con herramientas digitales.",
    ),
    # --- Afirmaciones médicas / salud milagrosa ---
    (
        PolicyCategory.HEALTH_MEDICAL_CLAIM,
        PolicySeverity.HIGH_RISK,
        re.compile(r"\b(?:cura(?:r)?\s+(?:enfermedades?|el\s+cancer|la\s+diabetes|la\s+artritis|el\s+dolor|todo)|elimina(?:r)?\s+(?:el\s+cancer|la\s+diabetes|la\s+artritis|enfermedades?))\b"),
        "Afirmación médica curativa prohibida para suplementos y productos de bienestar en Meta Ads.",
        "Usa enfoque de nutrición y hábitos: 'Apoya tu bienestar celular y vitalidad diaria con suplementación.'",
    ),
    (
        PolicyCategory.HEALTH_MEDICAL_CLAIM,
        PolicySeverity.HIGH_RISK,
        re.compile(r"\b(?:reemplaza(?:r)?\s+(?:tu|el|los)\s+medicamentos?|deja\s+(?:tus|los)\s+medicamentos?|efecto\s+medico\s+garantizado)\b"),
        "Sugerir reemplazar tratamiento médico es una violación crítica en Meta Ads.",
        "Aclara que el suplemento complementa una alimentación balanceada y estilo de vida saludable.",
    ),
    (
        PolicyCategory.HEALTH_MEDICAL_CLAIM,
        PolicySeverity.HIGH_RISK,
        re.compile(r"\b(?:garantizado\s+para\s+bajar\s+de\s+peso|baja\s+\d+\s*(?:kg|kilos)\s+en|resultados?\s+100%\s+garantizados?|producto\s+milagroso|cura\s+milagrosa)\b"),
        "Promesa de pérdida de peso o resultado de salud garantizado.",
        "Enfoca el mensaje en hábitos saludables, energía y acompañamiento en bienestar integral.",
    ),
    (
        PolicyCategory.HEALTH_MEDICAL_CLAIM,
        PolicySeverity.WARN,
        re.compile(
            r"\b(?:respaldad[oa]s?\s+cientificamente|clinicamente\s+probad[oa]s?|comprobad[oa]s?\s+cientificamente|aval\s+medico\s+garantizado)\b"
        ),
        "Afirmación científica o clínica absoluta que suele generar rechazos en Meta Ads / COFEPRIS sin sustento explícito.",
        "Enfoca el mensaje en hábitos saludables, nutrición celular diaria e información de ingredientes por WhatsApp.",
    ),
    # --- Atributos personales en segunda persona ---
    (
        PolicyCategory.PERSONAL_ATTRIBUTES,
        PolicySeverity.HIGH_RISK,
        re.compile(r"(?:^|[\s¿¡])(?:tienes|sufres\s+de|padeces(?:\s+de)?|te\s+sientes\s+enferm[oa]|tienes\s+problemas\s+de)\s+(?:diabetes|cancer|artritis|dolor(?:es)?|sobrepeso|obesidad|ansiedad|depresion|fatiga|enfermedad(?:es)?|insomnio|inflamacion)\b"),
        "Atributo personal en segunda persona prohibido por políticas de salud/privacidad de Meta.",
        "Reescribe en tercera persona o enfoque positivo: 'Descubre opciones de bienestar celular y energía para tu día a día.'",
    ),
    (
        PolicyCategory.PERSONAL_ATTRIBUTES,
        PolicySeverity.WARN,
        re.compile(r"\b(?:tu\s+(?:diabetes|sobrepeso|artritis|cancer|enfermedad|dolor\s+cronico)|estas\s+gord[oa]|estas\s+enferm[oa])\b"),
        "Alusión directa a la condición médica o física del lector (riesgo de rechazo en revisión).",
        "Enfoca el texto en hábitos y bienestar general sin señalar la condición personal del usuario.",
    ),
)


def evaluate_policy_compliance(texts: dict[str, str]) -> PolicyReport:
    """Evalúa un mapa `{campo: texto}` contra reglas anti-baneo de MLM, salud y atributos personales."""
    findings: list[PolicyFinding] = []
    warnings: list[str] = []

    for field_name, raw_text in texts.items():
        if not raw_text or not raw_text.strip():
            continue
        normalized = _normalize_text(raw_text)
        for category, severity, pattern, reason, suggestion in _POLICY_RULES:
            match = pattern.search(normalized)
            if match is None:
                continue
            matched = match.group(0).strip()
            finding = PolicyFinding(
                field=field_name,
                category=category,
                severity=severity,
                matched_text=matched,
                reason=reason,
                safe_suggestion=suggestion,
            )
            findings.append(finding)
            warnings.append(
                f"[Política Meta {severity.value} | {category.value} | {field_name}] "
                f"Se detectó '{matched}': {reason} Sugerencia: {suggestion}"
            )

    return PolicyReport(
        passed=len(findings) == 0,
        findings=findings,
        warnings=warnings,
    )


def enforce_policy_compliance(
    texts: dict[str, str],
    *,
    strict: bool = False,
) -> PolicyReport:
    """Evalúa cumplimiento y lanza `PolicyViolationError` si `strict=True` y hay hallazgos."""
    report = evaluate_policy_compliance(texts)
    if strict and not report.passed:
        summary = "\n".join(f"- {item}" for item in report.warnings)
        raise PolicyViolationError(
            f"Bloqueado por --strict-policy ({len(report.findings)} hallazgo(s) de riesgo Meta):\n{summary}"
        )
    return report
