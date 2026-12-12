"""Tests for GET /api/alerts/summary (read-only alert counts)."""

from __future__ import annotations


def _seed_price_drop(client, monkeypatch, n: int = 1) -> list[int]:
    from tests.test_watches import _StubFetcher

    wids = []
    for i in range(n):
        wid = client.post(
            "/api/watches",
            json={"url": f"https://ebay.test/sum{i}", "target_price": 100},
        ).get_json()["id"]
        monkeypatch.setattr(
            "app.watches.make_fetcher",
            lambda *a, **k: _StubFetcher(price_cents=4000),
        )
        assert client.post(f"/api/watches/{wid}/check").status_code == 200
        wids.append(wid)
    return wids


def _summary(client, query: str = ""):
    return client.get(f"/api/alerts/summary{query}")


def test_summary_empty_defaults_to_ending_soon_zeros(client):
    r = _summary(client)
    assert r.status_code == 200
    assert r.get_json() == {
        "total": 0,
        "active": 0,
        "dismissed": 0,
        "by_type": {"ending_soon": 0},
    }


def test_summary_price_drop_totals(client, monkeypatch):
    _seed_price_drop(client, monkeypatch, 2)
    body = _summary(client, "?type=price_drop").get_json()
    assert body["total"] == 2
    assert body["active"] == 2
    assert body["dismissed"] == 0
    assert body["by_type"] == {"price_drop": 2}


def test_summary_active_dismissed_split(client, monkeypatch):
    _seed_price_drop(client, monkeypatch, 2)
    alerts = client.get("/api/alerts?type=price_drop").get_json()["alerts"]
    assert client.delete(f"/api/alerts/{alerts[0]['id']}").status_code == 200
    body = _summary(client, "?type=price_drop").get_json()
    assert body["total"] == 2
    assert body["active"] == 1
    assert body["dismissed"] == 1


def test_summary_watch_id_filter(client, monkeypatch):
    wids = _seed_price_drop(client, monkeypatch, 2)
    body = _summary(client, f"?type=price_drop&watch_id={wids[0]}").get_json()
    assert body["total"] == 1
    assert _summary(client, "?type=price_drop&watch_id=999999").get_json()["total"] == 0


def test_summary_since_until_filter(client, monkeypatch):
    _seed_price_drop(client, monkeypatch, 1)
    assert _summary(client, "?type=price_drop&since=2099-01-01T00:00:00Z").get_json()["total"] == 0
    assert _summary(client, "?type=price_drop&since=2000-01-01T00:00:00Z").get_json()["total"] == 1
    assert _summary(client, "?type=price_drop&until=2000-01-01T00:00:00Z").get_json()["total"] == 0


def test_summary_unknown_type_zeros(client):
    r = _summary(client, "?type=bogus")
    assert r.status_code == 200
    assert r.get_json() == {"total": 0, "active": 0, "dismissed": 0, "by_type": {}}


def test_summary_invalid_timestamp_400(client):
    r = _summary(client, "?since=not-a-date")
    assert r.status_code == 400
    assert r.get_json() == {"errors": ["since must be an ISO-8601 timestamp"]}


def test_summary_invalid_watch_id_400(client):
    r = _summary(client, "?watch_id=abc")
    assert r.status_code == 400
    assert "errors" in r.get_json()


def test_summary_include_dismissed_counts_dismissed_rows(client, monkeypatch):
    _seed_price_drop(client, monkeypatch, 2)
    alerts = client.get("/api/alerts?type=price_drop").get_json()["alerts"]
    assert client.delete(f"/api/alerts/{alerts[0]['id']}").status_code == 200
    # Default: total counts every matching row, dismissed split included.
    default = _summary(client, "?type=price_drop").get_json()
    assert default["total"] == 2
    assert default["active"] == 1
    assert default["dismissed"] == 1
    # include_dismissed: same counts; the flag only validates the param.
    body = _summary(client, "?type=price_drop&include_dismissed=true").get_json()
    assert body["total"] == 2
    assert body["active"] == 1
    assert body["dismissed"] == 1
    assert body["by_type"] == {"price_drop": 2}


def test_summary_include_dismissed_invalid_400(client):
    r = _summary(client, "?include_dismissed=maybe")
    assert r.status_code == 400
    assert "errors" in r.get_json()


def test_summary_ending_soon_watch_id_filter(client):
    ids = []
    for i in range(2):
        ids.append(
            client.post(
                "/api/watches",
                json={"url": f"https://ebay.test/es{i}", "target_price": 100},
            ).get_json()["id"]
        )
    conn = client.application.db_conn
    conn.execute(
        "UPDATE watch SET ending_soon_notified_at = ? WHERE id = ?",
        ("2026-01-01T00:00:00+00:00", ids[0]),
    )
    conn.commit()
    assert _summary(client, "?type=ending_soon").get_json()["total"] == 1
    r = _summary(client, f"?type=ending_soon&watch_id={ids[0]}")
    assert r.status_code == 200
    assert r.get_json()["total"] == 1
    r = _summary(client, f"?type=ending_soon&watch_id={ids[1]}")
    assert r.status_code == 200
    assert r.get_json()["total"] == 0


def test_summary_type_is_case_insensitive(client, monkeypatch):
    _seed_price_drop(client, monkeypatch, 2)
    upper = _summary(client, "?type=PRICE_DROP")
    assert upper.status_code == 200
    assert upper.get_json() == _summary(client, "?type=price_drop").get_json()
    assert upper.get_json()["total"] == 2


def test_summary_blank_watch_id_is_400(client):
    r = _summary(client, "?watch_id=")
    assert r.status_code == 400
    assert "errors" in r.get_json()
