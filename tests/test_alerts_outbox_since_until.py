"""GET /api/alerts/outbox — optional ``since``/``until`` window (EXPERIMENT-124).

The sibling alert endpoints (``GET /api/alerts``,
``GET /api/watches/<id>/alerts``, ``GET /api/alerts/export.csv``) and
``GET /api/watches`` already accept an inclusive ``since``/``until`` creation
window; the outbox did not accept it. This module pins the parity: both
``/api/alerts/outbox`` and its trailing-slash twin parse the window with the
shared ``app.alerts._parse_since_until`` helper (so every equivalent ISO-8601
spelling denotes the same instant and an inverted pair is ``400``) and pass it
to both the list and the count, so ``total`` matches the filtered entries.

Rows are seeded straight through the ``conn`` fixture with explicit literal
``created_at`` values so ordering is deterministic; ``alert_id``/``event_id``
stay ``NULL`` because they are foreign keys enforced with
``PRAGMA foreign_keys = ON``.
"""

from __future__ import annotations

from app import models

#: The endpoint under test (and its trailing-slash twin).
OUTBOX_URL = "/api/alerts/outbox"
TWIN_URL = "/api/alerts/outbox/"


def _seed_outbox(conn, workspace_id, *, created_at, status="sent", error=None,
                 channel="outbox", payload="{}", alert_id=None, event_id=None):
    """Insert one outbox row for the workspace and return its id.

    ``alert_id``/``event_id`` default to ``NULL``: they are foreign keys with
    ``PRAGMA foreign_keys = ON``, so inventing ids would fail the insert.
    """
    cur = conn.execute(
        "INSERT INTO outbox (workspace_id, alert_id, event_id, channel, payload,"
        " status, error, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (workspace_id, alert_id, event_id, channel, payload, status, error, created_at),
    )
    conn.commit()
    return int(cur.lastrowid)


#: The fixture clock is fixed at 2025-06-15T12:00:00Z (``tests/conftest.py``).
EARLIER = "2025-06-15T10:00:00Z"
CANONICAL = "2025-06-15T12:00:00Z"
LATER = "2025-06-15T14:00:00Z"


def _seed_three(conn, workspace_id):
    """One row at 10:00Z, one at 12:00Z and one at 14:00Z (oldest first)."""
    return (
        _seed_outbox(conn, workspace_id, created_at=EARLIER),
        _seed_outbox(conn, workspace_id, created_at=CANONICAL),
        _seed_outbox(conn, workspace_id, created_at=LATER),
    )


def _ids(body) -> list[int]:
    """Entry ids, in the order the endpoint returned them (newest first)."""
    return [entry["id"] for entry in body["entries"]]


def _get(client, query: str = "", url: str = OUTBOX_URL):
    """GET the outbox with *query* appended; the response must be 200."""
    resp = client.get(f"{url}?{query}")
    assert resp.status_code == 200, resp.get_json()
    return resp.get_json()


# --------------------------------------------------------------------------
# The window narrows the entries and the total together
# --------------------------------------------------------------------------


def test_since_keeps_only_rows_at_or_after_the_bound(client, conn, workspace_id):
    earlier, canonical, later = _seed_three(conn, workspace_id)

    body = _get(client, f"since={CANONICAL}")
    assert _ids(body) == [later, canonical]
    assert body["total"] == 2  # the filtered count, not the unfiltered 3
    assert earlier not in _ids(body)


def test_until_keeps_only_rows_at_or_before_the_bound(client, conn, workspace_id):
    earlier, canonical, later = _seed_three(conn, workspace_id)

    body = _get(client, f"until={CANONICAL}")
    assert _ids(body) == [canonical, earlier]
    assert body["total"] == 2
    assert later not in _ids(body)


def test_window_bounds_are_inclusive(client, conn, workspace_id):
    _earlier, canonical, later = _seed_three(conn, workspace_id)

    # A row exactly equal to ``since`` (or to ``until``) is inside the window.
    assert _ids(_get(client, f"since={CANONICAL}"))[0] == later
    assert _ids(_get(client, f"until={CANONICAL}"))[0] == canonical
    assert _ids(_get(client, f"since={CANONICAL}&until={CANONICAL}")) == [canonical]

    # ...and a window between two rows still matches the row on the boundary.
    body = _get(client, f"since={CANONICAL}&until={LATER}")
    assert _ids(body) == [later, canonical]
    assert body["total"] == 2


def test_window_matching_nothing_is_empty_not_an_error(client, conn, workspace_id):
    _seed_three(conn, workspace_id)

    assert _get(client, "since=2099-01-01T00:00:00Z") == {"entries": [], "total": 0}
    assert _get(client, "until=2000-01-01T00:00:00Z") == {"entries": [], "total": 0}
    assert _get(client, "since=2025-06-15T11:00:00Z&until=2025-06-15T11:30:00Z") == {
        "entries": [],
        "total": 0,
    }


def test_trailing_slash_twin_honours_the_window(client, conn, workspace_id):
    _earlier, canonical, later = _seed_three(conn, workspace_id)

    windowed = _get(client, f"since={CANONICAL}", url=TWIN_URL)
    assert _ids(windowed) == [later, canonical]
    assert windowed["total"] == 2
    assert windowed == _get(client, f"since={CANONICAL}")

    resp = client.get(f"{TWIN_URL}?since=2099-01-01T00:00:00Z")
    assert resp.status_code == 200
    assert resp.get_json() == {"entries": [], "total": 0}


# --------------------------------------------------------------------------
# The window composes with the other query params
# --------------------------------------------------------------------------


def test_window_composes_with_status_and_channel(client, conn, workspace_id):
    window = f"since={EARLIER}&until={CANONICAL}"
    sent = _seed_outbox(conn, workspace_id, created_at=EARLIER, status="sent")
    errored = _seed_outbox(
        conn, workspace_id, created_at=CANONICAL, status="error", error="boom"
    )
    webhook = _seed_outbox(
        conn, workspace_id, created_at=CANONICAL, status="sent",
        channel="webhook+outbox",
    )
    _seed_outbox(conn, workspace_id, created_at=LATER, status="sent")

    # ``status`` narrows within the window...
    body = _get(client, f"{window}&status=sent")
    assert _ids(body) == [webhook, sent]
    assert body["total"] == 2
    # ...and the other status is a different (non-empty) set in it.
    errored_body = _get(client, f"{window}&status=error")
    assert _ids(errored_body) == [errored]
    assert errored_body["total"] == 1
    # ...as does ``channel``; both together narrow further.
    channel_body = _get(client, f"{window}&channel=outbox")
    assert _ids(channel_body) == [errored, sent]
    assert channel_body["total"] == 2
    both = _get(client, f"{window}&channel=webhook%2Boutbox&status=sent")
    assert _ids(both) == [webhook]
    assert both["total"] == 1
    # A combination matching nothing is an empty page, not an error.
    assert _get(client, f"{window}&channel=webhook%2Boutbox&status=error") == {
        "entries": [],
        "total": 0,
    }


def test_window_composes_with_limit_and_offset(client, conn, workspace_id):
    ids = [
        _seed_outbox(conn, workspace_id, created_at=f"2025-06-15T1{i}:00:00Z")
        for i in range(3)
    ]
    # Out of the window on both sides: it must not shift the pages.
    _seed_outbox(conn, workspace_id, created_at="2025-06-15T09:00:00Z")
    _seed_outbox(conn, workspace_id, created_at="2025-06-15T20:00:00Z")

    window = "since=2025-06-15T10:00:00Z&until=2025-06-15T12:00:00Z"
    first = _get(client, f"{window}&limit=2&offset=0")
    assert first["total"] == 3  # the windowed count, not the 5 seeded
    assert _ids(first) == list(reversed(ids))[:2]

    second = _get(client, f"{window}&limit=2&offset=2")
    assert second["total"] == 3
    assert _ids(second) == [ids[0]]


# --------------------------------------------------------------------------
# Spelling equivalence (the parser is shared with GET /api/alerts)
# --------------------------------------------------------------------------
# ``+`` in a query string decodes to a space, so offsets are exercised both as
# the raw ``%2B`` form (a literal plus) and via ``query_string``.


def test_offset_spellings_match_the_z_spelling(client, conn, workspace_id):
    earlier, canonical, later = _seed_three(conn, workspace_id)
    expected = [later, canonical]
    assert _ids(_get(client, f"since={CANONICAL}")) == expected

    # 14:00+02:00 is the 12:00Z instant, and a literal ``+`` goes as ``%2B``.
    assert _ids(_get(client, "since=2025-06-15T14:00:00%2B02:00")) == expected
    # A bare ``+`` decodes to a space, which the parser reads as ``T``.
    assert _ids(_get(client, "since=2025-06-15T14:00:00+02:00")) == expected
    body = client.get(OUTBOX_URL, query_string={"since": "2025-06-15T14:00:00+02:00"})
    assert body.status_code == 200
    assert _ids(body.get_json()) == expected

    # The offset is arithmetic, not decoration: 10:00+02:00 is 08:00Z, so this
    # spelling keeps the 10:00Z row that the 14:00+02:00 (= 12:00Z) spelling
    # drops — the offset shifts the instant, it does not just add characters.
    wider = _ids(_get(client, "since=2025-06-15T08:00:00Z"))
    assert wider == [later, canonical, earlier]
    assert _ids(_get(client, "since=2025-06-15T10:00:00%2B02:00")) == wider
    assert _ids(_get(client, "since=2025-06-15T10:00:00+02:00")) == wider
    assert earlier not in expected and wider != expected


def test_plus_zero_offset_and_date_only_and_space_match_canonical(client, conn, workspace_id):
    _seed_three(conn, workspace_id)
    canonical = _ids(_get(client, f"since={CANONICAL}"))

    assert _ids(_get(client, "since=2025-06-15T12:00:00%2B00:00")) == canonical
    assert _ids(_get(client, "since=2025-06-15T12:00:00+00:00")) == canonical
    # A space instead of ``T`` (raw and percent-encoded), naive = UTC.
    assert _ids(_get(client, "since=2025-06-15 12:00:00")) == canonical
    assert _ids(_get(client, "since=2025-06-15%2012:00:00")) == canonical
    # Date-only is midnight UTC, which keeps every seeded row.
    assert _ids(_get(client, "since=2025-06-15")) == _ids(_get(client))

    until = _ids(_get(client, f"until={CANONICAL}"))
    assert _ids(_get(client, "until=2025-06-15T14:00:00%2B02:00")) == until
    assert _ids(_get(client, "until=2025-06-15 12:00:00")) == until
    # Date-only ``until`` is midnight UTC: the 16th keeps every seeded row.
    assert _ids(_get(client, "until=2025-06-15")) == []
    assert _ids(_get(client, "until=2025-06-16")) == _ids(_get(client))


# --------------------------------------------------------------------------
# Errors (identical bodies to the sibling endpoints: one shared parser)
# --------------------------------------------------------------------------


def test_inverted_window_is_400(client, conn, workspace_id):
    _seed_three(conn, workspace_id)

    resp = client.get(
        f"{OUTBOX_URL}?since=2025-06-15T14:00:00Z&until=2025-06-15T13:00:00Z"
    )
    assert resp.status_code == 400
    assert "since must be <= until" in str(resp.get_json())

    # Instants, not raw strings: an equivalent-but-differently-spelled pair that
    # is ordered as instants is accepted.
    ok = client.get(
        f"{OUTBOX_URL}?since=2025-06-15T14:00:00%2B02:00&until=2025-06-15T13:00:00Z"
    )
    assert ok.status_code == 200
    assert _ids(ok.get_json()) == _ids(
        _get(client, f"since={CANONICAL}&until=2025-06-15T13:00:00Z")
    )


def test_malformed_bounds_400_naming_the_param(client, conn, workspace_id):
    _seed_three(conn, workspace_id)

    for param in ("since", "until"):
        resp = client.get(f"{OUTBOX_URL}?{param}=not-a-date")
        assert resp.status_code == 400, param
        errors = resp.get_json()["errors"]
        assert any(param in message for message in errors), errors
        assert errors == [f"{param} must be an ISO-8601 timestamp"]


# --------------------------------------------------------------------------
# Absent / empty params stay byte-identical to the old response
# --------------------------------------------------------------------------


def test_absent_window_returns_every_row_and_the_full_total(client, conn, workspace_id):
    earlier, canonical, later = _seed_three(conn, workspace_id)

    body = _get(client)
    assert _ids(body) == [later, canonical, earlier]
    assert body["total"] == 3
    assert set(body) == {"entries", "total"}

    # An empty or all-matching window adds no WHERE clause at all: the response
    # is byte-identical to the pre-change body.
    baseline = client.get(OUTBOX_URL).get_data()
    assert client.get(f"{OUTBOX_URL}?since=&until=").get_data() == baseline
    assert (
        client.get(f"{OUTBOX_URL}?since=2000-01-01T00:00:00Z").get_data() == baseline
    )


def test_model_helpers_share_the_window(client, conn, workspace_id):
    earlier, canonical, later = _seed_three(conn, workspace_id)

    rows = models.outbox_entries(conn, workspace_id, since=CANONICAL)
    assert [row["id"] for row in rows] == [later, canonical]
    assert models.count_outbox_entries(conn, workspace_id, since=CANONICAL) == 2

    assert [
        row["id"]
        for row in models.outbox_entries(conn, workspace_id, until=CANONICAL)
    ] == [canonical, earlier]
    assert models.count_outbox_entries(conn, workspace_id, until=CANONICAL) == 2

    window = models.outbox_entries(
        conn, workspace_id, since=CANONICAL, until=CANONICAL, status="sent"
    )
    assert [row["id"] for row in window] == [canonical]
    assert (
        models.count_outbox_entries(
            conn, workspace_id, since=CANONICAL, until=CANONICAL, status="sent"
        )
        == 1
    )
    # No window still counts every row.
    assert models.count_outbox_entries(conn, workspace_id) == 3
