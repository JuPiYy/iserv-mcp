"""Zentrale Umgebungsvariablen-Auswertung für iserv-mcp.

Alle ``os.environ``-Zugriffe liegen in diesem Modul; der Rest des Pakets
nutzt die folgenden Helper. Die Namen der Umgebungsvariablen sind Teil der
Konfiguration und dürfen nicht umbenannt werden.
"""

from __future__ import annotations

import os

_FALSE_VALUES = {"0", "false", "no", "off"}


def env_str(name: str, default: str = "") -> str:
    """Rohwert ohne Strip (wie die bisherigen ``os.environ.get``-Aufrufe)."""
    return os.environ.get(name, default)


def env_str_stripped(name: str, default: str = "") -> str:
    """Wert ohne führende/abschließende Leerzeichen."""
    return os.environ.get(name, default).strip()


def env_float(name: str, default: float) -> float:
    """Float-Wert; ungültige oder leere Werte liefern ``default``."""
    try:
        return float(os.environ.get(name, "").strip() or default)
    except (TypeError, ValueError):
        return default


def env_int(name: str, default: int) -> int:
    """Int-Wert; ungültige oder leere Werte liefern ``default``."""
    try:
        return int(os.environ.get(name, "").strip() or default)
    except (TypeError, ValueError):
        return default


def env_list(name: str) -> list[str]:
    """Kommagetrennte Liste (leere Einträge werden entfernt)."""
    return [item.strip() for item in os.environ.get(name, "").split(",") if item.strip()]


def env_flag(name: str, default: str = "true") -> bool:
    """Boolean-Flag; ``0``/``false``/``no``/``off`` (case-insensitiv) bedeuten False."""
    return os.environ.get(name, default).strip().lower() not in _FALSE_VALUES
