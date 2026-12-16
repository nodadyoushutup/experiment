"""Bidwatch route layer.

Server-rendered pages plus the two manual worker actions:

- ``GET  /``                          workspace dashboard (watchlist value,
                                      quota meter, value history, recent events)
- ``GET  /listings``                  listing list with search + status filter
- ``GET  /listings/new``              create form
- ``POST /listings``                  create (tier listing-limit enforced)
- ``GET  /listings/<int:listing_id>`` listing detail (snapshots + events)
- ``GET  /listings/<int:listing_id>/edit`` edit form
- ``POST /listings/<int:listing_id>`` update
- ``POST /listings/<int:listing_id>/delete`` delete
- ``GET  /events``                    workspace events feed
- ``POST /sweeps``                    manual sweep pass
- ``POST /alerts/deliver``              manual alert-delivery pass

Every handler talks to the app's SQLite connection (``current_app.db_conn``) —
no per-request connections, no ORM. Swept/delivered work is executed through
the sweep/alert modules so the manual actions behave exactly like the worker
thread's passes.
"""

from __future__ import annotations

import math
import sqlite3
from datetime import datetime, timedelta, timezone

from flask import (
    Blueprint,
    abort,
    current_app,
    flash,
    redirect,
    render_template,
    request,
    url_for,
)

import app.models as models
from app.alerts import AlertDeliverer
from app.clock import iso as clock_iso
from app.db import MAX_SQLITE_INT, current_period
from app.sweep import SweepWorker, make_fetcher, parse_iso

bp = Blueprint("bidwatch", __name__)


# ---------------------------------------------------------------- helpers


def _conn() -> sqlite3.Connection:
    """The app's SQLite connection (set by ``create_app``)."""
    conn = getattr(current_app, "db_conn", None)
    if conn is None:
        raise RuntimeError("current_app.db_conn missing (create_app did not open it?)")
    return conn


def _config() -> dict:
    return current_app.config["BIDWATCH"]


def _workspace() -> sqlite3.Row:
    return models.get_workspace_or_404(_conn())


def _cents_to_dollars(cents: int) -> str:
    return f"${cents / 100:,.2f}"


def _parse_price(raw: str | None) -> int | None:
    """Parse a form price like ``45.00`` / ``45`` into cents; ``None`` on bad input."""
    if raw is None:
        return None
    raw = raw.strip()
    if not raw:
        return None
    try:
        value = float(raw)
    except ValueError:
        return None
    if not math.isfinite(value) or value < 0:
        return None
    cents = int(round(value * 100))
    # A value above SQLite's INTEGER bound would raise ``sqlite3.OverflowError``
    # (a 500) when bound into ``price_cents``; reject it as bad input instead.
    if cents > MAX_SQLITE_INT:
        return None
    return cents


def _parse_ends_at(raw: str | None) -> str | None:
    """Normalize an ``ends_at`` form field to the stored UTC form; ``None`` when blank.

    The tolerant parser accepts the three shapes a user can submit — a naive
    ``datetime-local`` value (read as UTC), a ``Z``-suffixed value, and an
    explicit offset (``+02:00``) — and the parsed instant is re-rendered
    through the clock so what is stored is always the canonical
    ``%Y-%m-%dT%H:%M:%SZ`` UTC form (microseconds dropped). Text that does not
    parse is returned as typed, so ``_validate_listing`` can flag it and the
    error re-render can echo it back.
    """
    if raw is None:
        return None
    raw = raw.strip().replace(" ", "T")
    if not raw:
        return None
    parsed = parse_iso(raw)
    if parsed is None:
        return raw
    return clock_iso(parsed)


def _listing_form_fields() -> dict:
    """Read the shared listing form fields out of the request body."""
    form = request.form
    return {
        "title": form.get("title", "").strip(),
        "marketplace": form.get("marketplace", "").strip(),
        "url": form.get("url", "").strip(),
        # The raw text, so an error re-render can put it back in the price
        # input; ``price_cents`` below stays the parsed value for the models.
        "price": form.get("price", "").strip(),
        "price_cents": _parse_price(form.get("price")),
        "ends_at": _parse_ends_at(form.get("ends_at")),
        "notes": form.get("notes", "").strip(),
    }


def _validate_listing(fields: dict) -> list[str]:
    errors: list[str] = []
    if not fields["title"]:
        errors.append("Title is required.")
    if not fields["marketplace"]:
        errors.append("Marketplace is required.")
    if not fields["url"]:
        errors.append("URL is required.")
    elif "://" not in fields["url"]:
        errors.append("URL must include a scheme (e.g. https://…).")
    if fields["price_cents"] is None:
        errors.append("Price must be a number like 45.00.")
    if fields["ends_at"] is not None and parse_iso(fields["ends_at"]) is None:
        errors.append("Ends at is not a valid timestamp.")
    return errors


def _render_listing_form(template: str, listing=None, errors=None):
    config = _config()
    ws = _workspace()
    limit = config.get("LISTING_LIMIT", 200)
    count = models.count_listings(_conn(), ws["id"])
    if errors is None:
        errors = []
    if listing is None and count >= limit:
        errors = errors + [
            f"Listing limit reached ({count}/{limit}) — upgrade the tier to track more."
        ]
    return render_template(
        template,
        workspace=ws,
        listing=listing,
        errors=errors,
        form=(_listing_form_fields() if listing is None else None),
        limit=limit,
        count=count,
    )


# ---------------------------------------------------------------- pages


@bp.route("/")
def dashboard():
    conn = _conn()
    config = _config()
    ws = _workspace()
    period = current_period()

    value = models.workspace_value(conn, ws["id"])
    listing_count = models.count_listings(conn, ws["id"])
    limit = config.get("LISTING_LIMIT", 200)
    quota = config.get("ALERT_QUOTA_MONTHLY", 1000)
    delivered = models.delivered_alerts_in_period(conn, ws["id"], period)
    usage = models.usage_row(conn, ws["id"], period)

    window_days = config.get("VALUE_HISTORY_DAYS", 30)
    since = (datetime.now(timezone.utc) - timedelta(days=window_days)).strftime(
        "%Y-%m-%d"
    )
    history = [
        (day, total)
        for day, total in models.value_history(conn, ws["id"])
        if day >= since
    ]

    return render_template(
        "dashboard.html",
        page="dashboard",
        workspace=ws,
        period=period,
        watchlist_value=value,
        watchlist_value_dollars=_cents_to_dollars(value),
        listing_count=listing_count,
        listing_limit=limit,
        alerts_delivered=delivered,
        alert_quota=quota,
        quota_used=delivered,
        quota_remaining=max(quota - delivered, 0),
        metered_count=usage["metered_count"] if usage else 0,
        usage_charge_cents=usage["charge_cents"] if usage else 0,
        value_history=history,
        recent_events=models.workspace_events(conn, ws["id"], limit=10),
        tier=config.get("TIER", ws["tier"]),
        sweep_interval=config.get("SWEEP_INTERVAL_SECONDS", 3600),
        unit_price=config.get("ALERT_UNIT_PRICE", 0.005),
    )


@bp.route("/listings")
def listing_list():
    conn = _conn()
    ws = _workspace()
    search = request.args.get("search", "").strip()
    status = request.args.get("status", "").strip()

    listings = models.list_listings(conn, ws["id"], search=search)
    if status:
        listings = [row for row in listings if row["status"] == status]

    return render_template(
        "listings.html",
        page="listings",
        workspace=ws,
        listings=listings,
        search=search,
        status=status,
    )


@bp.route("/listings/new")
def listing_new():
    return _render_listing_form("listing_form.html", listing=None)


@bp.route("/listings", methods=["POST"])
def listing_create():
    conn = _conn()
    ws = _workspace()
    config = _config()
    fields = _listing_form_fields()
    limit = config.get("LISTING_LIMIT", 200)
    count = models.count_listings(conn, ws["id"])
    errors = _validate_listing(fields)
    if count >= limit:
        errors.append(
            f"Listing limit reached ({count}/{limit}) — upgrade the tier to track more."
        )
    if errors:
        return render_template(
            "listing_form.html",
            page="listing_form",
            workspace=ws,
            listing=None,
            errors=errors,
            form=fields,
            limit=limit,
            count=count,
        )
    listing_id = models.insert_listing(
        conn,
        workspace_id=ws["id"],
        title=fields["title"],
        marketplace=fields["marketplace"],
        url=fields["url"],
        price_cents=fields["price_cents"] or 0,
        ends_at=fields["ends_at"],
        notes=fields["notes"],
    )
    conn.commit()
    flash("Listing created.", "success")
    return redirect(url_for("bidwatch.listing_detail", listing_id=listing_id))


@bp.route("/listings/<int:listing_id>")
def listing_detail(listing_id: int):
    conn = _conn()
    listing = models.get_listing(conn, listing_id)
    if listing is None:
        abort(404)
    ws = _workspace()
    return render_template(
        "listing_detail.html",
        page="listing_detail",
        workspace=ws,
        listing=listing,
        snapshots=models.listing_snapshots(conn, listing_id),
        events=models.listing_events(conn, listing_id),
    )


@bp.route("/listings/<int:listing_id>/edit")
def listing_edit(listing_id: int):
    conn = _conn()
    listing = models.get_listing(conn, listing_id)
    if listing is None:
        abort(404)
    ws = _workspace()
    config = _config()
    limit = config.get("LISTING_LIMIT", 200)
    count = models.count_listings(conn, ws["id"])
    return render_template(
        "listing_form.html",
        page="listing_form",
        workspace=ws,
        listing=listing,
        errors=[],
        form={
            "title": listing["title"],
            "marketplace": listing["marketplace"],
            "url": listing["url"],
            "price": f"{listing['price_cents'] / 100:.2f}",
            "ends_at": listing["ends_at"] or "",
            "notes": listing["notes"],
        },
        limit=limit,
        count=count,
    )


@bp.route("/listings/<int:listing_id>", methods=["POST"])
def listing_update(listing_id: int):
    conn = _conn()
    listing = models.get_listing(conn, listing_id)
    if listing is None:
        abort(404)
    ws = _workspace()
    config = _config()
    limit = config.get("LISTING_LIMIT", 200)
    count = models.count_listings(conn, ws["id"])
    fields = _listing_form_fields()
    errors = _validate_listing(fields)
    if errors:
        return render_template(
            "listing_form.html",
            page="listing_form",
            workspace=ws,
            listing=listing,
            errors=errors,
            form=fields,
            limit=limit,
            count=count,
        )
    models.update_listing(
        conn,
        listing_id,
        title=fields["title"],
        marketplace=fields["marketplace"],
        url=fields["url"],
        price_cents=fields["price_cents"] or 0,
        ends_at=fields["ends_at"],
        notes=fields["notes"],
    )
    conn.commit()
    flash("Listing updated.", "success")
    return redirect(url_for("bidwatch.listing_detail", listing_id=listing_id))


@bp.route("/listings/<int:listing_id>/delete", methods=["POST"])
def listing_delete(listing_id: int):
    conn = _conn()
    listing = models.get_listing(conn, listing_id)
    if listing is None:
        abort(404)
    conn.execute("DELETE FROM listing WHERE id = ?", (listing_id,))
    conn.commit()
    flash(f"Deleted “{listing['title']}”.", "success")
    return redirect(url_for("bidwatch.listing_list"))


@bp.route("/events")
def events():
    conn = _conn()
    ws = _workspace()
    limit_raw = request.args.get("limit", "")
    try:
        # Clamp below SQLite's INTEGER max: a huge limit would otherwise be
        # bound into ``LIMIT ?`` and raise sqlite3.OverflowError (500).
        limit = min(max(int(limit_raw), 1), MAX_SQLITE_INT)
    except ValueError:
        limit = 50
    offset_raw = request.args.get("offset", "")
    try:
        # Same lenient clamp as ``limit``: an unparseable/blank offset is 0, a
        # negative one is 0, and anything past SQLite's INTEGER max is clamped
        # so ``OFFSET ?`` can never raise sqlite3.OverflowError (500).
        offset = min(max(int(offset_raw), 0), MAX_SQLITE_INT)
    except ValueError:
        offset = 0
    kind = request.args.get("kind", "").strip()
    known_kinds = {"price_drop", "ending_soon", "status_change"}
    if kind not in known_kinds:
        kind = None
    return render_template(
        "events.html",
        page="events",
        workspace=ws,
        events=models.workspace_events(
            conn, ws["id"], limit=limit, kind=kind, offset=offset
        ),
        kind=kind,
        limit=limit,
        offset=offset,
        max_limit=MAX_SQLITE_INT,
    )


# ---------------------------------------------------------------- actions


@bp.route("/sweeps", methods=["POST"])
def sweep_now():
    """Manual sweep pass — same worker the background thread runs, on the app's
    SQLite connection, using the configured fetcher mode/seed."""
    conn = _conn()
    config = _config()
    fetcher = make_fetcher(
        config.get("FETCH_MODE", "seeded"), config.get("FETCH_SEED", 42)
    )
    try:
        worker = SweepWorker(conn, fetcher, config)
        swept = worker.run_once()
    finally:
        # A live fetcher owns an HTTP connection pool; release it on success
        # and on failure alike, so no request leaks one.
        fetcher.close()
    return render_template(
        "sweep_result.html",
        page="sweep_result",
        swept=swept,
    )


@bp.route("/alerts/deliver", methods=["POST"])
def deliver_alerts():
    """Manual alert-delivery pass — deliver every pending event against the
    workspace's monthly quota (metered beyond quota)."""
    conn = _conn()
    config = _config()
    summary = AlertDeliverer(conn, config).deliver_pending()
    return render_template(
        "alert_result.html",
        page="alert_result",
        summary=summary,
    )