"""DELETE /api/alerts/<id> dismisses a price-drop alert.

Restoring a dismissed alert is covered by tests/test_alert_restore.py; the
dismissed rows stay reachable through ``?include_dismissed=true`` and the
``GET /api/alerts/export.csv`` read-only export.

``export.csv`` reuses the ``GET /api/alerts`` filter parsing, so an invalid
filter (e.g. ``?sort=bogus``) is the same ``400`` with an ``errors`` list.

Webhook notification for newly created alerts is covered by
tests/test_notifier.py.
"""

from __future__ import annotations

def _seed_price_drop(client, monkeypatch):
    from tests.test_watches import _StubFetcher

    wid = client.post(
        "/api/watches",
        json={"url": "https://ebay.test/dismiss", "target_price": 100},
    ).get_json()["id"]
    monkeypatch.setattr(
        "app.watches.make_fetcher",
        lambda *a, **k: _StubFetcher(price_cents=5000),
    )
    assert client.post(f"/api/watches/{wid}/check").status_code == 200
    alerts = client.get("/api/alerts?type=price_drop").get_json()["alerts"]
    assert alerts
    return wid, alerts[0]["id"]

def test_delete_alert_success(client, monkeypatch):
    wid, aid = _seed_price_drop(client, monkeypatch)
    r = client.delete(f"/api/alerts/{aid}")
    assert r.status_code == 200
    body = r.get_json()
    assert body["id"] == aid
    assert body["dismissed_at"]

def test_delete_alert_missing_404(client):
    r = client.delete("/api/alerts/999999")
    assert r.status_code == 404
    assert r.get_json()["error"] == "alert 999999 not found"

def test_delete_alert_second_time_404(client, monkeypatch):
    _wid, aid = _seed_price_drop(client, monkeypatch)
    assert client.delete(f"/api/alerts/{aid}").status_code == 200
    r = client.delete(f"/api/alerts/{aid}")
    assert r.status_code == 404

def test_dismissed_hidden_from_lists(client, monkeypatch):
    wid, aid = _seed_price_drop(client, monkeypatch)
    assert client.delete(f"/api/alerts/{aid}").status_code == 200
    collection = client.get("/api/alerts?type=price_drop").get_json()["alerts"]
    assert all(a["id"] != aid for a in collection)
    per_watch = client.get(f"/api/watches/{wid}/alerts").get_json()["alerts"]
    assert all(a["id"] != aid for a in per_watch)

def test_patch_restores_dismissed_alert(client, monkeypatch):
    _wid, aid = _seed_price_drop(client, monkeypatch)
    assert client.delete(f"/api/alerts/{aid}").status_code == 200
    r = client.patch(f"/api/alerts/{aid}", json={"dismissed": False})
    assert r.status_code == 200
    body = r.get_json()
    assert body["id"] == aid
    assert body["dismissed"] is False

def test_export_csv_success(client, monkeypatch):
    _wid, aid = _seed_price_drop(client, monkeypatch)
    r = client.get("/api/alerts/export.csv?type=price_drop")
    assert r.status_code == 200
    assert r.headers["Content-Type"] == "text/csv; charset=utf-8"
    assert r.headers["Content-Disposition"] == 'attachment; filename="alerts.csv"'
    text = r.get_data(as_text=True)
    lines = text.strip().splitlines()
    assert lines[0] == "id,watch_id,old_price,new_price,dismissed,created_at"
    assert any(line.split(",")[0] == str(aid) for line in lines[1:])
    assert any(line.split(",")[4] == "false" for line in lines[1:])

def test_export_csv_empty_only_header(client, monkeypatch):
    _wid, aid = _seed_price_drop(client, monkeypatch)
    assert client.delete(f"/api/alerts/{aid}").status_code == 200
    r = client.get("/api/alerts/export.csv?type=price_drop")
    assert r.status_code == 200
    assert r.get_data(as_text=True).strip() == (
        "id,watch_id,old_price,new_price,dismissed,created_at"
    )

def test_export_csv_include_dismissed(client, monkeypatch):
    _wid, aid = _seed_price_drop(client, monkeypatch)
    assert client.delete(f"/api/alerts/{aid}").status_code == 200
    r = client.get("/api/alerts/export.csv?type=price_drop&include_dismissed=true")
    assert r.status_code == 200
    rows = [
        line.split(",")
        for line in r.get_data(as_text=True).strip().splitlines()[1:]
    ]
    assert any(row[0] == str(aid) and row[4] == "true" for row in rows)

def test_export_csv_invalid_filter_400(client):
    r = client.get("/api/alerts/export.csv?type=price_drop&sort=bogus")
    assert r.status_code == 400
    assert "errors" in r.get_json()

def test_export_csv_does_not_shadow_get_by_id(client, monkeypatch):
    _wid, aid = _seed_price_drop(client, monkeypatch)
    r = client.get(f"/api/alerts/{aid}?type=price_drop")
    assert r.status_code == 200
    assert r.get_json()["id"] == aid

def test_dismiss_does_not_notify(client, monkeypatch):
    """Only alert creation notifies; dismissing/restoring stays silent."""
    import urllib.request

    _wid, aid = _seed_price_drop(client, monkeypatch)
    calls = []
    monkeypatch.setattr(urllib.request, "urlopen", lambda *a, **k: calls.append(a))
    monkeypatch.setenv("BIDWATCH_WEBHOOK_URL", "https://hooks.test/alerts")
    assert client.delete(f"/api/alerts/{aid}").status_code == 200
    assert client.patch(f"/api/alerts/{aid}", json={"dismissed": False}).status_code == 200
    assert calls == []