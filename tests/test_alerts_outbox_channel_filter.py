"""GET /api/alerts/outbox — the optional ``channel`` filter (EXPERIMENT-121).

``outbox.channel`` is a ``NOT NULL TEXT`` column holding the delivery channels
the alert deliverer appends rows for (``outbox`` for the always-on local sink,
``webhook+outbox`` when a webhook delivery is also attempted). The endpoint
gained an optional ``channel`` query param that mirrors the existing ``status``
filter: present means non-empty after ``strip()`` and at most 32 characters,
else ``400`` with an ``errors`` list.

Rows are seeded straight through the ``conn`` fixture with explicit literal
``created_at`` values so ordering is deterministic; ``alert_id``/``event_id``
stay ``NULL`` because they are foreign keys enforced with
``PRAGMA foreign_keys = ON``. The ``+`` in ``webhook+outbox`` must be sent as
``%2B`` (or via ``query_string``), since a bare ``+`` in a query string decodes
to a space.
"""

from __future__ import annotations

from app import models

#: The endpoint under test.
OUTBOX_URL = "/api/alerts/outbox"


def _seed_outbox(conn, workspace_id, *, channel="outbox", status="sent", error=None,
                 payload="{}", created_at="2025-06-15T12:00:00Z", alert_id=None,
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


def _seed_mixed(conn, workspace_id):
    """Seed two ``outbox`` rows and one ``webhook+outbox`` row (oldest first).

    Returns ``(outbox_ids, webhook_id)`` with ``outbox_ids`` in insertion order.
    """
    first = _seed_outbox(
        conn, workspace_id, channel="outbox", created_at="2025-06-15T10:00:00Z"
    )
    second = _seed_outbox(
        conn, workspace_id, channel="outbox", created_at="2025-06-15T11:00:00Z"
    )
    webhook = _seed_outbox(
        conn, workspace_id, channel="webhook+outbox", created_at="2025-06-15T12:00:00Z"
    )
    return [first, second], webhook


def test_outbox_channel_filter_selects_only_that_channel(client, conn, workspace_id):
    outbox_ids, webhook_id = _seed_mixed(conn, workspace_id)

    body = client.get(f"{OUTBOX_URL}?channel=outbox").get_json()
    assert body["total"] == 2
    assert [entry["id"] for entry in body["entries"]] == list(reversed(outbox_ids))
    assert {entry["channel"] for entry in body["entries"]} == {"outbox"}

    webhook = client.get(f"{OUTBOX_URL}?channel=webhook%2Boutbox").get_json()
    assert webhook["total"] == 1
    assert [entry["id"] for entry in webhook["entries"]] == [webhook_id]
    assert webhook["entries"][0]["channel"] == "webhook+outbox"


def test_outbox_channel_filter_via_query_string_encodes_plus(client, conn, workspace_id):
    _outbox_ids, webhook_id = _seed_mixed(conn, workspace_id)

    body = client.get(OUTBOX_URL, query_string={"channel": "webhook+outbox"}).get_json()
    assert body["total"] == 1
    assert [entry["id"] for entry in body["entries"]] == [webhook_id]


def test_outbox_channel_composes_with_status(client, conn, workspace_id):
    sent_id = _seed_outbox(
        conn, workspace_id, channel="outbox", status="sent",
        created_at="2025-06-15T10:00:00Z",
    )
    _seed_outbox(
        conn, workspace_id, channel="outbox", status="error", error="boom",
        created_at="2025-06-15T11:00:00Z",
    )
    _seed_outbox(
        conn, workspace_id, channel="webhook+outbox", status="sent",
        created_at="2025-06-15T12:00:00Z",
    )

    both = client.get(f"{OUTBOX_URL}?channel=outbox&status=sent").get_json()
    assert both["total"] == 1
    assert [entry["id"] for entry in both["entries"]] == [sent_id]
    assert both["entries"][0]["status"] == "sent"
    assert both["entries"][0]["channel"] == "outbox"

    # The same status with the other channel is a different (non-empty) set.
    other = client.get(f"{OUTBOX_URL}?channel=webhook%2Boutbox&status=sent").get_json()
    assert other["total"] == 1
    assert other["entries"][0]["channel"] == "webhook+outbox"

    # A combination matching nothing is an empty page, not an error.
    none = client.get(f"{OUTBOX_URL}?channel=webhook%2Boutbox&status=error").get_json()
    assert none == {"entries": [], "total": 0}


def test_outbox_channel_pages_with_limit_and_offset(client, conn, workspace_id):
    ids = [
        _seed_outbox(
            conn, workspace_id, channel="outbox",
            created_at=f"2025-06-15T1{i}:00:00Z",
        )
        for i in range(3)
    ]
    _seed_outbox(
        conn, workspace_id, channel="webhook+outbox", created_at="2025-06-15T20:00:00Z"
    )

    first = client.get(f"{OUTBOX_URL}?channel=outbox&limit=2&offset=0").get_json()
    assert first["total"] == 3
    assert [entry["id"] for entry in first["entries"]] == list(reversed(ids))[:2]

    last = client.get(f"{OUTBOX_URL}?channel=outbox&limit=2&offset=2").get_json()
    assert last["total"] == 3
    assert [entry["id"] for entry in last["entries"]] == [ids[0]]


def test_outbox_malformed_channel_400(client):
    empty = client.get(f"{OUTBOX_URL}?channel=")
    assert empty.status_code == 400
    assert "errors" in empty.get_json()

    too_long = client.get(f"{OUTBOX_URL}?channel={'x' * 33}")
    assert too_long.status_code == 400
    assert "errors" in too_long.get_json()


def test_outbox_unknown_channel_is_empty_not_404(client, conn, workspace_id):
    _seed_mixed(conn, workspace_id)

    body = client.get(f"{OUTBOX_URL}?channel=sms")
    assert body.status_code == 200
    assert body.get_json() == {"entries": [], "total": 0}


def test_outbox_without_channel_returns_every_row(client, conn, workspace_id):
    _seed_mixed(conn, workspace_id)

    body = client.get(OUTBOX_URL).get_json()
    assert body["total"] == 3
    assert {entry["channel"] for entry in body["entries"]} == {
        "outbox",
        "webhook+outbox",
    }


def test_model_outbox_entries_and_count_filter_by_channel(conn, workspace_id):
    outbox_ids, webhook_id = _seed_mixed(conn, workspace_id)

    rows = models.outbox_entries(conn, workspace_id, channel="outbox")
    assert [row["id"] for row in rows] == list(reversed(outbox_ids))
    assert models.count_outbox_entries(conn, workspace_id, channel="outbox") == 2

    webhook_rows = models.outbox_entries(conn, workspace_id, channel="webhook+outbox")
    assert [row["id"] for row in webhook_rows] == [webhook_id]
    assert models.count_outbox_entries(conn, workspace_id, channel="webhook+outbox") == 1

    # Channel composes with status, and no filter still counts every row.
    assert models.count_outbox_entries(conn, workspace_id) == 3
    assert models.count_outbox_entries(conn, workspace_id, status="sent") == 3
    assert (
        models.count_outbox_entries(conn, workspace_id, status="error", channel="outbox")
        == 0
    )
