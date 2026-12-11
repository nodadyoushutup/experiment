"""Range checks for numeric BIDWATCH_* settings (EXPERIMENT-71)."""

from __future__ import annotations

import pytest

from app.config import ConfigError, load_config


def _env(**kw):
    return {f"BIDWATCH_{k}": str(v) for k, v in kw.items()}


@pytest.mark.parametrize(
    "name,bad",
    [
        ("PORT", 0),
        ("PORT", 65536),
        ("PORT", -1),
        ("SWEEP_INTERVAL_SECONDS", 0),
        ("SWEEP_INTERVAL_SECONDS", -60),
        ("LISTING_LIMIT", -1),
        ("ALERT_QUOTA_MONTHLY", -1),
        ("FREE_WATCH_LIMIT", -1),
        ("PRO_WATCH_LIMIT", -1),
    ],
)
def test_out_of_range_int_env_rejected(name, bad):
    with pytest.raises(ConfigError) as exc:
        load_config(env=_env(**{name: bad}))
    assert f"BIDWATCH_{name}" in str(exc.value)


@pytest.mark.parametrize(
    "name,bad",
    [("PORT", 0), ("PORT", 70000), ("SWEEP_INTERVAL_SECONDS", -5), ("PRO_WATCH_LIMIT", -3)],
)
def test_out_of_range_int_override_rejected(name, bad):
    with pytest.raises(ConfigError) as exc:
        load_config(env={}, overrides={name: bad})
    assert f"BIDWATCH_{name}" in str(exc.value)


@pytest.mark.parametrize(
    "name,good",
    [
        ("PORT", 1),
        ("PORT", 65535),
        ("SWEEP_INTERVAL_SECONDS", 1),
        ("LISTING_LIMIT", 0),
        ("ALERT_QUOTA_MONTHLY", 0),
        ("FREE_WATCH_LIMIT", 0),
        ("PRO_WATCH_LIMIT", 0),
    ],
)
def test_boundary_int_values_accepted(name, good):
    assert load_config(env=_env(**{name: good}))[name] == good


@pytest.mark.parametrize("bad", ["0", "-1", "nan", "inf", "-inf"])
def test_fetch_timeout_must_be_finite_positive(bad):
    with pytest.raises(ConfigError) as exc:
        load_config(env=_env(FETCH_TIMEOUT=bad))
    assert "BIDWATCH_FETCH_TIMEOUT" in str(exc.value)


def test_fetch_timeout_valid_and_default():
    assert load_config(env=_env(FETCH_TIMEOUT="2.5"))["FETCH_TIMEOUT"] == 2.5
    assert load_config(env={})["FETCH_TIMEOUT"] == 10
