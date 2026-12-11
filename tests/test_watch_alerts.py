"""GET /api/watches/<id>/alerts coverage (EXPERIMENT-31, filters in -74)."""

from __future__ import annotations

import pytest


class _StubFetcher:
    def __init__(self, price_cents: int):
        self.price_cents = price_cents

    def fetch(self, listing):
        return {"price_cents": self.price_cents, "status": "active", "ends_at": None}


def _seed_watch(client):
    created = client.post(
        "/api/watches",
        json={"url": "https://ebay.test/i/WA0", "target_price": 100},
    )
    return created.get_json()["id"]


def test_watch_alerts_empty(client):
    watch_id = _seed_watch(client)
    body = client.get(f"/api/watches/{watch_id}/alerts").get_json()
    assert body == {"alerts": [], "total": 0}


def test_watch_alerts_after_drop(client, monkeypatch):
    watch_id = _seed_watch(client)
    monkeypatch.setattr(
        "app.watches.make_fetcher", lambda *a, **k: _StubFetcher(5000)
    )
    assert client.post(f"/api/watches/{watch_id}/check").status_code == 200
    body = client.get(f"/api/watches/{watch_id}/alerts").get_json()
    assert body["total"] == 1
    assert len(body["alerts"]) == 1
    assert body["alerts"][0]["watch_id"] == watch_id
    assert body["alerts"][0]["new_price"] == 50.0


def test_watch_alerts_unknown_404(client):
    resp = client.get("/api/watches/999/alerts")
    assert resp.status_code == 404
    assert "error" in resp.get_json()


def _seed_two_alerts(client, conn, timestamps):
    """Create a watch and trigger two price-drop alerts (5000 then 4000 cents).

    ``timestamps`` (ISO strings, oldest first) are injected into the two
    ``watch_alert`` rows so time-bound filters can assert on them even when
    the frozen clock gives both rows the same ``created_at``.
    """
    watch_id = _seed_watch(client)
    for price_cents in (5000, 4000):
        monkeypatch = pytest.MonkeyPatch()
        monkeypatch.setattr(
            "app.watches.make_fetcher",
            lambda *a, **k: _StubFetcher(price_cents),
        )
        assert client.post(f"/api/watches/{watch_id}/check").status_code == 200
        monkeypatch.undo()
    rows = conn.execute(
        "SELECT id FROM watch_alert WHERE watch_id = ? ORDER BY id", (watch_id,)
    ).fetchall()
    oldest_id, newest_id = rows[0]["id"], rows[1]["id"]
    conn.execute(
        "UPDATE watch_alert SET created_at = ? WHERE id = ?",
        (timestamps[0], oldest_id),
    )
    conn.execute(
        "UPDATE watch_alert SET created_at = ? WHERE id = ?",
        (timestamps[1], newest_id),
    )
    conn.commit()
    return watch_id


def test_watch_alerts_include_dismissed(client, monkeypatch):
    watch_id = _seed_watch(client)
    monkeypatch.setattr(
        "app.watches.make_fetcher", lambda *a, **k: _StubFetcher(5000)
    )
    assert client.post(f"/api/watches/{watch_id}/check").status_code == 200
    alert_id = client.get(
        f"/api/watches/{watch_id}/alerts"
    ).get_json()["alerts"][0]["id"]
    assert client.delete(f"/api/alerts/{alert_id}").status_code == 200
    default = client.get(f"/api/watches/{watch_id}/alerts").get_json()
    assert default["total"] == 0
    assert default["alerts"] == []
    included = client.get(
        f"/api/watches/{watch_id}/alerts?include_dismissed=true"
    ).get_json()
    assert included["total"] == 1
    match = [a for a in included["alerts"] if a["id"] == alert_id]
    assert match and match[0]["dismissed"] is True


def test_watch_alerts_include_dismissed_invalid_400(client):
    watch_id = _seed_watch(client)
    r = client.get(f"/api/watches/{watch_id}/alerts?include_dismissed=maybe")
    assert r.status_code == 400
    assert "errors" in r.get_json()


def test_watch_alerts_since_until(client, conn):
    watch_id = _seed_two_alerts(
        client, conn, ["2026-01-01T00:00:00Z", "2026-01-02T00:00:00Z"]
    )
    alerts = client.get(
        f"/api/watches/{watch_id}/alerts"
    ).get_json()["alerts"]
    newest, oldest = alerts[0], alerts[1]
    # since = oldest's created_at includes both rows (bounds are inclusive).
    body = client.get(
        f"/api/watches/{watch_id}/alerts?since={oldest['created_at']}"
    ).get_json()
    assert body["total"] == 2
    # until = oldest's created_at includes only the oldest row.
    body = client.get(
        f"/api/watches/{watch_id}/alerts?until={oldest['created_at']}"
    ).get_json()
    assert body["total"] == 1
    assert body["alerts"][0]["id"] == oldest["id"]
    r = client.get(f"/api/watches/{watch_id}/alerts?since=not-a-date")
    assert r.status_code == 400
    assert "errors" in r.get_json()


def test_watch_alerts_sort_and_order(client, conn):
    watch_id = _seed_two_alerts(
        client, conn, ["2026-01-01T00:00:00Z", "2026-01-02T00:00:00Z"]
    )
    alerts = client.get(
        f"/api/watches/{watch_id}/alerts?sort=price&order=asc"
    ).get_json()["alerts"]
    assert len(alerts) == 2
    assert [a["new_price"] for a in alerts] == [40.0, 50.0]
    default = client.get(
        f"/api/watches/{watch_id}/alerts"
    ).get_json()["alerts"]
    # Default order is created_at desc: the second (newer) alert first.
    assert [a["new_price"] for a in default] == [40, 50]
    r = client.get(f"/api/watches/{watch_id}/alerts?sort=nope")
    assert r.status_code == 400
    assert "errors" in r.get_json()


def test_watch_alerts_pagination(client, conn):
    watch_id = _seed_two_alerts(
        client, conn, ["2026-01-01T00:00:00Z", "2026-01-02T00:00:00Z"]
    )
    page = client.get(
        f"/api/watches/{watch_id}/alerts?limit=1&offset=1"
    ).get_json()
    assert page["total"] == 2
    assert len(page["alerts"]) == 1
    full = client.get(f"/api/watches/{watch_id}/alerts").get_json()["alerts"]
    assert page["alerts"][0]["id"] == full[1]["id"]
    r = client.get(f"/api/watches/{watch_id}/alerts?limit=0")
    assert r.status_code == 400
    assert "errors" in r.get_json()