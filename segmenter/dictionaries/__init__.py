"""Cargador de diccionarios JSON locales para segmentación WhatsApp."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

DICTIONARIES_DIR = Path(__file__).resolve().parent


def list_dictionaries() -> list[str]:
    """Lista los nombres de diccionarios JSON disponibles (sin extensión)."""
    return sorted(path.stem for path in DICTIONARIES_DIR.glob("*.json"))


def load_dictionary(name: str) -> dict[str, Any]:
    """Carga un diccionario JSON desde `segmenter/dictionaries/`."""
    clean_name = name.removesuffix(".json")
    target = DICTIONARIES_DIR / f"{clean_name}.json"
    if not target.is_file():
        available = ", ".join(list_dictionaries())
        raise FileNotFoundError(
            f"Diccionario '{name}' no encontrado. Disponibles: {available}"
        )
    return json.loads(target.read_text(encoding="utf-8"))
