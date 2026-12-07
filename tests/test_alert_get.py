"""GET /api/alerts/<id> single-alert read."""

from __future__ import annotations


def _seed_price_drop(client, monkeypatch):
    from tests.test_watches import _StubFetcher

    wid = client.post(
        "/api/watches",
        json={"url": "https://ebay.test/one", "target_price": 100},
    ).get_json()["id"]
    monkeypatch.setattr(
        "app.watches.make_fetcher",
        lambda *a, **k: _StubFetcher(price_cents=5000),
    )
    assert client.post(f"/api/watches/{wid}/check").status_code == 200
    alerts = client.get("/api/alerts?type=price_drop").get_json()["alerts"]
    assert alerts
    return alerts[0]["id"]


def test_get_alert_price_drop(client, monkeypatch):
    aid = _seed_price_drop(client, monkeypatch)
    r = client.get(f"/api/alerts/{aid}?type=price_drop")
    assert r.status_code == 200
    body = r.get_json()
    assert body["id"] == aid
    assert "new_price" in body


def test_get_alert_missing_404(client):
    r = client.get("/api/alerts/999999?type=price_drop")
    assert r.status_code == 404
    assert "error" in r.get_json()
