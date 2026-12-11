"""``GET /events`` kind filter + limit-clamping tests (EXPERIMENT-77).

The events feed gained an optional ``?kind=`` filter (price_drop /
ending_soon / status_change) and its ``limit`` parsing edges are pinned here:

- ``?kind=<known>`` renders only that kind;
- empty or unrecognized ``kind`` is ignored (unfiltered feed);
- ``?limit=0`` / ``?limit=-5`` clamp to 1; blank falls back to 50;
- ``models.workspace_events`` grows the same ``kind`` argument with the
  default behavior unchanged.
"""

from __future__ import annotations

import pytest

from app import models


def _body(response) -> str:
    return response.get_data(as_text=True)


@pytest.fixture
def mixed_events(conn, workspace_id, insert_listing, now_iso):
    """Insert one event of each known kind, plus an oddball kind.

    The first three share the fixed clock; the oddball gets an older
    timestamp so ``created_at DESC`` ordering is deterministic: newest is
    status_change, then ending_soon, then price_drop, then oddball.
    """
    listing_id = insert_listing("Event kind source")
    ids = {
        "price_drop": models.insert_event(
            conn,
            workspace_id=workspace_id,
            listing_id=listing_id,
            kind="price_drop",
            message="Price drop marker",
            prev_cents=2000,
            new_cents=1500,
            created_at=now_iso,
        ),
        "ending_soon": models.insert_event(
            conn,
            workspace_id=workspace_id,
            listing_id=listing_id,
            kind="ending_soon",
            message="Ending soon marker",
            created_at=now_iso,
        ),
        "status_change": models.insert_event(
            conn,
            workspace_id=workspace_id,
            listing_id=listing_id,
            kind="status_change",
            message="Status change marker",
            created_at=now_iso,
        ),
        "oddball": models.insert_event(
            conn,
            workspace_id=workspace_id,
            listing_id=listing_id,
            kind="oddball",
            message="Oddball marker",
            created_at="2025-06-01T00:00:00Z",
        ),
    }
    conn.commit()
    return ids


# ------------------------------------------------------------- model layer


def test_workspace_events_kind_filter(conn, workspace_id, mixed_events):
    """``workspace_events(kind=...)`` returns only rows of that kind."""
    drops = models.workspace_events(conn, workspace_id, kind="price_drop")
    assert [row["message"] for row in drops] == ["Price drop marker"]

    endings = models.workspace_events(conn, workspace_id, kind="ending_soon")
    assert [row["message"] for row in endings] == ["Ending soon marker"]

    changes = models.workspace_events(conn, workspace_id, kind="status_change")
    assert [row["message"] for row in changes] == ["Status change marker"]


def test_workspace_events_without_kind_is_unfiltered(conn, workspace_id, mixed_events):
    """The default call returns every kind (behavior unchanged)."""
    rows = models.workspace_events(conn, workspace_id)
    assert {row["message"] for row in rows} == {
        "Price drop marker",
        "Ending soon marker",
        "Status change marker",
        "Oddball marker",
    }


def test_workspace_events_kind_with_limit(conn, workspace_id, mixed_events):
    """Kind and limit combine: filter first, then cap."""
    rows = models.workspace_events(conn, workspace_id, limit=2, kind="price_drop")
    assert [row["message"] for row in rows] == ["Price drop marker"]


# ------------------------------------------------------------- route layer


def test_events_kind_filter_price_drop(client, mixed_events):
    """``?kind=price_drop`` renders only price-drop events."""
    response = client.get("/events?kind=price_drop")
    assert response.status_code == 200
    body = _body(response)
    assert "Price drop marker" in body
    assert "Ending soon marker" not in body
    assert "Status change marker" not in body
    assert "Oddball marker" not in body


def test_events_kind_filter_status_change(client, mixed_events):
    """``?kind=status_change`` renders only status-change events."""
    response = client.get("/events?kind=status_change")
    assert response.status_code == 200
    body = _body(response)
    assert "Status change marker" in body
    assert "Price drop marker" not in body
    assert "Ending soon marker" not in body


def test_events_kind_filter_ending_soon(client, mixed_events):
    """``?kind=ending_soon`` renders only ending-soon events."""
    response = client.get("/events?kind=ending_soon")
    assert response.status_code == 200
    body = _body(response)
    assert "Ending soon marker" in body
    assert "Price drop marker" not in body
    assert "Status change marker" not in body


def test_events_unknown_kind_is_ignored(client, mixed_events):
    """An unrecognized ``?kind=`` value renders the unfiltered feed."""
    response = client.get("/events?kind=NoSuchKind")
    assert response.status_code == 200
    body = _body(response)
    assert "Price drop marker" in body
    assert "Oddball marker" in body


def test_events_empty_kind_is_ignored(client, mixed_events):
    """An empty ``?kind=`` renders the unfiltered feed."""
    response = client.get("/events?kind=")
    assert response.status_code == 200
    body = _body(response)
    assert "Price drop marker" in body
    assert "Ending soon marker" in body


def test_events_limit_clamps_to_one(client, mixed_events):
    """``?limit=0`` and ``?limit=-5`` each clamp to a single newest event."""
    zeroed = client.get("/events?limit=0")
    assert zeroed.status_code == 200
    body = _body(zeroed)
    assert "Status change marker" in body
    assert "Price drop marker" not in body
    assert "Ending soon marker" not in body

    negative = client.get("/events?limit=-5")
    assert negative.status_code == 200
    body = _body(negative)
    assert "Status change marker" in body
    assert "Price drop marker" not in body
    assert "Ending soon marker" not in body


def test_events_blank_limit_falls_back_to_default(client, mixed_events):
    """``?limit=`` empty renders the feed (default 50) without error."""
    response = client.get("/events?limit=")
    assert response.status_code == 200
    body = _body(response)
    assert "Price drop marker" in body
    assert "Oddball marker" in body


def test_events_filter_form_renders_kind_select(client):
    """The events page exposes a kind select next to the limit control."""
    response = client.get("/events")
    assert response.status_code == 200
    body = _body(response)
    assert 'name="kind"' in body
    assert 'value="price_drop"' in body
    assert 'value="ending_soon"' in body
    assert 'value="status_change"' in body