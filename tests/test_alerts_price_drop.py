"""GET /api/alerts?type=price_drop coverage (EXPERIMENT-27)."""

from __future__ import annotations


class _StubFetcher:
    def __init__(self, price_cents: int):
        self.price_cents = price_cents

    def fetch(self, listing):
        return {"price_cents": self.price_cents, "status": "active", "ends_at": None}


def test_price_drop_empty(client):
    assert client.get("/api/alerts?type=price_drop").get_json() == {"alerts": [], "total": 0}


def test_price_drop_after_check(client, monkeypatch):
    created = client.post(
        "/api/watches",
        json={"url": "https://ebay.test/i/PD1", "target_price": 100},
    )
    assert created.status_code == 201
    watch_id = created.get_json()["id"]
    monkeypatch.setattr(
        "app.watches.make_fetcher", lambda *a, **k: _StubFetcher(price_cents=5000)
    )
    assert client.post(f"/api/watches/{watch_id}/check").status_code == 200

    payload = client.get("/api/alerts?type=price_drop").get_json()
    assert payload["total"] == 1
    body = payload["alerts"]
    assert len(body) == 1
    assert body[0]["watch_id"] == watch_id
    assert body[0]["old_price"] == 100
    assert body[0]["new_price"] == 50.0
    assert "id" in body[0] and "created_at" in body[0]


def test_unknown_alert_type_empty(client):
    assert client.get("/api/alerts?type=nope").get_json() == {"alerts": [], "total": 0}
