"""``GET /events`` echoes the applied limit (EXPERIMENT-112).

The events page used to render the *returned row count* as the Limit input's
value (``{{ events | length or 50 }}``), so ``?limit=7`` with 3 matching events
showed 3, ``?limit=0`` (clamped to 1) showed the row count, and an empty feed
showed 50 whatever the caller asked for. The handler already computes the
applied limit; these tests pin that it reaches the form:

- no ``limit`` / blank / unparseable fall back to 50;
- ``?limit=7`` renders 7 even when fewer than 7 events (or none) exist;
- ``?limit=0`` / ``?limit=-5`` render the clamp, 1;
- the applied limit still caps the rendered rows (newest first).
"""

from __future__ import annotations

import re

import pytest

from app import models
from app.db import MAX_SQLITE_INT


def _body(response) -> str:
    return response.get_data(as_text=True)


def _limit_input(body: str) -> str:
    """The full ``<input ... name="limit" ...>`` tag from the rendered page."""
    match = re.search(r'<input[^>]*name="limit"[^>]*>', body)
    assert match is not None, "the Limit number input is missing from the page"
    return match.group(0)


def _limit_value(body: str) -> str:
    """The ``value`` attribute of the Limit input (not of any other control)."""
    match = re.search(r'value="([^"]*)"', _limit_input(body))
    assert match is not None, "the Limit input has no value attribute"
    return match.group(1)


def _limit_max(body: str) -> str:
    """The ``max`` attribute of the Limit input."""
    match = re.search(r'max="([^"]*)"', _limit_input(body))
    assert match is not None, "the Limit input has no max attribute"
    return match.group(1)


@pytest.fixture
def two_events(conn, workspace_id, insert_listing, now_iso):
    """Two distinguishable events on the fixed clock, newest last inserted.

    Both share ``created_at``; ``workspace_events`` orders by
    ``created_at DESC, id DESC``, so the second insert is the newest.
    """
    listing_id = insert_listing("Limit echo source")
    older = models.insert_event(
        conn,
        workspace_id=workspace_id,
        listing_id=listing_id,
        kind="ending_soon",
        message="Older limit echo event",
        created_at=now_iso,
    )
    newer = models.insert_event(
        conn,
        workspace_id=workspace_id,
        listing_id=listing_id,
        kind="price_drop",
        message="Newer limit echo event",
        prev_cents=2000,
        new_cents=1500,
        created_at=now_iso,
    )
    conn.commit()
    assert older != newer
    return {"older": older, "newer": newer}


# ------------------------------------------------------------- the form


def test_events_default_limit_echoes_fifty(client):
    """Without ``?limit=`` the input shows the default 50, not the row count."""
    response = client.get("/events")
    assert response.status_code == 200
    body = _body(response)
    assert 'name="limit"' in body
    assert _limit_value(body) == "50"


def test_events_blank_limit_echoes_fifty(client, two_events):
    """``?limit=`` (blank) falls back to 50 in the input, not the row count."""
    response = client.get("/events?limit=")
    assert response.status_code == 200
    body = _body(response)
    assert _limit_value(body) == "50"
    assert "Newer limit echo event" in body


def test_events_unparseable_limit_echoes_fifty(client, two_events):
    """``?limit=abc`` falls back to 50 in the input, not the row count."""
    response = client.get("/events?limit=abc")
    assert response.status_code == 200
    body = _body(response)
    assert _limit_value(body) == "50"
    assert "Newer limit echo event" in body


def test_events_limit_echoes_applied_value_below_row_count(client, two_events):
    """``?limit=7`` with 2 rows shows 7, not 2 (the old template showed 2)."""
    response = client.get("/events?limit=7")
    assert response.status_code == 200
    body = _body(response)
    assert 'name="limit" min="1"' in body
    assert _limit_value(body) == "7"
    assert _limit_value(body) != "2"


def test_events_limit_echoes_applied_value_on_empty_feed(client):
    """``?limit=7`` on an empty feed shows 7, not the fallback 50."""
    response = client.get("/events?limit=7")
    assert response.status_code == 200
    body = _body(response)
    assert "No events recorded yet" in body
    assert _limit_value(body) == "7"
    assert _limit_value(body) != "50"


def test_events_zero_limit_echoes_the_clamp(client, two_events):
    """``?limit=0`` clamps to 1 and the input shows 1, not the row count."""
    response = client.get("/events?limit=0")
    assert response.status_code == 200
    body = _body(response)
    assert _limit_value(body) == "1"
    assert _limit_value(body) != "2"


def test_events_negative_limit_echoes_the_clamp(client, two_events):
    """``?limit=-5`` clamps to 1 and the input shows 1, not the row count."""
    response = client.get("/events?limit=-5")
    assert response.status_code == 200
    body = _body(response)
    assert _limit_value(body) == "1"
    assert _limit_value(body) != "2"


def test_events_huge_limit_echoes_the_clamp_bound(client):
    """A limit past SQLite's INTEGER max echoes the bound, matching ``max``."""
    response = client.get(f"/events?limit={MAX_SQLITE_INT + 1}")
    assert response.status_code == 200
    body = _body(response)
    assert _limit_value(body) == str(MAX_SQLITE_INT)
    assert _limit_max(body) == str(MAX_SQLITE_INT)


def test_events_limit_input_caps_at_max_sqlite_int(client):
    """The input advertises the same upper bound the handler clamps to."""
    response = client.get("/events")
    assert response.status_code == 200
    assert _limit_max(_body(response)) == str(MAX_SQLITE_INT)


# ------------------------------------------------------- the applied cap


def test_events_applied_limit_still_caps_rendered_rows(client, two_events):
    """``?limit=1`` renders the newest event only, and echoes 1."""
    response = client.get("/events?limit=1")
    assert response.status_code == 200
    body = _body(response)
    assert "Newer limit echo event" in body
    assert "Older limit echo event" not in body
    assert _limit_value(body) == "1"


def test_events_limit_above_row_count_renders_every_row(client, two_events):
    """``?limit=7`` still renders all 2 rows while echoing 7."""
    response = client.get("/events?limit=7")
    assert response.status_code == 200
    body = _body(response)
    assert "Newer limit echo event" in body
    assert "Older limit echo event" in body
    assert _limit_value(body) == "7"
