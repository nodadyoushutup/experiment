"""Bidwatch configuration layer (DESIGN.md §6).

Every runtime setting is an environment variable prefixed with ``BIDWATCH_``.
Per-tier defaults (listing limit, sweep cadence, monthly alert quota) are keyed
off the workspace tier from ``BIDWATCH_TIER`` and can each be overridden by an
explicit env var of the same name.

§6 table (authority):

=====================================  =========================================  ==
Variable                                Default
=====================================  =========================================  ==
``BIDWATCH_SECRET_KEY``                 ``dev-secret``
``BIDWATCH_PORT``                        ``8080``
``BIDWATCH_DB_PATH``                     ``/data/bidwatch.db``
``BIDWATCH_TIER``                        ``pro``  (free/pro/business)
``BIDWATCH_LISTING_LIMIT``               per-tier ``20``/``200``/``1000``
``BIDWATCH_SWEEP_INTERVAL_SECONDS``     per-tier ``86400``/``3600``/``900``
``BIDWATCH_ALERT_QUOTA_MONTHLY``         per-tier ``100``/``1000``/``10000``
``BIDWATCH_ALERT_UNIT_PRICE``            ``0.005``
``BIDWATCH_FETCH_MODE``                  ``seeded``  (seeded/live)
``BIDWATCH_ALERT_WEBHOOK_URL``           empty
``BIDWATCH_LOG_LEVEL``                   ``info``
=====================================  =========================================  ==

The fetch-related keys are validated here, at load time (i.e. app-factory
time via :func:`load_config`), so a misconfigured fetcher fails loudly instead
of mid-sweep:

- ``BIDWATCH_FETCH_MODE`` must be one of :data:`FETCH_MODES`
  (``seeded``/``live``); anything else raises :class:`ConfigError`.
- ``live`` mode additionally requires both ``BIDWATCH_MARKETPLACE_API_URL``
  and ``BIDWATCH_MARKETPLACE_API_KEY``; missing either raises
  :class:`ConfigError` naming the missing variable(s).

Extensions beyond the §6 table (documented here so later stages can mirror
them in ``.env.example``):

``BIDWATCH_MARKETPLACE_API_URL``       empty — base URL of the marketplace
                                        API the live fetcher queries
                                        (``{url}/listings``); required in
                                        ``live`` mode.
``BIDWATCH_MARKETPLACE_API_KEY``       empty — credential sent on the live
                                        fetcher's authenticated request;
                                        required in ``live`` mode.
``BIDWATCH_FETCH_TIMEOUT``             ``10`` — seconds to wait on a live
                                        marketplace request before giving up.

``BIDWATCH_FETCH_SEED``                ``42``  — deterministic seed for the
                                        seeded fetcher mode (tests use this).
``BIDWATCH_SWEEP_AUTOSTART``           ``false`` — start the sweep worker
                                        background thread with the app.
``BIDWATCH_ENDING_SOON_WINDOW_HOURS``  ``24``  — ending-soon window threshold.
``BIDWATCH_OVER_QUOTA``                ``meter`` — ``meter`` delivers over-quota
                                        alerts (metered at unit price, counted in
                                        ``usage``); ``suppress`` records the alert
                                        but does not deliver it.
``BIDWATCH_VALUE_HISTORY_DAYS``        ``30``  — window (days) for the value
                                        history chart on the workspace page.
``BIDWATCH_ALERT_WEBHOOK_TIMEOUT``     ``5``  — webhook POST timeout, in
                                        seconds (:data:`DEFAULT_ALERT_WEBHOOK_TIMEOUT`
                                        ``= 5.0``). Parsed leniently like
                                        ``BIDWATCH_ENDING_SOON_MINUTES``: an empty
                                        value (like the URL) means "unset", and an
                                        unparseable or non-positive one logs a
                                        single warning — both fall back to the
                                        ``5.0`` default instead of raising.
``BIDWATCH_TEMPLATE_DIR``              package ``app/templates`` — Jinja search
                                        root (later stages may point it elsewhere).
``BIDWATCH_STATIC_DIR``                package ``app/static`` — static root.
``BIDWATCH_NOW``                       unset — ISO-8601 clock override (test/dev
                                        seam for ``app.clock``; injected clocks
                                        win over it).

``NOW`` is part of the resolved config dict (``None`` when unset) so
``create_app`` can hand it to ``app.clock.configure_clock``: a ``{"NOW": ...}``
override beats ``BIDWATCH_NOW`` in the environment, which beats the wall clock.
A malformed ``BIDWATCH_NOW`` raises :class:`ConfigError` at load time rather
than silently falling back to wall time.

Precedence, highest first:

1. ``overrides`` — bare config names (``{"DB_PATH": ..., "NOW": ...}``), also
   accepted with the ``BIDWATCH_`` prefix or in lower case;
2. the ``BIDWATCH_*`` environment;
3. :data:`TIER_DEFAULTS` — per-tier listing limit / sweep cadence / monthly
   alert quota for the *environment's* tier.

Per-tier defaults are derived from ``BIDWATCH_TIER`` — the plan the process is
configured to run on — *before* overrides are layered on, so a ``TIER`` override
alone only relabels the workspace: the listing limit, sweep cadence and monthly
quota stay on the environment tier's numbers. Naming one of those three keys
explicitly (env or override) always wins over the tier default, and
``tests/conftest.env_from_overrides`` exists to turn a ``{"TIER": "free"}``
override into the matching ``BIDWATCH_*`` environment so that tier's defaults
follow it.
"""

from __future__ import annotations

import logging
import math
import os

from datetime import date, datetime

from pathlib import Path

ENV_PREFIX = "BIDWATCH_"

#: Per-tier defaults keyed off ``BIDWATCH_TIER`` (§1 plan tiers / §6 table).
TIER_DEFAULTS = {
    "free": {
        "LISTING_LIMIT": 20,
        "SWEEP_INTERVAL_SECONDS": 86400,
        "ALERT_QUOTA_MONTHLY": 100,
    },
    "pro": {
        "LISTING_LIMIT": 200,
        "SWEEP_INTERVAL_SECONDS": 3600,
        "ALERT_QUOTA_MONTHLY": 1000,
    },
    "business": {
        "LISTING_LIMIT": 1000,
        "SWEEP_INTERVAL_SECONDS": 900,
        "ALERT_QUOTA_MONTHLY": 10000,
    },
}

#: Keys whose default is derived from the tier (§6). Naming one of these
#: explicitly (env or override) suppresses the tier derivation for that key.
TIER_DEFAULT_KEYS = (
    "LISTING_LIMIT",
    "SWEEP_INTERVAL_SECONDS",
    "ALERT_QUOTA_MONTHLY",
)

DEFAULT_TIER = "pro"

#: Fetch modes ``BIDWATCH_FETCH_MODE`` accepts: the seeded stub (default,
#: deterministic fixtures) and the network-backed live fetcher.
FETCH_MODES = ("seeded", "live")

#: Default per-request timeout (seconds) for the live marketplace fetch.
DEFAULT_FETCH_TIMEOUT = 10

#: Fetch-mode keys with no default that ``live`` mode must provide.
REQUIRED_LIVE_FETCH_KEYS = (
    "MARKETPLACE_API_URL",
    "MARKETPLACE_API_KEY",
)

_TRUE = {"1", "true", "yes", "on", "y", "t"}
_FALSE = {"0", "false", "no", "off", "n", "f"}

logger = logging.getLogger(__name__)

#: Ending-soon lead time (minutes) used when ``BIDWATCH_ENDING_SOON_MINUTES``
#: is unset — and the value a malformed or negative one falls back to.
DEFAULT_ENDING_SOON_MINUTES = 60

#: Webhook POST timeout (seconds) used when ``BIDWATCH_ALERT_WEBHOOK_TIMEOUT``
#: is unset — and the value an unparseable/non-positive one falls back to.
DEFAULT_ALERT_WEBHOOK_TIMEOUT = 5.0


class ConfigError(RuntimeError):
    """Raised when an env var holds a value that cannot be parsed."""


def tier_limits(tier: str) -> dict:
    """Per-tier defaults for *tier*, falling back to the pro defaults."""
    return dict(TIER_DEFAULTS.get(tier, TIER_DEFAULTS[DEFAULT_TIER]))


def validate_tier(tier: str) -> str:
    """Return *tier* unchanged, or raise :class:`ConfigError` when unknown."""
    if tier not in TIER_DEFAULTS:
        raise ConfigError(
            f"{ENV_PREFIX}TIER={tier!r} is unknown "
            f"(expected one of: {', '.join(sorted(TIER_DEFAULTS))})"
        )
    return tier


def validate_fetch_mode(mode: str) -> str:
    """Return *mode* unchanged, or raise :class:`ConfigError` when unknown."""
    if mode not in FETCH_MODES:
        raise ConfigError(
            f"{ENV_PREFIX}FETCH_MODE={mode!r} is unknown "
            f"(expected one of: {', '.join(FETCH_MODES)})"
        )
    return mode


#: Over-quota policies ``BIDWATCH_OVER_QUOTA`` accepts: ``meter`` delivers
#: over-quota alerts (billed per unit), ``suppress`` drops them.
OVER_QUOTA_MODES = ("meter", "suppress")


def validate_over_quota(config: dict) -> dict:
    """Normalize and validate ``OVER_QUOTA`` on *config*; return *config*.

    A typo such as ``supress`` would otherwise silently behave as ``meter``,
    so an unknown value raises :class:`ConfigError` at app-factory time.
    """
    raw = config.get("OVER_QUOTA", "meter")
    mode = str(raw).strip().lower()
    if mode not in OVER_QUOTA_MODES:
        raise ConfigError(
            f"{ENV_PREFIX}OVER_QUOTA={raw!r} is unknown "
            f"(expected one of: {', '.join(OVER_QUOTA_MODES)})"
        )
    config["OVER_QUOTA"] = mode
    return config


def validate_fetch_config(config: dict) -> dict:
    """Validate the resolved fetch settings on *config*; return *config*.

    The mode is validated for every value, so a typo in
    ``BIDWATCH_FETCH_MODE`` fails at app-factory time rather than at sweep
    time. ``live`` mode additionally needs a marketplace URL and API key:
    the live fetcher has nothing to call (and nothing to authenticate with)
    without them, so a missing one raises :class:`ConfigError` naming every
    missing ``BIDWATCH_*`` variable at once.
    """
    mode = validate_fetch_mode(config["FETCH_MODE"])
    if mode == "live":
        missing = [
            f"{ENV_PREFIX}{key}"
            for key in REQUIRED_LIVE_FETCH_KEYS
            if not config.get(key)
        ]
        if missing:
            raise ConfigError(
                f"{ENV_PREFIX}FETCH_MODE='live' requires "
                f"{' and '.join(missing)} to be set"
            )
    return config


def _lookup(env: dict, name: str):
    return env.get(ENV_PREFIX + name)


def _env_has(env: dict, name: str) -> bool:
    """True when ``BIDWATCH_<name>`` is set to a non-empty value in *env*."""
    raw = _lookup(env, name)
    return raw is not None and raw != ""


def normalize_overrides(values: dict | None = None) -> dict:
    """Normalize an overrides/config mapping into bare ``BIDWATCH_*`` names.

    Keys are upper-cased and any ``BIDWATCH_`` prefix stripped (``"db_path"``,
    ``"DB_PATH"`` and ``"BIDWATCH_DB_PATH"`` all mean ``DB_PATH``). A ``NOW``
    value is run through :func:`coerce_now` so a malformed ISO string is a
    :class:`ConfigError` and a good one reaches ``app.clock`` as a
    ``datetime``. Values keep their Python type (``{"PORT": 9000}`` stays an
    ``int``).
    """
    normalized: dict = {}
    for key, value in (values or {}).items():
        name = str(key).upper()
        if name.startswith(ENV_PREFIX):
            name = name[len(ENV_PREFIX):]
        if name == "NOW":
            value = coerce_now(value)
        normalized[name] = value
    return normalized


def _pick(env: dict, overrides: dict, name: str):
    """Resolve *name*: an explicit override else the env var else ``None``.

    Returns ``(found, value)`` so callers can tell an explicit override apart
    from a default (which matters for tier derivation and for ``NOW``).
    """
    if name in overrides:
        return True, overrides[name]
    return False, _lookup(env, name)


def _str(env: dict, overrides: dict, name: str, default: str) -> str:
    _, raw = _pick(env, overrides, name)
    if raw is None or raw == "":
        return default
    return str(raw)


def _int(
    env: dict,
    overrides: dict,
    name: str,
    default: int,
    *,
    minimum: int | None = None,
    maximum: int | None = None,
) -> int:
    """Read an integer setting; optional inclusive bounds raise ConfigError."""
    _, raw = _pick(env, overrides, name)
    if raw is None or raw == "":
        return default
    if isinstance(raw, bool):  # ``True`` is an ``int``; reject it explicitly
        raise ConfigError(f"{ENV_PREFIX}{name}={raw!r} is not a valid integer")
    if isinstance(raw, int):
        value = raw
    else:
        try:
            value = int(str(raw).strip())
        except (TypeError, ValueError):
            raise ConfigError(f"{ENV_PREFIX}{name}={raw!r} is not a valid integer")
    if (minimum is not None and value < minimum) or (
        maximum is not None and value > maximum
    ):
        if minimum is not None and maximum is not None:
            allowed = f"between {minimum} and {maximum}"
        elif minimum is not None:
            allowed = f"at least {minimum}"
        else:
            allowed = f"at most {maximum}"
        raise ConfigError(f"{ENV_PREFIX}{name}={raw!r} must be {allowed}")
    return value


def _float(
    env: dict,
    overrides: dict,
    name: str,
    default: float,
    *,
    positive: bool = False,
) -> float:
    """Read a float setting; ``positive=True`` demands a finite value > 0."""
    _, raw = _pick(env, overrides, name)
    if raw is None or raw == "":
        return default
    if isinstance(raw, bool):
        raise ConfigError(f"{ENV_PREFIX}{name}={raw!r} is not a valid number")
    if isinstance(raw, (int, float)):
        value = float(raw)
    else:
        try:
            value = float(str(raw).strip())
        except (TypeError, ValueError):
            raise ConfigError(f"{ENV_PREFIX}{name}={raw!r} is not a valid number")
    if positive and not (math.isfinite(value) and value > 0):
        raise ConfigError(
            f"{ENV_PREFIX}{name}={raw!r} must be a finite number greater than 0"
        )
    return value


def _bool(env: dict, overrides: dict, name: str, default: bool) -> bool:
    _, raw = _pick(env, overrides, name)
    if raw is None or raw == "":
        return default
    if isinstance(raw, bool):
        return raw
    lowered = str(raw).strip().lower()
    if lowered in _TRUE:
        return True
    if lowered in _FALSE:
        return False
    raise ConfigError(f"{ENV_PREFIX}{name}={raw!r} is not a valid boolean")


def _ending_soon_minutes(env: dict, overrides: dict, name: str, default: int) -> int:
    """Resolve the ending-soon lead time (minutes), falling back to *default*.

    Unlike the strict readers above, a bad ``BIDWATCH_ENDING_SOON_MINUTES`` must
    not fail app startup: an unset, non-integer or negative value falls back to
    *default* and logs exactly one warning naming the variable and the fallback.
    """
    _, raw = _pick(env, overrides, name)
    if raw is None or raw == "":
        return default
    value = None
    if not isinstance(raw, bool):
        if isinstance(raw, int):
            value = raw
        else:
            try:
                value = int(str(raw).strip())
            except (TypeError, ValueError):
                value = None
    if value is None or value < 0:
        logger.warning(
            "%s%s=%r is not a non-negative integer; using %d minutes",
            ENV_PREFIX,
            name,
            raw,
            default,
        )
        return default
    return value


def _alert_webhook_timeout(
    env: dict, overrides: dict, name: str, default: float
) -> float:
    """Resolve the webhook POST timeout (seconds), falling back to *default*.

    Like :func:`_ending_soon_minutes`, this reader is lenient by design: a
    misconfigured webhook timeout must not fail app startup. An unset or empty
    value means "unset" (webhook delivery disabled alongside an empty URL), and
    a value that does not parse as a positive number falls back to *default*
    with exactly one warning naming the variable and the fallback.
    """
    _, raw = _pick(env, overrides, name)
    if raw is None or raw == "":
        return default
    value = None
    if not isinstance(raw, bool):
        if isinstance(raw, (int, float)):
            value = float(raw)
        else:
            try:
                value = float(str(raw).strip())
            except (TypeError, ValueError):
                value = None
    if value is None or value <= 0:
        logger.warning(
            "%s%s=%r is not a positive number; using %s seconds",
            ENV_PREFIX,
            name,
            raw,
            default,
        )
        return default
    return value


def coerce_now(raw, *, name: str = "NOW"):
    """Normalize a ``BIDWATCH_NOW`` / ``NOW`` value into a clock override.

    ``app.clock`` accepts a callable, a ``datetime``/``date``, or an ISO-8601
    string; this stores anything but an empty value in the resolved config as
    one of those shapes, raising :class:`ConfigError` for a malformed string so
    a typo in ``BIDWATCH_NOW`` fails at load time instead of being ignored.
    ``None`` / ``""`` mean "no override" and resolve to the wall clock.
    """
    if raw is None or callable(raw) or isinstance(raw, (datetime, date)):
        return raw
    value = str(raw).strip()
    if not value:
        return None
    text = value[:-1] + "+00:00" if value.endswith(("Z", "z")) else value
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        try:
            return datetime.combine(date.fromisoformat(value), datetime.min.time())
        except ValueError:
            raise ConfigError(
                f"{ENV_PREFIX}{name}={raw!r} is not an ISO-8601 date/time"
            ) from None


def resolve_env_tier(env: dict) -> str:
    """The *process* tier from ``BIDWATCH_TIER`` (validated).

    This is the tier the per-tier defaults are derived from: the plan the
    environment says the workspace runs on. Overriding ``TIER`` alone relabels
    the workspace without moving those numbers (see :func:`resolve_tier`).
    """
    return validate_tier(_str(env, {}, "TIER", DEFAULT_TIER))


def resolve_tier(env: dict, overrides: dict | None = None) -> str:
    """The workspace *label*: an override beats ``BIDWATCH_TIER`` (validated).

    Both spellings are validated, so an unknown tier fails loudly whether it
    came from the environment or from an override.
    """
    raw = (overrides or {}).get("TIER")
    if raw is None or raw == "":
        return resolve_env_tier(env)
    return validate_tier(str(raw))


def apply_tier_defaults(config: dict, tier: str, explicit=None) -> dict:
    """Fill the per-tier keys of *config* from *tier*.

    Keys listed in *explicit* (bare ``BIDWATCH_*`` names the caller set on
    purpose, in the env or as an override) are left alone — an explicit value
    always beats the tier default. Returns *config* for chaining.
    """
    explicit = set(explicit or ())
    limits = tier_limits(tier)
    for key in TIER_DEFAULT_KEYS:
        if key not in explicit:
            config[key] = limits[key]
    return config


def load_config(env: dict | None = None, overrides: dict | None = None) -> dict:
    """Build the app config dict from environment variables + overrides.

    ``env`` defaults to ``os.environ``. ``overrides`` is a plain dict keyed by
    config name without the ``BIDWATCH_`` prefix (e.g. ``{"DB_PATH": tmp}``);
    overrides win over the environment and are what tests use. Per-tier values
    are derived from the *environment's* tier (``BIDWATCH_TIER``), so a
    ``TIER`` override relabels the workspace without moving the tier numbers.
    """
    env = os.environ if env is None else env
    overrides = normalize_overrides(overrides)

    tier = resolve_tier(env, overrides)
    limits = tier_limits(resolve_env_tier(env))
    # Keys the caller set explicitly anywhere — never overwritten by tier
    # defaults further down.
    explicit = {key for key in overrides} | {
        key for key in TIER_DEFAULT_KEYS if _env_has(env, key)
    }

    now_found, now_raw = _pick(env, overrides, "NOW")

    config = {
        "SECRET_KEY": _str(env, overrides, "SECRET_KEY", "dev-secret"),
        "PORT": _int(env, overrides, "PORT", 8080, minimum=1, maximum=65535),
        "DB_PATH": _str(env, overrides, "DB_PATH", "/data/bidwatch.db"),
        "TIER": tier,
        "LISTING_LIMIT": _int(
            env, overrides, "LISTING_LIMIT", limits["LISTING_LIMIT"], minimum=0
        ),
        "SWEEP_INTERVAL_SECONDS": _int(
            env,
            overrides,
            "SWEEP_INTERVAL_SECONDS",
            limits["SWEEP_INTERVAL_SECONDS"],
            minimum=1,
        ),
        "ALERT_QUOTA_MONTHLY": _int(
            env,
            overrides,
            "ALERT_QUOTA_MONTHLY",
            limits["ALERT_QUOTA_MONTHLY"],
            minimum=0,
        ),
        # Per-tier watch limits (enforced by app.watches._quota_refusal): how many
        # active watches a workspace may keep. Resolved once, at load time.
        "FREE_WATCH_LIMIT": _int(env, overrides, "FREE_WATCH_LIMIT", 5, minimum=0),
        "PRO_WATCH_LIMIT": _int(env, overrides, "PRO_WATCH_LIMIT", 50, minimum=0),
        "ALERT_UNIT_PRICE": _float(env, overrides, "ALERT_UNIT_PRICE", 0.005),
        "FETCH_MODE": _str(env, overrides, "FETCH_MODE", "seeded").lower(),
        "FETCH_SEED": _int(env, overrides, "FETCH_SEED", 42),
        # Live-fetcher settings (see ``validate_fetch_config``): only required
        # in ``live`` mode; harmless (empty) while the seeded stub is default.
        "MARKETPLACE_API_URL": _str(env, overrides, "MARKETPLACE_API_URL", ""),
        "MARKETPLACE_API_KEY": _str(env, overrides, "MARKETPLACE_API_KEY", ""),
        "FETCH_TIMEOUT": _float(
            env, overrides, "FETCH_TIMEOUT", DEFAULT_FETCH_TIMEOUT, positive=True
        ),
        # Injectable-clock seam: None => wall clock. ``BIDWATCH_NOW`` is the
        # env half; a ``{"NOW": ...}`` override beats it (normalize_overrides
        # already coerced the override; the env value is coerced here).
        "NOW": coerce_now(now_raw),
        "ALERT_WEBHOOK_URL": _str(env, overrides, "ALERT_WEBHOOK_URL", ""),
        # Webhook POST timeout, in seconds. Read leniently: an empty value is
        # treated as unset and an unparseable/non-positive one is warned about,
        # both falling back to the 5s default just like an empty URL disables
        # webhook delivery.
        "ALERT_WEBHOOK_TIMEOUT": _alert_webhook_timeout(
            env, overrides, "ALERT_WEBHOOK_TIMEOUT", DEFAULT_ALERT_WEBHOOK_TIMEOUT
        ),
        "LOG_LEVEL": _str(env, overrides, "LOG_LEVEL", "info").lower(),
        "SWEEP_AUTOSTART": _bool(env, overrides, "SWEEP_AUTOSTART", False),
        "ENDING_SOON_WINDOW_HOURS": _int(
            env, overrides, "ENDING_SOON_WINDOW_HOURS", 24
        ),
        # Lead time (minutes) for the one-shot ending-soon alert fired by
        # ``check_watches``. Lenient by design: a malformed or negative value
        # falls back to 60 minutes with one warning instead of failing startup.
        "ENDING_SOON_MINUTES": _ending_soon_minutes(
            env, overrides, "ENDING_SOON_MINUTES", DEFAULT_ENDING_SOON_MINUTES
        ),
        "OVER_QUOTA": _str(env, overrides, "OVER_QUOTA", "meter").lower(),
        "VALUE_HISTORY_DAYS": _int(env, overrides, "VALUE_HISTORY_DAYS", 30),
        "TEMPLATE_DIR": _str(
            env, overrides, "TEMPLATE_DIR", str(Path(__file__).parent / "templates")
        ),
        "STATIC_DIR": _str(
            env, overrides, "STATIC_DIR", str(Path(__file__).parent / "static")
        ),
    }

    # Per-tier values already came from *limits* (the environment tier) above;
    # this guard keeps the invariant true even if a caller hands us a prebuilt
    # mapping later. It re-derives from the *environment* tier so a ``TIER``
    # override cannot move the per-tier numbers.
    apply_tier_defaults(config, resolve_env_tier(env), explicit)
    # Overrides win over the environment for every remaining key (including the
    # documented extensions that have no env reader above).
    for key, value in overrides.items():
        config[key] = value
    config["TIER"] = tier
    # Fetch settings are validated here, at load (app-factory) time: an unknown
    # mode, or ``live`` without a URL/key, must not wait for the sweep loop.
    validate_over_quota(config)
    return validate_fetch_config(config)
