"""``POST /api/watches/<id>/check`` persists the fetched price (EXPERIMENT-66)."""

from __future__ import annotations


class _Stub:
    def __init__(self, price_cents):
        self.price_cents = price_cents

    def fetch(self, listing):
        if self.price_cents is None:
            return None
        return {"price_cents": self.price_cents, "status": "active", "ends_at": None}


def _setup(client, monkeypatch, price_cents):
    monkeypatch.setattr("app.watches.make_fetcher", lambda *a, **k: _Stub(price_cents))
    resp = client.post(
        "/api/watches", json={"url": "https://ebay.test/i/P1", "target_price": 100}
    )
    return resp.get_json()["id"]


def test_check_persists_current_price_and_response_matches(client, conn, monkeypatch):
    watch_id = _setup(client, monkeypatch, 7550)

    body = client.post(f"/api/watches/{watch_id}/check").get_json()

    assert body["price"] == 75.5
    assert body["watch"]["current_price"] == 75.5
    got = client.get(f"/api/watches/{watch_id}").get_json()
    assert got["current_price"] == 75.5
    row = conn.execute(
        "SELECT current_price_cents FROM watch WHERE id = ?", (watch_id,)
    ).fetchone()
    assert row["current_price_cents"] == 7550


def test_check_without_drop_still_persists_price(client, monkeypatch):
    watch_id = _setup(client, monkeypatch, 12000)

    body = client.post(f"/api/watches/{watch_id}/check").get_json()

    assert body["alert"] is None
    assert body["watch"]["current_price"] == 120.0
    assert client.get(f"/api/watches/{watch_id}").get_json()["current_price"] == 120.0


def test_failed_fetch_leaves_current_price_unchanged(client, conn, monkeypatch):
    watch_id = _setup(client, monkeypatch, 8000)
    client.post(f"/api/watches/{watch_id}/check")

    monkeypatch.setattr("app.watches.make_fetcher", lambda *a, **k: _Stub(None))
    body = client.post(f"/api/watches/{watch_id}/check").get_json()

    assert body["price"] is None
    assert body["watch"]["current_price"] == 80.0
    assert client.get(f"/api/watches/{watch_id}").get_json()["current_price"] == 80.0


def test_check_updates_watch_summary(client, monkeypatch):
    watch_id = _setup(client, monkeypatch, 6000)
    client.post(f"/api/watches/{watch_id}/check")

    summary = client.get("/api/watches/summary").get_json()

    assert summary["priced_watch_count"] == 1
    assert summary["total_current_value"] == 60.0
