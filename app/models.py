"""Bidwatch data access models.

Thin helper layer over ``app.db``: workspace/listing/snapshot/event/alert/
outbox/usage queries plus the derived views the routes need (workspace value,
value history). Timestamps are stored as UTC ISO-8601 strings.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone

from app.db import current_period, utc_now_iso


# ---------------------------------------------------------------- workspace


def get_workspace(conn: sqlite3.Connection) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM workspace ORDER BY id LIMIT 1").fetchone()


def get_workspace_or_404(conn: sqlite3.Connection) -> sqlite3.Row:
    ws = get_workspace(conn)
    if ws is None:
        raise RuntimeError("workspace row missing (init_db did not seed?)")
    return ws


def workspace_value(conn: sqlite3.Connection, workspace_id: int) -> int:
    """Total value of active listings (cents)."""
    row = conn.execute(
        "SELECT COALESCE(SUM(price_cents), 0) AS total FROM listing"
        " WHERE workspace_id = ? AND status != 'ended'",
        (workspace_id,),
    ).fetchone()
    return row["total"]


def value_history(
    conn: sqlite3.Connection, workspace_id: int
) -> list[tuple[str, int]]:
    """Per-workspace watchlist value history, one point per sweep day.

    For each day with snapshots, the value is the sum of every listing's most
    recent snapshot price on that day (UTC).
    """
    rows = conn.execute(
        """
        SELECT date(s.taken_at) AS day, SUM(s.price_cents) AS total
        FROM (
            SELECT s1.* FROM snapshot s1
            WHERE s1.workspace_id = ?
              AND s1.taken_at = (
                  SELECT MAX(s2.taken_at) FROM snapshot s2
                  WHERE s2.listing_id = s1.listing_id
                    AND date(s2.taken_at) = date(s1.taken_at)
              )
        ) s
        GROUP BY day
        ORDER BY day ASC
        """,
        (workspace_id,),
    ).fetchall()
    return [(r["day"], r["total"]) for r in rows]


# ---------------------------------------------------------------- listing


def list_listings(
    conn: sqlite3.Connection,
    workspace_id: int,
    search: str = "",
) -> list[sqlite3.Row]:
    sql = (
        "SELECT * FROM listing WHERE workspace_id = ?"
    )
    params: list = [workspace_id]
    if search:
        sql += " AND (title LIKE ? OR marketplace LIKE ? OR url LIKE ?)"
        like = f"%{search}%"
        params.extend([like, like, like])
    sql += " ORDER BY title COLLATE NOCASE ASC"
    return conn.execute(sql, params).fetchall()


def get_listing(
    conn: sqlite3.Connection, listing_id: int
) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM listing WHERE id = ?", (listing_id,)
    ).fetchone()


def count_listings(conn: sqlite3.Connection, workspace_id: int) -> int:
    row = conn.execute(
        "SELECT COUNT(*) AS n FROM listing WHERE workspace_id = ?", (workspace_id,)
    ).fetchone()
    return row["n"]


def insert_listing(
    conn: sqlite3.Connection,
    *,
    workspace_id: int,
    title: str,
    marketplace: str,
    url: str,
    price_cents: int = 0,
    ends_at: str | None = None,
    notes: str = "",
) -> int:
    cur = conn.execute(
        "INSERT INTO listing (workspace_id, title, marketplace, url, status,"
        " price_cents, ends_at, notes, created_at)"
        " VALUES (?, ?, ?, ?, 'active', ?, ?, ?, ?)",
        (workspace_id, title, marketplace, url, price_cents, ends_at, notes, utc_now_iso()),
    )
    return cur.lastrowid


def update_listing(
    conn: sqlite3.Connection,
    listing_id: int,
    **fields,
) -> None:
    allowed = {"title", "marketplace", "url", "status", "price_cents", "ends_at", "notes"}
    cols = [k for k in fields if k in allowed]
    if not cols:
        return
    sets = ", ".join(f"{c} = ?" for c in cols)
    params = [fields[c] for c in cols] + [listing_id]
    conn.execute(f"UPDATE listing SET {sets} WHERE id = ?", params)


# ---------------------------------------------------------------- sweep

def due_listings(
    conn: sqlite3.Connection,
    workspace_id: int,
    cadence_seconds: int,
    now: datetime | None = None,
) -> list[sqlite3.Row]:
    """Active listings whose last sweep is at least *cadence_seconds* old.

    Listings never swept (``last_swept_at IS NULL``) are always due.
    """
    now = now or datetime.now(timezone.utc)
    cutoff = (now - timedelta(seconds=cadence_seconds)).strftime("%Y-%m-%dT%H:%M:%SZ")
    return conn.execute(
        "SELECT * FROM listing WHERE workspace_id = ? AND status != 'ended'"
        " AND (last_swept_at IS NULL OR last_swept_at <= ?) ORDER BY id",
        (workspace_id, cutoff),
    ).fetchall()


def mark_swept(conn: sqlite3.Connection, listing_ids: list[int], when: str | None = None) -> None:
    when = when or utc_now_iso()
    conn.executemany(
        "UPDATE listing SET last_swept_at = ? WHERE id = ?",
        [(when, lid) for lid in listing_ids],
    )


# ---------------------------------------------------------------- snapshot


def insert_snapshot(
    conn: sqlite3.Connection,
    *,
    workspace_id: int,
    listing_id: int,
    price_cents: int,
    status: str,
    taken_at: str | None = None,
) -> int:
    taken_at = taken_at or utc_now_iso()
    cur = conn.execute(
        "INSERT INTO snapshot (workspace_id, listing_id, taken_at, price_cents, status)"
        " VALUES (?, ?, ?, ?, ?)",
        (workspace_id, listing_id, taken_at, price_cents, status),
    )
    return cur.lastrowid


def listing_snapshots(
    conn: sqlite3.Connection, listing_id: int
) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM snapshot WHERE listing_id = ? ORDER BY taken_at ASC",
        (listing_id,),
    ).fetchall()


# ---------------------------------------------------------------- event


def insert_event(
    conn: sqlite3.Connection,
    *,
    workspace_id: int,
    listing_id: int,
    kind: str,
    message: str,
    prev_cents: int | None = None,
    new_cents: int | None = None,
    created_at: str | None = None,
) -> int:
    cur = conn.execute(
        "INSERT INTO event (workspace_id, listing_id, kind, message, prev_cents,"
        " new_cents, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            workspace_id,
            listing_id,
            kind,
            message,
            prev_cents,
            new_cents,
            created_at or utc_now_iso(),
        ),
    )
    return cur.lastrowid


def workspace_events(
    conn: sqlite3.Connection, workspace_id: int, limit: int = 50
) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM event WHERE workspace_id = ? ORDER BY created_at DESC, id DESC LIMIT ?",
        (workspace_id, limit),
    ).fetchall()


def listing_events(
    conn: sqlite3.Connection, listing_id: int, limit: int = 50
) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM event WHERE listing_id = ? ORDER BY created_at DESC, id DESC LIMIT ?",
        (listing_id, limit),
    ).fetchall()


# ---------------------------------------------------------------- alert/outbox/usage


def delivered_alerts_in_period(
    conn: sqlite3.Connection, workspace_id: int, period: str
) -> int:
    row = conn.execute(
        "SELECT COUNT(*) AS n FROM alert WHERE workspace_id = ? AND period = ? AND delivered = 1",
        (workspace_id, period),
    ).fetchone()
    return row["n"]


def insert_alert(
    conn: sqlite3.Connection,
    *,
    workspace_id: int,
    event_id: int,
    period: str,
    channel: str,
    delivered: bool = True,
    metered: bool = False,
    created_at: str | None = None,
) -> int:
    cur = conn.execute(
        "INSERT INTO alert (workspace_id, event_id, period, channel, delivered, metered,"
        " created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            workspace_id,
            event_id,
            period,
            channel,
            1 if delivered else 0,
            1 if metered else 0,
            created_at or utc_now_iso(),
        ),
    )
    return cur.lastrowid


def insert_outbox(
    conn: sqlite3.Connection,
    *,
    workspace_id: int,
    alert_id: int | None,
    event_id: int,
    channel: str,
    payload: str,
    status: str = "sent",
    error: str | None = None,
    created_at: str | None = None,
) -> int:
    cur = conn.execute(
        "INSERT INTO outbox (workspace_id, alert_id, event_id, channel, payload, status,"
        " error, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (
            workspace_id,
            alert_id,
            event_id,
            channel,
            payload,
            status,
            error,
            created_at or utc_now_iso(),
        ),
    )
    return cur.lastrowid


def outbox_entries(
    conn: sqlite3.Connection, workspace_id: int, limit: int = 50
) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM outbox WHERE workspace_id = ? ORDER BY created_at DESC, id DESC LIMIT ?",
        (workspace_id, limit),
    ).fetchall()


def usage_row(conn: sqlite3.Connection, workspace_id: int, period: str):
    return conn.execute(
        "SELECT * FROM usage WHERE workspace_id = ? AND period = ?",
        (workspace_id, period),
    ).fetchone()


def bump_usage(
    conn: sqlite3.Connection,
    workspace_id: int,
    period: str,
    charge_cents: int = 0,
) -> None:
    conn.execute(
        """
        INSERT INTO usage (workspace_id, period, metered_count, charge_cents)
        VALUES (?, ?, 1, ?)
        ON CONFLICT(workspace_id, period) DO UPDATE SET
            metered_count = metered_count + 1,
            charge_cents = charge_cents + ?
        """,
        (workspace_id, period, charge_cents, charge_cents),
    )