"""GET /api/alerts/outbox — read-only local-outbox listing (EXPERIMENT-104).

The endpoint exposes the ``outbox`` table the alert deliverer appends to
(``app.alerts``), scoped to the app's single workspace and ordered newest
first (``created_at DESC, id DESC``). It returns
``{"entries": [...], "total": <int>}`` where each entry carries ``id``,
``alert_id``, ``event_id``, ``channel``, ``status``, ``error``, ``created_at``
and ``payload`` — the payload being parsed JSON when the stored string is
valid JSON, else the raw stored string.

Paging reuses the shared ``_parse_paging`` helper: ``limit`` defaults to 50 and
must be ``1..100``, ``offset`` must be ``0..MAX_SQLITE_INT``; an optional
``status`` filter must be a non-empty value of at most 32 characters. Any
invalid value is ``400`` with an ``errors`` list (message text is not asserted).

Rows are seeded straight through the ``conn`` fixture — ``alert_id`` and
``event_id`` are left ``NULL`` because they are foreign keys enforced with
``PRAGMA foreign_keys = ON`` and this module tests the read surface, not the
deliverer. Every ``created_at`` is an explicit literal so ordering is
deterministic and independent of wall time.
"""

from __future__ import annotations

import json

#: The endpoint under test (and its trailing-slash twin).
OUTBOX_URL = "/api/alerts/outbox"


def _seed_outbox(conn, workspace_id, *, payload="{}", status="sent", error=None,
                 channel="outbox", created_at="2025-06-15T12:00:00Z", alert_id=None,
                 event_id=None):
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


def test_outbox_empty_returns_no_entries(client):
    body = client.get(OUTBOX_URL).get_json()
    assert body == {"entries": [], "total": 0}


def test_outbox_newest_first_with_all_keys_and_parsed_payload(client, conn, workspace_id):
    oldest = _seed_outbox(
        conn, workspace_id, created_at="2025-06-15T10:00:00Z",
        payload=json.dumps({"a": 1}), status="sent",
    )
    middle = _seed_outbox(
        conn, workspace_id, created_at="2025-06-15T11:00:00Z",
        payload="not json", status="error", error="boom",
    )
    newest = _seed_outbox(conn, workspace_id, created_at="2025-06-15T12:00:00Z")

    body = client.get(OUTBOX_URL).get_json()
    assert body["total"] == 3
    entries = body["entries"]
    assert [entry["id"] for entry in entries] == [newest, middle, oldest]

    expected_keys = {
        "id", "alert_id", "event_id", "channel", "status", "error", "created_at", "payload",
    }
    for entry in entries:
        assert set(entry) == expected_keys

    by_id = {entry["id"]: entry for entry in entries}
    assert by_id[oldest]["payload"] == {"a": 1}
    assert by_id[middle]["payload"] == "not json"


def test_outbox_limit_and_offset_page_but_total_counts_all(client, conn, workspace_id):
    for i in range(5):
        _seed_outbox(conn, workspace_id, created_at=f"2025-06-15T1{i}:00:00Z")

    first = client.get(f"{OUTBOX_URL}?limit=2&offset=0").get_json()
    assert first["total"] == 5
    assert len(first["entries"]) == 2

    last = client.get(f"{OUTBOX_URL}?limit=2&offset=4").get_json()
    assert last["total"] == 5
    assert len(last["entries"]) == 1


def test_outbox_status_filter(client, conn, workspace_id):
    sent_ids = [
        _seed_outbox(conn, workspace_id, status="sent", created_at=f"2025-06-15T1{i}:00:00Z")
        for i in range(2)
    ]
    error_id = _seed_outbox(
        conn, workspace_id, status="error", error="boom", created_at="2025-06-15T12:00:00Z"
    )

    sent = client.get(f"{OUTBOX_URL}?status=sent").get_json()
    assert sent["total"] == 2
    assert [entry["id"] for entry in sent["entries"]] == list(reversed(sent_ids))
    assert {entry["status"] for entry in sent["entries"]} == {"sent"}

    errored = client.get(f"{OUTBOX_URL}?status=error").get_json()
    assert errored["total"] == 1
    assert [entry["id"] for entry in errored["entries"]] == [error_id]
    assert errored["entries"][0]["status"] == "error"


def test_outbox_malformed_status_400(client):
    empty = client.get(f"{OUTBOX_URL}?status=")
    assert empty.status_code == 400
    assert "errors" in empty.get_json()

    too_long = client.get(f"{OUTBOX_URL}?status={'x' * 33}")
    assert too_long.status_code == 400
    assert "errors" in too_long.get_json()


def test_outbox_non_integer_limit_and_offset_400(client):
    bad_limit = client.get(f"{OUTBOX_URL}?limit=abc")
    assert bad_limit.status_code == 400
    assert "errors" in bad_limit.get_json()

    bad_offset = client.get(f"{OUTBOX_URL}?offset=abc")
    assert bad_offset.status_code == 400
    assert "errors" in bad_offset.get_json()


def test_outbox_out_of_range_paging_400(client):
    for query in ("limit=0", "limit=101", "offset=-1", f"offset={2**63}"):
        response = client.get(f"{OUTBOX_URL}?{query}")
        assert response.status_code == 400, query
        assert "errors" in response.get_json(), query


def test_outbox_trailing_slash_matches_bare_route(client, conn, workspace_id):
    _seed_outbox(conn, workspace_id, created_at="2025-06-15T12:00:00Z")
    assert client.get(f"{OUTBOX_URL}/").get_json() == client.get(OUTBOX_URL).get_json()
