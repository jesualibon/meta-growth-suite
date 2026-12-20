"""Pruebas de integridad de los diccionarios JSON en `segmenter/dictionaries/`."""

from __future__ import annotations

import pytest

from segmenter.dictionaries import list_dictionaries, load_dictionary
from shared.models import WhatsAppWelcomeTemplate


def test_all_required_dictionaries_present_and_valid() -> None:
    names = set(list_dictionaries())
    assert {"whatsapp_objectives", "buyer_signals", "placements", "countries_latam"}.issubset(names)

    objectives = load_dictionary("whatsapp_objectives")["objectives"]
    assert objectives["click_to_whatsapp"]["objective"] == "OUTCOME_ENGAGEMENT"
    assert objectives["click_to_whatsapp"]["destination_type"] == "WHATSAPP"
    assert objectives["click_to_whatsapp"]["optimization_goal"] == "CONVERSATIONS"
    assert "audience_network" in objectives["wa_me_traffic"]["exclude_publisher_platforms"]

    signals = load_dictionary("buyer_signals")
    assert signals["requires_meta_targeting_search"] is True
    assert "audience_network" in signals["low_quality_click_exclusions"]["exclude_publisher_platforms"]

    placements = load_dictionary("placements")["presets"]
    assert "audience_network" not in placements["wa_me_no_audience_network"]["publisher_platforms"]

    countries = load_dictionary("countries_latam")["countries"]
    assert countries["MX"]["currency"] == "MXN"
    assert countries["CL"]["minor_unit_factor"] == 1


def test_load_missing_dictionary_raises() -> None:
    with pytest.raises(FileNotFoundError):
        load_dictionary("no_existe")


def test_whatsapp_welcome_templates_valid_and_within_limit() -> None:
    templates = load_dictionary("whatsapp_objectives")["welcome_message_templates"]
    for key in ("epigenetic_health", "mlm_wellness_business", "default"):
        assert key in templates
        tpl = WhatsAppWelcomeTemplate.model_validate(templates[key])
        assert 1 <= len(tpl.ice_breakers) <= 4
        assert all(len(q) <= 80 for q in tpl.ice_breakers)
        payload = tpl.to_meta_page_welcome_message_dict()
        assert payload["type"] == "VISUAL_EDITOR"
        assert payload["version"] == 2
        assert payload["text_format"]["customer_action_type"] == "ice_breakers"
        assert len(payload["text_format"]["message"]["ice_breakers"]) == len(tpl.ice_breakers)
