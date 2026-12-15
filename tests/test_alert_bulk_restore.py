"""Tests for the bulk alert restore endpoint (``POST /api/alerts/restore``)."""

from __future__ import annotations


class _StubFetcher:
    """Minimal stand-in for the sweep fetcher: returns a fixed price."""

    def __init__(self, price_cents):
        self.price_cents = price_cents

    def fetch(self, listing):
        return {"price_cents": self.price_cents}


def _seed(client, monkeypatch):
    """Create a watch, fire a price-drop alert, return the alert id.

    The fetch is stubbed *below* the watch's target so ``POST
    /api/watches/<id>/check`` records a real price-drop alert; the alert id is
    read back from ``GET /api/alerts?type=price_drop``.
    """
    created = client.post(
        "/api/watches",
        json={"url": "https://ebay.test/bulk", "target_price": 100},
    )
    assert created.status_code == 201
    wid = created.get_json()["id"]

    monkeypatch.setattr(
        "app.watches.make_fetcher",
        lambda *a, **k: _StubFetcher(price_cents=5000),
    )
    assert client.post(f"/api/watches/{wid}/check").status_code == 200

    alerts = client.get("/api/alerts?type=price_drop").get_json()["alerts"]
    assert alerts
    return alerts[0]["id"]


def test_restore_makes_alert_visible_again(client, monkeypatch):
    aid = _seed(client, monkeypatch)
    assert client.delete(f"/api/alerts/{aid}").status_code == 200
    hidden = client.get("/api/alerts?type=price_drop").get_json()["alerts"]
    assert all(a["id"] != aid for a in hidden)

    r = client.post("/api/alerts/restore", json={"ids": [aid]})
    assert r.status_code == 200
    body = r.get_json()
    assert body["restored"] == 1
    assert body["ids"] == [aid]
    assert body["missing"] == []

    visible = client.get("/api/alerts?type=price_drop").get_json()["alerts"]
    shown = [a for a in visible if a["id"] == aid]
    assert shown and shown[0]["dismissed_at"] is None


def test_restore_dedupes_ids_preserving_first_seen_order(client, monkeypatch):
    aid = _seed(client, monkeypatch)
    assert client.delete(f"/api/alerts/{aid}").status_code == 200

    r = client.post("/api/alerts/restore", json={"ids": [aid, aid, aid]})
    assert r.status_code == 200
    body = r.get_json()
    assert body["restored"] == 1
    assert body["ids"] == [aid]
    assert body["missing"] == []


def test_already_active_id_reported_in_missing(client, monkeypatch):
    aid = _seed(client, monkeypatch)
    r = client.post("/api/alerts/restore", json={"ids": [aid, 999999]})
    assert r.status_code == 200
    body = r.get_json()
    assert body["restored"] == 0
    assert body["missing"] == [aid, 999999]


def test_invalid_body_returns_400_with_errors(client):
    for payload in ({}, {"ids": []}, {"ids": "nope"}, {"ids": [1, "x"]}):
        r = client.post("/api/alerts/restore", json=payload)
        assert r.status_code == 400
        assert isinstance(r.get_json().get("errors"), list)

    raw = client.post(
        "/api/alerts/restore",
        data="not json",
        content_type="application/json",
    )
    assert raw.status_code == 400
    assert isinstance(raw.get_json().get("errors"), list)


def test_bare_list_body_restores_alert(client, monkeypatch):
    aid = _seed(client, monkeypatch)
    assert client.delete(f"/api/alerts/{aid}").status_code == 200

    r = client.post("/api/alerts/restore", json=[aid])
    assert r.status_code == 200
    body = r.get_json()
    assert body["restored"] == 1
    assert body["ids"] == [aid]
    assert body["missing"] == []

    visible = client.get("/api/alerts?type=price_drop").get_json()["alerts"]
    shown = [a for a in visible if a["id"] == aid]
    assert shown and shown[0]["dismissed_at"] is None


def test_bare_list_and_object_body_are_equivalent(client, monkeypatch):
    aid = _seed(client, monkeypatch)
    assert client.delete(f"/api/alerts/{aid}").status_code == 200

    bare = client.post("/api/alerts/restore", json=[aid])
    # Dismiss it again so the object form sees the same starting state.
    assert client.delete(f"/api/alerts/{aid}").status_code == 200
    wrapped = client.post("/api/alerts/restore", json={"ids": [aid]})

    assert bare.status_code == wrapped.status_code == 200
    assert bare.get_json() == wrapped.get_json()


def test_bare_list_dedupes_ids_preserving_first_seen_order(client, monkeypatch):
    aid = _seed(client, monkeypatch)
    assert client.delete(f"/api/alerts/{aid}").status_code == 200

    r = client.post("/api/alerts/restore", json=[aid, aid, aid])
    assert r.status_code == 200
    body = r.get_json()
    assert body["restored"] == 1
    assert body["ids"] == [aid]
    assert body["missing"] == []


def test_bare_list_restore_reflected_by_watch_scoped_read_back(client, monkeypatch):
    aid = _seed(client, monkeypatch)
    loaded = client.get(f"/api/alerts/{aid}?type=price_drop").get_json()
    watch_id = loaded["watch_id"]

    assert client.delete(f"/api/alerts/{aid}").status_code == 200
    r = client.post("/api/alerts/restore", json=[aid])
    assert r.status_code == 200

    listed = client.get(
        f"/api/alerts?type=price_drop&watch_id={watch_id}"
    ).get_json()["alerts"]
    shown = [a for a in listed if a["id"] == aid]
    assert shown and shown[0]["dismissed_at"] is None


def test_bare_list_invalid_bodies_are_400_not_500(client):
    for payload in (5, [1, "x"], []):
        r = client.post("/api/alerts/restore", json=payload)
        assert r.status_code == 400, payload
        assert r.get_json()["errors"]

    raw = client.post(
        "/api/alerts/restore",
        data='"not json"',
        content_type="application/json",
    )
    assert raw.status_code == 400
    assert raw.get_json()["errors"]


def test_bare_list_id_outside_integer_range_400(client):
    r = client.post("/api/alerts/restore", json=[2**63])
    assert r.status_code == 400
    assert r.get_json()["errors"]
