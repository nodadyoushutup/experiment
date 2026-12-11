"""Configuration tests for the Bidwatch ``BIDWATCH_*`` surface (DESIGN.md §6).

These pin the configuration contract later stages (Dockerfile, GHA, compose)
will mirror in ``.env`` / ``.env.example``:

- the exact ``BIDWATCH_*`` variable names and their non-tier defaults,
- the per-tier defaults for ``free`` / ``pro`` / ``business`` (listing limit,
  sweep cadence, monthly alert quota),
- ``BIDWATCH_TIER`` defaulting to ``pro``,
- environment-vs-override precedence,
- the :class:`ConfigError` cases (unparseable ints/floats/bools, unknown tier),
- the SQLite ``BIDWATCH_DB_PATH`` fallback behavior.

Everything runs through ``app.config.load_config`` (never a live server) and
uses the ``clean_bidwatch_env`` autouse fixture so host ``BIDWATCH_*`` vars
cannot leak into an assertion.
"""

from __future__ import annotations

import os

import pytest

from app import _resolve_db_path
from app.config import (
    DEFAULT_TIER,
    ENV_PREFIX,
    TIER_DEFAULTS,
    ConfigError,
    load_config,
    tier_limits,
)

# ---------------------------------------------------------------------------
# Variable names / defaults straight out of the DESIGN.md §6 table
# ---------------------------------------------------------------------------

#: Non-tier defaults documented in §6: ``{config name: default value}``.
SECTION_6_DEFAULTS = {
    "SECRET_KEY": "dev-secret",
    "PORT": 8080,
    "DB_PATH": "/data/bidwatch.db",
    "TIER": "pro",
    "ALERT_UNIT_PRICE": 0.005,
    "FETCH_MODE": "seeded",
    "ALERT_WEBHOOK_URL": "",
    "LOG_LEVEL": "info",
}

#: Per-tier values documented in §6 (and the §1 plan table).
SECTION_6_TIERS = {
    "free": {"LISTING_LIMIT": 20, "SWEEP_INTERVAL_SECONDS": 86400, "ALERT_QUOTA_MONTHLY": 100},
    "pro": {"LISTING_LIMIT": 200, "SWEEP_INTERVAL_SECONDS": 3600, "ALERT_QUOTA_MONTHLY": 1000},
    "business": {
        "LISTING_LIMIT": 1000,
        "SWEEP_INTERVAL_SECONDS": 900,
        "ALERT_QUOTA_MONTHLY": 10000,
    },
}


def test_env_prefix_is_bidwatch_underscore():
    assert ENV_PREFIX == "BIDWATCH_"


def test_default_tier_is_pro():
    # §6: BIDWATCH_TIER defaults to pro.
    assert DEFAULT_TIER == "pro"
    assert load_config(env={})["TIER"] == "pro"


def test_documented_variable_names_are_read(monkeypatch):
    """Every §6 name is honored under its exact ``BIDWATCH_`` spelling."""
    monkeypatch.setenv("BIDWATCH_SECRET_KEY", "s3cret")
    monkeypatch.setenv("BIDWATCH_PORT", "9090")
    monkeypatch.setenv("BIDWATCH_DB_PATH", "/tmp/custom.db")
    monkeypatch.setenv("BIDWATCH_ALERT_UNIT_PRICE", "0.25")
    monkeypatch.setenv("BIDWATCH_FETCH_MODE", "live")
    # live mode now validates at load_config (app-factory) time and rejects a
    # missing marketplace URL/key, so provide both for this name-reading test.
    monkeypatch.setenv("BIDWATCH_MARKETPLACE_API_URL", "https://market.test")
    monkeypatch.setenv("BIDWATCH_MARKETPLACE_API_KEY", "k3y")
    monkeypatch.setenv("BIDWATCH_ALERT_WEBHOOK_URL", "https://hooks.test/x")
    monkeypatch.setenv("BIDWATCH_LOG_LEVEL", "debug")

    config = load_config()

    assert config["SECRET_KEY"] == "s3cret"
    assert config["PORT"] == 9090
    assert config["DB_PATH"] == "/tmp/custom.db"
    assert config["ALERT_UNIT_PRICE"] == 0.25
    assert config["FETCH_MODE"] == "live"
    assert config["ALERT_WEBHOOK_URL"] == "https://hooks.test/x"
    assert config["LOG_LEVEL"] == "debug"


def test_non_tier_defaults_match_section_6():
    config = load_config(env={})
    for name, expected in SECTION_6_DEFAULTS.items():
        assert config[name] == expected, f"{ENV_PREFIX}{name} default drifted"


def test_unprefixed_names_are_ignored():
    """A bare ``TIER`` (no prefix) must not be picked up as config."""
    config = load_config(env={"TIER": "business", "PORT": "1"})
    assert config["TIER"] == DEFAULT_TIER
    assert config["PORT"] == 8080


# ---------------------------------------------------------------------------
# Per-tier defaults
# ---------------------------------------------------------------------------


def test_tier_defaults_table_matches_section_6():
    assert set(TIER_DEFAULTS) == {"free", "pro", "business"}
    assert TIER_DEFAULTS == SECTION_6_TIERS


@pytest.mark.parametrize("tier", ["free", "pro", "business"])
def test_per_tier_defaults_for_each_plan(tier):
    config = load_config(env={f"{ENV_PREFIX}TIER": tier})
    expected = SECTION_6_TIERS[tier]
    assert config["TIER"] == tier
    for name, value in expected.items():
        assert config[name] == value, f"{tier} {name}"


@pytest.mark.parametrize("tier", ["free", "pro", "business"])
def test_tier_limits_helper_matches_config(tier):
    limits = tier_limits(tier)
    assert limits == SECTION_6_TIERS[tier]
    # A copy, not the shared table (callers must not mutate tier defaults).
    limits["LISTING_LIMIT"] = -1
    assert TIER_DEFAULTS[tier]["LISTING_LIMIT"] == SECTION_6_TIERS[tier]["LISTING_LIMIT"]


def test_unknown_tier_in_tier_limits_falls_back_to_pro():
    assert tier_limits("enterprise") == SECTION_6_TIERS["pro"]


def test_per_tier_values_are_overridable_individually():
    env = {
        f"{ENV_PREFIX}TIER": "free",
        f"{ENV_PREFIX}LISTING_LIMIT": "7",
        f"{ENV_PREFIX}SWEEP_INTERVAL_SECONDS": "120",
    }
    config = load_config(env=env)
    assert config["LISTING_LIMIT"] == 7
    assert config["SWEEP_INTERVAL_SECONDS"] == 120
    # Untouched per-tier value still comes from the tier defaults.
    assert config["ALERT_QUOTA_MONTHLY"] == SECTION_6_TIERS["free"]["ALERT_QUOTA_MONTHLY"]


# ---------------------------------------------------------------------------
# Env vs overrides precedence
# ---------------------------------------------------------------------------


def test_overrides_win_over_environment():
    env = {f"{ENV_PREFIX}PORT": "1111", f"{ENV_PREFIX}SECRET_KEY": "from-env"}
    config = load_config(env=env, overrides={"PORT": 2222, "SECRET_KEY": "from-override"})
    assert config["PORT"] == 2222
    assert config["SECRET_KEY"] == "from-override"


def test_overrides_accept_prefixed_and_lowercase_keys():
    config = load_config(
        env={},
        overrides={"BIDWATCH_DB_PATH": "/tmp/a.db", "log_level": "debug"},
    )
    assert config["DB_PATH"] == "/tmp/a.db"
    assert config["LOG_LEVEL"] == "debug"


def test_overriding_tier_does_not_recompute_per_tier_defaults():
    """Per-tier defaults resolve from the *env* tier, before overrides apply.

    ``create_app``/``load_config`` read ``BIDWATCH_TIER`` first; a later
    ``TIER`` override only changes the tier label unless the per-tier values
    are also supplied (this is what ``tests/conftest.env_from_overrides``
    exists to paper over).
    """
    env = {f"{ENV_PREFIX}TIER": "free"}
    config = load_config(env=env, overrides={"TIER": "business"})
    assert config["TIER"] == "business"
    assert config["LISTING_LIMIT"] == SECTION_6_TIERS["free"]["LISTING_LIMIT"]


def test_explicit_per_tier_env_beats_tier_default():
    env = {f"{ENV_PREFIX}TIER": "pro", f"{ENV_PREFIX}ALERT_QUOTA_MONTHLY": "5"}
    assert load_config(env=env)["ALERT_QUOTA_MONTHLY"] == 5


def test_empty_env_values_fall_back_to_defaults():
    env = {
        f"{ENV_PREFIX}SECRET_KEY": "",
        f"{ENV_PREFIX}PORT": "",
        f"{ENV_PREFIX}DB_PATH": "",
        f"{ENV_PREFIX}TIER": "",
    }
    config = load_config(env=env)
    assert config["SECRET_KEY"] == "dev-secret"
    assert config["PORT"] == 8080
    assert config["DB_PATH"] == "/data/bidwatch.db"
    assert config["TIER"] == DEFAULT_TIER


def test_env_dict_argument_does_not_touch_os_environ(monkeypatch):
    """``load_config(env=...)`` reads only the dict it is handed."""
    monkeypatch.setenv("BIDWATCH_PORT", "7777")
    assert load_config(env={})["PORT"] == 8080  # dict wins, host env ignored


def test_default_env_is_os_environ(monkeypatch):
    monkeypatch.setenv("BIDWATCH_PORT", "7777")
    monkeypatch.setenv("BIDWATCH_SECRET_KEY", "host")
    config = load_config()
    assert config["PORT"] == 7777
    assert config["SECRET_KEY"] == "host"


def test_normalized_string_values_are_lowercased():
    env = {
        f"{ENV_PREFIX}FETCH_MODE": "SEEDED",
        f"{ENV_PREFIX}LOG_LEVEL": "WARNING",
        f"{ENV_PREFIX}OVER_QUOTA": "SUPPRESS",
    }
    config = load_config(env=env)
    assert config["FETCH_MODE"] == "seeded"
    assert config["LOG_LEVEL"] == "warning"
    assert config["OVER_QUOTA"] == "suppress"


def test_tier_is_not_lowercased_by_config():
    """``TIER`` is compared as written; §6 documents lowercase values."""
    with pytest.raises(ConfigError):
        load_config(env={f"{ENV_PREFIX}TIER": "PRO"})


# ---------------------------------------------------------------------------
# ConfigError cases
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "name",
    [
        "PORT",
        "LISTING_LIMIT",
        "SWEEP_INTERVAL_SECONDS",
        "ALERT_QUOTA_MONTHLY",
        "FETCH_SEED",
        "ENDING_SOON_WINDOW_HOURS",
        "VALUE_HISTORY_DAYS",
    ],
)
def test_bad_integer_raises_config_error(name):
    with pytest.raises(ConfigError) as excinfo:
        load_config(env={f"{ENV_PREFIX}{name}": "not-an-int"})
    assert f"{ENV_PREFIX}{name}" in str(excinfo.value)


def test_bad_float_raises_config_error():
    with pytest.raises(ConfigError) as excinfo:
        load_config(env={f"{ENV_PREFIX}ALERT_UNIT_PRICE": "0.005usd"})
    assert f"{ENV_PREFIX}ALERT_UNIT_PRICE" in str(excinfo.value)


def test_bad_boolean_raises_config_error():
    with pytest.raises(ConfigError) as excinfo:
        load_config(env={f"{ENV_PREFIX}SWEEP_AUTOSTART": "maybe"})
    assert f"{ENV_PREFIX}SWEEP_AUTOSTART" in str(excinfo.value)


def test_unknown_tier_raises_config_error():
    with pytest.raises(ConfigError) as excinfo:
        load_config(env={f"{ENV_PREFIX}TIER": "platinum"})
    message = str(excinfo.value)
    assert "platinum" in message
    assert "business" in message and "free" in message and "pro" in message


def test_unknown_over_quota_raises_config_error():
    with pytest.raises(ConfigError) as excinfo:
        load_config(env={f"{ENV_PREFIX}OVER_QUOTA": "supress"})
    message = str(excinfo.value)
    assert f"{ENV_PREFIX}OVER_QUOTA" in message
    assert "supress" in message
    assert "meter" in message and "suppress" in message


def test_unknown_over_quota_override_raises_config_error():
    with pytest.raises(ConfigError):
        load_config(env={}, overrides={"OVER_QUOTA": "drop"})


@pytest.mark.parametrize("raw", ["meter", "suppress", "SUPPRESS", " Meter "])
def test_valid_over_quota_loads_normalized(raw):
    config = load_config(env={f"{ENV_PREFIX}OVER_QUOTA": raw})
    assert config["OVER_QUOTA"] == raw.strip().lower()


def test_over_quota_defaults_to_meter():
    assert load_config(env={})["OVER_QUOTA"] == "meter"


def test_config_error_is_a_runtime_error():
    assert issubclass(ConfigError, RuntimeError)


@pytest.mark.parametrize("raw", ["true", "1", "yes", "on", "Y", "T"])
def test_truthy_booleans(raw):
    assert load_config(env={f"{ENV_PREFIX}SWEEP_AUTOSTART": raw})["SWEEP_AUTOSTART"] is True


@pytest.mark.parametrize("raw", ["false", "0", "no", "off", "N", "F"])
def test_falsy_booleans(raw):
    assert load_config(env={f"{ENV_PREFIX}SWEEP_AUTOSTART": raw})["SWEEP_AUTOSTART"] is False


# ---------------------------------------------------------------------------
# DB path fallback
# ---------------------------------------------------------------------------


def test_db_path_default_is_the_compose_volume():
    assert load_config(env={})["DB_PATH"] == "/data/bidwatch.db"


def test_db_path_existing_parent_is_used_as_is(tmp_path):
    target = tmp_path / "nested" / "bidwatch.db"
    target.parent.mkdir()
    assert _resolve_db_path(str(target)) == str(target)


def test_db_path_missing_parent_falls_back_to_repo_adjacent_file():
    """``/data`` need not exist: the factory falls back next to the repo root.

    ``tests/conftest._keep_repo_clean`` redirects this fallback into a session
    temp dir, so assert the *properties* (non-missing parent, db filename)
    rather than a hardcoded repo path.
    """
    resolved = _resolve_db_path("/data/bidwatch.db")
    assert resolved != "/data/bidwatch.db"
    assert resolved.endswith("bidwatch.db")
    assert os.path.isdir(os.path.dirname(resolved))


def test_db_path_env_and_override_reach_config():
    env = {f"{ENV_PREFIX}DB_PATH": "/var/lib/bidwatch.db"}
    assert load_config(env=env)["DB_PATH"] == "/var/lib/bidwatch.db"
    assert (
        load_config(env=env, overrides={"DB_PATH": "/tmp/test.db"})["DB_PATH"]
        == "/tmp/test.db"
    )
