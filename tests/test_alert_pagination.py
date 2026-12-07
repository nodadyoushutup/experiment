"""GET /api/alerts limit/offset pagination + total."""

from __future__ import annotations


def _seed_price_drops(client, monkeypatch, n: int):
    from tests.test_watches import _StubFetcher

    ids = []
    for i in range(n):
        wid = client.post(
            "/api/watches",
            json={"url": f"https://ebay.test/a{i}", "target_price": 100},
        ).get_json()["id"]
        ids.append(wid)
        monkeypatch.setattr(
            "app.watches.make_fetcher",
            lambda *a, **k: _StubFetcher(price_cents=5000),
        )
        assert client.post(f"/api/watches/{wid}/check").status_code == 200
    return ids


def test_alerts_limit_and_total(client, monkeypatch):
    _seed_price_drops(client, monkeypatch, 5)
    body = client.get("/api/alerts?type=price_drop&limit=2&offset=0").get_json()
    assert body["total"] == 5
    assert len(body["alerts"]) == 2


def test_alerts_offset_last_page(client, monkeypatch):
    _seed_price_drops(client, monkeypatch, 5)
    body = client.get("/api/alerts?type=price_drop&limit=2&offset=4").get_json()
    assert body["total"] == 5
    assert len(body["alerts"]) == 1


def test_alerts_invalid_limit_400(client):
    r = client.get("/api/alerts?type=price_drop&limit=abc")
    assert r.status_code == 400
    assert "errors" in r.get_json()


def test_alerts_type_composes(client, monkeypatch):
    _seed_price_drops(client, monkeypatch, 3)
    body = client.get("/api/alerts?type=price_drop&limit=1&offset=0").get_json()
    assert body["total"] == 3
    assert len(body["alerts"]) == 1
