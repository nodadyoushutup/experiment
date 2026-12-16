"""``GET /events`` offset paging (EXPERIMENT-117).

The HTML feed gained ``?offset=`` next to the existing ``?kind=``/``?limit=``
filters, using the same lenient clamp the handler already applies to ``limit``
(unparseable/blank -> 0, negative -> 0, past SQLite's INTEGER max -> the max).
These tests pin both layers:

- ``models.workspace_events`` grows ``offset`` (default 0 keeps the old result)
  and pages the ``created_at DESC, id DESC`` ordering;
- ``?limit=2&offset=2`` renders the *older* page and omits the newest rows,
  while ``?limit=2&offset=0`` renders the newest page;
- ``?offset=abc`` / ``?offset=`` / ``?offset=-5`` are all treated as 0 (200);
- ``?offset=MAX_SQLITE_INT + 1`` clamps instead of overflowing (200, not 500);
- the rendered form echoes the applied offset, and offset combines with kind.
"""

from __future__ import annotations

import re

import pytest

from app import models
from app.db import MAX_SQLITE_INT


def _body(response) -> str:
    return response.get_data(as_text=True)


def _offset_input(body: str) -> str:
    """The full ``<input ... name="offset" ...>`` tag from the rendered page."""
    match = re.search(r'<input[^>]*name="offset"[^>]*>', body)
    assert match is not None, "the Offset number input is missing from the page"
    return match.group(0)


def _offset_value(body: str) -> str:
    """The ``value`` attribute of the Offset input (not of any other control)."""
    match = re.search(r'value="([^"]*)"', _offset_input(body))
    assert match is not None, "the Offset input has no value attribute"
    return match.group(1)


def _offset_max(body: str) -> str:
    """The ``max`` attribute of the Offset input."""
    match = re.search(r'max="([^"]*)"', _offset_input(body))
    assert match is not None, "the Offset input has no max attribute"
    return match.group(1)


@pytest.fixture
def paged_events(conn, workspace_id, insert_listing, now_iso):
    """Four distinguishable events sharing the fixed clock.

    ``workspace_events`` orders by ``created_at DESC, id DESC``, so the
    ordering is the reverse of insertion: ``row4`` (newest) .. ``row1``
    (oldest). The ``price_drop`` rows are ``row3`` (first) then ``row2``.
    """
    listing_id = insert_listing("Offset paging source")
    ids = {
        "row1": models.insert_event(
            conn,
            workspace_id=workspace_id,
            listing_id=listing_id,
            kind="ending_soon",
            message="Offset row 1 (oldest)",
            created_at=now_iso,
        ),
        "row2": models.insert_event(
            conn,
            workspace_id=workspace_id,
            listing_id=listing_id,
            kind="price_drop",
            message="Offset row 2",
            prev_cents=2000,
            new_cents=1500,
            created_at=now_iso,
        ),
        "row3": models.insert_event(
            conn,
            workspace_id=workspace_id,
            listing_id=listing_id,
            kind="price_drop",
            message="Offset row 3",
            prev_cents=3000,
            new_cents=2500,
            created_at=now_iso,
        ),
        "row4": models.insert_event(
            conn,
            workspace_id=workspace_id,
            listing_id=listing_id,
            kind="ending_soon",
            message="Offset row 4 (newest)",
            created_at=now_iso,
        ),
    }
    conn.commit()
    assert len(set(ids.values())) == 4
    return ids


# ------------------------------------------------------------- model layer


def test_workspace_events_offset_returns_the_third_and_fourth_rows(
    conn, workspace_id, paged_events
):
    """``limit=2, offset=2`` returns rows 3 and 4 of the newest-first order."""
    rows = models.workspace_events(conn, workspace_id, limit=2, offset=2)
    assert [row["message"] for row in rows] == ["Offset row 2", "Offset row 1 (oldest)"]


def test_workspace_events_offset_skips_the_newest_rows(conn, workspace_id, paged_events):
    """The first page (``offset=0``) is the newest two rows."""
    rows = models.workspace_events(conn, workspace_id, limit=2, offset=0)
    assert [row["message"] for row in rows] == [
        "Offset row 4 (newest)",
        "Offset row 3",
    ]


def test_workspace_events_without_offset_is_unchanged(conn, workspace_id, paged_events):
    """The default call (no ``offset``) returns the full newest-first feed."""
    rows = models.workspace_events(conn, workspace_id)
    assert [row["message"] for row in rows] == [
        "Offset row 4 (newest)",
        "Offset row 3",
        "Offset row 2",
        "Offset row 1 (oldest)",
    ]


def test_workspace_events_offset_beyond_the_feed_is_empty(
    conn, workspace_id, paged_events
):
    """An offset past the last row yields no rows rather than an error."""
    assert models.workspace_events(conn, workspace_id, limit=2, offset=99) == []


# ------------------------------------------------------------- route layer


def test_events_offset_two_renders_the_older_page(client, paged_events):
    """``?limit=2&offset=2`` renders rows 3-4 and omits the two newest."""
    response = client.get("/events?limit=2&offset=2")
    assert response.status_code == 200
    body = _body(response)
    assert "Offset row 2" in body
    assert "Offset row 1 (oldest)" in body
    assert "Offset row 4 (newest)" not in body
    assert "Offset row 3" not in body


def test_events_offset_zero_renders_the_newest_page(client, paged_events):
    """``?limit=2&offset=0`` renders the two newest rows only."""
    response = client.get("/events?limit=2&offset=0")
    assert response.status_code == 200
    body = _body(response)
    assert "Offset row 4 (newest)" in body
    assert "Offset row 3" in body
    assert "Offset row 2" not in body
    assert "Offset row 1 (oldest)" not in body


@pytest.mark.parametrize("raw", ["abc", "", "-5"])
def test_events_bad_offset_is_treated_as_zero(client, paged_events, raw):
    """Unparseable / blank / negative offsets all behave as ``offset=0`` (200)."""
    response = client.get(f"/events?offset={raw}")
    assert response.status_code == 200
    body = _body(response)
    assert "Offset row 4 (newest)" in body
    assert "Offset row 1 (oldest)" in body
    assert _offset_value(body) == "0"


def test_events_huge_offset_is_clamped_not_500(client, paged_events):
    """``offset=MAX_SQLITE_INT + 1`` clamps to the bound and stays a 200."""
    response = client.get(f"/events?offset={MAX_SQLITE_INT + 1}")
    assert response.status_code == 200
    body = _body(response)
    assert _offset_value(body) == str(MAX_SQLITE_INT)
    assert _offset_max(body) == str(MAX_SQLITE_INT)


def test_events_offset_form_input_defaults_to_zero(client, paged_events):
    """Without ``?offset=`` the input shows 0 (the applied offset)."""
    response = client.get("/events")
    assert response.status_code == 200
    body = _body(response)
    assert 'name="offset"' in body
    assert _offset_value(body) == "0"


def test_events_offset_form_input_echoes_applied_value(client, paged_events):
    """``?offset=2`` echoes 2 in the input, not the row count."""
    response = client.get("/events?offset=2")
    assert response.status_code == 200
    body = _body(response)
    assert _offset_value(body) == "2"
    assert _offset_value(body) != "4"


def test_events_offset_combines_with_kind(client, paged_events):
    """``?kind=price_drop&limit=1&offset=1`` skips the first price-drop event."""
    response = client.get("/events?kind=price_drop&limit=1&offset=1")
    assert response.status_code == 200
    body = _body(response)
    assert "Offset row 2" in body
    assert "Offset row 3" not in body
    assert "Offset row 4 (newest)" not in body
    assert "Offset row 1 (oldest)" not in body
