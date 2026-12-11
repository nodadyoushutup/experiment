"""Direct unit tests for the ``app.clock`` seam (EXPERIMENT-78).

``app/clock.py`` is the injectable "now" every consumer reads through (quota
metering in ``app.alerts``, the sweep cadence gate and event windows in
``app.sweep``, the seeded rows in ``app.__init__``), yet before this file no
test imported it directly — the suite only ever touched it through the
frozen-clock fixtures in ``conftest.py``. This module pins the seam down:

- ``_as_utc`` coercion (naive datetime / date / ISO string / tz string);
- ``parse_iso`` (Z suffix, offsets, date-only, empty + invalid values);
- ``iso`` rendering in the stored ``%Y-%m-%dT%H:%M:%SZ`` format;
- ``env_now`` with a plain dict and empty-string handling;
- the ``set_now_fn`` / ``reset_clock`` / ``get_now_fn`` injection lifecycle;
- ``now_fn`` precedence: injection beats ``BIDWATCH_NOW`` beats the wall clock;
- ``now_iso`` wall-clock delegation vs. the override path;
- ``current_period_for`` agreeing with ``app.db.current_period``;
- ``configure_clock`` installing the seam on an app (config NOW key,
  explicit ``"NOW": None`` clearing a prior injection, app attributes).

Every test that mutates module state restores it: ``clock_isolation`` resets
the module clock and scrubs ``BIDWATCH_NOW`` from ``os.environ`` before *and*
after each test, so no pinned clock leaks into the rest of the suite (the
autouse env fixture in ``conftest.py`` already scrubs it before each test).
"""

from __future__ import annotations

import datetime as dt
import os
from datetime import date, datetime, timezone
from typing import Any

import pytest

from app import clock
from app.clock import (
    ISO_FMT,
    NOW_ENV,
    _as_utc,
    configure_clock,
    current_period_for,
    env_now,
    get_now_fn,
    iso,
    make_clock,
    now,
    now_fn,
    now_iso,
    parse_iso,
    parse_now,
    reset_clock,
    set_now_fn,
    wall_clock,
)
from app.db import utc_now_iso

# ---------------------------------------------------------------------------
# Isolation
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def clock_isolation():
    """Scrub the module clock and ``BIDWATCH_NOW`` before and after each test.

    ``app.clock`` keeps the injected clock in a module global, so a test that
    pins time must not leak that pin into the next module the suite runs.
    """
    _clear_clock()
    yield
    _clear_clock()


def _clear_clock() -> None:
    reset_clock()
    os.environ.pop(NOW_ENV, None)


def _set_env_now(value: str) -> None:
    os.environ[NOW_ENV] = value


# ---------------------------------------------------------------------------
# _as_utc coercion
# ---------------------------------------------------------------------------


def test_as_utc_naive_datetime_is_read_as_utc() -> None:
    value = _as_utc(datetime(2025, 6, 15, 12, 0, 0))
    assert value == datetime(2025, 6, 15, 12, 0, 0, tzinfo=timezone.utc)
    assert value.tzinfo is timezone.utc


def test_as_utc_aware_datetime_is_converted_to_utc() -> None:
    tokyo = timezone(dt.timedelta(hours=9))
    value = _as_utc(datetime(2025, 6, 15, 21, 0, 0, tzinfo=tokyo))
    assert value == datetime(2025, 6, 15, 12, 0, 0, tzinfo=timezone.utc)


def test_as_utc_date_only_becomes_midnight_utc() -> None:
    value = _as_utc(date(2025, 6, 15))
    assert value == datetime(2025, 6, 15, 0, 0, 0, tzinfo=timezone.utc)


def test_as_utc_iso_string_with_z_suffix() -> None:
    value = _as_utc("2025-06-15T12:00:00Z")
    assert value == datetime(2025, 6, 15, 12, 0, 0, tzinfo=timezone.utc)


def test_as_utc_rejects_unrecognized_type() -> None:
    with pytest.raises(TypeError):
        _as_utc(12345)


# ---------------------------------------------------------------------------
# parse_iso
# ---------------------------------------------------------------------------


def test_parse_iso_accepts_z_suffix() -> None:
    assert parse_iso("2025-06-15T12:00:00Z") == datetime(
        2025, 6, 15, 12, 0, 0, tzinfo=timezone.utc
    )


def test_parse_iso_accepts_explicit_offset() -> None:
    parsed = parse_iso("2025-06-15T12:00:00+00:00")
    assert parsed == datetime(2025, 6, 15, 12, 0, 0, tzinfo=timezone.utc)
    offset = parse_iso("2025-06-15T14:00:00+02:00")
    assert offset.utcoffset() == dt.timedelta(hours=2)


def test_parse_iso_date_only_is_midnight() -> None:
    assert parse_iso("2025-06-15") == datetime(2025, 6, 15, 0, 0, 0)


def test_parse_iso_empty_string_is_loud() -> None:
    with pytest.raises(ValueError, match="empty string"):
        parse_iso("")


def test_parse_iso_garbage_names_the_env_var() -> None:
    with pytest.raises(ValueError) as excinfo:
        parse_iso("not-a-time")
    assert NOW_ENV in str(excinfo.value)


# ---------------------------------------------------------------------------
# iso rendering
# ---------------------------------------------------------------------------


def test_iso_formats_the_stored_timestamp_layout() -> None:
    rendered = iso(datetime(2025, 6, 15, 12, 3, 4, tzinfo=timezone.utc))
    assert rendered == "2025-06-15T12:03:04Z"  # second precision
    # strptime without %z yields a naive datetime for this format.
    assert datetime.strptime(rendered, ISO_FMT) == datetime(2025, 6, 15, 12, 3, 4)


def test_iso_defaults_to_the_resolved_now() -> None:
    set_now_fn("2025-06-15T12:00:00Z")
    assert iso() == "2025-06-15T12:00:00Z"


def test_iso_naive_input_is_read_as_utc() -> None:
    assert iso(datetime(2025, 6, 15, 12, 0, 0)) == "2025-06-15T12:00:00Z"


# ---------------------------------------------------------------------------
# env_now / parse_now
# ---------------------------------------------------------------------------


def test_env_now_returns_none_when_unset() -> None:
    assert env_now({}) is None


def test_env_now_returns_none_for_empty_string() -> None:
    assert env_now({NOW_ENV: ""}) is None


def test_env_now_parses_an_iso_value() -> None:
    parsed = env_now({NOW_ENV: "2025-06-15T12:00:00Z"})
    assert parsed == datetime(2025, 6, 15, 12, 0, 0, tzinfo=timezone.utc)


def test_env_now_reads_the_real_environment(monkeypatch) -> None:
    monkeypatch.setenv(NOW_ENV, "2025-06-15T12:00:00Z")
    assert env_now() == datetime(2025, 6, 15, 12, 0, 0, tzinfo=timezone.utc)


def test_parse_now_is_an_alias_of_env_now() -> None:
    assert parse_now({NOW_ENV: "2025-06-15T12:00:00Z"}) == env_now(
        {NOW_ENV: "2025-06-15T12:00:00Z"}
    )


# ---------------------------------------------------------------------------
# injection lifecycle
# ---------------------------------------------------------------------------


def test_set_now_fn_accepts_a_callable() -> None:
    pinned = datetime(2025, 6, 15, 12, 0, 0, tzinfo=timezone.utc)
    active = set_now_fn(lambda: pinned)
    assert active() == pinned
    assert now() == pinned


def test_set_now_fn_accepts_a_fixed_datetime() -> None:
    pinned = datetime(2025, 6, 15, 12, 0, 0, tzinfo=timezone.utc)
    set_now_fn(pinned)
    assert now() == pinned


def test_set_now_fn_accepts_an_iso_string() -> None:
    set_now_fn("2025-06-15T12:00:00Z")
    assert now() == datetime(2025, 6, 15, 12, 0, 0, tzinfo=timezone.utc)


def test_set_now_fn_none_clears_the_injection() -> None:
    set_now_fn("2025-06-15T12:00:00Z")
    set_now_fn(None)
    assert get_now_fn() is clock.DEFAULT_CLOCK


def test_reset_clock_clears_the_injection() -> None:
    set_now_fn("2025-06-15T12:00:00Z")
    reset_clock()
    assert get_now_fn() is clock.DEFAULT_CLOCK


def test_set_clock_is_an_alias_of_set_now_fn() -> None:
    pinned = datetime(2025, 6, 15, 12, 0, 0, tzinfo=timezone.utc)
    clock.set_clock(pinned)
    assert now() == pinned
    assert clock.get_clock() is get_now_fn()


def test_make_clock_rejects_a_non_clock_value() -> None:
    with pytest.raises(TypeError):
        make_clock(99)


def test_get_now_fn_prefers_injection_over_env(monkeypatch) -> None:
    monkeypatch.setenv(NOW_ENV, "2020-01-01T00:00:00Z")
    set_now_fn("2025-06-15T12:00:00Z")
    assert get_now_fn()() == datetime(2025, 6, 15, 12, 0, 0, tzinfo=timezone.utc)


def test_get_now_fn_falls_through_to_env() -> None:
    _set_env_now("2025-06-15T12:00:00Z")
    resolved = get_now_fn()()
    assert resolved == datetime(2025, 6, 15, 12, 0, 0, tzinfo=timezone.utc)


def test_get_now_fn_falls_through_to_the_wall_clock() -> None:
    assert get_now_fn() is clock.DEFAULT_CLOCK
    resolved = get_now_fn()()
    assert resolved.tzinfo is timezone.utc
    assert abs(resolved - wall_clock()) < dt.timedelta(seconds=1)


def test_now_fn_normalizes_a_naive_clock_value() -> None:
    set_now_fn(lambda: datetime(2025, 6, 15, 12, 0, 0))
    resolved = now_fn()
    assert resolved.tzinfo is timezone.utc
    assert resolved == datetime(2025, 6, 15, 12, 0, 0, tzinfo=timezone.utc)


def test_now_aliases_agree() -> None:
    set_now_fn("2025-06-15T12:00:00Z")
    assert now() == now_fn()


# ---------------------------------------------------------------------------
# now_iso
# ---------------------------------------------------------------------------


def test_now_iso_delegates_to_the_store_on_the_wall_clock() -> None:
    assert clock._is_wall_clock() is True
    assert now_iso() == utc_now_iso()


def test_now_iso_uses_the_override_when_pinned() -> None:
    set_now_fn("2025-06-15T12:00:00Z")
    assert now_iso() == "2025-06-15T12:00:00Z"
    assert clock._is_wall_clock() is False


def test_now_iso_follows_the_env_override() -> None:
    _set_env_now("2025-06-15T12:00:00Z")
    assert now_iso() == "2025-06-15T12:00:00Z"


# ---------------------------------------------------------------------------
# current_period_for
# ---------------------------------------------------------------------------


def test_current_period_for_defaults_to_the_resolved_now() -> None:
    set_now_fn("2025-06-15T12:00:00Z")
    assert current_period_for() == "2025-06"


def test_current_period_for_agrees_with_the_db_helper() -> None:
    from app.db import current_period

    assert current_period_for("2025-06-15T12:00:00Z") == current_period(
        datetime(2025, 6, 15, tzinfo=timezone.utc)
    )


def test_period_alias_matches_current_period_for() -> None:
    set_now_fn("2025-06-15T12:00:00Z")
    assert clock.period() == current_period_for()


# ---------------------------------------------------------------------------
# configure_clock
# ---------------------------------------------------------------------------


class _FakeApp:
    """Stand-in for the Flask app ``configure_clock`` decorates."""

    def __init__(self, bidwatch: dict[str, Any] | None = None) -> None:
        self.config: dict[str, Any] = {"BIDWATCH": bidwatch}


def test_configure_clock_pins_from_the_config_now_key() -> None:
    app = _FakeApp({"NOW": "2025-06-15T12:00:00Z"})
    seam = configure_clock(app)
    assert app.now_fn() == datetime(2025, 6, 15, 12, 0, 0, tzinfo=timezone.utc)
    assert seam() == app.now_fn()
    assert app.clock is seam
    assert app.clock_now_fn is now
    assert app.clock_fn is now
    assert callable(app.now_iso_fn)


def test_configure_clock_accepts_a_callable_now() -> None:
    pinned = datetime(2025, 6, 15, 12, 0, 0, tzinfo=timezone.utc)
    app = _FakeApp({"NOW": lambda: pinned})
    configure_clock(app)
    assert app.now_fn() == pinned


def test_configure_clock_explicit_none_clears_a_prior_injection() -> None:
    set_now_fn("2025-06-15T12:00:00Z")
    app = _FakeApp({"NOW": None})
    configure_clock(app)
    # The explicit None means "this app wants the fallback chain", not the
    # clock another app injected earlier in the process.
    assert get_now_fn() is clock.DEFAULT_CLOCK
    assert app.now_fn is clock.DEFAULT_CLOCK


def test_configure_clock_without_a_now_key_keeps_the_module_injection() -> None:
    set_now_fn("2025-06-15T12:00:00Z")
    app = _FakeApp({"LOG_LEVEL": "debug"})
    configure_clock(app)
    assert app.now_fn() == datetime(2025, 6, 15, 12, 0, 0, tzinfo=timezone.utc)


def test_configure_clock_reads_the_app_config_when_omitted() -> None:
    app = _FakeApp({"NOW": "2025-06-15T12:00:00Z"})
    configure_clock(app)  # config=None → app.config["BIDWATCH"]
    assert app.now_fn() == datetime(2025, 6, 15, 12, 0, 0, tzinfo=timezone.utc)


def test_configure_clock_accepts_a_bare_app_with_empty_config() -> None:
    class Bare:
        config: dict[str, Any] = {}

    app = Bare()
    configure_clock(app)
    assert callable(app.now_fn)