"""Webhook payloads built from a real ``sqlite3.Row`` (EXPERIMENT-87).

``app.models.insert_watch_alert`` returns a ``sqlite3.Row``, and that is what
every production call site (``app/watches.py``, ``app/sweep.py``) hands to
``app.notifier.send_alert_webhook``. A ``sqlite3.Row`` supports neither
attribute access nor ``.get()``, so before the fix every payload field
resolved to ``None``. These tests use real rows — not stand-in objects — to
prove that ``id``/``watch_id``/``price``/``created`` all serialize with the
stored values, that the price comes from the row's ``new_price`` column, and
that a NULL price still serializes as ``null`` instead of raising.
"""

from __future__ import annotations

import json
import sqlite3
import urllib.request

from app.notifier import send_alert_webhook

#: Shape of the ``watch_alert`` table as the app creates it (``app/models.py``
#: ``WATCH_SCHEMA_SQL``), reduced to the columns the notifier reads.
_ROW_DDL = """
CREATE TABLE watch_alert (
    id           INTEGER PRIMARY KEY,
    watch_id     INTEGER,
    old_price    NUMERIC,
    new_price    NUMERIC NOT NULL,
    created_at   TEXT    NOT NULL,
    dismissed_at TEXT
)
"""


class _FakeResponse:
    """Minimal 2xx ``urlopen`` result (mirrors tests/test_notifier.py)."""

    def __init__(self, status=200, body=b"{}"):
        self.status = status
        self._body = body

    def read(self):
        return self._body

    def getcode(self):
        return self.status

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _patch_urlopen(monkeypatch, response=None):
    """Replace ``urllib.request.urlopen``, capturing the Request it receives."""
    captured = {}

    def fake_urlopen(request, *args, **kwargs):
        captured["request"] = request
        captured["args"] = args
        captured["kwargs"] = kwargs
        return response if response is not None else _FakeResponse(200)

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    return captured


def _body(captured):
    """Decode the JSON body of the captured webhook request."""
    return json.loads(captured["request"].data.decode("utf-8"))


def _memory_row(ddl=_ROW_DDL, **columns) -> sqlite3.Row:
    """Insert one ``watch_alert`` row into a fresh in-memory DB and return it."""
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(ddl)
    cur = conn.execute(
        "INSERT INTO watch_alert (watch_id, old_price, new_price, created_at) "
        "VALUES (?, ?, ?, ?)",
        (
            columns.get("watch_id", 3),
            columns.get("old_price", 100.0),
            columns.get("new_price", 42.5),
            columns.get("created_at", "2025-06-15T12:00:00Z"),
        ),
    )
    row = conn.execute(
        "SELECT * FROM watch_alert WHERE id = ?", (cur.lastrowid,)
    ).fetchone()
    conn.close()
    return row


# ---------------------------------------------------------------------------
# Real sqlite3.Row payloads
# ---------------------------------------------------------------------------


def test_sqlite_row_payload_has_no_nulls(monkeypatch):
    """The production row type serializes real values, not all-null JSON."""
    monkeypatch.setenv("BIDWATCH_WEBHOOK_URL", "https://example.test/hook")
    captured = _patch_urlopen(monkeypatch, response=_FakeResponse(status=200))

    row = _memory_row()
    assert isinstance(row, sqlite3.Row)

    assert send_alert_webhook(row, url="https://example.test/hook") is True

    body = _body(captured)
    assert set(body) == {"id", "watch_id", "type", "price", "created"}
    assert body["id"] == row["id"]
    assert body["watch_id"] == 3
    assert body["price"] == 42.5  # the row's new_price column
    assert body["created"] == "2025-06-15T12:00:00Z"
    assert body["id"] is not None
    assert body["watch_id"] is not None
    assert body["price"] is not None
    assert body["created"] is not None


def test_insert_watch_alert_row_payload_has_no_nulls(monkeypatch, tmp_db_path):
    """A row from the real ``app.models.insert_watch_alert`` helper works too."""
    from app import models

    monkeypatch.setenv("BIDWATCH_WEBHOOK_URL", "https://example.test/hook")
    captured = _patch_urlopen(monkeypatch, response=_FakeResponse(status=200))

    conn = sqlite3.connect(tmp_db_path)
    conn.row_factory = sqlite3.Row
    try:
        models.init_watch_db(conn)
        conn.execute(
            "INSERT INTO watch (id, url, target_price, created_at)"
            " VALUES (?, ?, ?, ?)",
            (3, "https://ebay.test/i/ROW1", 100.0, "2025-06-15T00:00:00Z"),
        )
        row = models.insert_watch_alert(
            conn,
            watch_id=3,
            old_price=100.0,
            new_price=42.5,
            created_at="2025-06-15T12:00:00Z",
        )
    finally:
        conn.close()

    assert isinstance(row, sqlite3.Row)
    assert send_alert_webhook(row) is True

    body = _body(captured)
    assert body["id"] == row["id"]
    assert body["watch_id"] == 3
    assert body["price"] == 42.5
    assert body["created"] == "2025-06-15T12:00:00Z"


def test_null_new_price_serializes_as_null(monkeypatch):
    """A NULL price degrades to JSON null; it never raises."""
    nullable_ddl = _ROW_DDL.replace(
        "new_price    NUMERIC NOT NULL", "new_price    NUMERIC"
    )
    monkeypatch.setenv("BIDWATCH_WEBHOOK_URL", "https://example.test/hook")
    captured = _patch_urlopen(monkeypatch, response=_FakeResponse(status=200))

    row = _memory_row(nullable_ddl, new_price=None, old_price=None)
    assert row["new_price"] is None

    assert send_alert_webhook(row) is True

    body = _body(captured)
    assert body["price"] is None
    assert body["id"] == row["id"]
    assert body["watch_id"] == 3
    assert body["created"] == "2025-06-15T12:00:00Z"


def test_row_without_read_columns_serializes_nulls(monkeypatch):
    """A projection missing ``new_price``/``created_at`` yields nulls, not errors."""
    monkeypatch.setenv("BIDWATCH_WEBHOOK_URL", "https://example.test/hook")
    captured = _patch_urlopen(monkeypatch, response=_FakeResponse(status=200))

    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    try:
        conn.executescript(_ROW_DDL)
        conn.execute(
            "INSERT INTO watch_alert (id, watch_id, new_price, created_at)"
            " VALUES (7, 3, 42.5, '2025-06-15T12:00:00Z')"
        )
        projected = conn.execute(
            "SELECT id, watch_id FROM watch_alert WHERE id = 7"
        ).fetchone()
    finally:
        conn.close()

    assert projected["id"] == 7
    assert send_alert_webhook(projected) is True

    body = _body(captured)
    assert body["id"] == 7
    assert body["watch_id"] == 3
    assert body["price"] is None
    assert body["created"] is None
