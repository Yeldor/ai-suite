"""Theme persistence — the chosen colorway + any custom color overrides.

Stored as a small JSON file so the app opens in the user's theme every launch.
Shape: {"name": "<theme id>", "custom": {"bg": "#...", "accent": "#...", ...}}.
No SDK imports — stdlib only.
"""
from __future__ import annotations

import json
import os

THEME_FILE = os.path.abspath(
    os.environ.get("THEME_FILE", os.path.join(os.path.dirname(__file__), "theme.json"))
)
DEFAULT = {"name": "claude", "custom": {}}


def get_theme() -> dict:
    """The saved theme dict, or the default. Never raises."""
    try:
        with open(THEME_FILE, encoding="utf-8") as f:
            d = json.load(f)
        if isinstance(d, dict):
            return {"name": d.get("name") or "claude",
                    "custom": d.get("custom") if isinstance(d.get("custom"), dict) else {}}
    except (OSError, ValueError):
        pass
    return dict(DEFAULT)


def set_theme(data: dict) -> dict:
    """Persist {name, custom}. Custom values are coerced to strings. Atomic write."""
    data = data or {}
    custom = data.get("custom") if isinstance(data.get("custom"), dict) else {}
    out = {"name": str(data.get("name") or "claude"),
           "custom": {str(k): str(v) for k, v in custom.items()}}
    tmp = THEME_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=2)
    os.replace(tmp, THEME_FILE)
    return out
