"""Ending-soon trigger + GET /api/alerts (EXPERIMENT-20)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from app.alerts import should_fire_ending_soon


STAMP = "%Y-%m-%dT%H:%M:%SZ"
NOW = datetime(2025, 6, 1, 12, 0, 0, tzinfo=timezone.utc)


class _StubFetcher:
    def __init__(self, *, price_cents: int | None, ends_at: str | None):
        self.price_cents = price_cents
        self.ends_at = ends_at
        self.calls = []

    def fetch(self, listing):
        self.calls.append(listing)
        return {
            "price_cents": self.price_cents,
            "status": "active",
            "ends_at": self.ends_at,
        }


def _create(client, url="https://ebay.test/i/SOON1", target=100, **extra):
    return client.post("/api/watches", json={"url": url, "target_price": target, **extra})


def _stub(monkeypatch, *, price_cents, ends_at):
    stub = _StubFetcher(price_cents=price_cents, ends_at=ends_at)
    monkeypatch.setattr("app.watches.make_fetcher", lambda *a, **k: stub)
    return stub


def test_should_fire_ending_soon_boundary_inclusive():
    lead = 60
    at_boundary = NOW + timedelta(minutes=lead)
    past_boundary = NOW + timedelta(minutes=lead, seconds=1)
    assert should_fire_ending_soon(at_boundary.strftime(STAMP), NOW, lead) is True
    assert should_fire_ending_soon(past_boundary.strftime(STAMP), NOW, lead) is False
    assert should_fire_ending_soon(None, NOW, lead) is False
    assert should_fire_ending_soon((NOW - timedelta(seconds=1)).strftime(STAMP), NOW, lead) is False


def test_check_watches_fires_once_and_dedupes(client, conn, monkeypatch, app):
    created = _create(client)
    assert created.status_code == 201
    watch_id = created.get_json()["id"]
    ends = (NOW + timedelta(minutes=30)).strftime(STAMP)
    _stub(monkeypatch, price_cents=15000, ends_at=ends)
    app.now_fn = lambda: NOW

    first = client.post("/api/watches/check")
    assert first.status_code == 200
    body = first.get_json()
    assert body["checked"] == 1
    assert body["ending_soon"] == [{"id": watch_id, "item_name": "SOON1"}]

    row = conn.execute("SELECT * FROM watch WHERE id = ?", (watch_id,)).fetchone()
    assert row["ending_soon_notified_at"]
    assert row["ends_at"] == ends

    second = client.post("/api/watches/check")
    assert second.status_code == 200
    assert second.get_json()["ending_soon"] == []


def test_check_watches_skips_null_ends_at(client, conn, monkeypatch, app):
    created = _create(client, url="https://ebay.test/i/NULL1")
    assert created.status_code == 201
    _stub(monkeypatch, price_cents=15000, ends_at=None)
    app.now_fn = lambda: NOW
    resp = client.post("/api/watches/check")
    assert resp.status_code == 200
    assert resp.get_json()["ending_soon"] == []
    row = conn.execute(
        "SELECT ending_soon_notified_at FROM watch WHERE id = ?",
        (created.get_json()["id"],),
    ).fetchone()
    assert row["ending_soon_notified_at"] is None


def test_get_api_alerts_ending_soon(client, conn, monkeypatch, app):
    empty = client.get("/api/alerts?type=ending_soon")
    assert empty.status_code == 200
    assert empty.get_json() == {"alerts": [], "total": 0}

    created = _create(client, url="https://ebay.test/i/ALERT1")
    watch_id = created.get_json()["id"]
    ends = (NOW + timedelta(minutes=20)).strftime(STAMP)
    _stub(monkeypatch, price_cents=15000, ends_at=ends)
    app.now_fn = lambda: NOW
    assert client.post("/api/watches/check").status_code == 200

    resp = client.get("/api/alerts?type=ending_soon")
    assert resp.status_code == 200
    payload = resp.get_json()
    assert payload["total"] == 1
    assert len(payload["alerts"]) == 1
    row = payload["alerts"][0]
    assert row["watch_id"] == watch_id
    assert row["title"] == "ALERT1"
    assert row["current_price"] == 150.0
    assert row["ends_at"] == ends
    assert row["fired_at"]
