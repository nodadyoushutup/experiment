"""Tests for POST /api/alerts/dismiss (bulk dismiss) and alert listing behavior.

Covers the bulk-dismiss route added to the alerts blueprint in app/watches.py:
multi-id dismissal, idempotent re-posts, 400 validation failures, and the
``dismissed_at`` round-trip through ``GET /api/alerts`` (default excludes
dismissed rows; ``include_dismissed=true`` shows their ``dismissed_at``).
"""

from __future__ import annotations


def _StubFetcher(price_cents):
    from tests.test_watches import _StubFetcher as Stub

    return Stub(price_cents=price_cents)


def _seed(client, monkeypatch, n=1, price_cents=5000):
    """Create *n* alerts via the watch-check path; return their ids oldest first."""
    from tests.test_watches import _StubFetcher

    monkeypatch.setattr(
        "app.watches.make_fetcher",
        lambda *a, **k: _StubFetcher(price_cents=price_cents),
    )
    for i in range(n):
        wid = client.post(
            "/api/watches",
            json={"url": f"https://ebay.test/bulk-{i}", "target_price": 100},
        ).get_json()["id"]
        assert client.post(f"/api/watches/{wid}/check").status_code == 200
    alerts = client.get("/api/alerts?type=price_drop").get_json()["alerts"]
    assert len(alerts) == n
    return [a["id"] for a in alerts]


def test_bulk_dismiss_multiple_ids(client, monkeypatch):
    ids = _seed(client, monkeypatch, n=3)
    r = client.post("/api/alerts/dismiss", json={"ids": ids})
    assert r.status_code == 200
    body = r.get_json()
    assert body["dismissed"] == 3
    assert sorted(body["ids"]) == sorted(ids)
    assert body["missing"] == []

    listed = client.get("/api/alerts?type=price_drop").get_json()["alerts"]
    assert all(a["id"] not in ids for a in listed)


def test_bulk_dismiss_reports_missing_ids(client, monkeypatch):
    (aid,) = _seed(client, monkeypatch, n=1)
    r = client.post("/api/alerts/dismiss", json={"ids": [aid, 99999]})
    assert r.status_code == 200
    body = r.get_json()
    assert body["dismissed"] == 1
    assert body["ids"] == [aid]
    assert body["missing"] == [99999]


def test_bulk_dismiss_is_idempotent(client, monkeypatch):
    ids = _seed(client, monkeypatch, n=2)
    first = client.post("/api/alerts/dismiss", json={"ids": ids}).get_json()
    assert first["dismissed"] == 2
    second = client.post("/api/alerts/dismiss", json={"ids": ids})
    assert second.status_code == 200
    body = second.get_json()
    # ``missing`` keeps request order (duplicates removed), not sorted order.
    assert body == {"dismissed": 0, "ids": [], "missing": ids}


def test_bulk_dismiss_collapses_duplicate_ids(client, monkeypatch):
    (aid,) = _seed(client, monkeypatch, n=1)
    body = client.post("/api/alerts/dismiss", json={"ids": [aid, aid]}).get_json()
    assert body["dismissed"] == 1
    assert body["ids"] == [aid]


def test_bulk_dismiss_non_json_400(client):
    r = client.post(
        "/api/alerts/dismiss", data="not json", content_type="application/json"
    )
    assert r.status_code == 400
    assert "errors" in r.get_json()


def test_bulk_dismiss_missing_ids_key_400(client):
    r = client.post("/api/alerts/dismiss", json={"id": [1]})
    assert r.status_code == 400
    assert "errors" in r.get_json()


def test_bulk_dismiss_empty_ids_400(client):
    r = client.post("/api/alerts/dismiss", json={"ids": []})
    assert r.status_code == 400
    assert "errors" in r.get_json()


def test_bulk_dismiss_non_list_ids_400(client):
    r = client.post("/api/alerts/dismiss", json={"ids": 7})
    assert r.status_code == 400
    assert "errors" in r.get_json()


def test_bulk_dismiss_non_integer_ids_400(client):
    for bad in (["1"], [1.5], [True], [None]):
        r = client.post("/api/alerts/dismiss", json={"ids": bad})
        assert r.status_code == 400, bad
        assert "errors" in r.get_json()


def test_dismissed_alert_hidden_by_default_shown_with_include_dismissed(client, monkeypatch):
    (aid,) = _seed(client, monkeypatch, n=1)
    assert client.post("/api/alerts/dismiss", json={"ids": [aid]}).status_code == 200

    default = client.get("/api/alerts?type=price_drop").get_json()["alerts"]
    assert all(a["id"] != aid for a in default)

    included = client.get(
        "/api/alerts?type=price_drop&include_dismissed=true"
    ).get_json()["alerts"]
    match = [a for a in included if a["id"] == aid]
    assert match and match[0]["dismissed_at"] and match[0]["dismissed"] is True

