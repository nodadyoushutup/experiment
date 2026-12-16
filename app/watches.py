"""Bidwatch watch/alert API (REQ-001 .. REQ-004).

``/api/watches`` manages the persisted watches (``app.models``, tables created
by ``init_watch_db`` in the app factory) and can re-check a watch on demand:

- ``POST   /api/watches``                  — create a watch (201 / 400)
- ``GET    /api/watches``                  — list watches (``?active=``, ``?q=``,
  ``?currency=``, ``?has_current_price=``, ``?since=``, ``?until=`` filters,
  sort/order, limit/offset)
- ``GET    /api/watches/summary``          — read-only watchlist totals over
  the same ``active``/``q``/``currency``/``has_current_price``/``since``/
  ``until`` scope as the
  list (active only by default)
- ``GET    /api/watches/quota``            — active used / tier limit / remaining
- ``GET    /api/watches/<watch_id>``       — single watch (200 / 404)
- ``PATCH  /api/watches/<watch_id>``       — update target_price/active/currency (200 / 400 / 404)
- ``DELETE /api/watches/<watch_id>``       — delete (204 / 404)
- ``GET    /api/watches/<watch_id>/alerts`` — price-drop alerts for one watch
  (``?sort=``, ``?order=``, ``?since=``, ``?until=``, ``?include_dismissed=``,
  ``?limit=``, ``?offset=`` — same filter contract as ``GET /api/alerts``)
- ``POST   /api/watches/<watch_id>/check`` — fetch the current price now and
  record an alert only when it is *strictly* below the watch's target

The price comes from the pluggable sweep fetcher (``app.sweep.make_fetcher``,
``BIDWATCH_FETCH_MODE`` = ``seeded``/``live``), so tests stay offline while the
route never depends on the marketplace being reachable.

Both the bare and the trailing-slash form of each collection rule are
registered, so clients never have to follow a redirect.

Newly created price-drop alerts are also pushed to the optional
``BIDWATCH_ALERT_WEBHOOK_URL`` webhook through :mod:`app.notifier` (best-effort:
a missing/blank URL skips the call and any transport failure is logged and
ignored). The legacy alias ``BIDWATCH_WEBHOOK_URL`` is still honored when the
documented variable is unset or blank.
"""

from __future__ import annotations

import logging
import math

from datetime import datetime, timezone

from flask import Blueprint, current_app, jsonify, request

import app.models as models
from app.alerts import (
    _alert_json,
    _item_name,
    _parse_paging,
    _parse_since_until,
    _price_drop_filter_args,
    _price_drop_query,
    should_fire_ending_soon,
)
from app.clock import iso as clock_iso
from app.db import is_sqlite_int
from app.sweep import _notify_new_alert, make_fetcher

logger = logging.getLogger(__name__)

bp = Blueprint("watches", __name__, url_prefix="/api/watches")


# ---------------------------------------------------------------- sweep check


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


def _close_fetcher(fetcher) -> None:
    """Release *fetcher* if it has a ``close``; never fail the request.

    The fetchers ``app.sweep.make_fetcher`` builds all release their transport
    through ``close()`` (``LiveFetcher`` the ``httpx`` client it created), but
    tests inject duck-typed stubs through that factory, so a missing ``close``
    is tolerated and a raising one is logged rather than turned into a 500 —
    the check's result is what the client asked for, not the cleanup.
    """
    close = getattr(fetcher, "close", None)
    if not callable(close):
        return
    try:
        close()
    except Exception:  # pragma: no cover - release is best-effort
        logger.exception("fetcher close failed")


def check_watches() -> dict:
    """Refresh every active watch's price and report the triggered ones.

    Each active watch is re-fetched through the configured fetcher, its
    ``current_price_cents`` / ``ends_at`` persisted, and every watch whose price
    met its target is disabled (``active = 0``) so a later run cannot alert on
    it twice. Ending-soon fires at most once per watch per listing end via
    ``ending_soon_notified_at``; it needs a fetched price (a price-drop alert
    row stores it), so a check that got none leaves that notification pending
    instead of recording a placeholder or failing. The alert timestamp and the
    ``ending_soon_notified_at`` stamp both come from the app clock seam — the
    same ``now`` that gated the fire. Pending alerts are then delivered once
    via ``app.alerts.deliver_pending``; a delivery failure is logged but never
    fails the request. The fetcher is released before delivery, on the success
    and the failure path alike, and a release failure is logged rather than
    turned into a 500 — the alerts still go out.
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
    try:
        for watch in rows:
            result = fetcher.fetch(_fetchable(watch))
            price_cents = None if not result or result.get("price_cents") is None else int(result["price_cents"])
            if price_cents is not None and not is_sqlite_int(price_cents):
                # A fetched price past SQLite's INTEGER bound cannot be bound
                # into ``current_price_cents`` (``sqlite3.OverflowError`` — a
                # 500); treat it like a missing price and keep the existing
                # "no price" handling.
                price_cents = None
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
            if notified or price_cents is None:
                continue
            if should_fire_ending_soon(new_ends, now, lead):
                fired_at = clock_iso(now)
                row = models.insert_watch_alert(
                    conn,
                    watch_id=watch["id"],
                    old_price=None,
                    new_price=price_cents / 100.0,
                    created_at=fired_at,
                )
                _notify_new_alert(row)
                conn.execute(
                    "UPDATE watch SET ending_soon_notified_at = ? WHERE id = ?",
                    (fired_at, watch["id"]),
                )
                ending_soon.append({"id": watch["id"], "item_name": _item_name(watch)})
        conn.commit()
    finally:
        # A live fetcher holds an ``httpx`` connection pool; release it here so
        # neither the price pass nor a delivery pass leaks one.
        _close_fetcher(fetcher)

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
@bp.post("/check/")
def check_all_watches():
    """Re-check every active watch now.

    Served at both ``POST /api/watches/check`` and its trailing-slash alias
    ``POST /api/watches/check/``.
    """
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


def _as_number(value):
    """Coerce a JSON number (or numeric string) to float; ``None`` if invalid.

    A JSON int too large for ``float`` (``float(10**400)`` raises
    ``OverflowError``) can never be a usable price, so it is rejected exactly
    like any other non-numeric value: uncoercible input returns ``None`` and
    the callers turn that into their documented 400 instead of a 500.
    """
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        # ``float("1e400")`` is ``inf`` and is dropped by the ``isfinite``
        # guard below, but a huge *int* literal raises instead — which would
        # escape as a 500. Treat it as invalid input.
        try:
            number = float(value)
        except (OverflowError, ValueError, TypeError):
            return None
    elif isinstance(value, str):
        try:
            number = float(value.strip())
        except ValueError:
            return None
    else:
        return None
    return number if math.isfinite(number) else None


def _valid_currency(value) -> bool:
    """True when ``value`` is a 3-letter alphabetic currency code."""
    if not isinstance(value, str):
        return False
    code = value.strip()
    return len(code) == 3 and code.isalpha()


def _watch_scope_args(args) -> tuple[dict, tuple | None]:
    """Parse the shared active/q/currency/has_current_price scope params.

    Returns ``(scope, error)`` where *scope* has keys ``active``, ``q``,
    ``currency``, ``has_current_price``, ``since`` and ``until``, and *error*
    is a ready-to-return ``(payload, status)`` tuple, or ``None``.
    ``GET /api/watches`` and
    ``GET /api/watches/summary`` both use this so their filter contracts can
    never drift: ``active`` defaults to ``True`` (active only), ``all`` means
    no active filter, ``q`` is passed through untouched (the model strips and
    ignores an empty needle), ``currency`` is a 3-letter alphabetic code
    (case-insensitive), and ``has_current_price`` selects priced / never
    priced watches. ``since`` / ``until`` bound ``watch.created_at``
    inclusively and are parsed by the shared
    :func:`app.alerts._parse_since_until` contract (every equivalent ISO-8601
    spelling, normalized to canonical UTC; ``None`` when absent). Anything
    else is a ``400`` with the documented message.
    """
    raw = args.get("active")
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
            return {}, (
                jsonify({"errors": ["active must be 1, 0, true, false, or all"]}),
                400,
            )
    q = args.get("q")
    currency_raw = args.get("currency")
    currency = None
    if currency_raw is not None and str(currency_raw).strip() != "":
        currency = str(currency_raw).strip()
        if not _valid_currency(currency):
            return {}, (
                jsonify({"errors": ["currency must be a 3-letter alphabetic code"]}),
                400,
            )
    has_raw = args.get("has_current_price")
    has_current_price: bool | None = None
    if has_raw is not None and has_raw.strip() != "":
        key = has_raw.strip().lower()
        if key in ("1", "true"):
            has_current_price = True
        elif key in ("0", "false"):
            has_current_price = False
        else:
            return {}, (
                jsonify(
                    {"errors": ["has_current_price must be 1, 0, true, or false"]}
                ),
                400,
            )
    since, until, range_error = _parse_since_until()
    if range_error is not None:
        return {}, range_error
    return {
        "active": active,
        "q": q,
        "currency": currency,
        "has_current_price": has_current_price,
        "since": since,
        "until": until,
    }, None


def _validate(body: dict) -> tuple[dict, list[str]]:
    """Validate a create-watch body; return ``(fields, errors)``.

    ``url`` must be a non-empty string and ``target_price`` a finite,
    non-negative number whose scaled cents fit SQLite's INTEGER bound;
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
    elif target_price < 0:
        errors.append("target_price must not be negative")
    elif not is_sqlite_int(int(round(target_price * 100))):
        errors.append("target_price is too large")
    else:
        fields["target_price"] = target_price

    currency = body.get("currency", "USD")
    if _valid_currency(currency):
        fields["currency"] = currency.strip()
    else:
        errors.append("currency must be a 3-letter alphabetic code")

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
        elif target_price < 0:
            errors.append("target_price must not be negative")
        elif not is_sqlite_int(int(round(target_price * 100))):
            errors.append("target_price is too large")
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
        if _valid_currency(currency):
            fields["currency"] = currency.strip()
        else:
            errors.append("currency must be a 3-letter alphabetic code")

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


# ---------------------------------------------------------------- routes



def watchlist_summary(
    conn,
    *,
    active: bool | None = True,
    q: str | None = None,
    currency: str | None = None,
    has_current_price: bool | None = None,
    since: str | None = None,
    until: str | None = None,
) -> dict:
    """Aggregate watchlist value totals over the shared watch scope.

    The totals cover exactly the rows ``GET /api/watches`` would list for the
    same ``active`` / ``q`` / ``currency`` / ``has_current_price`` scope and
    the same inclusive ``since`` / ``until`` ``created_at`` window (the
    ``models.list_watches_filtered`` query without paging), so watches the
    list view hides — e.g. the ones auto-deactivated after a trigger — stop
    inflating ``watch_count`` and the value totals.
    """
    rows = models.list_watches_filtered(
        conn,
        active=active,
        q=q,
        currency=currency,
        has_current_price=has_current_price,
        since=since,
        until=until,
    )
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
    """Aggregate watchlist totals over the same scope as ``GET /api/watches``.

    Accepts ``?active=`` (default ``1``), ``?q=``, ``?currency=``,
    ``?has_current_price=``, ``?since=``, and ``?until=`` with the list's
    exact contract (the ``since``/``until`` window bounds ``created_at``
    inclusively); ``sort`` /
    ``order`` / ``limit`` / ``offset`` do not apply here (they are neither
    validated nor applied).
    """
    scope, scope_err = _watch_scope_args(request.args)
    if scope_err is not None:
        return scope_err
    return jsonify(watchlist_summary(current_app.db_conn, **scope))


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


def _quota_refusal(conn):
    """Return a ``402`` response when the active-watch quota is exhausted.

    Body: ``{error, tier, limit, current}``; ``None`` when there is room.
    """
    config = current_app.config.get("BIDWATCH", {}) or {}
    quota = watch_quota(conn, config)
    if quota["used"] < quota["limit"]:
        return None
    tier = str(config.get("TIER") or "pro").lower()
    return (
        jsonify(
            {
                "error": "watch limit reached for tier",
                "tier": tier,
                "limit": quota["limit"],
                "current": quota["used"],
            }
        ),
        402,
    )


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
    if fields.get("active", True):
        refused = _quota_refusal(conn)
        if refused is not None:
            return refused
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
    ``has_current_price`` is an optional ``1``/``true`` (watches with a priced
    sweep) or ``0``/``false`` (watches never priced); empty/absent means no
    filter; invalid values are ``400``.
    ``since`` / ``until`` are optional ISO-8601 creation-window bounds
    (inclusive, normalized to UTC like the alert list); absent means no bound.
    ``sort``: ``created_at`` (default), ``target_price``, or ``url``.
    ``order``: ``desc`` (default) or ``asc``.
    """
    scope, scope_error = _watch_scope_args(request.args)
    if scope_error is not None:
        return scope_error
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
        active=scope["active"],
        q=scope["q"],
        currency=scope["currency"],
        has_current_price=scope["has_current_price"],
        since=scope["since"],
        until=scope["until"],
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
    if fields.get("active") is True:
        existing = models.get_watch(conn, watch_id)
        if existing is not None and not existing["active"]:
            refused = _quota_refusal(conn)
            if refused is not None:
                return refused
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
    """Price-drop alerts for one watch, or 404 if the watch is missing.

    Shares the ``GET /api/alerts`` filter contract through
    :func:`app.alerts._price_drop_query` (the ``watch_id`` filter is fixed to
    this watch): optional ``sort`` (``created_at`` default, or ``price``),
    ``order`` (``desc`` default, or ``asc``), ``since``/``until`` ISO bounds on
    ``created_at``, ``include_dismissed`` (default false) to include
    soft-dismissed rows, and ``limit`` (default 50, max 100) / ``offset``
    pagination. Invalid values are ``400`` with an ``errors`` list. The
    response is ``{"alerts": [...], "total": N}`` where ``total`` counts every
    row matching the filter before pagination.
    """
    conn = current_app.db_conn
    if models.get_watch(conn, watch_id) is None:
        return jsonify({"error": f"watch {watch_id} not found"}), 404
    filters, filter_err = _price_drop_filter_args()
    if filter_err is not None:
        return filter_err
    filters["watch_id"] = watch_id
    alerts, total = _price_drop_query(filters, [])
    return jsonify({"alerts": alerts, "total": total})


@bp.route("/<int:watch_id>/check", methods=["POST"])
@bp.route("/<int:watch_id>/check/", methods=["POST"])
def check_watch(watch_id: int):
    """Fetch the watch's price now; alert only on a real (strict) drop.

    An unknown watch is ``404``; an inactive watch (``active = 0``) is refused
    with ``409`` before the fetcher is built, so a deactivated watch is never
    re-priced and can never raise a new price-drop alert. Otherwise the
    response always carries an ``alert`` key: the stored alert payload when the
    fetched price is strictly below ``target_price``, else ``None``. The
    fetcher is released once its single price has been read — on the
    price-found and the price-missing path alike — and a release failure is
    logged rather than turned into a 500.
    """
    conn = current_app.db_conn
    watch = models.get_watch(conn, watch_id)
    if watch is None:
        return jsonify({"error": f"watch {watch_id} not found"}), 404
    if not bool(watch["active"]):
        return jsonify({"error": f"watch {watch_id} is inactive"}), 409

    config = current_app.config.get("BIDWATCH", {}) or {}
    fetcher = make_fetcher(
        config.get("FETCH_MODE", "seeded"),
        config.get("FETCH_SEED", 42),
        clock=current_app.now_fn,
    )
    target_price = float(watch["target_price"])
    try:
        price = _current_price(fetcher, watch)
    finally:
        # The fetcher is only needed for this one price; a live one owns an
        # ``httpx`` pool that must not outlive the request (either path).
        _close_fetcher(fetcher)
    if price is not None and not is_sqlite_int(int(round(price * 100))):
        # A fetched price past SQLite's INTEGER bound cannot be bound into
        # ``current_price_cents`` (``sqlite3.OverflowError`` — a 500), so treat
        # it like a missing price and take the "no usable price" path below.
        price = None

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

    conn.execute(
        "UPDATE watch SET current_price_cents = ? WHERE id = ?",
        (int(round(price * 100)), watch["id"]),
    )
    conn.commit()
    watch = models.get_watch(conn, watch_id) or watch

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
