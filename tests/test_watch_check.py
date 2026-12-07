"""Bulk watch check tests: ``POST /api/watches/check`` (REQ-003).

The route re-fetches every active watch through the configured fetcher, so the
fetcher is stubbed (``app.watches.make_fetcher``) — no server is started and no
marketplace is contacted. Watches are created through the API on the per-test
temp database built by ``tests/conftest.py``.

Run with::

    python -m pytest tests/test_watch_check.py -v
"""

from __future__ import annotations


# ---------------------------------------------------------------- helpers


class _StubFetcher:
    """Fetcher returning one fixed price (in cents) for every listing."""

    def __init__(self, price_cents: int | None):
        self.price_cents = price_cents
        self.calls: list = []

    def fetch(self, listing):
        self.calls.append(listing)
        if self.price_cents is None:
            return None
        return {
            "price_cents": self.price_cents,
            "status": "active",
            "ends_at": None,
        }


def _create(client, url: str = "https://ebay.test/i/W1", target=100, **extra):
    """Create a watch through the API; returns the ``Response``."""
    payload = {"url": url, "target_price": target, **extra}
    return client.post("/api/watches", json=payload)


def _stub(monkeypatch, price_cents: int | None) -> _StubFetcher:
    stub = _StubFetcher(price_cents=price_cents)
    monkeypatch.setattr("app.watches.make_fetcher", lambda *a, **k: stub)
    return stub


# ---------------------------------------------------------------- check all


def test_check_all_triggers_watch_below_target(client, conn, monkeypatch):
    created = _create(client, url="https://ebay.test/i/DROP1", target=100)
    assert created.status_code == 201
    watch_id = created.get_json()["id"]

    stub = _stub(monkeypatch, price_cents=7500)  # $75.00 < $100 target

    resp = client.post("/api/watches/check")

    assert resp.status_code == 200
    body = resp.get_json()
    assert isinstance(body["checked"], int)
    assert body["checked"] == 1
    assert body["triggered"] == [{"id": watch_id, "item_name": "DROP1"}]
    assert stub.calls and stub.calls[0]["url"] == "https://ebay.test/i/DROP1"

    row = conn.execute(
        "SELECT * FROM watch WHERE id = ?", (watch_id,)
    ).fetchone()
    assert row["current_price_cents"] == 7500


def test_check_all_triggers_watch_at_target_price(client, conn, monkeypatch):
    """A fetched price equal to the target triggers: ``evaluate_watch`` uses ``<=``."""
    created = _create(client, url="https://ebay.test/i/EQUAL1", target=100)
    assert created.status_code == 201
    watch_id = created.get_json()["id"]

    _stub(monkeypatch, price_cents=10000)  # exactly the $100.00 target

    resp = client.post("/api/watches/check")

    assert resp.status_code == 200
    body = resp.get_json()
    assert body["checked"] == 1
    assert body["triggered"] == [{"id": watch_id, "item_name": "EQUAL1"}]

    row = conn.execute("SELECT * FROM watch WHERE id = ?", (watch_id,)).fetchone()
    assert row["current_price_cents"] == 10000
    assert row["active"] == 0  # triggered watches are disabled


def test_check_all_skips_inactive_watch(client, conn, monkeypatch):
    """A watch created with ``active=False`` is never fetched nor triggered."""
    created = _create(
        client, url="https://ebay.test/i/OFF1", target=100, active=False
    )
    assert created.status_code == 201
    watch_id = created.get_json()["id"]

    stub = _stub(monkeypatch, price_cents=5000)  # $50.00 would trigger if checked

    resp = client.post("/api/watches/check")

    assert resp.status_code == 200
    body = resp.get_json()
    assert body["checked"] == 0
    assert body["triggered"] == []
    assert stub.calls == []  # the inactive watch was never re-fetched

    row = conn.execute("SELECT * FROM watch WHERE id = ?", (watch_id,)).fetchone()
    assert row["active"] == 0
    assert row["current_price_cents"] is None
    assert (
        conn.execute("SELECT COUNT(*) AS n FROM watch_alert").fetchone()["n"] == 0
    )


def test_repeated_check_does_not_deliver_a_second_alert(
    client, conn, monkeypatch
):
    """After a trigger the watch is disabled, so the next check alerts once only."""
    created = _create(client, url="https://ebay.test/i/ONCE1", target=100)
    assert created.status_code == 201
    watch_id = created.get_json()["id"]

    _stub(monkeypatch, price_cents=7500)  # $75.00 < $100 target

    # Each check delivers once; count how many watches were triggered (= disabled
    # after meeting their target) at each delivery point.
    delivered: list[int] = []

    def _fake_deliver(conn_arg, config, **kwargs):
        delivered.append(
            conn_arg.execute(
                "SELECT COUNT(*) AS n FROM watch WHERE active = 0"
            ).fetchone()["n"]
        )
        return {}

    monkeypatch.setattr("app.alerts.deliver_pending", _fake_deliver)

    first = client.post("/api/watches/check")
    assert first.status_code == 200
    assert first.get_json()["triggered"] == [{"id": watch_id, "item_name": "ONCE1"}]

    second = client.post("/api/watches/check")
    assert second.status_code == 200
    body = second.get_json()
    assert body["checked"] == 0  # the triggered watch is no longer active
    assert body["triggered"] == []

    row = conn.execute("SELECT * FROM watch WHERE id = ?", (watch_id,)).fetchone()
    assert row["active"] == 0
    # Exactly one alert-producing trigger across both checks: the second check
    # produced no new alert, so the same watch is not alerted on twice.
    assert delivered == [1, 1]
