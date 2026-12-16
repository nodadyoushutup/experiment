"""Over-quota alert pricing: the documented ``$0.005`` rate must not meter for
free (Jira EXPERIMENT-116).

``BIDWATCH_ALERT_UNIT_PRICE`` is a *dollar* amount per alert beyond the monthly
quota (DESIGN.md §1 / §6, ``.env.example``). The shipped default ``0.005`` is
exactly half a cent, and the old ``int(round(unit_price * 100))`` rounded that
half to **even** — ``round(0.5) == 0`` — so every over-quota alert on the pro
default was delivered, counted in ``usage.metered_count``, and charged **0¢**.

These tests pin the fixed contract:

- ``_cents_from_price`` rounds **half-up** on ``Decimal(str(unit_price))``
  (no binary-float artifacts) and charges a **minimum of 1¢ for any strictly
  positive rate**, so ``0.005`` → 1¢; a ``0``/negative rate stays ``0``;
- an unparseable / ``NaN`` / ``Infinity`` rate logs a warning and prices at 0¢
  instead of raising out of ``deliver_pending``;
- end to end, the **default** rate (no override) meters a real charge:
  quota+2 over-quota alerts → ``metered_count == 2`` and ``charge_cents == 2``;
- a ``0`` rate still counts the overage but charges nothing;
- whole-cent rates stay exact through delivery (``0.25`` → ``metered * 25``);
- ``suppress`` mode still delivers nothing over quota and charges nothing.

Everything runs offline on the fixed conftest clock, exactly like
``tests/test_alerts.py`` and ``tests/test_worker_routes.py``.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

import pytest

from app.alerts import AlertDeliverer, _cents_from_price
from app.models import insert_event, usage_row

#: Events are stamped well in the past, so every one of them is pending for the
#: deliverer's *first* pass whatever the wall clock says (the alert rows it
#: stamps come from its own clock and therefore sit above these events).
EVENT_EPOCH = datetime(2024, 1, 1, 0, 0, 0, tzinfo=timezone.utc)


#: Every delivery pass returns this exact summary shape.
EMPTY_SUMMARY = {"events": 0, "delivered": 0, "metered": 0, "suppressed": 0}


def summary(events: int = 0, delivered: int = 0, metered: int = 0, suppressed: int = 0) -> dict:
    """The exact delivery summary ``deliver_pending`` returns."""
    return {"events": events, "delivered": delivered, "metered": metered, "suppressed": suppressed}


@pytest.fixture(autouse=True)
def _propagate_app_logs(monkeypatch):
    """Let ``app.alerts`` records reach the root logger so ``caplog`` sees them.

    ``create_app`` sets ``propagate = False`` on the ``app`` logger, so this is
    re-applied per test (mirroring ``tests/test_notifier.py``).
    """
    monkeypatch.setattr(logging.getLogger("app"), "propagate", True)
    monkeypatch.setattr(logging.getLogger("app.alerts"), "disabled", False)


# ------------------------------------------------------------------- helpers


def add_event(
    conn,
    workspace_id: int,
    listing_id: int,
    *,
    offset: int = 0,
) -> int:
    """Insert one sweep event at a fixed past timestamp and commit it."""
    created_at = (EVENT_EPOCH + timedelta(seconds=offset)).strftime("%Y-%m-%dT%H:%M:%SZ")
    event_id = insert_event(
        conn,
        workspace_id=workspace_id,
        listing_id=listing_id,
        kind="price_drop",
        message=f"price_drop: rounding event {offset}",
        prev_cents=45000,
        new_cents=38000,
        created_at=created_at,
    )
    conn.commit()
    return event_id


def make_deliverer(conn, config: dict, now, **overrides) -> AlertDeliverer:
    """An ``AlertDeliverer`` on the fixed clock, webhook disabled (outbox only)."""
    return AlertDeliverer(conn, {**config, "ALERT_WEBHOOK_URL": "", **overrides}, now=now)


def seed_over_quota_events(conn, workspace_id: int, listing_id: int, count: int) -> list[int]:
    """Seed *count* pending events, one every 30s on the fixed past epoch."""
    return [
        add_event(conn, workspace_id, listing_id, offset=i * 30) for i in range(count)
    ]


# --------------------------------------------------------- unit-level contract


@pytest.mark.parametrize(
    ("unit_price", "expected_cents"),
    [
        # The documented pro default: exactly half a cent, which banker's
        # rounding used to bank as 0 — the bug this file exists for.
        (0.005, 1),
        # Other exact halves must round *up* too, not to even.
        (0.015, 2),
        # Any positive rate is worth at least 1¢ (0.1¢ and 0.4999¢ both → 1¢).
        (0.001, 1),
        (0.004999, 1),
        # Whole-cent rates are untouched by the minimum.
        (0.25, 25),
        (0.5, 50),
        (1.0, 100),
        (10.0, 1000),
        # 14.5¢ → 15¢: half-up on the *string* form, so the binary-float
        # artifact (14.499999...) cannot drag it down to 14¢.
        (0.145, 15),
        (0.105, 11),
        (1.005, 101),
        # A zero rate disables the charge; a negative one is nonsense that can
        # never produce a charge either (``-inf`` too: it is simply non-positive).
        (0, 0),
        (0.0, 0),
        (-0.5, 0),
        (-0.005, 0),
        (float("-inf"), 0),
    ],
)
def test_cents_from_price_rounds_half_up_with_a_one_cent_minimum(
    unit_price, expected_cents
):
    """The unit-price → whole-cent contract (EXPERIMENT-116)."""
    assert _cents_from_price(unit_price) == expected_cents


@pytest.mark.parametrize(
    "bad_rate",
    ["not-a-number", None, float("nan"), float("inf")],
)
def test_unparseable_unit_price_warns_and_prices_at_zero(bad_rate, caplog):
    """A rate that cannot be priced (``NaN``/``Infinity``/garbage) warns, 0¢."""
    with caplog.at_level(logging.WARNING, logger="app.alerts"):
        assert _cents_from_price(bad_rate) == 0

    assert any("ALERT_UNIT_PRICE" in r.getMessage() for r in caplog.records)


def test_default_unit_price_is_one_cent_not_zero(resolved_config):
    """The pro default no longer rounds to a free alert."""
    assert resolved_config["ALERT_UNIT_PRICE"] == 0.005
    assert _cents_from_price(resolved_config["ALERT_UNIT_PRICE"]) == 1


# ------------------------------------------------------- end-to-end delivery


def test_default_unit_price_meters_over_quota_alerts_for_one_cent_each(
    conn, resolved_config, workspace_id, listings, now, period
):
    """The regression, end to end: the *default* rate meters, it is not free.

    The unit price is deliberately **not** overridden — this drives the shipped
    ``$0.005`` pro default through the real delivery pass (``deliver_pending``)
    and asserts the usage row charges 1¢ per metered alert.
    """
    quota = 3
    assert resolved_config["ALERT_UNIT_PRICE"] == 0.005, "pro default must be 0.005"
    seed_over_quota_events(conn, workspace_id, listings[0]["id"], quota + 2)

    deliverer = make_deliverer(conn, resolved_config, now, ALERT_QUOTA_MONTHLY=quota)
    result = deliverer.deliver_pending()

    assert result == summary(events=quota + 2, delivered=quota, metered=2)
    rows = conn.execute("SELECT delivered, metered FROM alert ORDER BY id").fetchall()
    # Over-quota alerts still ship; they are priced, not dropped.
    assert [r["delivered"] for r in rows] == [1] * (quota + 2)
    assert [r["metered"] for r in rows] == [0] * quota + [1] * 2

    usage = usage_row(conn, workspace_id, period)
    assert usage is not None
    assert usage["metered_count"] == 2
    # 2 metered alerts × 1¢ (the half-up minimum for the $0.005 default).
    assert usage["charge_cents"] == 2

    # A second pass finds nothing pending, so the charge does not grow.
    assert deliverer.deliver_pending() == EMPTY_SUMMARY
    assert usage_row(conn, workspace_id, period)["charge_cents"] == 2


def test_zero_unit_price_counts_the_overage_but_charges_nothing(
    conn, resolved_config, workspace_id, listings, now, period
):
    """A ``0`` rate is the documented way to disable the charge."""
    quota = 2
    seed_over_quota_events(conn, workspace_id, listings[0]["id"], quota + 2)

    deliverer = make_deliverer(
        conn, resolved_config, now, ALERT_QUOTA_MONTHLY=quota, ALERT_UNIT_PRICE=0
    )
    result = deliverer.deliver_pending()

    assert result == summary(events=quota + 2, delivered=quota, metered=2)
    usage = usage_row(conn, workspace_id, period)
    assert usage is not None
    # The overage is still counted — only the price is disabled.
    assert usage["metered_count"] == 2
    assert usage["charge_cents"] == 0


def test_whole_cent_rate_stays_exact_through_the_delivery_path(
    conn, resolved_config, workspace_id, listings, now, period
):
    """``$0.25``/alert still accumulates exactly 25¢ per metered alert."""
    quota = 3
    assert _cents_from_price(0.25) == 25
    seed_over_quota_events(conn, workspace_id, listings[0]["id"], quota + 2)

    deliverer = make_deliverer(
        conn, resolved_config, now, ALERT_QUOTA_MONTHLY=quota, ALERT_UNIT_PRICE=0.25
    )
    assert deliverer.deliver_pending()["metered"] == 2

    usage = usage_row(conn, workspace_id, period)
    assert usage["metered_count"] == 2
    assert usage["charge_cents"] == usage["metered_count"] * 25 == 50


def test_suppress_mode_still_charges_nothing(
    conn, resolved_config, workspace_id, listings, now, period, fetch_rows
):
    """Rounding must not leak a charge into ``suppress`` mode."""
    quota = 1
    seed_over_quota_events(conn, workspace_id, listings[0]["id"], quota + 2)

    deliverer = make_deliverer(
        conn,
        resolved_config,
        now,
        ALERT_QUOTA_MONTHLY=quota,
        ALERT_UNIT_PRICE=resolved_config["ALERT_UNIT_PRICE"],  # the 0.005 default
        OVER_QUOTA="suppress",
    )
    assert deliverer.over_quota_mode == "suppress"
    result = deliverer.deliver_pending()

    assert result == summary(events=quota + 2, delivered=quota, metered=0, suppressed=2)
    # No charge row at all, and only the within-quota alert reached the outbox.
    assert usage_row(conn, workspace_id, period) is None
    assert len(fetch_rows("outbox")) == quota
