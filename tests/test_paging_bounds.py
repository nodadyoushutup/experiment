"""EXPERIMENT-92: bound user-supplied ``offset``/``limit`` at SQLite's INTEGER max.

``_parse_paging`` lower-bounded ``offset`` at 0 but had no upper bound, so a
value above SQLite's signed 64-bit INTEGER max was bound into
``LIMIT ? OFFSET ?`` and raised ``sqlite3.OverflowError`` — a 500 HTML
response instead of the intended 400 JSON. ``GET /events`` had the same hole:
``?limit=`` was clamped at 1 with no upper bound before reaching ``LIMIT ?``.

Shared seeds come from the existing suites (the same cross-module helper style
``tests/test_alert_pagination.py`` already uses for ``_StubFetcher``).
"""

from __future__ import annotations

from tests.test_alert_pagination import _seed_price_drops
from tests.test_watch_alerts import _seed_watch

#: Far above SQLite's signed 64-bit INTEGER max.
HUGE = 10**20

#: Exactly the bound: this value itself must stay accepted.
MAX_OK = 2**63 - 1


def test_price_drop_huge_offset_is_400_json(client, monkeypatch):
    _seed_price_drops(client, monkeypatch, 3)
    resp = client.get(f"/api/alerts?type=price_drop&limit=1&offset={HUGE}")
    assert resp.status_code == 400
    assert resp.is_json
    errors = resp.get_json()["errors"]
    assert isinstance(errors, list) and errors


def test_ending_soon_huge_offset_is_400_json(client):
    resp = client.get(f"/api/alerts?limit=1&offset={HUGE}")
    assert resp.status_code == 400
    assert resp.is_json
    errors = resp.get_json()["errors"]
    assert isinstance(errors, list) and errors


def test_price_drop_offset_at_max_sqlite_int_is_accepted(client, monkeypatch):
    _seed_price_drops(client, monkeypatch, 3)
    resp = client.get(f"/api/alerts?type=price_drop&limit=1&offset={MAX_OK}")
    assert resp.status_code == 200
    body = resp.get_json()
    assert body["alerts"] == []
    assert body["total"] == 3


def test_price_drop_offset_just_past_max_is_400(client, monkeypatch):
    _seed_price_drops(client, monkeypatch, 3)
    resp = client.get(f"/api/alerts?type=price_drop&limit=1&offset={MAX_OK + 1}")
    assert resp.status_code == 400
    assert resp.is_json
    assert resp.get_json()["errors"]


def test_watch_list_huge_offset_is_400_json(client):
    resp = client.get(f"/api/watches?limit=1&offset={HUGE}")
    assert resp.status_code == 400
    assert resp.is_json
    errors = resp.get_json()["errors"]
    assert isinstance(errors, list) and errors


def test_watch_alerts_huge_offset_is_400_json(client):
    watch_id = _seed_watch(client)
    resp = client.get(f"/api/watches/{watch_id}/alerts?limit=1&offset={HUGE}")
    assert resp.status_code == 400
    assert resp.is_json
    errors = resp.get_json()["errors"]
    assert isinstance(errors, list) and errors


def test_export_csv_huge_offset_is_400_json(client, monkeypatch):
    _seed_price_drops(client, monkeypatch, 3)
    resp = client.get(f"/api/alerts/export.csv?offset={HUGE}")
    assert resp.status_code == 400
    assert resp.is_json
    errors = resp.get_json()["errors"]
    assert isinstance(errors, list) and errors


def test_events_huge_limit_is_clamped(client):
    resp = client.get(f"/events?limit={HUGE}")
    assert resp.status_code == 200
    assert resp.mimetype == "text/html"


def test_events_zero_limit_still_clamped(client):
    resp = client.get("/events?limit=0")
    assert resp.status_code == 200
    assert resp.mimetype == "text/html"


def test_price_drop_negative_offset_is_400_json(client, monkeypatch):
    _seed_price_drops(client, monkeypatch, 3)
    resp = client.get("/api/alerts?type=price_drop&offset=-1")
    assert resp.status_code == 400
    assert resp.is_json
    errors = resp.get_json()["errors"]
    assert isinstance(errors, list) and errors
