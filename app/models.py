"""Bidwatch data access models.

Thin helper layer over ``app.db``: workspace/listing/snapshot/event/alert/
outbox/usage/watch queries plus the derived views the routes need (workspace
value, value history). Timestamps are stored as UTC ISO-8601 strings.

Webhook delivery of new watch alerts is best-effort and deliberately kept out
of this layer: the alert rows inserted here (``insert_watch_alert``) are
notified by the caller via ``app.notifier``.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Mapping
from dataclasses import dataclass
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

    ``taken_at`` is whole-second granularity, so two snapshots of the same
    listing can share a timestamp; exactly one row per (listing, day) may be
    summed or the day's total is inflated. The contributing row is the one with
    the greatest ``(taken_at, id)`` pair — latest timestamp, newest insert.
    """
    rows = conn.execute(
        """
        SELECT date(s.taken_at) AS day, SUM(s.price_cents) AS total
        FROM (
            SELECT s1.* FROM snapshot s1
            WHERE s1.workspace_id = ?
              AND s1.id = (
                  SELECT s2.id FROM snapshot s2
                  WHERE s2.listing_id = s1.listing_id
                    AND date(s2.taken_at) = date(s1.taken_at)
                  ORDER BY s2.taken_at DESC, s2.id DESC
                  LIMIT 1
              )
        ) s
        GROUP BY day
        ORDER BY day ASC
        """,
        (workspace_id,),
    ).fetchall()
    return [(r["day"], r["total"]) for r in rows]


def escape_like(text: str) -> str:
    """Escape ``\\``, ``%`` and ``_`` so text matches literally in a LIKE
    clause that uses ``ESCAPE '\\'``."""
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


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
        sql += (
            " AND (title LIKE ? ESCAPE '\\' OR marketplace LIKE ? ESCAPE '\\'"
            " OR url LIKE ? ESCAPE '\\')"
        )
        like = f"%{escape_like(search)}%"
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
    """Every snapshot for a listing, oldest first.

    ``taken_at`` is whole-second granularity, so same-second rows are ordered by
    ascending ``id`` (insertion order) to keep the result deterministic.
    """
    return conn.execute(
        "SELECT * FROM snapshot WHERE listing_id = ? ORDER BY taken_at ASC, id ASC",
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
    conn: sqlite3.Connection,
    workspace_id: int,
    limit: int = 50,
    kind: str | None = None,
    offset: int = 0,
) -> list[sqlite3.Row]:
    """Events for *workspace_id*, newest first (``created_at DESC, id DESC``).

    ``kind`` optionally restricts to one event kind; ``limit``/``offset`` page
    the matching rows (``offset=0`` keeps the historical behavior).
    """
    sql = "SELECT * FROM event WHERE workspace_id = ?"
    params: list = [workspace_id]
    if kind:
        sql += " AND kind = ?"
        params.append(kind)
    sql += " ORDER BY created_at DESC, id DESC LIMIT ? OFFSET ?"
    params.extend([limit, offset])
    return conn.execute(sql, params).fetchall()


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
    conn: sqlite3.Connection,
    workspace_id: int,
    limit: int = 50,
    offset: int = 0,
    status: str | None = None,
    channel: str | None = None,
    since: str | None = None,
    until: str | None = None,
) -> list[sqlite3.Row]:
    """Outbox rows for *workspace_id*, newest first (``created_at DESC, id DESC``).

    ``status`` optionally restricts to one delivery status and ``channel`` to one
    delivery channel (``outbox``, ``webhook+outbox``, ...). Optional ``since`` /
    ``until`` bound ``created_at`` inclusively (``>=`` / ``<=``); both must
    already be canonical UTC stamps (``%Y-%m-%dT%H:%M:%SZ``) as normalized by
    ``app.alerts._parse_since_until``, and ``None`` leaves the column
    unfiltered. ``limit``/``offset`` page the matching rows.
    """
    where = ["workspace_id = ?"]
    params: list[object] = [workspace_id]
    if status is not None:
        where.append("status = ?")
        params.append(status)
    if channel is not None:
        where.append("channel = ?")
        params.append(channel)
    if since:
        where.append("created_at >= ?")
        params.append(since)
    if until:
        where.append("created_at <= ?")
        params.append(until)
    return conn.execute(
        f"SELECT * FROM outbox WHERE {' AND '.join(where)} "
        "ORDER BY created_at DESC, id DESC LIMIT ? OFFSET ?",
        [*params, limit, offset],
    ).fetchall()


def count_outbox_entries(
    conn: sqlite3.Connection,
    workspace_id: int,
    status: str | None = None,
    channel: str | None = None,
    since: str | None = None,
    until: str | None = None,
) -> int:
    """Count outbox rows for *workspace_id*, filtered by ``status``/``channel``.

    Optional ``since`` / ``until`` bound ``created_at`` inclusively (``>=`` /
    ``<=``); both must already be canonical UTC stamps
    (``%Y-%m-%dT%H:%M:%SZ``) as normalized by ``app.alerts._parse_since_until``,
    and ``None`` leaves the column unfiltered. The where-clause is kept
    identical to :func:`outbox_entries` so the count cannot drift from the list.
    Mirrors :func:`count_listings`: ``SELECT COUNT(*) AS n`` then ``row["n"]``.
    """
    where = ["workspace_id = ?"]
    params: list[object] = [workspace_id]
    if status is not None:
        where.append("status = ?")
        params.append(status)
    if channel is not None:
        where.append("channel = ?")
        params.append(channel)
    if since:
        where.append("created_at >= ?")
        params.append(since)
    if until:
        where.append("created_at <= ?")
        params.append(until)
    row = conn.execute(
        f"SELECT COUNT(*) AS n FROM outbox WHERE {' AND '.join(where)}", params
    ).fetchone()
    return row["n"]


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


# ---------------------------------------------------------------- watch / alert

#: Watch/alert DDL, applied on top of ``SCHEMA_SQL`` by :func:`init_watch_db`.
#:
#: ``watch`` tracks a marketplace URL with a target price; ``watch_alert``
#: records each fetched price that fell below it. The alert table is named
#: ``watch_alert`` — ``alert`` is already taken by the delivery/metering table
#: in ``app.db.SCHEMA_SQL`` (``workspace_id`` / ``event_id`` / ``period`` /
#: ``channel``), so the watch feature keeps its own table. Its
#: ``REFERENCES watch(id) ON DELETE CASCADE`` is enforced because the shared
#: connection runs ``PRAGMA foreign_keys = ON``.
WATCH_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS watch (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    url          TEXT    NOT NULL,
    target_price NUMERIC NOT NULL,
    current_price_cents INTEGER,
    currency     TEXT    NOT NULL DEFAULT 'USD',
    active       INTEGER NOT NULL DEFAULT 1,
    created_at   TEXT    NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_watch_active ON watch(active, created_at);

CREATE TABLE IF NOT EXISTS watch_alert (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    watch_id   INTEGER NOT NULL REFERENCES watch(id) ON DELETE CASCADE,
    old_price  NUMERIC,
    new_price  NUMERIC NOT NULL,
    created_at TEXT    NOT NULL,
    dismissed_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_watch_alert_watch ON watch_alert(watch_id, created_at);
"""


def init_watch_db(conn: sqlite3.Connection) -> None:
    """Create the ``watch`` / ``watch_alert`` tables on *conn* (idempotent)."""
    conn.executescript(WATCH_SCHEMA_SQL)
    for ddl in (
        "ALTER TABLE watch ADD COLUMN current_price_cents INTEGER",
        "ALTER TABLE watch ADD COLUMN ends_at TEXT",
        "ALTER TABLE watch ADD COLUMN ending_soon_notified_at TEXT",
        "ALTER TABLE watch_alert ADD COLUMN dismissed_at TEXT",
    ):
        try:
            conn.execute(ddl)
        except sqlite3.OperationalError:
            pass
    conn.commit()


def init_db(app) -> None:
    """Create the watch/alert tables against *app*'s shared connection.

    ``create_app`` calls :func:`init_watch_db` directly; this wrapper is for
    callers (and tests) that hand over the app instead of its connection.
    """
    conn = getattr(app, "db_conn", None)
    if conn is None:
        conn = app
    init_watch_db(conn)


def create_watch(
    conn: sqlite3.Connection,
    *,
    url: str,
    target_price: float,
    currency: str = "USD",
    active: bool = True,
) -> sqlite3.Row | None:
    """Insert a watch and return the stored row (``active`` normalized to 0/1)."""
    cur = conn.execute(
        "INSERT INTO watch (url, target_price, currency, active, created_at)"
        " VALUES (?, ?, ?, ?, ?)",
        (url, target_price, currency, 1 if active else 0, utc_now_iso()),
    )
    return get_watch(conn, cur.lastrowid)


def list_active_watches(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """Enabled watches, newest first (``created_at DESC, id DESC``)."""
    return conn.execute(
        "SELECT * FROM watch WHERE active = 1 ORDER BY created_at DESC, id DESC"
    ).fetchall()


_WATCH_SORT_COLUMNS = {
    "created_at": "created_at",
    "target_price": "target_price",
    "url": "url",
}
_WATCH_SORT_ORDERS = {"asc": "ASC", "desc": "DESC"}


def list_watches_filtered(
    conn: sqlite3.Connection,
    *,
    active: bool | None,
    q: str | None = None,
    currency: str | None = None,
    has_current_price: bool | None = None,
    since: str | None = None,
    until: str | None = None,
    sort: str = "created_at",
    order: str = "desc",
    limit: int | None = None,
    offset: int = 0,
) -> list[sqlite3.Row]:
    """Watches with optional ``active`` / ``q`` / ``currency`` filters.

    Optional ``q`` applies a case-insensitive substring match on ``url``.
    Empty/whitespace ``q`` is ignored. Optional ``currency`` is a
    case-insensitive exact match on the ``currency`` column. Optional
    ``has_current_price`` keeps only watches with a priced sweep
    (``current_price_cents IS NOT NULL``) when ``True`` and only watches
    never priced (``current_price_cents IS NULL``) when ``False``; ``None``
    (default) leaves the column unfiltered. Optional ``since`` / ``until``
    bound ``created_at`` inclusively (``>=`` / ``<=``); both must already be
    canonical UTC stamps (``%Y-%m-%dT%H:%M:%SZ``) as normalized by
    ``app.alerts._parse_since_until``, and ``None`` leaves the column
    unfiltered. ``sort`` / ``order`` must already
    be validated by the caller (whitelist only — never raw SQL fragments).
    ``limit`` / ``offset`` paginate after ordering. A ``limit`` pages with
    ``LIMIT ? OFFSET ?``; a lone non-zero ``offset`` skips that many rows with
    SQLite's "no limit" spelling ``LIMIT -1 OFFSET ?``; supplying neither (or
    ``offset=0``) adds no clause at all, so the default dump is unchanged.
    """
    needle = (q or "").strip()
    clauses: list[str] = []
    params: list[object] = []
    if active is not None:
        clauses.append("active = ?")
        params.append(1 if active else 0)
    if needle:
        clauses.append("LOWER(url) LIKE ? ESCAPE '\\'")
        params.append(f"%{escape_like(needle.casefold())}%")
    if currency:
        clauses.append("LOWER(currency) = ?")
        params.append(currency.casefold())
    if has_current_price is not None:
        if has_current_price:
            clauses.append("current_price_cents IS NOT NULL")
        else:
            clauses.append("current_price_cents IS NULL")
    if since:
        clauses.append("created_at >= ?")
        params.append(since)
    if until:
        clauses.append("created_at <= ?")
        params.append(until)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    column = _WATCH_SORT_COLUMNS.get(sort, "created_at")
    direction = _WATCH_SORT_ORDERS.get(order, "DESC")
    sql = f"SELECT * FROM watch {where} ORDER BY {column} {direction}, id DESC"
    if limit is not None:
        sql += " LIMIT ? OFFSET ?"
        params.extend([int(limit), int(offset)])
    elif offset:
        sql += " LIMIT -1 OFFSET ?"
        params.append(int(offset))
    return conn.execute(sql, params).fetchall()


def get_watch(conn: sqlite3.Connection, watch_id: int) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM watch WHERE id = ?", (watch_id,)).fetchone()


def update_watch(
    conn: sqlite3.Connection,
    watch_id: int,
    *,
    target_price: float | None = None,
    active: bool | None = None,
    currency: str | None = None,
) -> sqlite3.Row | None:
    """Patch ``target_price`` / ``active`` / ``currency``; ``None`` if missing."""
    row = get_watch(conn, watch_id)
    if row is None:
        return None
    new_target = row["target_price"] if target_price is None else target_price
    new_active = row["active"] if active is None else (1 if active else 0)
    new_currency = row["currency"] if currency is None else currency
    conn.execute(
        "UPDATE watch SET target_price = ?, active = ?, currency = ? WHERE id = ?",
        (new_target, new_active, new_currency, watch_id),
    )
    return get_watch(conn, watch_id)


def delete_watch(conn: sqlite3.Connection, watch_id: int) -> bool:
    """Delete a watch (its alerts cascade); ``True`` when a row was removed."""
    cur = conn.execute("DELETE FROM watch WHERE id = ?", (watch_id,))
    return cur.rowcount > 0


def insert_watch_alert(
    conn: sqlite3.Connection,
    *,
    watch_id: int,
    old_price: float | None,
    new_price: float,
    created_at: str | None = None,
) -> sqlite3.Row | None:
    """Record one price-drop alert and return the stored row.

    Named ``insert_watch_alert`` (not ``insert_alert``): :func:`insert_alert`
    above already inserts the delivery/metering alert row, so the watch alert
    keeps its own name rather than shadowing it.
    """
    cur = conn.execute(
        "INSERT INTO watch_alert (watch_id, old_price, new_price, created_at)"
        " VALUES (?, ?, ?, ?)",
        (watch_id, old_price, new_price, created_at or utc_now_iso()),
    )
    return conn.execute(
        "SELECT * FROM watch_alert WHERE id = ?", (cur.lastrowid,)
    ).fetchone()


def restore_watch_alert(
    conn: sqlite3.Connection, alert_id: int
) -> sqlite3.Row | None:
    """Clear the dismissed state of one watch alert.

    Returns the refreshed row, or ``None`` when no alert has that id. The
    inverse of the dismiss path (which sets ``dismissed_at``); no other column
    is touched.
    """
    row = conn.execute(
        "SELECT * FROM watch_alert WHERE id = ?", (alert_id,)
    ).fetchone()
    if row is None:
        return None
    conn.execute(
        "UPDATE watch_alert SET dismissed_at = NULL WHERE id = ?", (alert_id,)
    )
    conn.commit()
    return conn.execute(
        "SELECT * FROM watch_alert WHERE id = ?", (alert_id,)
    ).fetchone()


def watch_alert_export_row(row) -> dict:
    """Map a ``watch_alert`` row to the ``/api/alerts/export.csv`` columns.

    ``dismissed`` is derived from ``dismissed_at`` (``True`` once the alert has
    been dismissed, ``False`` while it is still open); the remaining values are
    passed through unchanged.
    """
    return {
        "id": row["id"],
        "watch_id": row["watch_id"],
        "old_price": row["old_price"],
        "new_price": row["new_price"],
        "dismissed": bool(row["dismissed_at"]),
        "created_at": row["created_at"],
    }


# ---------------------------------------------------------------- tracked watches


@dataclass(frozen=True)
class Watch:
    """A tracked price watch (row of the ``watches`` table).

    ``active`` is stored as the raw-SQLite INTEGER 0/1 and exposes the ``bool``
    here; timestamps stay UTC ISO-8601 strings like every other table.
    """

    id: int
    item_name: str
    target_price_cents: int
    current_price_cents: int
    active: bool
    created_at: str

    @classmethod
    def from_row(cls, row) -> "Watch":
        return cls(
            id=row["id"],
            item_name=row["item_name"],
            target_price_cents=row["target_price_cents"],
            current_price_cents=row["current_price_cents"],
            active=bool(row["active"]),
            created_at=row["created_at"],
        )

    @property
    def triggered(self) -> bool:
        return evaluate_watch(self)

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "item_name": self.item_name,
            "target_price_cents": self.target_price_cents,
            "current_price_cents": self.current_price_cents,
            "active": self.active,
            "created_at": self.created_at,
            "triggered": self.triggered,
        }


def _watch_field(watch, name: str):
    """Read *name* off a :class:`Watch` (attribute) or a row (mapping key)."""
    if isinstance(watch, Mapping):
        return watch[name]
    if hasattr(watch, name):
        return getattr(watch, name)
    return watch[name]


def evaluate_watch(watch) -> bool:
    """Pure trigger predicate for a watch: fire only while active and reached.

    ``watch`` is any object exposing ``active`` / ``current_price_cents`` /
    ``target_price_cents`` (a :class:`Watch`, a dict, or a ``sqlite3.Row``).
    Returns ``True`` only when the watch is active and the current price has
    fallen to (or below) the target — an equal price triggers.
    """
    if not _watch_field(watch, "active"):
        return False
    return int(_watch_field(watch, "current_price_cents")) <= int(
        _watch_field(watch, "target_price_cents")
    )


def insert_watch(
    conn: sqlite3.Connection,
    *,
    item_name: str,
    target_price_cents: int,
    current_price_cents: int | None = None,
    active: bool = True,
    created_at: str | None = None,
) -> int:
    """Insert a tracked watch; ``current_price_cents`` defaults to the target.

    Distinct from :func:`create_watch`, which stores the URL/target ``watch``
    row used by the fetch-and-alert job; this helper writes the ``watches``
    table the :class:`Watch` dataclass reads back.
    """
    if current_price_cents is None:
        current_price_cents = target_price_cents
    cur = conn.execute(
        "INSERT INTO watches (item_name, target_price_cents, current_price_cents,"
        " active, created_at) VALUES (?, ?, ?, ?, ?)",
        (
            item_name,
            target_price_cents,
            current_price_cents,
            1 if active else 0,
            created_at or utc_now_iso(),
        ),
    )
    conn.commit()
    return cur.lastrowid


def list_watches(conn: sqlite3.Connection) -> list[Watch]:
    rows = conn.execute("SELECT * FROM watches ORDER BY id ASC").fetchall()
    return [Watch.from_row(row) for row in rows]


def get_tracked_watch(conn: sqlite3.Connection, watch_id: int) -> Watch | None:
    """Fetch a tracked watch by id; ``None`` when absent.

    Named ``get_tracked_watch`` (not ``get_watch``): :func:`get_watch` above
    already reads back the URL/target ``watch`` row inserted by
    :func:`create_watch`, so the dataclass view over ``watches`` keeps its own
    name rather than shadowing it.
    """
    row = conn.execute("SELECT * FROM watches WHERE id = ?", (watch_id,)).fetchone()
    return Watch.from_row(row) if row is not None else None


def delete_tracked_watch(conn: sqlite3.Connection, watch_id: int) -> bool:
    """Hard-delete a tracked watch; ``False`` when no such row existed.

    Kept separate from :func:`delete_watch`, which removes the ``watch`` row
    (and cascades to ``watch_alert``).
    """
    cur = conn.execute("DELETE FROM watches WHERE id = ?", (watch_id,))
    conn.commit()
    return cur.rowcount > 0


# ---------------------------------------------------------------- alert export


#: Header row for ``GET /api/alerts/export.csv`` (one ``watch_alert`` per line).
ALERT_CSV_HEADER = ("id", "watch_id", "old_price", "new_price", "dismissed", "created_at")


def alert_csv_row(row) -> tuple:
    """Serialize one ``watch_alert`` row as CSV cells.

    ``dismissed`` is the boolean text form (``true`` / ``false``) derived from
    the nullable ``dismissed_at`` column, matching the export contract.
    """
    dismissed_at = row["dismissed_at"] if "dismissed_at" in row.keys() else None
    return (
        row["id"],
        row["watch_id"],
        row["old_price"],
        row["new_price"],
        "true" if dismissed_at is not None else "false",
        row["created_at"],
    )


def alerts_csv(rows) -> str:
    """Render ``watch_alert`` rows as the ``/api/alerts/export.csv`` text.

    ``ALERT_CSV_HEADER`` is always emitted first, so an empty *rows* still
    yields the header line; one :func:`alert_csv_row` line follows per row.
    Lines use the standard CRLF terminator and the text ends with a trailing
    newline.
    """
    import csv
    import io

    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(ALERT_CSV_HEADER)
    for row in rows:
        writer.writerow(alert_csv_row(row))
    return buffer.getvalue()


def alert_csv_text(rows) -> str:
    """Render ``watch_alert`` rows as the export CSV body (header included).

    Uses :data:`ALERT_CSV_HEADER` and :func:`alert_csv_row`, so the header and
    every cell stay in one place; rows arrive already ordered by the caller.
    """
    import csv
    import io

    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(ALERT_CSV_HEADER)
    for row in rows:
        writer.writerow(alert_csv_row(row))
    return buffer.getvalue()