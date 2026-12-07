"""GET /api/alerts?type=price_drop&watch_id= restricts rows to one watch."""

from __future__ import annotations


def _seed_price_drop(client, monkeypatch, url: str) -> int:
    """Create *url* watch, force a drop, and return the watch id."""
    from tests.test_watches import _StubFetcher

    wid = client.post(
        "/api/watches", json={"url": url, "target_price": 100}
    ).get_json()["id"]
    monkeypatch.setattr(
        "app.watches.make_fetcher",
        lambda *a, **k: _StubFetcher(price_cents=4000),
    )
    assert client.post(f"/api/watches/{wid}/check").status_code == 200
    return wid


def test_watch_id_filters_price_drop_alerts(client, monkeypatch):
    keep = _seed_price_drop(client, monkeypatch, "https://ebay.test/keep")
    other = _seed_price_drop(client, monkeypatch, "https://ebay.test/other")

    body = client.get(
        f"/api/alerts?type=price_drop&watch_id={keep}"
    ).get_json()

    assert body["total"] == 1
    assert [row["watch_id"] for row in body["alerts"]] == [keep]
    assert other != keep


def test_watch_id_invalid_400(client):
    r = client.get("/api/alerts?type=price_drop&watch_id=abc")

    assert r.status_code == 400
    assert "errors" in r.get_json()


def test_watch_id_omitted_unchanged(client, monkeypatch):
    first = _seed_price_drop(client, monkeypatch, "https://ebay.test/first")
    second = _seed_price_drop(client, monkeypatch, "https://ebay.test/second")

    body = client.get("/api/alerts?type=price_drop").get_json()

    assert body["total"] == 2
    assert {row["watch_id"] for row in body["alerts"]} == {first, second}