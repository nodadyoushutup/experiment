"""Bidwatch watch/alert API (REQ-001 .. REQ-004).

``/api/watches`` manages the persisted watches (``app.models``, tables created
by ``init_watch_db`` in the app factory) and can re-check a watch on demand:

- ``POST   /api/watches``                  — create a watch (201 / 400)
- ``GET    /api/watches``                  — list watches (``?active=`` filter)
- ``GET    /api/watches/summary``          — read-only watchlist totals
- ``GET    /api/watches/quota``            — active used / tier limit / remaining
- ``GET    /api/watches/<watch_id>``       — single watch (200 / 404)
- ``PATCH  /api/watches/<watch_id>``       — update target_price/active/currency (200 / 400 / 404)
- ``DELETE /api/watches/<watch_id>``       — delete (204 / 404)
- ``GET    /api/watches/<watch_id>/alerts`` — price-drop alerts for one watch
- ``POST   /api/watches/<watch_id>/check`` — fetch the current price now and
  record an alert only when it is *strictly* below the watch's target
- ``GET    /api/alerts``                    — list persisted alerts (``?type=``)
- ``GET    /api/alerts/export.csv``         — export matching alerts as CSV
  (``?watch_id=``, ``?since=``, ``?until=``, ``?include_dismissed=`` reused
  from the listing endpoint; a bad value is ``400`` with an ``errors`` list)
- ``GET    /api/alerts/<alert_id>``         — one persisted alert (200 / 404)
- ``PATCH  /api/alerts/<alert_id>``         — restore a dismissed alert with
  ``{"dismissed": false}`` (200 / 400 / 404)
- ``POST   /api/alerts/dismiss``            — bulk-dismiss alerts by id (200 / 400)
- ``POST   /api/alerts/restore``            — bulk restore dismissed alerts from
  ``{"ids": [...]}`` (200 / 400)

The price comes from the pluggable sweep fetcher (``app.sweep.make_fetcher``,
``BIDWATCH_FETCH_MODE`` = ``seeded``/``live``), so tests stay offline while the
route never depends on the marketplace being reachable.

Both the bare and the trailing-slash form of each collection rule are
registered, so clients never have to follow a redirect.

Newly created price-drop alerts are also pushed to the optional
``BIDWATCH_WEBHOOK_URL`` webhook through :mod:`app.notifier` (best-effort: a
missing/blank URL skips the call and any transport failure is logged and
ignored).
"""

from __future__ import annotations

import csv
import io
import logging
import math

from datetime import datetime, timezone

from flask import Blueprint, current_app, jsonify, request

import app.models as models
from app.alerts import should_fire_ending_soon
from app.db import utc_now_iso
from app.sweep import _notify_new_alert, make_fetcher

logger = logging.getLogger(__name__)

bp = Blueprint("watches", __name__, url_prefix="/api/watches")
alerts_bp = Blueprint("watch_alerts", __name__, url_prefix="/api/alerts")


# ---------------------------------------------------------------- sweep check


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


def evaluate_watch(watch, price_cents) -> bool:
    """``True`` when *watch* is active and *price_cents* meets its target.

    ``target_price`` is stored in whole currency units, so it is scaled to cents
    before the comparison; a fetched price equal to the target triggers.
    """
    return (
        bool(watch["active"])
        and price_cents is not None
        and int(price_cents) <= int(round(float(watch["target_price"]) * 100))
    )


def check_watches() -> dict:
    """Refresh every active watch's price and report the triggered ones.

    Each active watch is re-fetched through the configured fetcher, its
    ``current_price_cents`` / ``ends_at`` persisted, and every watch whose price
    met its target is disabled (``active = 0``) so a later run cannot alert on
    it twice. Ending-soon fires at most once per watch per listing end via
    ``ending_soon_notified_at``. Pending alerts are then delivered once via
    ``app.alerts.deliver_pending``; a delivery failure is logged but never
    fails the request.
    """
    conn = current_app.db_conn
    config = current_app.config.get("BIDWATCH", {}) or {}
    fetcher = make_fetcher(
        config.get("FETCH_MODE", "seeded"),
        config.get("FETCH_SEED", 42),
        clock=current_app.now_fn,
    )
    lead = float(config.get("ENDING_SOON_MINUTES", 60) or 60)
    now = current_app.now_fn()
    if not isinstance(now, datetime):
        now = datetime.now(timezone.utc)

    rows = models.list_active_watches(conn)
    triggered: list[dict] = []
    ending_soon: list[dict] = []
    for watch in rows:
        result = fetcher.fetch(_fetchable(watch))
        price_cents = None if not result or result.get("price_cents") is None else int(result["price_cents"])
        new_ends = None if not result else result.get("ends_at")
        if new_ends is None:
            new_ends = watch["ends_at"] if "ends_at" in watch.keys() else None
        old_ends = watch["ends_at"] if "ends_at" in watch.keys() else None
        notified = (
            watch["ending_soon_notified_at"]
            if "ending_soon_notified_at" in watch.keys()
            else None
        )
        if new_ends != old_ends:
            notified = None
        conn.execute(
            "UPDATE watch SET current_price_cents = ?, ends_at = ?, "
            "ending_soon_notified_at = ? WHERE id = ?",
            (price_cents, new_ends, notified, watch["id"]),
        )
        if evaluate_watch(watch, price_cents):
            triggered.append({"id": watch["id"], "item_name": _item_name(watch)})
            conn.execute("UPDATE watch SET active = 0 WHERE id = ?", (watch["id"],))
            continue
        if notified:
            continue
        if should_fire_ending_soon(new_ends, now, lead):
            fired_at = utc_now_iso()
            row = models.insert_watch_alert(
                conn,
                watch_id=watch["id"],
                old_price=None,
                new_price=(None if price_cents is None else price_cents / 100.0),
                created_at=fired_at,
            )
            _notify_new_alert(row)
            conn.execute(
                "UPDATE watch SET ending_soon_notified_at = ? WHERE id = ?",
                (fired_at, watch["id"]),
            )
            ending_soon.append({"id": watch["id"], "item_name": _item_name(watch)})
    conn.commit()

    try:
        from app.alerts import deliver_pending

        deliver_pending(conn, config)
    except Exception:  # pragma: no cover - delivery is best-effort
        logger.exception("watch alert delivery failed")

    return {
        "checked": len(rows),
        "triggered": triggered,
        "ending_soon": ending_soon,
    }


@bp.post("/check")
def check_all_watches():
    """Re-check every active watch now (``POST /api/watches/check``)."""
    return jsonify(check_watches())


# ---------------------------------------------------------------- helpers


def _watch_json(row) -> dict:
    """Serialize a ``watch`` row (``active`` as a real boolean)."""
    cents = None
    if "current_price_cents" in row.keys():
        cents = row["current_price_cents"]
    return {
        "id": row["id"],
        "url": row["url"],
        "target_price": row["target_price"],
        "currency": row["currency"],
        "active": bool(row["active"]),
        "current_price": None if cents is None else cents / 100.0,
        "created_at": row["created_at"],
    }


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


def _as_number(value):
    """Coerce a JSON number (or numeric string) to float; ``None`` if invalid."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        number = float(value)
    elif isinstance(value, str):
        try:
            number = float(value.strip())
        except ValueError:
            return None
    else:
        return None
    return number if math.isfinite(number) else None


def _validate(body: dict) -> tuple[dict, list[str]]:
    """Validate a create-watch body; return ``(fields, errors)``.

    ``url`` must be a non-empty string and ``target_price`` a finite number;
    ``currency`` defaults to ``USD`` and ``active`` to ``True``.
    """
    errors: list[str] = []
    fields: dict = {}

    url = body.get("url")
    if isinstance(url, str) and url.strip():
        fields["url"] = url.strip()
    else:
        errors.append("url is required and must be a non-empty string")

    target_price = _as_number(body.get("target_price"))
    if target_price is None:
        errors.append("target_price is required and must be a number")
    else:
        fields["target_price"] = target_price

    currency = body.get("currency", "USD")
    if isinstance(currency, str) and currency.strip():
        fields["currency"] = currency.strip()
    else:
        errors.append("currency must be a non-empty string")

    active = body.get("active", True)
    if isinstance(active, bool):
        fields["active"] = active
    else:
        errors.append("active must be a boolean")

    return fields, errors


def _validate_patch(body: dict) -> tuple[dict, list[str]]:
    """Validate a PATCH body; at least one updatable field required."""
    errors: list[str] = []
    fields: dict = {}

    if "target_price" in body:
        target_price = _as_number(body.get("target_price"))
        if target_price is None:
            errors.append("target_price must be a number")
        else:
            fields["target_price"] = target_price

    if "active" in body:
        active = body.get("active")
        if isinstance(active, bool):
            fields["active"] = active
        else:
            errors.append("active must be a boolean")

    if "currency" in body:
        currency = body.get("currency")
        if isinstance(currency, str) and currency.strip():
            fields["currency"] = currency.strip()
        else:
            errors.append("currency must be a non-empty string")

    if not fields and not errors:
        errors.append("provide target_price, active, and/or currency")

    return fields, errors


def _fetchable(watch) -> dict:
    """Shape a watch row so the sweep fetchers accept it as a "listing".

    The seeded fetcher derives its price from the row's ``price_cents``; a watch
    has no stored price, so the seeded drift is centred on its target (``live``
    mode ignores that and uses ``url``).
    """
    ends_at = watch["ends_at"] if "ends_at" in watch.keys() else None
    return {
        "id": watch["id"],
        "url": watch["url"],
        "status": "active",
        "ends_at": ends_at,
        "price_cents": int(round(float(watch["target_price"]) * 100)),
    }


def _current_price(fetcher, watch):
    """Fetch *watch*; return the price in whole currency units, or ``None``."""
    result = fetcher.fetch(_fetchable(watch))
    if not result or result.get("price_cents") is None:
        return None
    return int(result["price_cents"]) / 100.0


def _parse_paging(args) -> tuple[int | None, int, tuple | None]:
    """Parse the shared ``limit``/``offset`` query params for list endpoints.

    Returns ``(limit, offset, error)``: *limit* is ``None`` when the parameter
    was absent (each caller decides its own default), *offset* defaults to
    ``0``, and *error* is a ready-to-return ``(payload, status)`` tuple when a
    value is not an integer in range — otherwise ``None``. ``limit`` must be
    ``1..100`` and ``offset`` must be ``>= 0``.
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
            return None, 0, ({"errors": ["offset must be an integer >= 0"]}, 400)
        if offset < 0:
            return None, 0, ({"errors": ["offset must be an integer >= 0"]}, 400)
    return limit, offset, None


# ---------------------------------------------------------------- routes



def watchlist_summary(conn) -> dict:
    """Aggregate watchlist value totals from the persisted ``watch`` table."""
    rows = conn.execute(
        "SELECT target_price, current_price_cents FROM watch"
    ).fetchall()
    watch_count = len(rows)
    total_current = 0.0
    priced = 0
    total_target = 0.0
    targeted = 0
    for row in rows:
        cents = row["current_price_cents"]
        if cents is not None:
            priced += 1
            total_current += float(cents) / 100.0
        target = row["target_price"]
        if target is not None:
            targeted += 1
            total_target += float(target)
    total_current = round(total_current, 2)
    total_target = round(total_target, 2)
    return {
        "watch_count": watch_count,
        "priced_watch_count": priced,
        "total_current_value": total_current,
        "targeted_watch_count": targeted,
        "total_target_value": total_target,
        "total_savings_vs_target": round(total_target - total_current, 2),
    }


@bp.get("/summary")
@bp.get("/summary/")
def get_watchlist_summary():
    """Return aggregated watchlist value totals (``GET /api/watches/summary``)."""
    return jsonify(watchlist_summary(current_app.db_conn))


def watch_quota(conn, config: dict) -> dict:
    """Active watch usage vs the configured per-tier limit."""
    used = conn.execute(
        "SELECT COUNT(*) AS n FROM watch WHERE active = 1"
    ).fetchone()["n"]
    tier = str(config.get("TIER") or "pro").lower()
    if tier == "free":
        limit = int(config.get("FREE_WATCH_LIMIT", 5))
    else:
        limit = int(config.get("PRO_WATCH_LIMIT", 50))
    remaining = max(0, limit - used)
    return {"used": used, "limit": limit, "remaining": remaining}


@bp.get("/quota")
@bp.get("/quota/")
def get_watch_quota():
    """Return ``used`` / ``limit`` / ``remaining`` for active watches."""
    config = current_app.config.get("BIDWATCH", {}) or {}
    return jsonify(watch_quota(current_app.db_conn, config))


@bp.route("", methods=["POST"])
@bp.route("/", methods=["POST"])
def create_watch():
    """Create a watch: 201 with the watch payload, else 400 + error list."""
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        body = {}
    fields, errors = _validate(body)
    if errors:
        return jsonify({"errors": errors}), 400

    conn = current_app.db_conn
    watch = models.create_watch(conn, **fields)
    conn.commit()
    return jsonify(_watch_json(watch)), 201


@bp.route("", methods=["GET"])
@bp.route("/", methods=["GET"])
def list_watches():
    """List watches; optional ``?active=``, ``?q=``, ``?currency=``, sort/order.

    ``active`` values: omitted/``1``/``true`` → active only; ``0``/``false`` →
    inactive only; ``all`` → every row. Anything else is ``400``.
    ``q`` is an optional case-insensitive substring match on ``url``; empty
    ``q`` is ignored and combines with ``active``.
    ``currency`` is an optional 3-letter alphabetic code (case-insensitive
    exact match); invalid values are ``400``.
    ``sort``: ``created_at`` (default), ``target_price``, or ``url``.
    ``order``: ``desc`` (default) or ``asc``.
    """
    raw = request.args.get("active")
    if raw is None or raw == "":
        active: bool | None = True
    else:
        key = raw.strip().lower()
        if key in ("1", "true"):
            active = True
        elif key in ("0", "false"):
            active = False
        elif key == "all":
            active = None
        else:
            return jsonify({"errors": ["active must be 1, 0, true, false, or all"]}), 400
    q = request.args.get("q")
    currency_raw = request.args.get("currency")
    currency = None
    if currency_raw is not None and str(currency_raw).strip() != "":
        currency = str(currency_raw).strip()
        if len(currency) != 3 or not currency.isalpha():
            return jsonify({"errors": ["currency must be a 3-letter alphabetic code"]}), 400
    sort = (request.args.get("sort") or "created_at").strip().lower()
    order = (request.args.get("order") or "desc").strip().lower()
    if sort not in ("created_at", "target_price", "url"):
        return jsonify({"errors": ["sort must be created_at, target_price, or url"]}), 400
    if order not in ("asc", "desc"):
        return jsonify({"errors": ["order must be asc or desc"]}), 400
    limit: int | None = None
    offset = 0
    limit, offset, paging_error = _parse_paging(request.args)
    if paging_error is not None:
        return jsonify(paging_error[0]), paging_error[1]
    rows = models.list_watches_filtered(
        current_app.db_conn,
        active=active,
        q=q,
        currency=currency,
        sort=sort,
        order=order,
        limit=limit,
        offset=offset,
    )
    return jsonify([_watch_json(row) for row in rows])


@bp.route("/<int:watch_id>", methods=["GET"])
@bp.route("/<int:watch_id>/", methods=["GET"])
def get_watch(watch_id: int):
    """Return one watch as JSON, or 404 when it is gone."""
    row = models.get_watch(current_app.db_conn, watch_id)
    if row is None:
        return jsonify({"error": f"watch {watch_id} not found"}), 404
    return jsonify(_watch_json(row))


@bp.route("/<int:watch_id>", methods=["PATCH"])
@bp.route("/<int:watch_id>/", methods=["PATCH"])
def patch_watch(watch_id: int):
    """Update ``target_price``, ``active``, and/or ``currency`` (200 / 400 / 404)."""
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return jsonify({"errors": ["JSON object body required"]}), 400
    fields, errors = _validate_patch(body)
    if errors:
        return jsonify({"errors": errors}), 400
    conn = current_app.db_conn
    row = models.update_watch(conn, watch_id, **fields)
    if row is None:
        return jsonify({"error": f"watch {watch_id} not found"}), 404
    conn.commit()
    return jsonify(_watch_json(row))


@bp.route("/<int:watch_id>", methods=["DELETE"])
@bp.route("/<int:watch_id>/", methods=["DELETE"])
def delete_watch(watch_id: int):
    """Delete a watch: 204 with an empty body, or 404 when it is gone."""
    conn = current_app.db_conn
    if not models.delete_watch(conn, watch_id):
        return jsonify({"error": f"watch {watch_id} not found"}), 404
    conn.commit()
    return "", 204


@bp.route("/<int:watch_id>/alerts", methods=["GET"])
@bp.route("/<int:watch_id>/alerts/", methods=["GET"])
def list_watch_alerts(watch_id: int):
    """Price-drop alerts for one watch (newest first), or 404 if missing."""
    conn = current_app.db_conn
    if models.get_watch(conn, watch_id) is None:
        return jsonify({"error": f"watch {watch_id} not found"}), 404
    rows = conn.execute(
        "SELECT * FROM watch_alert WHERE watch_id = ? "
        "AND dismissed_at IS NULL "
        "ORDER BY created_at DESC, id DESC",
        (watch_id,),
    ).fetchall()
    return jsonify([_alert_json(row) for row in rows])


@bp.route("/<int:watch_id>/check", methods=["POST"])
@bp.route("/<int:watch_id>/check/", methods=["POST"])
def check_watch(watch_id: int):
    """Fetch the watch's price now; alert only on a real (strict) drop.

    The response always carries an ``alert`` key: the stored alert payload when
    the fetched price is strictly below ``target_price``, else ``None``.
    """
    conn = current_app.db_conn
    watch = models.get_watch(conn, watch_id)
    if watch is None:
        return jsonify({"error": f"watch {watch_id} not found"}), 404

    config = current_app.config.get("BIDWATCH", {}) or {}
    fetcher = make_fetcher(
        config.get("FETCH_MODE", "seeded"),
        config.get("FETCH_SEED", 42),
        clock=current_app.now_fn,
    )
    target_price = float(watch["target_price"])
    price = _current_price(fetcher, watch)

    if price is None:
        # No usable price (transport/parse failure): nothing to compare.
        return jsonify(
            {
                "watch_id": watch["id"],
                "watch": _watch_json(watch),
                "target_price": target_price,
                "price": None,
                "alert": None,
            }
        )

    alert = None
    if price < target_price:
        row = models.insert_watch_alert(
            conn,
            watch_id=watch["id"],
            old_price=target_price,
            new_price=price,
        )
        conn.commit()
        _notify_new_alert(row)
        alert = _alert_json(row)

    return jsonify(
        {
            "watch_id": watch["id"],
            "watch": _watch_json(watch),
            "target_price": target_price,
            "price": price,
            "alert": alert,
        }
    )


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

    Returns ``(since, until, error_response)``. Bounds are compared as strings
    against ISO ``created_at`` / ``ending_soon_notified_at`` values.
    """
    since = (request.args.get("since") or "").strip() or None
    until = (request.args.get("until") or "").strip() or None
    for label, raw in (("since", since), ("until", until)):
        if raw is None:
            continue
        # Minimal ISO-8601 sanity: must parse via fromisoformat after Z→+00:00.
        try:
            from datetime import datetime
            # Query strings turn "+" into space; normalize before parse.
            normalized = raw.replace(" ", "+").replace("Z", "+00:00")
            datetime.fromisoformat(normalized)
        except ValueError:
            return None, None, (jsonify({"errors": [f"{label} must be an ISO-8601 timestamp"]}), 400)
    if since and until and since > until:
        return None, None, (jsonify({"errors": ["since must be <= until"]}), 400)
    return since, until, None


def _parse_alert_filters(default_type: str = "ending_soon"):
    """Parse the shared alert list filters; return (filters, error_response).

    ``filters`` carries ``type`` (default *default_type*), ``watch_id`` and the
    ``since``/``until`` bounds, matching ``list_alerts`` semantics exactly
    (``sort``/``order``/``limit``/``offset``/``include_dismissed`` are not
    relevant to counting and stay out of the helper).
    """
    alert_type = (request.args.get("type") or "").strip() or default_type
    watch_id = None
    raw_watch_id = (request.args.get("watch_id") or "").strip()
    if raw_watch_id:
        try:
            watch_id = int(raw_watch_id)
        except ValueError:
            return None, (
                jsonify({"errors": ["watch_id must be an integer"]}),
                400,
            )
    since, until, range_err = _parse_since_until()
    if range_err is not None:
        return None, range_err
    return {
        "type": alert_type,
        "watch_id": watch_id,
        "since": since,
        "until": until,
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
    soft-dismissed price-drop rows when true.
    """
    alert_type = _type_arg()
    filters, filter_err = _price_drop_filter_args()
    if filter_err is not None:
        return filter_err
    watch_id = filters["watch_id"]
    sort = filters["sort"]
    order = filters["order"]
    since = filters["since"]
    until = filters["until"]
    include_dismissed = filters["include_dismissed"]
    offset = filters["offset"]
    limit = filters["limit"]
    if limit is None:
        limit = 50
    conn = current_app.db_conn
    direction = "ASC" if order == "asc" else "DESC"
    if alert_type == "price_drop":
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
        total = conn.execute(
            f"SELECT COUNT(*) FROM watch_alert WHERE {where_sql}", params
        ).fetchone()[0]
        sort_column = "new_price" if sort == "price" else "created_at"
        rows = conn.execute(
            f"SELECT * FROM watch_alert WHERE {where_sql} "
            f"ORDER BY {sort_column} {direction}, id {direction} "
            "LIMIT ? OFFSET ?",
            [*params, limit, offset],
        ).fetchall()
        return jsonify({"alerts": [_alert_json(row) for row in rows], "total": int(total)})
    if alert_type != "ending_soon":
        return jsonify({"alerts": [], "total": 0})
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
    ``errors`` list. The response is a ``text/csv`` attachment named
    ``alerts.csv``; a filter that matches nothing still returns ``200`` with
    just the header row.
    """
    filters, filter_err = _price_drop_filter_args()
    if filter_err is not None:
        return filter_err
    watch_id = filters["watch_id"]
    since = filters["since"]
    until = filters["until"]
    include_dismissed = filters["include_dismissed"]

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
    rows = conn.execute(
        f"SELECT * FROM watch_alert WHERE {where_sql} "
        "ORDER BY created_at ASC, id ASC",
        params,
    ).fetchall()

    buffer = io.StringIO()
    writer = csv.writer(buffer)
    # Fixed header row: one data row per alert, oldest (created_at) first.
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


def alert_summary(conn, filters: dict) -> dict:
    """Count alerts matching *filters*, split by active/dismissed and type."""
    alert_type = filters["type"]
    if alert_type not in ("price_drop", "ending_soon"):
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
        where.append("watch_id = ?")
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
    from datetime import datetime, timezone

    conn = current_app.db_conn
    row = conn.execute(
        "SELECT * FROM watch_alert WHERE id = ? AND dismissed_at IS NULL",
        (alert_id,),
    ).fetchone()
    if row is None:
        return jsonify({"error": f"alert {alert_id} not found"}), 404
    stamp = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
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
    if isinstance(body, dict):
        raw_ids = body.get("ids")
    elif isinstance(body, list):
        raw_ids = body
    else:
        return jsonify({"errors": ["JSON body must be a list of ids or an object with ids"]}), 400
    if not isinstance(raw_ids, list) or not raw_ids:
        return jsonify({"errors": ["ids is required and must be a non-empty list"]}), 400
    ids: list[int] = []
    for value in raw_ids:
        if isinstance(value, bool) or not isinstance(value, int):
            return jsonify({"errors": ["ids must be integers"]}), 400
        if value not in ids:
            ids.append(value)

    conn = current_app.db_conn
    stamp = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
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

    Requires a JSON object with an ``ids`` list of unique-able integers;
    order is preserved, duplicates collapse.
    """
    if not isinstance(body, dict):
        return [], ["JSON object body required"]
    if "ids" not in body:
        return [], ["ids is required"]
    raw = body.get("ids")
    if not isinstance(raw, list):
        return [], ["ids must be a non-empty list of integers"]
    if not raw:
        return [], ["ids must be a non-empty list of integers"]
    ids: list[int] = []
    errors: list[str] = []
    for value in raw:
        if isinstance(value, bool) or not isinstance(value, int):
            errors.append("ids must contain only integers")
            continue
        if value not in ids:
            ids.append(value)
    return ids, errors


@alerts_bp.post("/restore")
@alerts_bp.post("/restore/")
def restore_alerts():
    """Restore several dismissed price-drop alerts at once.

    The JSON body must hold a non-empty ``ids`` list of integers; a missing /
    non-JSON body, an absent or empty list, or any non-integer entry is ``400``
    with an ``errors`` list. Ids are deduped preserving first-seen order; each
    unique id has its ``dismissed_at`` cleared and the response reports how
    many rows changed (``restored``), the deduped ``ids``, and the ids that
    matched nothing or were already active (``missing``).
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
    :func:`_alert_json`; anything else selects an ending-soon ``watch`` row
    serialized with :func:`_ending_soon_alert_json`. A missing id is a ``404``
    with ``{"error": "alert not found"}``.
    """
    conn = current_app.db_conn
    alert_type = (request.args.get("type") or "").strip()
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