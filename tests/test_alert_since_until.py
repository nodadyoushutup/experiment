"""GET /api/alerts?since=&until= timestamp window filters."""

from __future__ import annotations


def _seed_price_drop(client, monkeypatch, n: int = 1):
    from tests.test_watches import _StubFetcher

    for i in range(n):
        wid = client.post(
            "/api/watches",
            json={"url": f"https://ebay.test/t{i}", "target_price": 100},
        ).get_json()["id"]
        monkeypatch.setattr(
            "app.watches.make_fetcher",
            lambda *a, **k: _StubFetcher(price_cents=4000),
        )
        assert client.post(f"/api/watches/{wid}/check").status_code == 200


def test_alerts_since_filters(client, monkeypatch):
    _seed_price_drop(client, monkeypatch, 1)
    body = client.get("/api/alerts?type=price_drop").get_json()
    assert body["total"] >= 1
    empty = client.get("/api/alerts?type=price_drop&since=2099-01-01T00:00:00Z").get_json()
    assert empty["total"] == 0
    full = client.get("/api/alerts?type=price_drop&since=2000-01-01T00:00:00Z").get_json()
    assert full["total"] >= 1


def test_alerts_invalid_since_400(client):
    r = client.get("/api/alerts?type=price_drop&since=not-a-date")
    assert r.status_code == 400
    assert "errors" in r.get_json()
