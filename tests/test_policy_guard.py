"""Pruebas unitarias de `shared/policy_guard.py` (anti-baneo Meta Ads MLM y Salud)."""

from __future__ import annotations

import pytest

from shared.models import PolicyViolationError
from shared.policy_guard import (
    PolicyCategory,
    PolicySeverity,
    enforce_policy_compliance,
    evaluate_policy_compliance,
)


def test_policy_guard_detects_mlm_income_claims() -> None:
    report = evaluate_policy_compliance(
        {
            "caption": "Gana dinero rápido y recupera tu inversión con ingresos garantizados",
        }
    )
    assert report.passed is False
    categories = {f.category for f in report.findings}
    assert PolicyCategory.MLM_INCOME_CLAIM in categories
    assert len(report.findings) >= 2
    assert all(f.safe_suggestion for f in report.findings)


def test_policy_guard_detects_medical_and_personal_attribute_claims() -> None:
    report = evaluate_policy_compliance(
        {
            "prompt": "¿Tienes diabetes o dolor? Este suplemento cura enfermedades y elimina el cáncer.",
            "headline": "Garantizado para bajar de peso",
        }
    )
    assert report.passed is False
    categories = {f.category for f in report.findings}
    assert PolicyCategory.HEALTH_MEDICAL_CLAIM in categories
    assert PolicyCategory.PERSONAL_ATTRIBUTES in categories


def test_policy_guard_allows_compliant_wellness_and_business_copy() -> None:
    report = enforce_policy_compliance(
        {
            "caption": "Conoce nuestra línea de suplementación y bienestar celular. Escríbenos por WhatsApp.",
            "business": "Infórmate sobre el proyecto independiente de distribución con capacitación y acompañamiento.",
        },
        strict=True,
    )
    assert report.passed is True
    assert report.findings == []


def test_policy_guard_strict_mode_raises() -> None:
    with pytest.raises(PolicyViolationError):
        enforce_policy_compliance(
            {"caption": "Hazte rico desde casa con dinero fácil"},
            strict=True,
        )


def test_policy_guard_warns_unsubstantiated_scientific_claims() -> None:
    report = evaluate_policy_compliance(
        {"hook_1": "Opciones respaldadas científicamente y clínicamente probadas"}
    )
    assert report.passed is False
    assert any(
        f.category == PolicyCategory.HEALTH_MEDICAL_CLAIM and f.severity == PolicySeverity.WARN
        for f in report.findings
    )
    with pytest.raises(PolicyViolationError):
        enforce_policy_compliance(
            {"hook_1": "Opciones respaldadas científicamente y clínicamente probadas"},
            strict=True,
        )
