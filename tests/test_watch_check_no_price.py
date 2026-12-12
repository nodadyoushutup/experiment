"""``POST /api/watches/check`` when the fetcher yields no price.

The ending-soon branch used to record an alert even when a check fetched no
price, binding ``None`` to the ``NOT NULL`` ``watch_alert.new_price`` column and
turning the request into a 500. The branch needs a real price, so a check with
no price must leave the notification pending (``ending_soon_notified_at``
stays ``NULL``) and let a later check that does get a price fire it.

Run with::

    python -m pytest tests/test_watch_check_no_price.py -v
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone


STAMP = "%Y-%m-%dT%H:%M:%SZ"
NOW = datetime(2025, 6, 15, 12, 0, 0, tzinfo=timezone.utc)
LEAD_MINUTES = 60


class _StubFetcher:
    """Fetcher returning one fixed result for every listing.

    ``price_cents=None`` with a real ``ends_at`` means "the listing was read but
    no usable price came back"; ``no_result=True`` means the fetch itself failed
    and returns ``None``. Both leave the watch without a price.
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


def _create(client, url="https://ebay.test/i/NOPRICE1", target=100, **extra):
    payload = {"url": url, "target_price": target, **extra}
    return client.post("/api/watches", json=payload)


def _stub(monkeypatch, **kwargs):
    stub = _StubFetcher(**kwargs)
    monkeypatch.setattr("app.watches.make_fetcher", lambda *a, **k: stub)
    return stub


def _seed_ending_soon(conn, watch_id, *, minutes_out, now=NOW):
    """Store an ``ends_at`` *minutes_out* ahead of *now* (bypassing the route)."""
    ends = (now + timedelta(minutes=minutes_out)).strftime(STAMP)
    conn.execute("UPDATE watch SET ends_at = ? WHERE id = ?", (ends, watch_id))
    conn.commit()
    return ends


def _watch_row(conn, watch_id):
    return conn.execute("SELECT * FROM watch WHERE id = ?", (watch_id,)).fetchone()


def _alert_count(conn):
    return conn.execute("SELECT COUNT(*) AS n FROM watch_alert").fetchone()["n"]


def _no_price_then_price(client, conn, monkeypatch, app, *, no_result):
    """Drive the defer-then-fire flow; returns ``(watch_id, first, second)``.

    Both checks run while ``ends_at`` sits inside the 60-minute window, so the
    first one *would* have recorded an ending-soon alert had it had a price:
    that is what made it a 500 (``NOT NULL watch_alert.new_price``) before the
    fix. *no_result* picks how the first check loses its price: a failed fetch
    (``None``) or a fetched result whose ``price_cents`` is ``None``.
    """
    created = _create(client)
    assert created.status_code == 201
    watch_id = created.get_json()["id"]

    # ends_at 45 minutes after the pinned clock — inside the window from the
    # start, and still in the future 20 minutes later when the second check
    # runs (so the deferred notification is really fired by a later check).
    ends = _seed_ending_soon(conn, watch_id, minutes_out=45)
    clock = [NOW]
    app.now_fn = lambda: clock[0]

    _stub(monkeypatch, price_cents=None, ends_at=ends, no_result=no_result)
    first = client.post("/api/watches/check")
    assert first.status_code == 200
    body = first.get_json()
    assert body["checked"] == 1
    assert body["triggered"] == []
    assert body["ending_soon"] == []
    assert _alert_count(conn) == 0
    row = _watch_row(conn, watch_id)
    assert row["ending_soon_notified_at"] is None
    assert row["active"] == 1

    # 20 minutes later ends_at is still 25 minutes out (window: 60).
    clock[0] = NOW + timedelta(minutes=20)
    _stub(monkeypatch, price_cents=15000, ends_at=ends)
    second = client.post("/api/watches/check")
    assert second.status_code == 200
    return watch_id, first, second


def test_check_watches_without_price_does_not_500(client, conn, monkeypatch, app):
    """The failed fetch leaves the ending-soon notification pending, not sent."""
    watch_id, first, second = _no_price_then_price(
        client, conn, monkeypatch, app, no_result=True
    )

    assert first.status_code == 200  # 500 before the fix (NOT NULL new_price)
    assert second.get_json()["ending_soon"] == [
        {"id": watch_id, "item_name": "NOPRICE1"}
    ]
    row = _watch_row(conn, watch_id)
    assert row["ending_soon_notified_at"]
    assert row["current_price_cents"] == 15000

    alerts = conn.execute("SELECT * FROM watch_alert").fetchall()
    assert len(alerts) == 1
    assert alerts[0]["watch_id"] == watch_id
    assert alerts[0]["new_price"] is not None
    assert float(alerts[0]["new_price"]) == 150.0


def test_check_watches_with_null_price_does_not_500(client, conn, monkeypatch, app):
    """A fetched result whose ``price_cents`` is ``None`` behaves the same way."""
    watch_id, first, second = _no_price_then_price(
        client, conn, monkeypatch, app, no_result=False
    )

    assert first.status_code == 200
    assert second.get_json()["ending_soon"] == [
        {"id": watch_id, "item_name": "NOPRICE1"}
    ]
    alerts = conn.execute("SELECT * FROM watch_alert").fetchall()
    assert len(alerts) == 1
    assert float(alerts[0]["new_price"]) == 150.0
    assert _watch_row(conn, watch_id)["ends_at"]


def test_ending_soon_still_fires_when_price_is_fetched(client, conn, monkeypatch, app):
    """Control: with a price the ending-soon alert fires on the first check."""
    created = _create(client, url="https://ebay.test/i/PRICE1")
    assert created.status_code == 201
    watch_id = created.get_json()["id"]
    ends = _seed_ending_soon(conn, watch_id, minutes_out=45)
    app.now_fn = lambda: NOW

    _stub(monkeypatch, price_cents=15000, ends_at=ends)
    resp = client.post("/api/watches/check")

    assert resp.status_code == 200
    assert resp.get_json()["ending_soon"] == [{"id": watch_id, "item_name": "PRICE1"}]
    row = _watch_row(conn, watch_id)
    assert row["ending_soon_notified_at"]
    assert _alert_count(conn) == 1
