"""Webhook notifier for BIDWATCH alerts.

Posts a JSON description of a newly created alert to the URL configured in
the ``BIDWATCH_ALERT_WEBHOOK_URL`` environment variable, the documented name
(``app/config.py``, DESIGN.md §6, ``.env.example``). The legacy alias
``BIDWATCH_WEBHOOK_URL`` is still honored when the documented variable is
unset or blank. The URL is read at call time (not import time) so tests can
monkeypatch the environment. The socket timeout comes from the documented
``BIDWATCH_ALERT_WEBHOOK_TIMEOUT`` variable (``app/config.py``, DESIGN.md §6,
``.env.example``) and is likewise read at call time; it falls back leniently
to the default :data:`_TIMEOUT` seconds when it is unset, blank, unparseable,
or not positive. Every failure is logged and swallowed: alert creation must
never break because a webhook is missing or unreachable. The public entry
point returns ``True`` only for a 2xx response and ``False`` when no URL is
configured or any delivery step fails.
"""

from __future__ import annotations

import json
import logging
import os
import urllib.error
import urllib.request
from datetime import datetime, timezone

# Module logger follows the repo convention (see app/alerts.py, app/watches.py).
logger = logging.getLogger(__name__)
# Keep records reachable from the root logger (and pytest's ``caplog``): an
# earlier logging configuration may have disabled this logger or stopped
# propagation on it.
logger.disabled = False
logger.propagate = True

# Default socket timeout (seconds) for the webhook POST.
_TIMEOUT = 5.0

# Public API of this module.
__all__ = ["send_alert_webhook"]

# Documented name of the environment variable holding the webhook target URL
# (app/config.py, DESIGN.md §6, .env.example).
_URL_ENV = "BIDWATCH_ALERT_WEBHOOK_URL"

# Legacy alias of the webhook target URL, kept working for existing
# deployments; consulted only when the documented variable is unset or blank.
_LEGACY_URL_ENV = "BIDWATCH_WEBHOOK_URL"

# Documented name of the environment variable holding the webhook POST timeout
# in seconds (app/config.py, DESIGN.md §6, .env.example).
_TIMEOUT_ENV = "BIDWATCH_ALERT_WEBHOOK_TIMEOUT"

# Public surface of this module; the sweep flow imports ``send_alert_webhook``
# directly, so keep the name stable.
__all__ = ["send_alert_webhook"]


def _field(alert, *names):
    """Read the first present field from *alert*.

    Attribute access is tried first (ORM objects, simple records) and
    dict-style ``.get()`` is used as a fallback for plain mappings. A
    ``sqlite3.Row`` — what ``app.models.insert_watch_alert`` returns and what
    the production webhook call sites hand to :func:`send_alert_webhook` —
    supports neither, so its ``keys()`` plus ``row[name]`` indexing surface
    is read as a last resort.
    Returns ``None`` when nothing matches, so missing fields serialize as
    null rather than raising.
    """
    for name in names:
        value = getattr(alert, name, None)
        if value is not None:
            return value
    getter = getattr(alert, "get", None)
    if callable(getter):
        for name in names:
            try:
                value = getter(name)
            except Exception:  # pragma: no cover - defensive
                value = None
            if value is not None:
                return value
    # sqlite3.Row exposes ``keys()`` and ``__getitem__`` but no attribute or
    # ``.get()`` access; match the requested names against the real column
    # list so an absent column degrades to ``None`` instead of ``IndexError``.
    keys = getattr(alert, "keys", None)
    if callable(keys):
        try:
            known = keys()
        except Exception:  # pragma: no cover - defensive
            return None
        for name in names:
            if name in known:
                try:
                    value = alert[name]
                except (KeyError, IndexError, TypeError):  # pragma: no cover
                    value = None
                if value is not None:
                    return value
    return None


def _alert_created(alert):
    """Best-effort read of an alert's created timestamp."""
    return _field(alert, "created_at", "created", "created_on", "timestamp")


def _build_payload(alert) -> dict:
    """Build the JSON payload for an alert using attribute/get fallbacks.

    A ``watch_alert`` row stores the new price in ``new_price``, so that
    column is the last price alias for the production ``sqlite3.Row`` path.
    """
    price = _field(alert, "price", "current_price", "new_price")

    created = _alert_created(alert)
    if isinstance(created, datetime):
        if created.tzinfo is None:
            created = created.replace(tzinfo=timezone.utc)
        created = created.isoformat()

    return {
        "id": _field(alert, "id"),
        "watch_id": _field(alert, "watch_id"),
        "type": _field(alert, "type"),
        "price": price,
        "created": created,
    }


def _resolve_target(url: str | None = None) -> str:
    """Return the webhook target URL, or ``""`` when none is configured.

    Precedence: a non-blank explicit *url* argument, then the documented
    ``BIDWATCH_ALERT_WEBHOOK_URL`` variable, then its legacy alias
    ``BIDWATCH_WEBHOOK_URL``. The environment is read at call time so tests
    can monkeypatch it, and every candidate is stripped so a blank/whitespace
    value falls through (and an all-blank lookup means "no webhook").
    """
    candidates = (url, os.environ.get(_URL_ENV), os.environ.get(_LEGACY_URL_ENV))
    for candidate in candidates:
        target = (candidate or "").strip()
        if target:
            return target
    return ""


def _resolve_timeout() -> float:
    """Return the webhook POST timeout in seconds, defaulting to :data:`_TIMEOUT`.

    Reads the documented ``BIDWATCH_ALERT_WEBHOOK_TIMEOUT`` variable at call
    time (not import time) so tests can monkeypatch the environment, mirroring
    :func:`_resolve_target`. An unset, blank/whitespace-only, unparseable, or
    non-positive value falls back to :data:`_TIMEOUT` rather than crashing
    delivery; an unparseable or non-positive value also logs one warning.
    """
    raw = os.environ.get(_TIMEOUT_ENV)
    if raw is None or not raw.strip():
        return _TIMEOUT
    try:
        timeout = float(raw.strip())
    except (TypeError, ValueError):
        timeout = None
    if timeout is None or timeout <= 0:
        logger.warning(
            "invalid %s %r; using %s seconds", _TIMEOUT_ENV, raw, _TIMEOUT
        )
        return _TIMEOUT
    return timeout


def send_alert_webhook(alert, url: str | None = None) -> bool:
    """POST *alert* as JSON to the configured webhook URL.

    Returns ``True`` when the alert was delivered (a 2xx response) and
    ``False`` when no URL is configured or the delivery failed. Never
    raises.
    """
    target = _resolve_target(url)
    if not target:
        return False

    try:
        data = json.dumps(_build_payload(alert), default=str).encode("utf-8")
        request = urllib.request.Request(
            target,
            data=data,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        timeout = _resolve_timeout()
        with urllib.request.urlopen(request, timeout=timeout) as response:
            status = getattr(response, "status", None) or getattr(response, "code", 200)
            if 200 <= int(status) < 300:
                return True
            logger.warning(
                "Webhook POST to %s returned non-2xx status %s", target, status
            )
            return False
    except urllib.error.HTTPError as exc:
        logger.error("Webhook POST to %s failed with HTTP %s", target, exc.code)
        return False
    except urllib.error.URLError as exc:
        logger.warning("Webhook POST to %s failed: %s", target, exc.reason)
        return False
    except (TimeoutError, OSError) as exc:
        logger.warning("Webhook POST to %s timed out or failed: %s", target, exc)
        return False
    except Exception:  # pragma: no cover - defensive: never propagate
        logger.exception("Unexpected error sending webhook to %s", target)
        return False
