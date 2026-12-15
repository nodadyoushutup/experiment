"""Ending-soon alerts are stamped through the app clock seam.

EXPERIMENT-107: the ending-soon branch of ``app.watches.check_watches()`` gated
its fire on the injected app clock (``current_app.now_fn()``) but stamped the
alert it created — and the ``watch.ending_soon_notified_at`` dedupe marker —
with ``app.db.utc_now_iso()``, a straight wall-clock read. A pinned clock
therefore decided *whether* to fire while the wall clock decided *what instant*
was stored, so the two never agreed and the value could not match
``app.now_iso_fn()``. The branch now renders the same ``now`` that gated the
fire through ``app.clock.iso``.

The clock is pinned to :data:`PINNED` — deliberately *not* the suite-wide
``FIXED_NOW`` — so a direct wall-clock read (or a leaked default pin) cannot
pass by accident.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

#: A pinned instant that is deliberately not the suite-wide ``FIXED_NOW``.
PINNED = datetime(2024, 3, 4, 5, 6, 7, tzinfo=timezone.utc)

#: The canonical stored spelling of :data:`PINNED` (``app.db``'s format).
PINNED_ISO = "2024-03-04T05:06:07Z"

#: ``watch.ends_at`` / ``app.sweep`` timestamp format (UTC, seconds).
STAMP = "%Y-%m-%dT%H:%M:%SZ"

#: ``ending_soon`` lead time the suite-wide config pins (``BIDWATCH`` default).
LEAD_MINUTES = 60


class _StubFetcher:
    """Fetcher returning one fixed result for every listing.

    ``price_cents=None`` (or ``no_result=True``) models a check that got no
    usable price; the ending-soon branch needs a real price, so such a check
    must leave the notification pending for a later one.
    """

    def __init__(self, *, price_cents=None, ends_at=None, no_result=False):
        self.price_cents = price_cents
        self.ends_at = ends_at
        self.no_result = no_result
        self.calls = []

    def fetch(self, listing):
        self.calls.append(listing)
        if self.no_result:
            return None
        return {
            "price_cents": self.price_cents,
            "status": "active",
            "ends_at": self.ends_at,
        }


@pytest.fixture(autouse=True)
def _restore_module_clock():
    """Undo the module-level clock pin the ``NOW`` override installs.

    ``configure_clock`` writes the injected clock to a module global in
    ``app.clock``, so pinning :data:`PINNED` here would otherwise leak into the
    rest of the suite (``tests/test_clock.py`` guards itself the same way).
    """
    from app import clock

    yield
    clock.reset_clock()


def _pinned_app(client_factory):
    """A client whose app clock seam is pinned to :data:`PINNED`.

    The pin comes from the ``NOW`` config override, because that is what
    ``configure_clock`` turns into the clock the app's ``now_fn`` reads.
    """
    client = client_factory(NOW=PINNED)
    application = client.application
    assert application.now_fn() == PINNED
    return application, client


def _create(client, url="https://ebay.test/i/SOONCLOCK1", target=100, **extra):
    return client.post("/api/watches", json={"url": url, "target_price": target, **extra})


def _stub(monkeypatch, **kwargs):
    stub = _StubFetcher(**kwargs)
    monkeypatch.setattr("app.watches.make_fetcher", lambda *a, **k: stub)
    return stub


def _watch_row(application, watch_id):
    return application.db_conn.execute(
        "SELECT * FROM watch WHERE id = ?", (watch_id,)
    ).fetchone()


def _alert_rows(application, watch_id):
    return application.db_conn.execute(
        "SELECT * FROM watch_alert WHERE watch_id = ?", (watch_id,)
    ).fetchall()


def test_ending_soon_stamps_created_at_and_notified_at_from_the_clock_seam(
    client_factory, monkeypatch
):
    """The fired alert and its dedupe marker carry the seam's canonical instant."""
    application, client = _pinned_app(client_factory)
    assert application.now_iso_fn() == PINNED_ISO

    created = _create(client)
    assert created.status_code == 201
    watch_id = created.get_json()["id"]
    ends = (PINNED + timedelta(minutes=30)).strftime(STAMP)
    _stub(monkeypatch, price_cents=15000, ends_at=ends)

    resp = client.post("/api/watches/check")

    assert resp.status_code == 200
    assert resp.get_json()["ending_soon"] == [
        {"id": watch_id, "item_name": "SOONCLOCK1"}
    ]

    notified_at = _watch_row(application, watch_id)["ending_soon_notified_at"]
    assert notified_at == PINNED_ISO
    assert notified_at.endswith("Z")
    assert "+00:00" not in notified_at

    alerts = _alert_rows(application, watch_id)
    assert len(alerts) == 1
    assert alerts[0]["created_at"] == PINNED_ISO
    assert alerts[0]["created_at"].endswith("Z")
    assert "+00:00" not in alerts[0]["created_at"]


def test_deferred_ending_soon_fire_stamps_the_seam_instant(client_factory, monkeypatch):
    """A check with no price defers the fire; the later firing check stamps it."""
    application, client = _pinned_app(client_factory)

    created = _create(client, url="https://ebay.test/i/SOONCLOCK2")
    assert created.status_code == 201
    watch_id = created.get_json()["id"]
    ends = (PINNED + timedelta(minutes=45)).strftime(STAMP)

    _stub(monkeypatch, price_cents=None, ends_at=ends, no_result=True)
    first = client.post("/api/watches/check")
    assert first.status_code == 200
    assert first.get_json()["ending_soon"] == []
    assert _watch_row(application, watch_id)["ending_soon_notified_at"] is None
    assert _alert_rows(application, watch_id) == []

    _stub(monkeypatch, price_cents=15000, ends_at=ends)
    second = client.post("/api/watches/check")
    assert second.status_code == 200
    assert second.get_json()["ending_soon"] == [
        {"id": watch_id, "item_name": "SOONCLOCK2"}
    ]

    notified_at = _watch_row(application, watch_id)["ending_soon_notified_at"]
    assert notified_at == PINNED_ISO
    alerts = _alert_rows(application, watch_id)
    assert len(alerts) == 1
    assert alerts[0]["created_at"] == PINNED_ISO
