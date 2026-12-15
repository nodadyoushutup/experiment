"""``POST /api/watches/<id>/check`` refuses an inactive watch (EXPERIMENT-109).

The single-watch check shares the bulk route's rule that only active watches
are re-priced (``app.watches.evaluate_watch``), so a deactivated watch must be
refused with ``409`` before the fetcher is built: no fetch, no persisted
``current_price_cents``, no ``watch_alert`` row and no webhook. The fetcher is
stubbed (``app.watches.make_fetcher``) — no server is started and no
marketplace is contacted. Watches are created through the API on the per-test
temp database built by ``tests/conftest.py``.

Run with::

    python -m pytest tests/test_watch_check_inactive.py -v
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


def _create(client, url: str = "https://ebay.test/i/INACTIVE1", target=100, **extra):
    """Create a watch through the API; returns the ``Response``."""
    payload = {"url": url, "target_price": target, **extra}
    return client.post("/api/watches", json=payload)


def _stub(monkeypatch, price_cents: int | None) -> _StubFetcher:
    stub = _StubFetcher(price_cents=price_cents)
    monkeypatch.setattr("app.watches.make_fetcher", lambda *a, **k: stub)
    return stub


def _alert_count(conn) -> int:
    return conn.execute("SELECT COUNT(*) AS n FROM watch_alert").fetchone()["n"]


# ---------------------------------------------------------------- 409 refusal


def test_check_one_inactive_watch_is_409_and_never_fetches(client, conn, monkeypatch):
    """A watch created with ``active=False`` is refused, never fetched."""
    created = _create(client, url="https://ebay.test/i/OFF2", target=100, active=False)
    assert created.status_code == 201
    watch_id = created.get_json()["id"]

    stub = _stub(monkeypatch, price_cents=5000)  # $50.00 would trigger if checked

    resp = client.post(f"/api/watches/{watch_id}/check")

    assert resp.status_code == 409
    assert resp.get_json() == {"error": f"watch {watch_id} is inactive"}
    assert stub.calls == []  # the inactive watch was never re-fetched

    row = conn.execute("SELECT * FROM watch WHERE id = ?", (watch_id,)).fetchone()
    assert row["current_price_cents"] is None
    assert _alert_count(conn) == 0


def test_check_one_watch_deactivated_via_patch_is_409(client, conn, monkeypatch):
    """``PATCH {"active": false}`` turns a later check into the same refusal."""
    created = _create(client, url="https://ebay.test/i/OFF3", target=100)
    assert created.status_code == 201
    watch_id = created.get_json()["id"]

    patched = client.patch(f"/api/watches/{watch_id}", json={"active": False})
    assert patched.status_code == 200
    assert patched.get_json()["active"] is False

    stub = _stub(monkeypatch, price_cents=5000)  # $50.00 would trigger if checked

    resp = client.post(f"/api/watches/{watch_id}/check")

    assert resp.status_code == 409
    assert resp.get_json() == {"error": f"watch {watch_id} is inactive"}
    assert stub.calls == []

    row = conn.execute("SELECT * FROM watch WHERE id = ?", (watch_id,)).fetchone()
    assert row["active"] == 0
    assert row["current_price_cents"] is None
    assert _alert_count(conn) == 0


# ---------------------------------------------------------------- active path


def test_check_one_active_watch_still_alerts_on_drop(client, conn, monkeypatch):
    """Regression guard: the active path still fetches, persists and alerts."""
    created = _create(client, url="https://ebay.test/i/DROP2", target=100)
    assert created.status_code == 201
    watch_id = created.get_json()["id"]

    stub = _stub(monkeypatch, price_cents=5000)  # $50.00 < $100 target

    resp = client.post(f"/api/watches/{watch_id}/check")

    assert resp.status_code == 200
    body = resp.get_json()
    assert body["watch_id"] == watch_id
    assert body["alert"] is not None
    assert body["price"] == 50.0
    assert stub.calls and stub.calls[0]["url"] == "https://ebay.test/i/DROP2"

    row = conn.execute("SELECT * FROM watch WHERE id = ?", (watch_id,)).fetchone()
    assert row["current_price_cents"] == 5000
    assert _alert_count(conn) == 1


def test_check_one_active_watch_no_drop_returns_200(client, conn, monkeypatch):
    """An active watch above its target is still checked and priced, no alert."""
    created = _create(client, url="https://ebay.test/i/NODROP1", target=100)
    assert created.status_code == 201
    watch_id = created.get_json()["id"]

    _stub(monkeypatch, price_cents=12000)  # $120.00 > $100 target

    resp = client.post(f"/api/watches/{watch_id}/check")

    assert resp.status_code == 200
    body = resp.get_json()
    assert body["alert"] is None
    assert body["price"] == 120.0

    row = conn.execute("SELECT * FROM watch WHERE id = ?", (watch_id,)).fetchone()
    assert row["current_price_cents"] == 12000
    assert _alert_count(conn) == 0


# ---------------------------------------------------------------- 404 wins


def test_check_one_unknown_watch_is_still_404(client, conn, monkeypatch):
    """An unknown id keeps the 404 precedence over the inactive 409."""
    stub = _stub(monkeypatch, price_cents=5000)

    resp = client.post("/api/watches/999/check")

    assert resp.status_code == 404
    assert "error" in resp.get_json()
    assert stub.calls == []
    assert _alert_count(conn) == 0
