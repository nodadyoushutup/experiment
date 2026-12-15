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


def test_get_alert_type_is_case_insensitive(client, monkeypatch):
    aid = _seed_price_drop(client, monkeypatch)
    expected = client.get(f"/api/alerts/{aid}?type=price_drop").get_json()
    for value in ("PRICE_DROP", "Price_Drop"):
        r = client.get(f"/api/alerts/{aid}?type={value}")
        assert r.status_code == 200
        body = r.get_json()
        assert body["id"] == aid
        assert body == expected


def test_get_alert_unknown_mixed_case_type_404(client):
    r = client.get("/api/alerts/999999?type=BOGUS")
    assert r.status_code == 404
    assert "error" in r.get_json()


def test_get_alert_missing_404(client):
    r = client.get("/api/alerts/999999?type=price_drop")
    assert r.status_code == 404
    assert "error" in r.get_json()


def _seed_ending_soon(client, conn, fired_at="2025-06-15T12:00:00Z"):
    """One watch stamped as a fired ending-soon alert at *fired_at* (UTC)."""
    wid = client.post(
        "/api/watches",
        json={"url": "https://ebay.test/ending-soon/get", "target_price": 100},
    ).get_json()["id"]
    conn.execute(
        "UPDATE watch SET ending_soon_notified_at = ? WHERE id = ?", (fired_at, wid)
    )
    conn.commit()
    return wid


def test_get_alert_unknown_type_on_ending_soon_id_404(client, conn):
    """An unknown ``type`` is "no such alert" even when the id has a row.

    Before the fix ``get_alert`` fell through to the ending-soon ``watch``
    query for every non-``price_drop`` type, so an unknown value returned the
    real ending-soon payload (200) instead of 404.
    """
    wid = _seed_ending_soon(client, conn)
    # The fall-through the fix removes: with no ``type`` the row still reads.
    assert client.get(f"/api/alerts/{wid}").status_code == 200
    for value in ("bogus", "BOGUS", "Bogus"):
        r = client.get(f"/api/alerts/{wid}?type={value}")
        assert r.status_code == 404
        assert r.get_json() == {"error": "alert not found"}


def test_get_alert_ending_soon_type_200(client, conn):
    wid = _seed_ending_soon(client, conn)
    r = client.get(f"/api/alerts/{wid}?type=ending_soon")
    assert r.status_code == 200
    body = r.get_json()
    assert body["watch_id"] == wid
    assert body["fired_at"] == "2025-06-15T12:00:00Z"


def test_get_alert_unknown_type_on_price_drop_id_404(client, monkeypatch):
    aid = _seed_price_drop(client, monkeypatch)
    r = client.get(f"/api/alerts/{aid}?type=bogus")
    assert r.status_code == 404
    assert r.get_json() == {"error": "alert not found"}
