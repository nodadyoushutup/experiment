"""Bidwatch alerts: event → alert delivery + quota metering.

Delivery pipeline (per sweep pass, called by the worker):

1. Collect ``event`` rows newer than the workspace's last delivered alert
   (the event-id cursor), oldest first.
2. For each event, deliver an alert to the configured channels:
   - **webhook** — ``BIDWATCH_ALERT_WEBHOOK_URL`` via the pluggable transport
     (``RecordingTransport`` in tests, ``httpx`` in production). The POST body
     carries *only* the watch-alert fields ``watch_id``, ``title``,
     ``current_price``, ``threshold`` and ``timestamp`` (prices are numbers,
     the timestamp is ISO-8601 UTC); the outbox/event fields stay local to the
     outbox instead of being merged into the POST. It uses
     ``BIDWATCH_ALERT_WEBHOOK_TIMEOUT`` seconds and is retried **once** on a 5xx
     response; an unset URL or a failing webhook is logged and skipped;
   - **local outbox** — every delivered alert is appended to the ``outbox``
     table (the local outbox is the always-on channel) and keeps the original
     event payload.
3. Meter against the monthly quota (``BIDWATCH_ALERT_QUOTA_MONTHLY`` per
   workspace per month): alerts within quota are free; alerts beyond quota are
   *metered* at ``BIDWATCH_ALERT_UNIT_PRICE`` ($0.005 modeled charge each,
   rounded half-up to whole cents with a minimum of 1 cent for any positive
   rate — so the ``$0.005`` default charges 1¢ per over-quota alert, and a ``0``
   rate disables the charge) and counted in the ``usage`` table. The alert is
   still delivered — usage-based metering ties price to actual usage instead of
   dropping noisy months — but the delivered/metered split is recorded so an
   over-quota month is visible.
   Set ``BIDWATCH_OVER_QUOTA = suppress|meter`` (default ``meter``) to choose.

The delivered-alert count per workspace per period is the metering unit: one
alert per event (channels don't multiply the count).
"""

from __future__ import annotations

import csv
import io
import json
import logging
from datetime import datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal
from enum import Enum

from flask import Blueprint, current_app, jsonify, request

import app.models as models
from app.db import MAX_SQLITE_INT, current_period, is_sqlite_int
from app.models import delivered_alerts_in_period

#: The alert API blueprint (``/api/alerts``). The alert-only read/write
#: endpoints live in this module; the watch-scoped routes stay on the watches
#: blueprint in ``app/watches.py``.
alerts_bp = Blueprint("watch_alerts", __name__, url_prefix="/api/alerts")

logger = logging.getLogger(__name__)


def _alert_json(row) -> dict:
    """Serialize a ``watch_alert`` row."""
    keys = row.keys()
    dismissed_at = row["dismissed_at"] if "dismissed_at" in keys else None
    return {
        "id": row["id"],
        "watch_id": row["watch_id"],
        "old_price": row["old_price"],
        "new_price": row["new_price"],
        "created_at": row["created_at"],
        "dismissed_at": dismissed_at,
        "dismissed": dismissed_at is not None,
    }


def _outbox_entry_json(row) -> dict:
    """Serialize an ``outbox`` row for ``GET /api/alerts/outbox``.

    ``payload`` is stored as text; it is returned as parsed JSON when the stored
    string is valid JSON, otherwise verbatim as the raw string.
    """
    payload = row["payload"]
    try:
        parsed = json.loads(payload)
    except (TypeError, ValueError):
        parsed = payload
    return {
        "id": row["id"],
        "alert_id": row["alert_id"],
        "event_id": row["event_id"],
        "channel": row["channel"],
        "status": row["status"],
        "error": row["error"],
        "created_at": row["created_at"],
        "payload": parsed,
    }


def _item_name(watch) -> str:
    """Human-readable label for *watch*: its URL's last non-empty segment.

    The ``watch`` table stores no ``item_name`` column, so the label is derived
    from the marketplace URL; when the URL carries no path segment at all the
    URL string itself is the fallback.
    """
    url = watch["url"] or ""
    path = url.split("?", 1)[0].split("#", 1)[0]
    segments = [segment for segment in path.split("/") if segment]
    return segments[-1] if segments else url


def _parse_paging(args) -> tuple[int | None, int, tuple | None]:
    """Parse the shared ``limit``/``offset`` query params for list endpoints.

    Returns ``(limit, offset, error)``: *limit* is ``None`` when the parameter
    was absent (each caller decides its own default), *offset* defaults to
    ``0``, and *error* is a ready-to-return ``(payload, status)`` tuple when a
    value is not an integer in range — otherwise ``None``. ``limit`` must be
    ``1..100`` and ``offset`` must be ``0..MAX_SQLITE_INT``; the upper bound
    keeps an oversized offset from overflowing SQLite's INTEGER (500).
    """
    limit: int | None = None
    offset = 0
    if "limit" in args:
        raw_limit = (args.get("limit") or "").strip()
        try:
            limit = int(raw_limit)
        except ValueError:
            return None, 0, ({"errors": ["limit must be an integer 1..100"]}, 400)
        if limit < 1 or limit > 100:
            return None, 0, ({"errors": ["limit must be an integer 1..100"]}, 400)
    if "offset" in args:
        raw_offset = (args.get("offset") or "").strip()
        try:
            offset = int(raw_offset)
        except ValueError:
            return None, 0, (
                {"errors": [f"offset must be an integer 0..{MAX_SQLITE_INT}"]},
                400,
            )
        if offset < 0 or offset > MAX_SQLITE_INT:
            return None, 0, (
                {"errors": [f"offset must be an integer 0..{MAX_SQLITE_INT}"]},
                400,
            )
    return limit, offset, None


def _ending_soon_alert_json(watch) -> dict:
    """Shape a fired ending-soon alert for ``GET /api/alerts``."""
    cents = watch["current_price_cents"] if "current_price_cents" in watch.keys() else None
    return {
        "watch_id": watch["id"],
        "title": _item_name(watch),
        "current_price": None if cents is None else cents / 100.0,
        "ends_at": watch["ends_at"] if "ends_at" in watch.keys() else None,
        "fired_at": watch["ending_soon_notified_at"],
    }



def _parse_since_until():
    """Parse optional ``since``/``until`` ISO timestamps; return bounds or error.

    Returns ``(since, until, error_response)``. Each bound is parsed to an
    instant, normalized to canonical UTC (``%Y-%m-%dT%H:%M:%SZ``, byte-identical
    to :func:`app.db.utc_now_iso`) and compared with the stored
    ``created_at`` / ``ending_soon_notified_at`` strings as instants: an
    offset (``+HH:MM``), ``Z``, ``+00:00``, a date-only value and a space
    separator all denote the same instant, so ``since``/``until`` are ordered
    as instants too. A naive value is read as UTC.
    """
    since = (request.args.get("since") or "").strip() or None
    until = (request.args.get("until") or "").strip() or None
    parsed: dict[str, datetime] = {}
    for label, raw in (("since", since), ("until", until)):
        if raw is None:
            continue
        # Query strings turn "+" into a space and may use a space for "T";
        # try both separators so every equivalent spelling parses.
        for sep in ("+", "T"):
            candidate = raw.replace(" ", sep).replace("Z", "+00:00")
            try:
                parsed[label] = _as_utc(datetime.fromisoformat(candidate))
                break
            except (ValueError, OverflowError):
                # ``OverflowError``: an extreme UTC offset (e.g.
                # ``0001-01-01T00:00:00+23:59``) shifts the instant past the
                # representable ``datetime`` range, so normalizing it in
                # ``_as_utc`` raises. That is just as invalid as a malformed
                # string — without this it escaped as a 500.
                continue
        else:
            return None, None, (jsonify({"errors": [f"{label} must be an ISO-8601 timestamp"]}), 400)
    if "since" in parsed and "until" in parsed and parsed["since"] > parsed["until"]:
        return None, None, (jsonify({"errors": ["since must be <= until"]}), 400)
    canonical = "%Y-%m-%dT%H:%M:%SZ"
    return (
        parsed["since"].strftime(canonical) if "since" in parsed else None,
        parsed["until"].strftime(canonical) if "until" in parsed else None,
        None,
    )


def _price_drop_query(filters: dict, params: list[object]) -> tuple[list[dict], int]:
    """Run a filtered ``watch_alert`` query; return ``(alerts, total)``.

    *filters* is the dict produced by :func:`_price_drop_filter_args` (its
    ``watch_id`` key is optional and may be ``None`` when the endpoint scopes
    the query another way). ``params`` is prepended before the filter values
    so callers can add their own leading predicates (``params + [...]``).
    ``include_dismissed`` decides whether soft-dismissed rows are included.

    Shared by ``GET /api/alerts`` and ``GET /api/watches/<id>/alerts`` so the
    two cannot disagree about filter semantics, sort direction, or pagination.
    """
    conn = current_app.db_conn
    where = ["1=1"] if filters["include_dismissed"] else ["dismissed_at IS NULL"]
    where_params: list[object] = []
    if filters["watch_id"] is not None:
        where.append("watch_id = ?")
        where_params.append(filters["watch_id"])
    if filters["since"]:
        where.append("created_at >= ?")
        where_params.append(filters["since"])
    if filters["until"]:
        where.append("created_at <= ?")
        where_params.append(filters["until"])
    where_sql = " AND ".join(where)
    total = conn.execute(
        f"SELECT COUNT(*) FROM watch_alert WHERE {where_sql}",
        [*params, *where_params],
    ).fetchone()[0]
    sort_column = "new_price" if filters["sort"] == "price" else "created_at"
    direction = "ASC" if filters["order"] == "asc" else "DESC"
    limit = filters["limit"] if filters["limit"] is not None else 50
    rows = conn.execute(
        f"SELECT * FROM watch_alert WHERE {where_sql} "
        f"ORDER BY {sort_column} {direction}, id {direction} "
        "LIMIT ? OFFSET ?",
        [*params, *where_params, limit, filters["offset"]],
    ).fetchall()
    return [_alert_json(row) for row in rows], int(total)


def _parse_alert_filters(default_type: str = "ending_soon"):
    """Parse the shared alert list filters; return (filters, error_response).

    ``filters`` carries ``type`` (default *default_type*), ``watch_id``, the
    ``since``/``until`` bounds and ``include_dismissed``, parsed and validated
    like on ``list_alerts`` (kept for parity; ``sort``/``order``/``limit``/
    ``offset`` stay out of the helper as they are not relevant to counting —
    ``include_dismissed`` only validates the param, counting ignores it).
    """
    alert_type = (request.args.get("type") or "").strip().lower() or default_type
    watch_id = None
    if "watch_id" in request.args:
        raw_watch_id = (request.args.get("watch_id") or "").strip()
        try:
            watch_id = int(raw_watch_id)
        except ValueError:
            watch_id = None
        # An id outside SQLite's INTEGER range can never name a row and would
        # raise ``sqlite3.OverflowError`` (a 500) when bound to ``?``, so it is
        # rejected exactly like a non-integer value.
        if watch_id is None or not is_sqlite_int(watch_id):
            return None, (
                jsonify({"errors": ["watch_id must be an integer"]}),
                400,
            )
    since, until, range_err = _parse_since_until()
    if range_err is not None:
        return None, range_err
    include_dismissed, dismissed_err = _include_dismissed_arg()
    if dismissed_err is not None:
        return None, dismissed_err
    return {
        "type": alert_type,
        "watch_id": watch_id,
        "since": since,
        "until": until,
        "include_dismissed": include_dismissed,
    }, None


def _include_dismissed_arg() -> tuple[bool, tuple | None]:
    """Parse the optional ``include_dismissed`` query param.

    Returns ``(include_dismissed, error_response)``. Accepted spellings mirror
    the other boolean args: absent/``0``/``false``/``no`` mean ``False`` and
    ``1``/``true``/``yes`` mean ``True``; anything else is a ready-to-return
    ``400`` error tuple.
    """
    raw = (request.args.get("include_dismissed") or "").strip().lower()
    if raw in ("", "0", "false", "no"):
        return False, None
    if raw in ("1", "true", "yes"):
        return True, None
    return None, (jsonify({"errors": ["include_dismissed must be 1, 0, true, or false"]}), 400)


#: The alert ``type`` vocabulary shared by every alert read endpoint. An
#: unknown value matches no rows: the list and summary endpoints report an
#: empty result and ``GET /api/alerts/<id>`` answers ``404``.
ALERT_TYPES = ("price_drop", "ending_soon")


def _type_arg() -> str:
    """Read the optional ``type`` query param, defaulting to ``ending_soon``."""
    return (request.args.get("type") or "").strip().lower() or "ending_soon"


def _price_drop_filter_args() -> tuple[dict | None, tuple | None]:
    """Parse the filter/sort query args shared by the alert read endpoints.

    Used by both ``GET /api/alerts`` and ``GET /api/alerts/export.csv`` so the
    two can never disagree about what a bad filter means. Returns
    ``(filters, error_response)``; *filters* carries ``watch_id``, ``sort``,
    ``order``, ``since``, ``until``, ``include_dismissed``, ``limit`` (``None``
    when the parameter is absent, so each caller picks its own default) and
    ``offset``. Any invalid value yields a ready-to-return ``(response, 400)``
    tuple with an ``errors`` list instead of filters.
    """
    watch_id = None
    if "watch_id" in request.args:
        raw_watch_id = (request.args.get("watch_id") or "").strip()
        try:
            watch_id = int(raw_watch_id)
        except ValueError:
            watch_id = None
        # An id outside SQLite's INTEGER range can never name a row and would
        # raise ``sqlite3.OverflowError`` (a 500) when bound to ``?``, so it is
        # rejected exactly like a non-integer value.
        if watch_id is None or not is_sqlite_int(watch_id):
            return None, (jsonify({"errors": ["watch_id must be an integer."]}), 400)
    sort = (request.args.get("sort") or "created_at").strip().lower()
    order = (request.args.get("order") or "desc").strip().lower()
    if sort not in ("created_at", "price"):
        return None, (jsonify({"errors": ["sort must be created_at or price"]}), 400)
    if order not in ("asc", "desc"):
        return None, (jsonify({"errors": ["order must be asc or desc"]}), 400)
    since, until, range_err = _parse_since_until()
    if range_err is not None:
        return None, range_err
    limit, offset, paging_error = _parse_paging(request.args)
    if paging_error is not None:
        return None, (jsonify(paging_error[0]), paging_error[1])
    include_dismissed, dismissed_err = _include_dismissed_arg()
    if dismissed_err is not None:
        return None, dismissed_err
    return (
        {
            "watch_id": watch_id,
            "sort": sort,
            "order": order,
            "since": since,
            "until": until,
            "include_dismissed": include_dismissed,
            "limit": limit,
            "offset": offset,
        },
        None,
    )


@alerts_bp.get("")
@alerts_bp.get("/")
def list_alerts():
    """Return persisted alerts.

    ``?type=`` (default / ``ending_soon``): ending-soon one-shot fires from
    ``watch``. ``type=price_drop``: rows from ``watch_alert``. Unknown types
    return an empty list. Optional ``sort`` (``created_at`` default, or
    ``price``) and ``order`` (``desc`` default, or ``asc``) control the
    ordering; invalid values are ``400``. Optional ``limit`` (default 50, max
    100) and ``offset`` (>=0) paginate the matching collection; response
    includes ``alerts`` and ``total``. Optional ``watch_id`` (integer) further
    restricts ``type=price_drop`` rows to that watch; a non-integer value is
    ``400``. Optional ``include_dismissed`` (default false) includes
    soft-dismissed price-drop rows when true. ``since``/``until`` accept any
    equivalent ISO-8601 spelling and are normalized to UTC instants before the
    comparison.
    """
    alert_type = _type_arg()
    filters, filter_err = _price_drop_filter_args()
    if filter_err is not None:
        return filter_err
    watch_id = filters["watch_id"]
    limit = filters["limit"]
    if limit is None:
        limit = 50
    if alert_type == "price_drop":
        alerts, total = _price_drop_query(filters, [])
        return jsonify({"alerts": alerts, "total": total})
    if alert_type not in ALERT_TYPES:
        return jsonify({"alerts": [], "total": 0})
    since = filters["since"]
    until = filters["until"]
    sort = filters["sort"]
    order = filters["order"]
    offset = filters["offset"]
    direction = "ASC" if order == "asc" else "DESC"
    conn = current_app.db_conn
    where = ["ending_soon_notified_at IS NOT NULL"]
    params = []
    if watch_id is not None:
        where.append("id = ?")
        params.append(watch_id)
    if since:
        where.append("ending_soon_notified_at >= ?")
        params.append(since)
    if until:
        where.append("ending_soon_notified_at <= ?")
        params.append(until)
    where_sql = " AND ".join(where)
    total = conn.execute(
        f"SELECT COUNT(*) FROM watch WHERE {where_sql}", params
    ).fetchone()[0]
    sort_column = (
        "current_price_cents" if sort == "price" else "ending_soon_notified_at"
    )
    rows = conn.execute(
        f"SELECT * FROM watch WHERE {where_sql} "
        f"ORDER BY {sort_column} {direction}, id {direction} LIMIT ? OFFSET ?",
        [*params, limit, offset],
    ).fetchall()
    return jsonify(
        {"alerts": [_ending_soon_alert_json(row) for row in rows], "total": int(total)}
    )



@alerts_bp.get("/export.csv")
@alerts_bp.get("/export.csv/")
def export_alerts_csv():
    """Export the matching price-drop alerts as CSV, oldest first.

    Reuses the ``GET /api/alerts`` filter parsing: the optional ``watch_id``,
    ``since``, ``until`` and ``include_dismissed`` arguments behave exactly as
    they do for the listing endpoint, and a bad value is ``400`` with an
    ``errors`` list. The ``sort`` (``created_at`` default, or ``price``),
    ``order`` (``asc``/``desc``), ``limit`` (max 100) and ``offset`` arguments
    are applied here too, so the dump can be reordered or paged. With no
    parameters the export stays an *unpaged* oldest-first dump — unlike
    ``GET /api/alerts``, which defaults to ``limit`` 50 — and its body is
    unchanged by the sort/paging support. The response is a ``text/csv``
    attachment named ``alerts.csv``; a filter that matches nothing still
    returns ``200`` with just the header row. ``since``/``until`` are
    normalized to UTC instants before the comparison.

    The optional ``type`` selects which alert collection is dumped: only
    ``type=price_drop`` (matched case-insensitively, and the default when the
    argument is absent or empty) yields data rows. Any other value matches no
    rows and returns ``200`` with the header row only, mirroring the empty
    result ``GET /api/alerts`` reports for an unknown type.
    """
    filters, filter_err = _price_drop_filter_args()
    if filter_err is not None:
        return filter_err
    # ``type`` is read with the same lowercase convention as ``_type_arg``, but
    # defaults to ``price_drop`` (the export's own collection) rather than the
    # listing endpoint's ``ending_soon``: a paramless export must keep dumping
    # price-drop rows. Validation above still runs for every request, so an
    # unknown type never masks a bad ``sort``/``offset``/etc.
    alert_type = (request.args.get("type") or "").strip().lower() or "price_drop"
    watch_id = filters["watch_id"]
    since = filters["since"]
    until = filters["until"]
    include_dismissed = filters["include_dismissed"]

    # Compatibility rule: ``sort`` picks the column and ``order`` is honoured
    # only when the caller actually sent it. ``_price_drop_filter_args`` parses
    # and validates both, but defaults ``order`` to "desc" for the listing
    # endpoint; that default must not leak into this endpoint's documented
    # oldest-first dump, so a paramless export (and one that only names a sort
    # column) keeps ``direction = "ASC"`` and its body stays byte-identical.
    sort_column = "new_price" if filters["sort"] == "price" else "created_at"
    direction = (
        "DESC" if "order" in request.args and filters["order"] == "desc" else "ASC"
    )
    # Paging is opt-in and never truncates the default dump: a limit pages
    # with ``LIMIT ? OFFSET ?``, a lone non-zero offset offsets with SQLite's
    # "no limit" spelling ``LIMIT -1``, and supplying neither adds no clause.
    paging_sql = ""
    paging_params: list[object] = []
    if filters["limit"] is not None:
        paging_sql = " LIMIT ? OFFSET ?"
        paging_params = [filters["limit"], filters["offset"]]
    elif filters["offset"]:
        paging_sql = " LIMIT -1 OFFSET ?"
        paging_params = [filters["offset"]]

    conn = current_app.db_conn
    where = ["1=1"] if include_dismissed else ["dismissed_at IS NULL"]
    params: list[object] = []
    if watch_id is not None:
        where.append("watch_id = ?")
        params.append(watch_id)
    if since:
        where.append("created_at >= ?")
        params.append(since)
    if until:
        where.append("created_at <= ?")
        params.append(until)
    where_sql = " AND ".join(where)
    # An unknown ``type`` matches no rows, so the query is skipped entirely and
    # the response falls through to the shared header-only writer below.
    rows = (
        conn.execute(
            f"SELECT * FROM watch_alert WHERE {where_sql} "
            f"ORDER BY {sort_column} {direction}, id {direction}{paging_sql}",
            [*params, *paging_params],
        ).fetchall()
        if alert_type == "price_drop"
        else []
    )

    buffer = io.StringIO()
    writer = csv.writer(buffer)
    # Fixed header row: one data row per alert, ordered per ``sort``/``order``
    # (oldest ``created_at`` first when the request asks for neither).
    writer.writerow(
        ["id", "watch_id", "old_price", "new_price", "dismissed", "created_at"]
    )
    for row in rows:
        alert = _alert_json(row)
        writer.writerow(
            [
                alert["id"],
                alert["watch_id"],
                "" if alert["old_price"] is None else alert["old_price"],
                "" if alert["new_price"] is None else alert["new_price"],
                "true" if alert["dismissed"] else "false",
                alert["created_at"],
            ]
        )
    return (
        buffer.getvalue(),
        200,
        {
            "Content-Type": "text/csv; charset=utf-8",
            "Content-Disposition": 'attachment; filename="alerts.csv"',
        },
    )


@alerts_bp.get("/outbox")
@alerts_bp.get("/outbox/")
def list_outbox_entries():
    """Read the local delivery outbox (``GET /api/alerts/outbox``).

    Every alert the delivery pipeline sends is appended to the local ``outbox``
    table — the always-on channel — so this endpoint is the operator's view of
    what the app actually delivered and which deliveries failed
    (``status='error'`` with the stored ``error`` text). Read-only and scoped to
    the app's single workspace.

    Query params: ``limit`` (default 50, 1..100) and ``offset``
    (0..MAX_SQLITE_INT) via the shared paging parser, plus two optional filters:
    ``status`` and ``channel`` (each a non-empty value of at most 32
    characters), and the optional ``since``/``until`` creation window
    (ISO-8601 timestamps in any equivalent spelling — trailing ``Z``, a
    ``+HH:MM`` offset, ``+00:00``, date-only, or a space instead of ``T`` —
    normalized to UTC and bounding ``created_at`` inclusively, same contract as
    ``GET /api/alerts``; an inverted pair is ``400``). Invalid values are
    ``400`` with an ``errors`` list. Rows come back newest first
    (``created_at DESC, id DESC``) as ``{"entries": [...], "total": n}``, and
    ``total`` counts the windowed rows, not the unfiltered table.
    """
    since, until, window_error = _parse_since_until()
    if window_error is not None:
        return window_error[0], window_error[1]

    limit, offset, paging_error = _parse_paging(request.args)
    if paging_error is not None:
        return jsonify(paging_error[0]), paging_error[1]

    status = None
    if "status" in request.args:
        status = (request.args.get("status") or "").strip()
        if not status or len(status) > 32:
            return (
                jsonify(
                    {
                        "errors": [
                            "status must be a non-empty value of at most 32 characters"
                        ]
                    }
                ),
                400,
            )

    channel = None
    if "channel" in request.args:
        channel = (request.args.get("channel") or "").strip()
        if not channel or len(channel) > 32:
            return (
                jsonify(
                    {
                        "errors": [
                            "channel must be a non-empty value of at most 32 characters"
                        ]
                    }
                ),
                400,
            )

    conn = current_app.db_conn
    workspace_id = models.get_workspace_or_404(conn)["id"]
    if limit is None:
        limit = 50
    rows = models.outbox_entries(
        conn,
        workspace_id,
        limit=limit,
        offset=offset,
        status=status,
        channel=channel,
        since=since,
        until=until,
    )
    total = models.count_outbox_entries(
        conn, workspace_id, status=status, channel=channel, since=since, until=until
    )
    return jsonify(
        {"entries": [_outbox_entry_json(row) for row in rows], "total": int(total)}
    )


def alert_summary(conn, filters: dict) -> dict:
    """Count alerts matching *filters*, split by active/dismissed and type.

    ``total`` counts every row matching the where-clause filters (active and
    soft-dismissed rows alike); ``active`` counts only rows not yet dismissed
    (``dismissed_at IS NULL``); ``dismissed`` is the remainder. The
    ``include_dismissed`` filter only validates the query param (bad values
    are rejected with a 400 before counting) — it does not change the counts.
    """
    alert_type = filters["type"]
    if alert_type not in ALERT_TYPES:
        # Unknown type matches no rows: zeros, no error.
        return {"total": 0, "active": 0, "dismissed": 0, "by_type": {}}

    if alert_type == "price_drop":
        table, type_key, stamp = "watch_alert", "price_drop", "created_at"
    else:
        table, type_key = "watch", "ending_soon"
        stamp = "ending_soon_notified_at"

    where: list[str] = []
    params: list[object] = []
    if table == "watch":
        where.append("ending_soon_notified_at IS NOT NULL")
    if filters["watch_id"] is not None:
        # ``watch_alert`` rows reference ``watch_id``; the ``watch`` table's
        # own key column is ``id``.
        where.append("id = ?" if table == "watch" else "watch_id = ?")
        params.append(filters["watch_id"])
    if filters["since"]:
        where.append(f"{stamp} >= ?")
        params.append(filters["since"])
    if filters["until"]:
        where.append(f"{stamp} <= ?")
        params.append(filters["until"])
    where_sql = (" WHERE " + " AND ".join(where)) if where else ""

    if table == "watch":
        total = conn.execute(
            f"SELECT COUNT(*) FROM watch{where_sql}", params
        ).fetchone()[0]
        active, dismissed = int(total), 0
    else:
        active = conn.execute(
            f"SELECT COUNT(*) FROM watch_alert{where_sql}"
            + (" AND " if where else " WHERE ")
            + "dismissed_at IS NULL",
            params,
        ).fetchone()[0]
        total = conn.execute(
            f"SELECT COUNT(*) FROM watch_alert{where_sql}", params
        ).fetchone()[0]
        dismissed = int(total) - int(active)

    by_type = {type_key: int(total)} if total else {type_key: 0}
    return {
        "total": int(total),
        "active": int(active),
        "dismissed": int(dismissed),
        "by_type": by_type,
    }


@alerts_bp.get("/summary")
@alerts_bp.get("/summary/")
def get_alert_summary():
    """Read-only alert counts (``GET /api/alerts/summary``)."""
    filters, error = _parse_alert_filters()
    if error is not None:
        return error
    return jsonify(alert_summary(current_app.db_conn, filters))


@alerts_bp.delete("/<int:alert_id>")
@alerts_bp.delete("/<int:alert_id>/")
def delete_alert(alert_id: int):
    """Dismiss one price-drop alert (soft-delete via ``dismissed_at``).

    Missing or already-dismissed ids return 404. Success returns 200 with the
    updated alert JSON (``dismissed_at`` set).
    """
    conn = current_app.db_conn
    row = conn.execute(
        "SELECT * FROM watch_alert WHERE id = ? AND dismissed_at IS NULL",
        (alert_id,),
    ).fetchone()
    if row is None:
        return jsonify({"error": f"alert {alert_id} not found"}), 404
    stamp = current_app.now_iso_fn()
    conn.execute(
        "UPDATE watch_alert SET dismissed_at = ? WHERE id = ?",
        (stamp, alert_id),
    )
    conn.commit()
    updated = conn.execute(
        "SELECT * FROM watch_alert WHERE id = ?", (alert_id,)
    ).fetchone()
    return jsonify(_alert_json(updated)), 200


@alerts_bp.patch("/<int:alert_id>")
@alerts_bp.patch("/<int:alert_id>/")
def restore_alert(alert_id: int):
    """Restore a dismissed price-drop alert (``PATCH /api/alerts/<id>``).

    The JSON body must contain ``dismissed`` set to ``false``; the stored
    ``dismissed_at`` is cleared and the updated alert is returned with
    ``dismissed`` false. Unknown ids are ``404``; a missing / non-JSON body, a
    missing ``dismissed`` key, or any value other than ``false`` is ``400``.
    """
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return jsonify({"error": "JSON object body required"}), 400
    if "dismissed" not in body:
        return jsonify({"error": "dismissed is required"}), 400
    if body.get("dismissed") is not False:
        return jsonify({"error": "dismissed must be false"}), 400

    conn = current_app.db_conn
    row = conn.execute(
        "SELECT * FROM watch_alert WHERE id = ?", (alert_id,)
    ).fetchone()
    if row is None:
        return jsonify({"error": f"alert {alert_id} not found"}), 404
    conn.execute(
        "UPDATE watch_alert SET dismissed_at = NULL WHERE id = ?",
        (alert_id,),
    )
    conn.commit()
    updated = conn.execute(
        "SELECT * FROM watch_alert WHERE id = ?", (alert_id,)
    ).fetchone()
    payload = _alert_json(updated)
    payload["type"] = "price_drop"
    return jsonify(payload), 200


@alerts_bp.post("/dismiss")
def dismiss_alerts():
    """Bulk-dismiss price-drop alerts (soft-delete via ``dismissed_at``).

    The JSON body is either a list of integer alert ids or a dict carrying the
    list under ``ids``. Every id must be a real integer (``bool`` is rejected);
    an empty selection, a non-object/list body, or a non-integer id is ``400``
    with an ``errors`` list. Missing ids are reported rather than fatal and the
    call is idempotent: only rows whose ``dismissed_at`` is still ``NULL`` are
    updated, so re-posting already-dismissed ids dismisses nothing.
    """
    body = request.get_json(silent=True)
    ids, errors = _parse_alert_ids(body)
    if errors:
        return jsonify({"errors": errors}), 400

    conn = current_app.db_conn
    stamp = current_app.now_iso_fn()
    dismissed: list[int] = []
    missing: list[int] = []
    for alert_id in ids:
        row = conn.execute(
            "SELECT * FROM watch_alert WHERE id = ? AND dismissed_at IS NULL",
            (alert_id,),
        ).fetchone()
        if row is None:
            missing.append(alert_id)
            continue
        conn.execute(
            "UPDATE watch_alert SET dismissed_at = ? WHERE id = ?",
            (stamp, alert_id),
        )
        dismissed.append(alert_id)
    conn.commit()
    return jsonify(
        {"dismissed": len(dismissed), "ids": dismissed, "missing": missing}
    ), 200


@alerts_bp.post("/dismiss/")
def dismiss_alerts_slash():
    """Trailing-slash alias for ``POST /api/alerts/dismiss``."""
    return dismiss_alerts()


def _parse_alert_ids(body):
    """Validate a bulk-alert body; return ``(ids, errors)``.

    The body is either a bare JSON list of integer ids or a dict carrying the
    list under ``ids``; both spellings are equivalent. Any other body, an
    absent / non-list / empty ``ids`` value, or a non-integer entry (``bool``
    included) yields a non-empty ``errors`` list, accumulated across entries
    rather than aborting on the first. Order is preserved and duplicates
    collapse.
    """
    if isinstance(body, dict):
        raw = body.get("ids")
    elif isinstance(body, list):
        raw = body
    else:
        return [], ["JSON body must be a list of ids or an object with ids"]
    if not isinstance(raw, list) or not raw:
        return [], ["ids must be a non-empty list of integers"]
    ids: list[int] = []
    errors: list[str] = []
    for value in raw:
        if isinstance(value, bool) or not isinstance(value, int):
            errors.append("ids must contain only integers")
            continue
        if not is_sqlite_int(value):
            # Outside SQLite's INTEGER range: never a real row, and binding it
            # would raise OverflowError (a 500) instead of this 400.
            errors.append("ids must contain only integers")
            continue
        if value not in ids:
            ids.append(value)
    return ids, errors


@alerts_bp.post("/restore")
@alerts_bp.post("/restore/")
def restore_alerts():
    """Restore several dismissed price-drop alerts at once.

    The JSON body is either a list of integer alert ids or a dict carrying the
    list under ``ids``. A missing / non-JSON body, an absent or empty list, or
    any non-integer entry is ``400`` with an ``errors`` list. Ids are deduped
    preserving first-seen order; each unique id has its ``dismissed_at``
    cleared and the response reports how many rows changed (``restored``), the
    deduped ``ids``, and the ids that matched nothing or were already active
    (``missing``).
    """
    body = request.get_json(silent=True)
    ids, errors = _parse_alert_ids(body)
    if errors:
        return jsonify({"errors": errors}), 400

    conn = current_app.db_conn
    restored = 0
    missing: list[int] = []
    for alert_id in ids:
        cursor = conn.execute(
            "UPDATE watch_alert SET dismissed_at = NULL "
            "WHERE id = ? AND dismissed_at IS NOT NULL",
            (alert_id,),
        )
        if cursor.rowcount:
            restored += int(cursor.rowcount)
        else:
            missing.append(alert_id)
    conn.commit()
    return jsonify({"restored": restored, "ids": ids, "missing": missing}), 200


@alerts_bp.get("/<int:alert_id>")
@alerts_bp.get("/<int:alert_id>/")
def get_alert(alert_id: int):
    """Return a single persisted alert by id (same shape as ``GET /api/alerts``).

    ``?type=price_drop`` selects a ``watch_alert`` row serialized with
    :func:`_alert_json`; ``?type=ending_soon`` (the default) selects an
    ending-soon ``watch`` row serialized with
    :func:`_ending_soon_alert_json`. The ``type`` value is matched
    case-insensitively (see :func:`_type_arg`); a value outside
    :data:`ALERT_TYPES` is treated as "no such alert" and is a ``404`` with
    ``{"error": "alert not found"}``, matching the list and summary reads,
    where an unknown type matches no rows. A missing id is the same ``404``.
    """
    conn = current_app.db_conn
    alert_type = _type_arg()
    if alert_type not in ALERT_TYPES:
        # Unknown type matches no rows, exactly like the list/summary reads.
        return jsonify({"error": "alert not found"}), 404
    if alert_type == "price_drop":
        row = conn.execute(
            "SELECT * FROM watch_alert WHERE id = ?", (alert_id,)
        ).fetchone()
        if row is None:
            return jsonify({"error": "alert not found"}), 404
        return jsonify(_alert_json(row))
    row = conn.execute(
        "SELECT * FROM watch WHERE id = ? AND ending_soon_notified_at IS NOT NULL",
        (alert_id,),
    ).fetchone()
    if row is None:
        return jsonify({"error": "alert not found"}), 404
    return jsonify(_ending_soon_alert_json(row))


#: Webhook POST timeout used when the config does not name one (seconds). The
#: resolved config always carries ``ALERT_WEBHOOK_TIMEOUT`` (default ``5``); this
#: is the fallback for direct ``make_transport`` callers.
DEFAULT_WEBHOOK_TIMEOUT = 5.0

#: Two attempts = the initial POST plus one retry. The retry only fires on a
#: 5xx response (a transient server error); 4xx/success return immediately.
MAX_WEBHOOK_ATTEMPTS = 2

#: Alert kinds the delivery pipeline understands. The values are the stored
#: ``event.kind`` / API ``type`` strings, so an enum member compares equal to
#: the plain string.
class AlertType(str, Enum):
    PRICE_DROP = "price_drop"
    ENDING_SOON = "ending_soon"
    STATUS_CHANGE = "status_change"


#: Default lead time for the ending-soon trigger (minutes). The resolved config
#: always carries ``ENDING_SOON_MINUTES`` (default ``60``); this is the fallback
#: for direct :func:`should_fire_ending_soon` callers.
DEFAULT_ENDING_SOON_MINUTES = 60


def should_fire_ending_soon(ends_at, now: datetime, lead_minutes: float) -> bool:
    """True when an ending-soon alert is due for *ends_at*.

    Pure predicate (no I/O, no clock of its own):

    - ``ends_at`` of ``None``/empty/unparseable → ``False`` (nothing to watch);
    - the timestamp is parsed as ISO-8601 UTC (a trailing ``Z`` and a naive
      value are both read as UTC);
    - fires only when ``ends_at`` is *strictly* in the future and within the
      lead window: ``now < ends_at <= now + lead_minutes`` — the upper boundary
      is inclusive.
    """
    ends_dt = _parse_iso_utc(ends_at)
    if ends_dt is None:
        return False
    now_dt = _as_utc(now)
    if ends_dt <= now_dt:
        return False
    try:
        lead = timedelta(minutes=float(lead_minutes))
    except (TypeError, ValueError):  # pragma: no cover — defensive
        return False
    return ends_dt <= now_dt + lead


def _parse_iso_utc(value) -> datetime | None:
    """Parse an ISO-8601 timestamp into an aware UTC datetime (or ``None``).

    ``None`` covers every unusable input, including an instant that is outside
    ``datetime``'s representable range: an extreme UTC offset (e.g.
    ``0001-01-01T00:00:00+23:59``) parses fine, but normalizing it to UTC in
    :func:`_as_utc` raises ``OverflowError``. That is just as unusable as a
    malformed string, so it is caught here rather than in ``_as_utc`` — the
    latter is a plain normalizer whose callers all want the same "not a valid
    timestamp" answer, and widening one ``except`` is the minimal fix.
    """
    if value is None or isinstance(value, datetime):
        return _as_utc(value) if isinstance(value, datetime) else None
    text = str(value).strip()
    if not text:
        return None
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        return _as_utc(datetime.fromisoformat(text))
    except (TypeError, ValueError, OverflowError):
        return None


def _as_utc(value: datetime) -> datetime:
    """Read a naive datetime as UTC and normalize aware ones to UTC."""
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


# ---------------------------------------------------------------- transports


def _http_post(url: str, *, json: dict, timeout: float):
    """POST *json* to *url* with the project's HTTP client; return the status code.

    This module-level function is the single overridable HTTP seam: the
    production transport calls it for every webhook POST, and tests monkeypatch
    ``app.alerts._http_post`` to observe the URL/body/timeout (or to simulate a
    status code) without touching the network. It is called with the configured
    timeout on every attempt.
    """
    import httpx

    response = httpx.post(url, json=json, timeout=timeout)
    return response.status_code


class RecordingTransport:
    """Test transport: records every POST body, always succeeds."""

    name = "recording"

    def __init__(self):
        self.sent: list[dict] = []

    def post(self, url: str, payload: dict) -> bool:
        self.sent.append({"url": url, "payload": payload})
        return True


class HttpxTransport:
    """Production transport: real webhook POST via httpx.

    ``post`` returns the HTTP status code (an ``int``) so the deliverer can tell
    a retryable 5xx from a terminal 4xx. Test doubles may keep returning a plain
    ``bool``; :func:`webhook_outcome` normalizes both.
    """

    name = "httpx"

    def __init__(self, client=None, timeout: float = DEFAULT_WEBHOOK_TIMEOUT):
        self.timeout = timeout
        self._client = client

    def post(self, url: str, payload: dict):
        client = self._client
        if client is None:
            # The overridable module seam does the real POST.
            return _http_post(url, json=payload, timeout=self.timeout)
        resp = client.post(url, json=payload, timeout=self.timeout)
        return resp.status_code


def make_transport(url: str, *, timeout: float = DEFAULT_WEBHOOK_TIMEOUT):
    """Pick a transport for *url*: recording when the URL is empty (no webhook
    configured — outbox-only), httpx otherwise.

    *timeout* is the webhook POST timeout in seconds and is applied to the
    production ``HttpxTransport`` (the recording transport ignores it).
    """
    return RecordingTransport() if not url else HttpxTransport(timeout=timeout)


def webhook_outcome(result) -> tuple[bool, bool]:
    """Normalize a transport result into ``(ok, retryable)``.

    ``HttpxTransport`` reports an HTTP status code (``int``): ``< 400`` is a
    success, ``5xx`` is a retryable server error, anything else is a terminal
    failure. A boolean transport double reports ``True``/``False`` directly
    (never retryable). Unknown values are treated as a plain failure.
    """
    if isinstance(result, bool):
        return result, False
    if isinstance(result, int):
        return result < 400, 500 <= result < 600
    if hasattr(result, "status_code"):  # pragma: no cover - duck-typed responses
        code = int(result.status_code)
        return code < 400, 500 <= code < 600
    return bool(result), False


def webhook_error(result) -> str:
    """A human-readable error for a failed :func:`webhook_outcome` result.

    A plain ``bool`` (a test double replying ``False``) is reported as a generic
    failure; ``bool`` is an ``int`` subclass, so it must be checked *before* the
    int branch or a ``False`` would render as "HTTP False".
    """
    if isinstance(result, bool):
        return "webhook transport returned failure"
    if isinstance(result, int):
        return f"webhook transport returned HTTP {result}"
    return "webhook transport returned failure"


# ---------------------------------------------------------------- deliverer


class AlertDeliverer:
    """Deliver events → alerts with webhook + outbox + monthly quota metering.

    Channels are best-effort and independent:

    - the **webhook** sink (``BIDWATCH_ALERT_WEBHOOK_URL``) is optional: when the
      URL is unset nothing is posted, and when a POST fails the error is logged
      and recorded on the outbox row but never drops the alert;
    - the **local outbox** is the always-on channel: every delivered alert is
      appended to the ``outbox`` table with the event payload.
    """

    def __init__(self, conn, config: dict, *, transport=None, now: datetime | None = None):
        self.conn = conn
        self.config = config
        self.webhook_timeout = _coerce_timeout(
            config.get("ALERT_WEBHOOK_TIMEOUT", DEFAULT_WEBHOOK_TIMEOUT)
        )
        self.transport = transport if transport is not None else make_transport(
            config.get("ALERT_WEBHOOK_URL", ""), timeout=self.webhook_timeout
        )
        self._now = now
        self.over_quota_mode = str(
            config.get("OVER_QUOTA", "meter")
        ).lower()

    # -- helpers -----------------------------------------------------

    def _now_dt(self) -> datetime:
        """The deliverer's clock: a passed datetime *or* the app clock seam.

        ``now`` may be a zero-argument callable returning a ``datetime`` (the
        ``app.now_fn`` seam the sweep worker shares), so the quota period and
        every stamped row come from one "now". Naive values are
        read as UTC.
        """
        value = self._now() if callable(self._now) else self._now
        if value is None:
            return datetime.now(timezone.utc)
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)

    def period(self) -> str:
        return current_period(self._now_dt())

    def delivered_count(self, workspace_id: int) -> int:
        """Delivered alerts for *workspace_id* in the current metering period."""
        return delivered_alerts_in_period(self.conn, workspace_id, self.period())

    def watermark(self, workspace_id: int) -> int | None:
        """The highest delivered ``event_id`` for the workspace, or ``None``
        before the first delivery.

        Alert rows carry a NOT NULL ``event_id``, so the cursor never regresses
        on a same-second timestamp (the old ``MAX(alert.created_at)`` cursor did:
        it is a second-resolution string shared by every event of one sweep).
        """
        row = self.conn.execute(
            "SELECT MAX(event_id) AS w FROM alert WHERE workspace_id = ?",
            (workspace_id,),
        ).fetchone()
        return row["w"] if row and row["w"] is not None else None

    def pending_events(self, workspace_id: int) -> list:
        watermark = self.watermark(workspace_id)
        sql = (
            "SELECT * FROM event WHERE workspace_id = ?"
            + (" AND id > ?" if watermark is not None else "")
        )
        params: list = [workspace_id] + ([watermark] if watermark is not None else [])
        sql += " ORDER BY created_at ASC, id ASC"
        return self.conn.execute(sql, params).fetchall()

    # -- webhook ------------------------------------------------------

    def _post_webhook(self, url: str, payload: dict) -> str | None:
        """POST *payload* to *url*; return an error string, or ``None`` on success.

        Best effort: a dead host (exception) is caught, logged and reported so
        the caller can still record the alert in the outbox. A **5xx** response
        is retried **once** (the initial attempt plus a single retry); any other
        failure (4xx, boolean-false double) is terminal. Nothing here ever
        raises out of the delivery loop.
        """
        attempt = 0
        while True:
            attempt += 1
            try:
                result = self.transport.post(url, payload)
            except Exception as exc:  # a dead host is terminal, not retried
                message = f"webhook transport error: {exc}"
                logger.warning("alert webhook delivery failed (%s): %s", url, message)
                return message

            ok, retryable = webhook_outcome(result)
            if ok:
                return None
            if retryable and attempt < MAX_WEBHOOK_ATTEMPTS:
                logger.warning(
                    "alert webhook returned %s; retrying (%d/%d)",
                    result,
                    attempt + 1,
                    MAX_WEBHOOK_ATTEMPTS,
                )
                continue
            message = webhook_error(result)
            logger.warning("alert webhook delivery failed (%s): %s", url, message)
            return message

    # -- main ---------------------------------------------------------

    def deliver_pending(self) -> dict:
        """Deliver all pending events; return a delivery summary."""
        ws_row = self.conn.execute(
            "SELECT * FROM workspace ORDER BY id LIMIT 1"
        ).fetchone()
        if ws_row is None:
            return {"events": 0, "delivered": 0, "metered": 0, "suppressed": 0}
        workspace_id = ws_row["id"]
        events = self.pending_events(workspace_id)
        quota = self.config.get("ALERT_QUOTA_MONTHLY", 1000)
        unit_price = self.config.get("ALERT_UNIT_PRICE", 0.005)
        period = self.period()

        summary = {"events": len(events), "delivered": 0, "metered": 0, "suppressed": 0}
        now_iso = self._now_dt().strftime("%Y-%m-%dT%H:%M:%SZ")
        listing_of = {
            r["id"]: dict(r)
            for r in self.conn.execute(
                "SELECT id, title, price_cents FROM listing"
            ).fetchall()
        }

        for event in events:
            delivered_count = self.conn.execute(
                "SELECT COUNT(*) AS n FROM alert WHERE workspace_id = ? AND period = ?"
                " AND delivered = 1",
                (workspace_id, period),
            ).fetchone()["n"]
            within_quota = delivered_count < quota
            metered = not within_quota
            if metered and self.over_quota_mode == "suppress":
                # Over quota in suppress mode: record but do not deliver.
                alert_id = _insert_alert(
                    self.conn,
                    workspace_id=workspace_id,
                    event_id=event["id"],
                    period=period,
                    channel="outbox",
                    delivered=False,
                    metered=False,
                    created_at=now_iso,
                )
                summary["suppressed"] += 1
                continue

            if not within_quota:
                charge_cents = _cents_from_price(unit_price)
                _bump_usage(self.conn, workspace_id, period, charge_cents)
                summary["metered"] += 1

            if within_quota:
                summary["delivered"] += 1

            alert_id = _insert_alert(
                self.conn,
                workspace_id=workspace_id,
                event_id=event["id"],
                period=period,
                channel="webhook+outbox",
                delivered=True,
                metered=metered,
                created_at=now_iso,
            )

            payload = {
                "alert_id": alert_id,
                "event_id": event["id"],
                "kind": event["kind"],
                "message": event["message"],
                "listing_id": event["listing_id"],
                "listing_title": listing_of.get(event["listing_id"], {}).get("title", ""),
                "workspace_id": workspace_id,
                "period": period,
                "metered": metered,
                "created_at": now_iso,
            }

            # Webhook channel (best effort; failure still lands in outbox).
            webhook_url = self.config.get("ALERT_WEBHOOK_URL", "")
            error = None
            if webhook_url:
                webhook_payload = _webhook_payload(
                    event=event,
                    listing=listing_of.get(event["listing_id"]),
                    timestamp=now_iso,
                )
                error = self._post_webhook(webhook_url, webhook_payload)

            # Local outbox channel — every delivered alert lands here.
            _insert_outbox(
                self.conn,
                workspace_id=workspace_id,
                alert_id=alert_id,
                event_id=event["id"],
                channel="outbox",
                payload=json.dumps(payload),
                status="sent" if error is None else "error",
                error=error,
                created_at=now_iso,
            )

        self.conn.commit()
        return summary


def _coerce_timeout(value) -> float:
    """Resolve the webhook POST timeout in seconds (default :data:`DEFAULT_WEBHOOK_TIMEOUT`).

    ``BIDWATCH_ALERT_WEBHOOK_TIMEOUT`` arrives as a number (``load_config`` uses
    ``_float``); an empty/``None`` value means "unset" and falls back to the
    default, mirroring how an empty URL disables the webhook. A value that does
    not parse is also treated as unset rather than crashing delivery.
    """
    if value is None or value == "":
        return DEFAULT_WEBHOOK_TIMEOUT
    try:
        return float(value)
    except (TypeError, ValueError):
        logger.warning(
            "invalid ALERT_WEBHOOK_TIMEOUT %r; using %s seconds",
            value,
            DEFAULT_WEBHOOK_TIMEOUT,
        )
        return DEFAULT_WEBHOOK_TIMEOUT


def _cents_to_dollars(cents) -> str | None:
    """Format *cents* as ``$1,234.56`` (or ``None`` when the amount is unknown)."""
    if cents is None:
        return None
    return f"${int(cents) / 100:,.2f}"


def _cents_to_number(cents):
    """Convert *cents* to a JSON number of dollars (``None`` when unknown).

    The webhook body carries prices as numbers, not formatted strings, so this
    returns ``round(cents / 100, 2)`` (a ``float``) and preserves ``None``.
    """
    if cents is None:
        return None
    return round(int(cents) / 100, 2)


def _webhook_payload(event, listing: dict | None, timestamp: str) -> dict:
    """The watch-alert JSON body POSTed to the webhook.

    The POST body carries *exactly* the watch-alert keys — ``watch_id``,
    ``title``, ``current_price``, ``threshold`` and ``timestamp`` — describing
    one watch hitting its alert condition:

    - ``watch_id``     — the watched listing's id (the watch this alert is for);
    - ``title``        — the listing title;
    - ``current_price``— the price that tripped the alert (``new_cents`` when the
      event carries one, else the listing's latest price), in dollars, as a JSON
      number;
    - ``threshold``    — the pre-drop price the alert is measured against
      (``prev_cents``), in dollars, as a JSON number (``None`` when the event
      records none);
    - ``timestamp``    — the alert timestamp (the deliverer's clock, ISO-8601).

    The outbox/event fields stay local to the outbox row instead of leaking into
    the POSTed body.
    """
    listing = listing or {}
    current_cents = event["new_cents"] if event["new_cents"] is not None else listing.get(
        "price_cents"
    )
    return {
        "watch_id": event["listing_id"],
        "title": listing.get("title", "") or "",
        "current_price": _cents_to_number(current_cents),
        "threshold": _cents_to_number(event["prev_cents"]),
        "timestamp": timestamp,
    }


def _cents_from_price(unit_price: float) -> int:
    """Modeled charge for one over-quota alert, in whole cents.

    ``BIDWATCH_ALERT_UNIT_PRICE`` is a *dollar* amount per alert, so the charge
    is ``unit_price * 100`` rounded **half-up** to whole cents. Half-up matters
    for the documented ``$0.005`` default: it is exactly half a cent, and
    ``round(0.5)`` is ``0`` (banker's rounding), so the shipped default metered
    every over-quota alert for free. The rounding runs on
    ``Decimal(str(unit_price))`` — the string form the operator wrote — so a
    rate like ``0.145`` rounds as 14.5¢ → 15¢ instead of being dragged down by
    the binary-float artifact (14.499999...).

    A strictly **positive** rate therefore charges at least **1 cent** (half a
    cent can never round down to a free alert), while a **zero or negative**
    rate stays ``0``: a zero rate is the documented way to disable the charge.
    A value that cannot be parsed — non-numeric, ``NaN``, ``Infinity`` — is
    logged and treated as ``0``, so metering can never raise out of
    ``deliver_pending``.
    """
    try:
        cents = Decimal(str(unit_price)) * 100
        if cents <= 0:
            return 0
        return max(1, int(cents.to_integral_value(rounding=ROUND_HALF_UP)))
    except (ArithmeticError, TypeError, ValueError):
        logger.warning("invalid ALERT_UNIT_PRICE %r; metering it as 0 cents", unit_price)
        return 0


def _insert_alert(conn, *, workspace_id, event_id, period, channel, delivered, metered, created_at=None) -> int:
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
            created_at or _now_utc_iso(),
        ),
    )
    return cur.lastrowid


def _insert_outbox(conn, *, workspace_id, alert_id, event_id, channel, payload, status="sent", error=None, created_at=None) -> int:
    cur = conn.execute(
        "INSERT INTO outbox (workspace_id, alert_id, event_id, channel, payload, status,"
        " error, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (workspace_id, alert_id, event_id, channel, payload, status, error, created_at or _now_utc_iso()),
    )
    return cur.lastrowid


def _bump_usage(conn, workspace_id, period, charge_cents) -> None:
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


def _now_utc_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def deliver_pending(conn, config: dict, *, transport=None, now: datetime | None = None) -> dict:
    """Module-level convenience wrapper around :class:`AlertDeliverer`."""
    return AlertDeliverer(conn, config, transport=transport, now=now).deliver_pending()