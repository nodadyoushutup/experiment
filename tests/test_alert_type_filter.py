"""GET /api/alerts?type= dispatch (ending_soon vs price_drop vs unknown)."""

from __future__ import annotations


def _seed_price_drop(client, monkeypatch, url="https://ebay.test/td"):
    from tests.test_watches import _StubFetcher

    wid = client.post(
        "/api/watches", json={"url": url, "target_price": 100}
    ).get_json()["id"]
    monkeypatch.setattr(
        "app.watches.make_fetcher",
        lambda *a, **k: _StubFetcher(price_cents=5000),
    )
    assert client.post(f"/api/watches/{wid}/check").status_code == 200
    return wid


def test_type_price_drop_returns_only_price_drop(client, monkeypatch):
    wid = _seed_price_drop(client, monkeypatch)
    body = client.get("/api/alerts?type=price_drop").get_json()
    assert body["total"] == len(body["alerts"]) == 1
    assert body["alerts"][0]["watch_id"] == wid


def test_type_ending_soon_returns_only_ending_soon(client, conn, monkeypatch):
    price_wid = _seed_price_drop(client, monkeypatch)
    soon_wid = client.post(
        "/api/watches", json={"url": "https://ebay.test/soon", "target_price": 100}
    ).get_json()["id"]
    conn.execute(
        "UPDATE watch SET ending_soon_notified_at = ? WHERE id = ?",
        ("2024-01-01T00:00:00", soon_wid),
    )
    conn.commit()
    r = client.get("/api/alerts?type=ending_soon")
    assert r.status_code == 200
    body = r.get_json()
    assert body["total"] == len(body["alerts"]) == 1
    assert body["alerts"][0]["watch_id"] == soon_wid
    assert price_wid != soon_wid


def test_unknown_type_returns_empty_200(client, monkeypatch):
    _seed_price_drop(client, monkeypatch)
    r = client.get("/api/alerts?type=bogus")
    assert r.status_code == 200
    assert r.get_json() == {"alerts": [], "total": 0}


def test_watch_id_combines_with_include_dismissed(client, monkeypatch):
    wid = _seed_price_drop(client, monkeypatch)
    aid = client.get("/api/alerts?type=price_drop").get_json()["alerts"][0]["id"]
    assert client.delete(f"/api/alerts/{aid}").status_code == 200
    hidden = client.get(
        f"/api/alerts?type=price_drop&watch_id={wid}"
    ).get_json()
    assert hidden["alerts"] == [] and hidden["total"] == 0
    shown = client.get(
        f"/api/alerts?type=price_drop&watch_id={wid}&include_dismissed=true"
    ).get_json()
    assert shown["total"] == 1
    assert [a["id"] for a in shown["alerts"]] == [aid]
    assert shown["alerts"][0]["dismissed"] is True
    other = client.get("/api/alerts?type=price_drop&watch_id=9999").get_json()
    assert other["alerts"] == [] and other["total"] == 0
