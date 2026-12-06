"""Bidwatch clock seam — one injectable, stdlib-only source of "now" (UTC).

Everything in the app that needs a timestamp (snapshots, events, the sweep
cadence gate, the monthly alert-quota period) can call through this module, so
a test can pin time without touching the wall clock and the sweep worker and
the alert meter always agree on what "now" is.

Resolution order for UTC "now" — first match wins:

1. the injected callable (``set_now_fn`` / ``set_clock`` / ``configure_clock``),
   i.e. the ``app.now_fn`` seam: a zero-argument callable returning a
   ``datetime`` (naive datetimes are read as UTC);
2. the optional ``BIDWATCH_NOW`` environment variable, an ISO-8601 value
   (``2025-06-15T12:00:00Z``, ``2025-06-15T12:00:00+00:00`` or
   ``2025-06-15T12:00:00``); a date-only value is midnight UTC;
3. the UTC wall clock (``datetime.now(timezone.utc)``).

``BIDWATCH_NOW`` is *not* part of the DESIGN.md §6 table — it is the test/dev
seam for this module (documented here so later stages can mirror it in
``.env.example``); unset in production, where the vendored wall clock applies.

Helpers:

- ``now()`` / ``now_fn()``   — the resolved aware UTC ``datetime`` (``now_fn``
  is the same callable, exported as the app seam ``app.now_fn``).
- ``now_iso()``             — the resolved instant in the timestamp format
  ``app.db`` stores (``%Y-%m-%dT%H:%M:%SZ``, second precision).
- ``current_period_for()``  — the monthly metering period (``2025-06``), which
  delegates to ``app.db.current_period`` so the alert meter and the clock can
  never disagree on the period boundary.

Nothing here imports Flask or touches the network, and stdlib is the only
dependency.
"""

from __future__ import annotations

import os
from datetime import date, datetime, timezone
from typing import Any, Callable

from app.db import current_period, utc_now_iso

#: Timestamp format shared with ``app.db`` / ``app.sweep`` (UTC, seconds).
ISO_FMT = "%Y-%m-%dT%H:%M:%SZ"

#: Environment variable holding the optional ISO-8601 "now" override.
NOW_ENV = "BIDWATCH_NOW"
ENV_PREFIX = "BIDWATCH_"

ENV_VAR = NOW_ENV  #: alias (older spelling)

#: ``app.config["BIDWATCH"]`` / overrides key without the ``BIDWATCH_`` prefix.
NOW_CONFIG_KEY = "NOW"

#: Keys accepted inside a resolved config dict, most specific first.
NOW_CONFIG_KEYS = (NOW_CONFIG_KEY, NOW_ENV)

ClockFn = Callable[[], datetime]


def wall_clock() -> datetime:
    """The vendored system clock: aware UTC "now" (step 3 of the resolution order)."""
    return datetime.now(timezone.utc)


#: The default seam installed on an app when nothing is injected.
DEFAULT_CLOCK: ClockFn = wall_clock


#: The injected clock, or ``None`` to fall through to the env override/wall clock.
_now_fn: ClockFn | None = None


def _as_utc(value: Any) -> datetime:
    """Coerce *value* (datetime / date / ISO-8601 string) to aware UTC.

    Naive datetimes and date-only ISO values are read as UTC — Bidwatch stores
    and meters everything in UTC, so there is exactly one interpretation.
    """
    if isinstance(value, datetime):
        moment = value
    elif isinstance(value, date):
        moment = datetime(value.year, value.month, value.day)
    elif isinstance(value, str):
        moment = _parse_iso(value)
    else:  # pragma: no cover - programming error, not a runtime condition
        raise TypeError(f"cannot interpret {value!r} as a time")
    if moment.tzinfo is None:
        return moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc)


def _parse_iso(value: str) -> datetime:
    """Parse an ISO-8601 string; ``Z`` suffix and date-only values are accepted.

    Raises ``ValueError`` with the offending value so a bad ``BIDWATCH_NOW`` is
    loud rather than silently falling back to wall time.
    """
    text = value.strip()
    if not text:
        raise ValueError(f"{NOW_ENV} is set to an empty string")
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        try:
            return datetime.combine(date.fromisoformat(text), datetime.min.time())
        except ValueError:
            raise ValueError(
                f"{NOW_ENV}={value!r} is not an ISO-8601 date/time"
            ) from None


#: Public alias for the parser (tests and the sweep worker may use either).
parse_iso = _parse_iso


def iso(when: datetime | str | date | None = None) -> str:
    """Render *when* (default: resolved now) in the stored timestamp format."""
    return _as_utc(when if when is not None else now()).strftime(ISO_FMT)


def env_now(env: dict | None = None) -> datetime | None:
    """The ``BIDWATCH_NOW`` override as aware UTC, or ``None`` when unset.

    ``env`` defaults to ``os.environ``; pass a plain dict in tests.
    """
    source = os.environ if env is None else env
    raw = source.get(NOW_ENV)
    if raw is None or raw == "":
        return None
    if isinstance(raw, datetime):
        return _as_utc(raw)
    return _as_utc(str(raw))


def parse_now(env: dict | None = None) -> datetime | None:
    """Alias for :func:`env_now` (reads the ``BIDWATCH_NOW`` env override)."""
    return env_now(env)


# --------------------------------------------------------------- injection


def set_now_fn(fn: Any | None) -> ClockFn:
    """Install the injectable clock and return the active callable.

    *fn* may be a zero-argument callable returning a ``datetime``, a fixed
    ``datetime``, or an ISO-8601 string (handy in tests:
    ``set_now_fn("2025-06-15T12:00:00Z")``). ``None`` clears the injection so
    resolution falls back to ``BIDWATCH_NOW`` and then the wall clock.
    """
    global _now_fn
    _now_fn = None if fn is None else make_clock(fn)
    return get_now_fn()


#: Alias: the seam is "the clock", the callable is "now_fn".
set_clock = set_now_fn


def make_clock(fn: Any) -> ClockFn:
    """Wrap *fn* (callable / datetime / ISO string) as a zero-argument callable."""
    if callable(fn):
        return fn  # type: ignore[return-value]
    if isinstance(fn, (datetime, date, str)):
        fixed = _as_utc(fn)
        return lambda: fixed
    raise TypeError(f"cannot use {fn!r} as a clock")


def inject(fn: Any | None = None) -> ClockFn:
    """Alias for :func:`set_now_fn`."""
    return set_now_fn(fn)


def reset_clock() -> ClockFn:
    """Clear any injection and return the fallback clock (env → wall clock)."""
    global _now_fn
    _now_fn = None
    return get_now_fn()


#: Alias for :func:`reset_clock`.
clear = reset_clock


def get_now_fn() -> ClockFn:
    """The active clock callable without calling it (injected → env → wall)."""
    if _now_fn is not None:
        return _now_fn
    frozen = env_now()
    if frozen is not None:
        return lambda: frozen
    return DEFAULT_CLOCK


def get_clock() -> ClockFn:
    """Alias for :func:`get_now_fn`."""
    return get_now_fn()


def now_fn() -> datetime:
    """The resolved aware UTC "now" — the ``app.now_fn`` seam.

    An injected clock wins; otherwise ``BIDWATCH_NOW``; otherwise the wall
    clock. Values are normalized to aware UTC.
    """
    if _now_fn is not None:
        return _as_utc(_now_fn())
    frozen = env_now()
    if frozen is not None:
        return frozen
    return wall_clock()


def now() -> datetime:
    """Alias for :func:`now_fn` — the resolved aware UTC "now"."""
    return now_fn()


def utcnow() -> datetime:
    """Alias for :func:`now_fn` (explicitly UTC, unlike deprecated ``utcnow``)."""
    return now_fn()


def now_iso() -> str:
    """The resolved "now" in ``app.db``'s stored format (``...T12:00:00Z``).

    Delegates to ``app.db.utc_now_iso`` when no clock override is in play, so
    the default path is byte-for-byte the store's own timestamp helper.
    """
    if _is_wall_clock():
        return utc_now_iso()
    return iso()


def _is_wall_clock() -> bool:
    """True when resolution reaches the vendored wall clock (no override)."""
    return _now_fn is None and env_now() is None


def current_period_for(when: datetime | str | None = None) -> str:
    """Monthly metering period for *when* (default: resolved now), e.g. ``2025-06``.

    Delegates to ``app.db.current_period`` so the alert meter (which stamps
    ``alert.period`` / ``usage.period`` with that helper) and the clock always
    agree on where a month ends.
    """
    moment = now() if when is None else _as_utc(when)
    return current_period(moment)


def period(when: datetime | str | None = None) -> str:
    """Alias for :func:`current_period_for`."""
    return current_period_for(when)


# --------------------------------------------------------------- app wiring


def configure_clock(app: Any, config: dict | None = None) -> ClockFn:
    """Install the clock seam on *app* and return the active callable.

    Sets ``app.now_fn`` to the resolved clock callable, ``app.now_iso_fn`` to
    ``now_iso`` and ``app.clock`` / ``app.clock_now_fn`` / ``app.clock_fn`` to
    the same seam, so an app can inject a deterministic clock via ``create_app``
    config (``{"NOW": "2025-06-15T12:00:00Z"}`` or ``{"NOW": lambda: ...}``)
    without importing this module's globals.

    Precedence, first match wins — a *config* entry beats the environment:

    1. ``config["NOW"]`` / ``config["BIDWATCH_NOW"]`` — the value
       ``create_app`` resolved (``{"NOW": ...}`` override → ``BIDWATCH_NOW``),
       so a pinned app never depends on module state;
    2. the process-wide injection (``set_now_fn``) when no config key is set;
    3. ``BIDWATCH_NOW`` in the environment;
    4. the wall clock.

    Installing is *per app*: a config that explicitly carries ``"NOW": None``
    clears any earlier process-wide injection, so one app's pinned clock cannot
    leak into the next app built in the same process. *config* defaults to the
    app's own ``app.config["BIDWATCH"]`` mapping when omitted.
    """
    if config is None:
        app_config = getattr(app, "config", None)
        if app_config is None:
            config = {}
        else:
            try:
                config = app_config.get("BIDWATCH") or {}
            except AttributeError:  # pragma: no cover — exotic mapping
                config = dict(app_config)
    config = config or {}

    has_key = False
    injected: Any = None
    for key in NOW_CONFIG_KEYS:
        if key in config:
            has_key = True
            injected = config[key]
            if injected is not None:
                break
    if injected is not None:
        set_now_fn(injected)
    elif has_key:
        # Explicit ``"NOW": None`` (or "") — this app wants the fallback chain
        # (BIDWATCH_NOW → wall clock), not whatever another app injected.
        reset_clock()

    clock = get_now_fn()
    if app is not None:
        app.now_fn = clock
        app.now_iso_fn = now_iso
        app.clock_now_fn = now
        app.clock_fn = now
        app.clock = clock
    return clock

