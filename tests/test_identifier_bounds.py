"""EXPERIMENT-95: oversized integer identifiers must not reach SQL parameters.

A user-supplied id above SQLite's signed 64-bit INTEGER max was bound to ``?``
and raised ``sqlite3.OverflowError`` — an unhandled 500 HTML page instead of
the status each endpoint already documents (400 for a query/body value, 404
for a path id). EXPERIMENT-92 fixed the same hole for ``limit``/``offset``.

The fix is shared, not per endpoint:

- ``app/db.is_sqlite_int`` — the one predicate for "can this be bound?";
- ``app.SqliteIntConverter`` — the ``int`` URL converter, bounded at
  ``MAX_SQLITE_INT``, so an oversized path id never matches the rule and Flask
  answers 404 on every ``<int:...>`` route (watches, alerts, listings);
- ``app.alerts`` — both ``watch_id`` query parsers and both bulk-id body
  validators reject an out-of-range value exactly like a non-integer one.

The repro URLs come from the ticket; the in-range and boundary cases prove the
bounds did not tighten any accepted value.
"""

from __future__ import annotations

import pytest

#: Far above SQLite's signed 64-bit INTEGER max.
HUGE = 10**20

#: The bound itself — still a legal (if never-used) identifier.
MAX_OK = 2**63 - 1

#: Query-param repros: oversized ``watch_id`` must be 400 with an ``errors`` list.
QUERY_WATCH_ID_400 = [
    f"/api/alerts?type=price_drop&watch_id={HUGE}",
    f"/api/alerts?watch_id={HUGE}",
    f"/api/alerts/summary?watch_id={HUGE}",
    f"/api/alerts/export.csv?watch_id={HUGE}",
]

#: Body repros: an oversized id in ``ids`` must be 400 with an ``errors`` list.
BULK_ID_400 = ["/api/alerts/dismiss", "/api/alerts/restore"]

#: Path repros: an oversized path id must be 404 (JSON for the API routes).
API_PATH_ID_404 = [
    ("GET", f"/api/watches/{HUGE}"),
    ("DELETE", f"/api/watches/{HUGE}"),
    ("GET", f"/api/watches/{HUGE}/alerts"),
    ("POST", f"/api/watches/{HUGE}/check"),
    ("GET", f"/api/alerts/{HUGE}?type=price_drop"),
]

#: Path repros on the server-rendered pages: 404 as HTML, not JSON.
HTML_PATH_ID_404 = [f"/listings/{HUGE}", f"/listings/{HUGE}/edit"]


def _seed_watch(client) -> int:
    """Create a watch through the API and return its id."""
    resp = client.post(
        "/api/watches",
        json={"url": "https://ebay.test/i/BOUNDS", "target_price": 100},
    )
    assert resp.status_code == 201
    return resp.get_json()["id"]


@pytest.mark.parametrize("url", QUERY_WATCH_ID_400)
def test_oversized_watch_id_query_param_is_400(client, url):
    """An out-of-range ``watch_id`` is rejected like a non-integer one."""
    resp = client.get(url)
    assert resp.status_code == 400, resp.get_data(as_text=True)[:200]
    assert resp.headers["Content-Type"].startswith("application/json")
    errors = resp.get_json()["errors"]
    assert isinstance(errors, list) and errors


@pytest.mark.parametrize("url", BULK_ID_400)
def test_oversized_bulk_id_body_is_400(client, url):
    """An out-of-range id inside a bulk ``ids`` list is rejected like a string."""
    resp = client.post(url, json={"ids": [HUGE]})
    assert resp.status_code == 400, resp.get_data(as_text=True)[:200]
    assert resp.headers["Content-Type"].startswith("application/json")
    errors = resp.get_json()["errors"]
    assert isinstance(errors, list) and errors


@pytest.mark.parametrize("method,url", API_PATH_ID_404)
def test_oversized_api_path_id_is_404(client, method, url):
    """An out-of-range path id never matches the rule: JSON 404, never a 500."""
    resp = client.open(url, method=method)
    assert resp.status_code == 404, resp.get_data(as_text=True)[:200]
    assert resp.headers["Content-Type"].startswith("application/json")
    assert resp.get_json()["error"]


@pytest.mark.parametrize("url", HTML_PATH_ID_404)
def test_oversized_page_path_id_is_404(client, url):
    """The same bound applies to the server-rendered listing pages."""
    resp = client.get(url)
    assert resp.status_code == 404, resp.get_data(as_text=True)[:200]


def test_oversized_id_is_never_a_server_error(client):
    """Guard the ticket's symptom: ``OverflowError`` surfaced as an HTML 500."""
    resp = client.get(f"/api/watches/{HUGE}")
    assert resp.status_code != 500
    assert b"OverflowError" not in resp.data


@pytest.mark.parametrize("watch_id", [0, MAX_OK])
def test_boundary_watch_ids_still_accepted(client, watch_id):
    """Both ends of the accepted range stay valid (0 and MAX_SQLITE_INT)."""
    resp = client.get(f"/api/alerts?watch_id={watch_id}")
    assert resp.status_code == 200, resp.get_data(as_text=True)[:200]
    assert resp.get_json()["alerts"] == []


def test_in_range_but_missing_path_id_is_still_404(client):
    """A legal id that names no row keeps the handler's own 404 (not the converter)."""
    resp = client.get("/api/watches/999999")
    assert resp.status_code == 404
    assert resp.get_json() == {"error": "watch 999999 not found"}


def test_in_range_id_still_works_end_to_end(client):
    """A real watch is created, fetched and filtered by its (legal) id."""
    watch_id = _seed_watch(client)
    assert watch_id <= MAX_OK

    resp = client.get(f"/api/watches/{watch_id}")
    assert resp.status_code == 200
    assert resp.get_json()["id"] == watch_id

    resp = client.get(f"/api/alerts?watch_id={watch_id}")
    assert resp.status_code == 200
    assert resp.get_json()["alerts"] == []


@pytest.mark.parametrize("watch_id", ["abc", "1.5", "", "  "])
def test_non_numeric_watch_id_is_unchanged(client, watch_id):
    """The pre-existing non-integer rejection is untouched."""
    resp = client.get(f"/api/alerts?watch_id={watch_id}")
    assert resp.status_code == 400
    assert resp.get_json()["errors"] == ["watch_id must be an integer."]


def test_non_numeric_path_id_is_unchanged(client):
    """A non-numeric path id never matched ``<int:...>`` and still does not."""
    resp = client.get("/api/watches/abc")
    assert resp.status_code == 404
