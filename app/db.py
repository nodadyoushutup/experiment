"""Bidwatch SQLite storage layer.

One SQLite file at ``BIDWATCH_DB_PATH`` holds the whole workspace:

- ``workspace``      — the single v1 workspace (tier field, sweep cadence)
- ``listing``        — tracked listings (marketplace label, URL, price, ...)
- ``snapshot``       — per-listing price/status history (watchlist value)
- ``event``          — price-drop / ending-soon / status-change events
- ``alert``          — delivered alerts, metered against the monthly quota
- ``outbox``         — local outbox (every delivered alert lands here)
- ``usage``          — modeled overage accounting ($0.005/alert beyond quota)

Connection helper: ``connect(db_path)`` opens a connection with foreign keys
on and ``Row`` factory; ``init_db(db_path)`` creates the schema and seeds the
default workspace/listings when the file is fresh.
"""

from __future__ import annotations

import os
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

#: SQLite's signed 64-bit INTEGER bound. A bound parameter above it raises
#: ``sqlite3.OverflowError`` (a 500, not a 400), so any caller that binds a
#: user-supplied integer (e.g. ``LIMIT ?`` / ``OFFSET ?``) must clamp at or
#: below this value before running the statement.
MAX_SQLITE_INT = 2**63 - 1


def is_sqlite_int(value: int) -> bool:
    """``True`` when *value* can be bound as a SQLite INTEGER parameter.

    Every primary key here is a non-negative autoincrement id, so the accepted
    range is ``0 <= value <= MAX_SQLITE_INT``. A user-supplied identifier above
    the bound cannot be bound to ``?`` (``sqlite3.OverflowError`` — a 500, not
    the 400/404 the endpoint documents) and can never name a row, so callers
    check it with this shared predicate instead of clamping.
    """
    return 0 <= value <= MAX_SQLITE_INT


SCHEMA_SQL = """
-- Bidwatch schema (one SQLite file per workspace, at ``BIDWATCH_DB_PATH``).
--
-- Every child table declares a FOREIGN KEY back to its parent and cascades on
-- delete, so the ``PRAGMA foreign_keys = ON`` that ``connect()`` /
-- ``create_app`` set is load-bearing: deleting a tracked listing removes its
-- snapshots and events (they are derived history), and deleting the workspace
-- removes everything that belongs to it — listings, their snapshot/event
-- history, alerts, the outbox, and the monthly quota counters. ``outbox`` is
-- the durable delivery record, so its ``alert_id`` / ``event_id`` links are
-- ``ON DELETE SET NULL`` instead: the delivered payload survives even when the
-- row it pointed at is pruned.

CREATE TABLE IF NOT EXISTS workspace (
    id            INTEGER PRIMARY KEY,
    name          TEXT    NOT NULL,
    tier          TEXT    NOT NULL DEFAULT 'pro'
                  CHECK (tier IN ('free', 'pro', 'business')),
    sweep_interval_seconds INTEGER,
    webhook_url   TEXT,
    created_at    TEXT    NOT NULL
);

CREATE TABLE IF NOT EXISTS listing (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    workspace_id  INTEGER NOT NULL REFERENCES workspace(id) ON DELETE CASCADE,
    title         TEXT    NOT NULL,
    marketplace   TEXT    NOT NULL,
    url           TEXT    NOT NULL,
    status        TEXT    NOT NULL DEFAULT 'active',
    price_cents   INTEGER NOT NULL DEFAULT 0,
    ends_at       TEXT,
    notes         TEXT    NOT NULL DEFAULT '',
    last_swept_at TEXT,
    created_at    TEXT    NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_listing_workspace ON listing(workspace_id);
CREATE INDEX IF NOT EXISTS idx_listing_status ON listing(workspace_id, status);
CREATE INDEX IF NOT EXISTS idx_listing_due ON listing(workspace_id, last_swept_at);

CREATE TABLE IF NOT EXISTS snapshot (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    workspace_id  INTEGER NOT NULL REFERENCES workspace(id) ON DELETE CASCADE,
    listing_id    INTEGER NOT NULL REFERENCES listing(id) ON DELETE CASCADE,
    taken_at      TEXT    NOT NULL,
    price_cents   INTEGER NOT NULL,
    status        TEXT    NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_snapshot_workspace_date ON snapshot(workspace_id, taken_at);
CREATE INDEX IF NOT EXISTS idx_snapshot_listing ON snapshot(listing_id, taken_at);

CREATE TABLE IF NOT EXISTS event (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    workspace_id  INTEGER NOT NULL REFERENCES workspace(id) ON DELETE CASCADE,
    listing_id    INTEGER NOT NULL REFERENCES listing(id) ON DELETE CASCADE,
    kind          TEXT    NOT NULL,
    message       TEXT    NOT NULL,
    prev_cents    INTEGER,
    new_cents     INTEGER,
    created_at    TEXT    NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_event_workspace_date ON event(workspace_id, created_at);
CREATE INDEX IF NOT EXISTS idx_event_listing ON event(listing_id, created_at);

CREATE TABLE IF NOT EXISTS alert (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    workspace_id  INTEGER NOT NULL REFERENCES workspace(id) ON DELETE CASCADE,
    event_id      INTEGER NOT NULL REFERENCES event(id) ON DELETE CASCADE,
    period        TEXT    NOT NULL,
    channel       TEXT    NOT NULL,
    delivered     INTEGER NOT NULL DEFAULT 1 CHECK (delivered IN (0, 1)),
    metered       INTEGER NOT NULL DEFAULT 0 CHECK (metered IN (0, 1)),
    created_at    TEXT    NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_alert_workspace_period ON alert(workspace_id, period);
CREATE INDEX IF NOT EXISTS idx_alert_event ON alert(event_id);

CREATE TABLE IF NOT EXISTS outbox (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    workspace_id  INTEGER NOT NULL REFERENCES workspace(id) ON DELETE CASCADE,
    alert_id      INTEGER REFERENCES alert(id) ON DELETE SET NULL,
    event_id      INTEGER REFERENCES event(id) ON DELETE SET NULL,
    channel       TEXT    NOT NULL,
    payload       TEXT    NOT NULL,
    status        TEXT    NOT NULL DEFAULT 'sent',
    error         TEXT,
    created_at    TEXT    NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_outbox_workspace ON outbox(workspace_id, created_at);

CREATE TABLE IF NOT EXISTS usage (
    workspace_id  INTEGER NOT NULL REFERENCES workspace(id) ON DELETE CASCADE,
    period        TEXT    NOT NULL,
    metered_count INTEGER NOT NULL DEFAULT 0,
    charge_cents  INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (workspace_id, period)
);

CREATE TABLE IF NOT EXISTS watches (
    id                   INTEGER PRIMARY KEY AUTOINCREMENT,
    item_name            TEXT    NOT NULL,
    target_price_cents   INTEGER NOT NULL,
    current_price_cents  INTEGER NOT NULL,
    active               INTEGER NOT NULL DEFAULT 1 CHECK (active IN (0, 1)),
    created_at           TEXT    NOT NULL
);
"""


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def current_period(now: datetime | None = None) -> str:
    """Monthly metering period, e.g. ``2025-06`` (UTC)."""
    now = now or datetime.now(timezone.utc)
    return now.strftime("%Y-%m")


def connect(db_path: str | os.PathLike) -> sqlite3.Connection:
    path = Path(db_path)
    if path.parent and not path.parent.exists() and path.parent != Path("."):
        path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def init_db(db_path: str | os.PathLike, *, seed: bool = True) -> sqlite3.Connection:
    """Open *db_path* and create the schema; seed default data when fresh."""
    conn = connect(db_path)
    conn.executescript(SCHEMA_SQL)
    if seed:
        _seed(conn)
        conn.commit()
    return conn


def _seed(conn: sqlite3.Connection) -> None:
    row = conn.execute("SELECT id FROM workspace LIMIT 1").fetchone()
    if row is not None:
        return
    now = utc_now_iso()
    cur = conn.execute(
        "INSERT INTO workspace (name, tier, sweep_interval_seconds, webhook_url, created_at)"
        " VALUES ('main', 'pro', 3600, NULL, ?)",
        (now,),
    )
    workspace_id = cur.lastrowid
    ends = (datetime.now(timezone.utc) + timedelta(hours=6)).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )
    conn.execute(
        "INSERT INTO listing (workspace_id, title, marketplace, url, status,"
        " price_cents, ends_at, notes, created_at)"
        " VALUES (?, 'Vintage Omega Seamaster', 'ebay', 'https://ebay.test/i/OM1', 'active',"
        " 45000, ?, 'Original box, papers.', ?)",
        (workspace_id, ends, now),
    )
    conn.execute(
        "INSERT INTO listing (workspace_id, title, marketplace, url, status,"
        " price_cents, ends_at, notes, created_at)"
        " VALUES (?, 'Rolex Submariner 16610', 'ebay', 'https://ebay.test/i/SUB2', 'active',"
        " 82500, NULL, 'Serviced 2023.', ?)",
        (workspace_id, now),
    )