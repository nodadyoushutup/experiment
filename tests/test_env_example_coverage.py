"""Every ``BIDWATCH_*`` variable ``app/config.py`` reads must appear in
``.env.example`` (the file advertises itself as the full list)."""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _config_variables() -> set[str]:
    source = (ROOT / "app" / "config.py").read_text(encoding="utf-8")
    names = set(re.findall(r'env,\s*overrides,\s*"([A-Z][A-Z0-9_]*)"', source))
    names |= set(re.findall(r'"BIDWATCH_([A-Z][A-Z0-9_]*)"', source))
    return names


def test_scan_finds_known_variables():
    names = _config_variables()
    assert {"PORT", "MARKETPLACE_API_URL", "ENDING_SOON_MINUTES"} <= names


def test_env_example_mentions_every_config_variable():
    text = (ROOT / ".env.example").read_text(encoding="utf-8")
    missing = sorted(
        f"BIDWATCH_{name}"
        for name in _config_variables()
        if not re.search(rf"\bBIDWATCH_{name}\b", text)
    )
    assert not missing, f".env.example is missing: {missing}"


def test_live_mode_requirements_documented():
    text = (ROOT / ".env.example").read_text(encoding="utf-8")
    for name in (
        "BIDWATCH_MARKETPLACE_API_URL",
        "BIDWATCH_MARKETPLACE_API_KEY",
        "BIDWATCH_FETCH_TIMEOUT",
        "BIDWATCH_ENDING_SOON_MINUTES",
    ):
        assert name in text
