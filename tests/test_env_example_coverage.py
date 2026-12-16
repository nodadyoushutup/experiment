"""Every ``BIDWATCH_*`` variable ``app/config.py`` reads and every
``BIDWATCH_*`` name ``app/notifier.py`` honours must appear in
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


def _notifier_variables() -> set[str]:
    """Names (without the ``BIDWATCH_`` prefix) of every quoted
    ``BIDWATCH_*`` literal in ``app/notifier.py`` — the documented webhook
    variable and its legacy alias both live there as string constants."""
    source = (ROOT / "app" / "notifier.py").read_text(encoding="utf-8")
    return set(re.findall(r'"BIDWATCH_([A-Z][A-Z0-9_]*)"', source))


def _missing_from_env_example(names: set[str], text: str) -> list[str]:
    """Fully-qualified names in *names* that are not a whole word in *text*."""
    return sorted(
        f"BIDWATCH_{name}"
        for name in names
        if not re.search(rf"\bBIDWATCH_{name}\b", text)
    )


def _undeclared_in_env_example(names: set[str], text: str) -> list[str]:
    """Fully-qualified names in *names* with no ``NAME=`` entry in *text*.

    A whole-word match is not enough on its own: comments legitimately mention
    variables by name, so an entry counts only as an assignment line — live or
    commented out (``# ``) — mirroring the file's own conventions.
    """
    return sorted(
        f"BIDWATCH_{name}"
        for name in names
        if not re.search(rf"^[ \t]*#?[ \t]*BIDWATCH_{name}[ \t]*=", text, re.M)
    )


def test_scan_finds_known_variables():
    names = _config_variables()
    assert {"PORT", "MARKETPLACE_API_URL", "ENDING_SOON_MINUTES"} <= names


def test_notifier_scan_finds_webhook_variables():
    names = _notifier_variables()
    # The documented variable and the deprecated legacy alias are both read
    # by app/notifier.py, so both must be visible to the drift check.
    assert "ALERT_WEBHOOK_URL" in names
    assert "WEBHOOK_URL" in names


def test_env_example_mentions_every_config_variable():
    text = (ROOT / ".env.example").read_text(encoding="utf-8")
    names = _config_variables() | _notifier_variables()
    assert not _missing_from_env_example(names, text), (
        ".env.example is missing: " + repr(_missing_from_env_example(names, text))
    )
    # Every variable needs an entry, not just a passing mention in a comment —
    # otherwise deleting the line would go unnoticed.
    assert not _undeclared_in_env_example(names, text)


def test_env_example_mentions_every_notifier_variable():
    text = (ROOT / ".env.example").read_text(encoding="utf-8")
    names = _notifier_variables()
    assert not _missing_from_env_example(names, text), (
        ".env.example is missing notifier variables: "
        + repr(_missing_from_env_example(names, text))
    )
    assert not _undeclared_in_env_example(names, text)


def test_drift_detection_flags_a_removed_entry():
    """Dropping an entry from .env.example must be reported, not ignored."""
    text = (ROOT / ".env.example").read_text(encoding="utf-8")
    assert _missing_from_env_example({"WEBHOOK_URL"}, text) == []
    assert _undeclared_in_env_example({"WEBHOOK_URL"}, text) == []
    pruned = re.sub(r"\bBIDWATCH_WEBHOOK_URL\b", "", text)
    assert _missing_from_env_example({"WEBHOOK_URL"}, pruned) == [
        "BIDWATCH_WEBHOOK_URL"
    ]
    # And deleting just the assignment (leaving a comment that names it) still
    # counts as undeclared.
    no_entry = re.sub(r"^[ \t]*BIDWATCH_WEBHOOK_URL[ \t]*=.*$", "", text, flags=re.M)
    assert _undeclared_in_env_example({"WEBHOOK_URL"}, no_entry) == [
        "BIDWATCH_WEBHOOK_URL"
    ]


def test_live_mode_requirements_documented():
    text = (ROOT / ".env.example").read_text(encoding="utf-8")
    for name in (
        "BIDWATCH_MARKETPLACE_API_URL",
        "BIDWATCH_MARKETPLACE_API_KEY",
        "BIDWATCH_FETCH_TIMEOUT",
        "BIDWATCH_ENDING_SOON_MINUTES",
    ):
        assert name in text
