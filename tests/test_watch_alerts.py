"""GET /api/watches/<id>/alerts coverage (EXPERIMENT-31)."""

from __future__ import annotations


class _StubFetcher:
    def __init__(self, price_cents: int):
        self.price_cents = price_cents

    def fetch(self, listing):
        return {"price_cents": self.price_cents, "status": "active", "ends_at": None}


def test_watch_alerts_empty(client):
    created = client.post(
        "/api/watches",
        json={"url": "https://ebay.test/i/WA0", "target_price": 100},
    )
    watch_id = created.get_json()["id"]
    assert client.get(f"/api/watches/{watch_id}/alerts").get_json() == []


def test_watch_alerts_after_drop(client, monkeypatch):
    created = client.post(
        "/api/watches",
        json={"url": "https://ebay.test/i/WA1", "target_price": 100},
    )
    watch_id = created.get_json()["id"]
    monkeypatch.setattr(
        "app.watches.make_fetcher", lambda *a, **k: _StubFetcher(5000)
    )
    assert client.post(f"/api/watches/{watch_id}/check").status_code == 200
    body = client.get(f"/api/watches/{watch_id}/alerts").get_json()
    assert len(body) == 1
    assert body[0]["watch_id"] == watch_id
    assert body[0]["new_price"] == 50.0


def test_watch_alerts_unknown_404(client):
    resp = client.get("/api/watches/999/alerts")
    assert resp.status_code == 404
    assert "error" in resp.get_json()
