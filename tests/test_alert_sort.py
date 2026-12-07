"""GET /api/alerts?sort=&order= for price_drop alerts."""

from __future__ import annotations


def _seed_price_drops(client, monkeypatch, prices_cents: list[int]):
    from tests.test_watches import _StubFetcher

    ids = []
    for i, cents in enumerate(prices_cents):
        wid = client.post(
            "/api/watches",
            json={"url": f"https://ebay.test/s{i}", "target_price": 100},
        ).get_json()["id"]
        ids.append(wid)
        monkeypatch.setattr(
            "app.watches.make_fetcher",
            lambda *a, cents=cents, **k: _StubFetcher(price_cents=cents),
        )
        assert client.post(f"/api/watches/{wid}/check").status_code == 200
    return ids


def test_alerts_sort_price_asc(client, monkeypatch):
    _seed_price_drops(client, monkeypatch, [9000, 3000, 6000])
    body = client.get("/api/alerts?type=price_drop&sort=price&order=asc").get_json()
    prices = [a["new_price"] for a in body["alerts"]]
    assert prices == sorted(prices)


def test_alerts_invalid_sort_400(client):
    r = client.get("/api/alerts?type=price_drop&sort=nope")
    assert r.status_code == 400
    assert "errors" in r.get_json()


def test_alerts_sort_composes_with_limit(client, monkeypatch):
    _seed_price_drops(client, monkeypatch, [9000, 3000, 6000])
    body = client.get(
        "/api/alerts?type=price_drop&sort=price&order=asc&limit=2"
    ).get_json()
    assert body["total"] == 3
    assert len(body["alerts"]) == 2
    assert body["alerts"][0]["new_price"] <= body["alerts"][1]["new_price"]
