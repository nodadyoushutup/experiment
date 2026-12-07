"""GET /api/alerts?include_dismissed= (EXPERIMENT-48)."""

from __future__ import annotations


def _seed(client, monkeypatch):
    from tests.test_watches import _StubFetcher

    wid = client.post(
        "/api/watches",
        json={"url": "https://ebay.test/inc", "target_price": 100},
    ).get_json()["id"]
    monkeypatch.setattr(
        "app.watches.make_fetcher",
        lambda *a, **k: _StubFetcher(price_cents=5000),
    )
    assert client.post(f"/api/watches/{wid}/check").status_code == 200
    alerts = client.get("/api/alerts?type=price_drop").get_json()["alerts"]
    assert alerts
    return alerts[0]["id"]


def test_default_hides_dismissed(client, monkeypatch):
    aid = _seed(client, monkeypatch)
    assert client.delete(f"/api/alerts/{aid}").status_code == 200
    body = client.get("/api/alerts?type=price_drop").get_json()["alerts"]
    assert all(a["id"] != aid for a in body)


def test_include_dismissed_true_shows_row(client, monkeypatch):
    aid = _seed(client, monkeypatch)
    assert client.delete(f"/api/alerts/{aid}").status_code == 200
    body = client.get(
        "/api/alerts?type=price_drop&include_dismissed=true"
    ).get_json()["alerts"]
    match = [a for a in body if a["id"] == aid]
    assert match and match[0]["dismissed_at"] and match[0]["dismissed"] is True


def test_include_dismissed_invalid_400(client):
    r = client.get("/api/alerts?type=price_drop&include_dismissed=maybe")
    assert r.status_code == 400
    assert "errors" in r.get_json()


def test_restore_via_patch_puts_row_back_in_default_listing(client, monkeypatch):
    aid = _seed(client, monkeypatch)
    assert client.delete(f"/api/alerts/{aid}").status_code == 200
    hidden = client.get("/api/alerts?type=price_drop").get_json()["alerts"]
    assert all(a["id"] != aid for a in hidden)

    restored = client.patch(f"/api/alerts/{aid}", json={"dismissed": False})
    assert restored.status_code == 200
    assert restored.get_json()["dismissed"] is False

    visible = client.get("/api/alerts?type=price_drop").get_json()["alerts"]
    shown = [a for a in visible if a["id"] == aid]
    assert shown and shown[0]["dismissed_at"] is None


def test_bulk_restore_puts_row_back_in_default_listing(client, monkeypatch):
    aid = _seed(client, monkeypatch)
    assert client.delete(f"/api/alerts/{aid}").status_code == 200

    restored = client.post("/api/alerts/restore", json={"ids": [aid]})
    assert restored.status_code == 200
    body = restored.get_json()
    assert body["restored"] == 1
    assert aid in body["ids"]

    visible = client.get("/api/alerts?type=price_drop").get_json()["alerts"]
    shown = [a for a in visible if a["id"] == aid]
    assert shown and shown[0]["dismissed_at"] is None
