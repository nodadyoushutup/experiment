"""Bidwatch application package — the ``create_app`` factory.

Wires everything the other modules expect (DESIGN.md §4 layout)::

- ``load_config`` (``app/config.py``, DESIGN.md §6) — every runtime setting is
  a ``BIDWATCH_*`` env var with per-tier defaults; the resolved dict is stored
  on ``app.config["BIDWATCH"]`` and mirrored onto ``current_app`` as the
  plain attributes ``SweepThread`` reads (``app.config`` stays Flask's own
  mapping; ``create_app`` copies the values onto the app object directly).
- ``app/db.py`` — the SQLite connection is opened once and held on the app
  object as ``app.db_conn``; routes reach it via ``current_app.db_conn`` (no
  per-request connections, no ORM). The connection is opened with
  ``check_same_thread=False`` and wrapped so ``close()`` is a no-op: it lives
  as long as the app, shared by request threads and the sweep worker thread.
- Template/static roots come from ``BIDWATCH_TEMPLATE_DIR`` /
  ``BIDWATCH_STATIC_DIR`` (package ``app/templates`` / ``app/static`` by
  default).
- Clock seam: the injectable clock (``app/clock.py``) is installed on the app
  by ``configure_clock(app, config)`` — ``app.now_fn`` / ``app.now_iso_fn`` /
  ``app.clock`` / ``app.clock_now_fn``. Quota accounting (``app/alerts.py``)
  and the ending-soon window (``app/sweep.py``) therefore share one "now":
  a ``{"NOW": ...}`` override beats ``BIDWATCH_NOW`` in the environment,
  which in turn beats the wall clock. The same resolved clock stamps the
  seeded fixture rows, so pinned time ⇒ deterministic data.
- Logger configured from ``BIDWATCH_LOG_LEVEL``; secret key from
  ``BIDWATCH_SECRET_KEY``; Jinja helpers (``cents_to_dollars``, ``period``)
  registered; 404 handled by a small rendered error page.
- Routes: the ``bidwatch`` blueprint from ``app/routes.py``; the watch API
  blueprint from ``app/watches.py`` — ``watches_bp`` is mounted at
  ``/api/watches`` — and the alert blueprint from ``app/alerts.py`` —
  ``alerts_bp`` at ``/api/alerts`` (no ``url_prefix`` is passed here, so the
  prefixes live on the blueprint constructors). The
  alerts blueprint carries the read-only ``GET /api/alerts/export.csv``
  download: it reuses the ``GET /api/alerts`` filter parsing (``watch_id``,
  ``since``, ``until``, ``include_dismissed``, ``sort``/``order``), keeps the
  same ``400 {"errors": [...]}`` contract for a bad filter, and streams an
  attached ``alerts.csv`` with the fixed header
  ``id,watch_id,old_price,new_price,dismissed,created_at``, rows ordered by
  ``created_at`` ascending (header only when nothing matches). The static
  ``export.csv`` rule cannot be shadowed by the ``GET /api/alerts/<int:alert_id>``
  detail rule — the ``int`` converter never matches ``export.csv``.
- Sweep autostart: the background sweep thread (``app/sweep.py``) is started
  only when ``BIDWATCH_SWEEP_AUTOSTART`` is true, so tests never spawn it; the
  handle is held on ``app.sweep_thread`` (``stop()`` shuts it down).

Usage::

    from app import create_app

    app = create_app(overrides={"DB_PATH": ":memory:"})   # tests

The module-level ``app = create_app()`` at the bottom is the WSGI entrypoint
gunicorn serves (``bidwatch:app``); tests build their own app via
``create_app(overrides=...)``.

``BIDWATCH_DB_PATH`` defaults to ``/data/bidwatch.db`` (the compose volume);
when that directory is not writable (e.g. local dev/tests on a workstation)
the factory falls back to ``.venv``-adjacent ``bidwatch.db`` next to the repo
root and logs the fallback, so importing ``app`` never needs ``/data``.
"""

from __future__ import annotations

import logging
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

from flask import Flask, jsonify, render_template, request
from werkzeug.routing import IntegerConverter, ValidationError

from app.clock import configure_clock, iso as clock_iso, now as clock_now
from app.clock import now_iso as clock_now_iso
from app.config import (
    DEFAULT_TIER,
    ENV_PREFIX,
    ConfigError,
    TIER_DEFAULTS,
    coerce_now,
    load_config,
    tier_limits,
)
from app.db import MAX_SQLITE_INT, current_period, SCHEMA_SQL
from app.models import init_watch_db
from app.routes import bp as bidwatch_bp
from app.sweep import start_sweep_thread
from app.watches import bp as watches_bp
from app.alerts import alerts_bp

_LOG_LEVELS = {
    "critical": logging.CRITICAL,
    "error": logging.ERROR,
    "warning": logging.WARNING,
    "warn": logging.WARNING,
    "info": logging.INFO,
    "debug": logging.DEBUG,
}


def cents_to_dollars(cents: int) -> str:
    """Jinja helper: integer cents → ``$1,234.56``."""
    return f"${cents / 100:,.2f}"


def _sqlite_int_pattern(max_value: int) -> str:
    """Regex for the decimal strings of ``0..max_value`` (leading zeros allowed).

    Used by :class:`SqliteIntConverter`: the bound has to live in the *regex*,
    not only in ``to_python``. A converter that accepts ``\\d+`` and then
    raises ``ValidationError`` from ``to_python`` makes the matcher fall back
    to "path matched another method" — Werkzeug turns that ``NoMatch`` into a
    ``405``, not the ``404`` an out-of-range id must produce. Rejecting the
    value in the pattern itself means the rule never matches at all.
    """
    digits = str(max_value)
    width = len(digits)
    # A shorter run of digits is always <= max_value ("007" included: the
    # leading-zero prefix below lets it be read as 7).
    alternatives = [rf"\d{{1,{width - 1}}}"] if width > 1 else []
    prefix = ""
    for index, digit in enumerate(digits):
        high = int(digit) - 1
        if high >= 0:
            alternatives.append(
                prefix + f"[0-{high}]" + rf"\d{{{width - index - 1}}}"
            )
        prefix += digit
    alternatives.append(prefix)
    return "0*(?:" + "|".join(alternatives) + ")"


class SqliteIntConverter(IntegerConverter):
    """``<int:...>`` converter bounded at SQLite's INTEGER max (EXPERIMENT-95).

    Every ``<int:...>`` route variable here is a primary key, so a value above
    ``MAX_SQLITE_INT`` can never name a row — and binding it to ``?`` raises
    ``sqlite3.OverflowError`` (a 500) instead of the 404 the route documents.
    :attr:`regex` therefore only matches ids ``0..MAX_SQLITE_INT``, so an
    oversized path id simply does not match the rule and Flask answers 404:
    the JSON handler for ``/api/*`` and the rendered page for HTML routes.
    In-range ids (including the bound itself) parse exactly as before.
    """

    regex = _sqlite_int_pattern(MAX_SQLITE_INT)

    def to_python(self, value: str):
        parsed = super().to_python(value)
        if parsed > MAX_SQLITE_INT:
            raise ValidationError()
        return parsed


def period(now=None) -> str:
    """Jinja helper: the monthly metering period, e.g. ``2025-06``.

    Reads "now" through the clock seam (``app.clock.now``) so a pinned clock
    moves the displayed period along with the quota window.
    """
    return current_period(clock_now() if now is None else now)


def _resolve_db_path(db_path: str) -> str:
    """Validate *db_path* is usable; fall back to ``./bidwatch.db``.

    ``BIDWATCH_DB_PATH`` defaults to ``/data/bidwatch.db`` — the compose
    volume. On a workstation (or a test import of the module-level ``app``)
    ``/data`` usually does not exist, so open the database next to the repo
    root instead of crashing the factory.
    """
    path = Path(db_path)
    if path.parent.exists():
        return db_path
    fallback = Path(__file__).parent.parent / "bidwatch.db"
    logging.getLogger("bidwatch").debug(
        "%s is not usable; falling back to %s", db_path, fallback
    )
    return str(fallback)


def _open_db(db_path: str, now_iso: str | None = None) -> sqlite3.Connection:
    """Open *db_path* with a single shared connection (SQLite serializes).

    The connection is opened ``check_same_thread=False`` because the sweep
    worker commits on its own thread; SQLite serializes access. The schema is
    created here (``SCHEMA_SQL``) and the default workspace/listings seeded so
    a fresh file is ready to use. *now_iso* is the clock-seam instant used to
    stamp the seeded rows (defaults to the wall clock), so a pinned clock
    yields deterministic fixtures.
    """
    path = Path(db_path)
    if path.parent and not path.parent.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.executescript(SCHEMA_SQL)
    _seed(conn, now_iso=now_iso)
    conn.commit()
    return conn


def _seed(conn: sqlite3.Connection, now_iso: str | None = None) -> None:
    """Seed the default workspace + listings when the file is fresh.

    Timestamps come from the clock seam (``now_iso`` / ``BIDWATCH_NOW`` / the
    wall clock) — never ``datetime.now`` directly — so the seeded fixtures move
    with a pinned clock (DESIGN.md §6 "now" seam).
    """
    row = conn.execute("SELECT id FROM workspace LIMIT 1").fetchone()
    if row is not None:
        return
    if now_iso is None:
        now_iso = clock_now_iso()
    stamp = str(now_iso)
    # ``ends_at`` is relative to the seam instant: the seeded listing is always
    # ~6h out from "now" (ending-soon window demos stay deterministic).
    ends = clock_iso(
        datetime.fromisoformat(stamp.replace("Z", "+00:00")) + timedelta(hours=6)
    )
    cur = conn.execute(
        "INSERT INTO workspace (name, tier, sweep_interval_seconds, webhook_url, created_at)"
        " VALUES ('main', 'pro', 3600, NULL, ?)",
        (stamp,),
    )
    workspace_id = cur.lastrowid
    conn.execute(
        "INSERT INTO listing (workspace_id, title, marketplace, url, status,"
        " price_cents, ends_at, notes, created_at)"
        " VALUES (?, 'Vintage Omega Seamaster', 'ebay', 'https://ebay.test/i/OM1', 'active',"
        " 45000, ?, 'Original box, papers.', ?)",
        (workspace_id, ends, stamp),
    )
    conn.execute(
        "INSERT INTO listing (workspace_id, title, marketplace, url, status,"
        " price_cents, ends_at, notes, created_at)"
        " VALUES (?, 'Rolex Submariner 16610', 'ebay', 'https://ebay.test/i/SUB2', 'active',"
        " 82500, NULL, 'Serviced 2023.', ?)",
        (workspace_id, stamp),
    )


class SharedConnection:
    """A SQLite connection shared with the worker thread.

    ``check_same_thread=True`` is the sqlite3 default; the sweep worker
    commits on its own thread, so the factory opens the connection with
    ``check_same_thread=False`` (SQLite serializes access; writers hold the
    database write lock). ``close()`` is a no-op — the connection outlives
    every request context; the app object holds it for the worker.
    """

    def __init__(self, conn):
        self._conn = conn

    def __getattr__(self, name):
        return getattr(self._conn, name)

    def close(self):
        return None


def resolve_config(
    overrides: dict | None = None,
    *,
    config: dict | None = None,
    env: dict | None = None,
) -> dict:
    """Resolve the app config for ``create_app``: overrides beat env.

    ``create_app``/``create_app(config=...)`` is the documented precedence
    order:

    1. ``overrides`` — bare config names (``{"DB_PATH": ..., "NOW": ...}``),
       also accepted with the ``BIDWATCH_`` prefix or in lower case;
    2. the environment — every ``BIDWATCH_*`` variable (``env`` defaults to
       ``os.environ``);
    3. ``TIER_DEFAULTS`` — the per-tier listing limit / sweep cadence / monthly
       alert quota (DESIGN.md §6), keyed off the resolved ``TIER``.

    A prebuilt ``config`` dict (handy in tests) is the starting point; anything
    it omits is filled from the environment and the tier defaults, and
    ``overrides`` are applied last, so overrides always win. A ``NOW`` entry is
    coerced through :func:`app.config.coerce_now` and a bad value raises
    :class:`ConfigError` — ``create_app`` never silently half-configures.
    """
    if not overrides and config is None:
        return load_config(env=env)

    base = load_config(env=env)
    merged = {**base, "TIER": base.get("TIER", DEFAULT_TIER)}
    if config:
        merged.update(config)
    for key, value in (overrides or {}).items():
        normalized = key.upper()
        if normalized.startswith(ENV_PREFIX):
            normalized = normalized[len(ENV_PREFIX):]
        if normalized == "NOW":
            value = coerce_now(value)
        merged[normalized] = value
    # Env-vs-overrides precedence holds even when a prebuilt config carried a
    # value the explicit overrides did not touch.
    merged.setdefault("TIER", DEFAULT_TIER)
    return merged


def create_app(overrides: dict | None = None, *, config: dict | None = None) -> Flask:
    """Build the Bidwatch Flask app.

    ``overrides`` is a plain dict keyed by config name without the ``BIDWATCH_``
    prefix (e.g. ``{"DB_PATH": tmp_path, "FETCH_MODE": "seeded", "NOW": "..."}``);
    it wins over the environment, which wins over the per-tier defaults. ``config``
    may be a fully resolved config dict (tests that build one by hand); overrides
    are layered on top of it. ``env`` is read from ``os.environ`` — tests clear
    ``BIDWATCH_*`` and pass ``overrides`` instead.
    """
    config = resolve_config(overrides, config=config)

    app = Flask(
        __name__,
        template_folder=config.get("TEMPLATE_DIR"),
        static_folder=config.get("STATIC_DIR"),
    )

    # -- core settings ---------------------------------------------------
    app.config["BIDWATCH"] = config
    # Mirror the config onto the app object: SweepThread reads plain attributes
    # (``app.config.get(...)``, ``app.db_conn``, ``app.logger``) off the Flask
    # app it was handed.
    for key, value in config.items():
        setattr(app, key, value)
    app.config["BIDWATCH"] = config
    app.secret_key = config.get("SECRET_KEY", "dev-secret")

    # -- clock seam (injectable "now" for quota + windows) ---------------
    # Installed before the DB is seeded so the seeded rows are stamped with the
    # pinned instant. Resolution: the config ``NOW`` (which ``load_config``
    # already populated from ``BIDWATCH_NOW``, and which an explicit
    # ``{"NOW": ...}`` override beats) → module injection → wall clock.
    clock = configure_clock(app, config)
    app.now_fn = clock
    app.now_iso_fn = clock_now_iso
    app.now_iso = clock_now_iso
    app.clock = clock
    app.clock_fn = clock
    app.clock_now_fn = clock_now
    # Every consumer (quota in ``app.alerts``, windows in ``app.sweep``) reads
    # "now" through this seam, never ``datetime.now`` directly. ``period_fn`` is
    # the clock-aware monthly period (``2025-06``), so the quota window follows
    # the same pinned clock as the timestamps.
    app.period_fn = period

    # -- logger ----------------------------------------------------------
    level_name = str(config.get("LOG_LEVEL", "info")).lower()
    level = _LOG_LEVELS.get(level_name, logging.INFO)
    handler = logging.StreamHandler()
    handler.setFormatter(
        logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
    )
    app.logger.handlers.clear()
    app.logger.addHandler(handler)
    app.logger.setLevel(level)
    app.logger.propagate = False

    # -- SQLite connection, held on the app object ----------------------
    db_path = _resolve_db_path(config.get("DB_PATH", "/data/bidwatch.db"))
    # Seed with the resolved clock instant (not wall time) so fixtures move
    # with a pinned clock and the quota period matches the seeded rows.
    app.db_conn = SharedConnection(_open_db(db_path, now_iso=clock_now_iso()))
    # The watch/alert tables live alongside SCHEMA_SQL and are created on the
    # same shared connection, so ``/api/watches`` is usable on a fresh file.
    init_watch_db(app.db_conn)

    # -- helpers ---------------------------------------------------------
    app.jinja_env.filters["cents"] = cents_to_dollars
    app.jinja_env.globals["cents_to_dollars"] = cents_to_dollars
    app.jinja_env.globals["period"] = period

    # -- routes ----------------------------------------------------------
    # Bound the ``int`` converter *before* any rule is added: rules capture
    # their converters at ``Map.add``/``Rule.bind`` time, so an oversized path
    # id must be rejected by the matcher for every ``<int:...>`` route
    # (watches, alerts, listings) instead of reaching a handler and raising
    # ``sqlite3.OverflowError`` (EXPERIMENT-95).
    app.url_map.converters["int"] = SqliteIntConverter
    app.register_blueprint(bidwatch_bp)
    app.register_blueprint(watches_bp)
    app.register_blueprint(alerts_bp)

    # -- health (EXPERIMENT-63) ------------------------------------------
    @app.get("/api/health")
    @app.get("/api/health/")
    def health():
        """Liveness probe: runs ``SELECT 1`` on the shared DB connection."""
        try:
            app.db_conn.execute("SELECT 1").fetchone()
        except Exception:  # noqa: BLE001 - any DB failure means unhealthy
            app.logger.exception("health check failed")
            return jsonify({"status": "error"}), 503
        return jsonify({"status": "ok", "tier": config.get("TIER")}), 200

    # -- 404 -------------------------------------------------------------
    @app.errorhandler(404)
    def not_found(_error):
        app.logger.debug("404: %s", _error)
        if request.path.startswith("/api/") or request.path == "/api":
            return jsonify({"error": "not found"}), 404
        return render_template("404.html"), 404

    # -- 405 (JSON for the API, Flask default elsewhere) -----------------
    @app.errorhandler(405)
    def method_not_allowed(error):
        if request.path.startswith("/api/") or request.path == "/api":
            resp = jsonify({"error": "method not allowed"})
            resp.status_code = 405
            allow = getattr(error, "valid_methods", None)
            if allow:
                resp.headers["Allow"] = ", ".join(sorted(allow))
            return resp
        return error

    # -- 500 (JSON for the API, Flask default elsewhere) -----------------
    # Completes the JSON error contract for /api/* (404, 405, 500): an
    # unhandled exception answers with {"error": ...} instead of Flask's
    # HTML page. The exception text is logged, never sent to the client.
    @app.errorhandler(500)
    def internal_server_error(error):
        """Unhandled failure: JSON 500 for the API, Flask's page elsewhere."""
        if request.path.startswith("/api/") or request.path == "/api":
            original = getattr(error, "original_exception", None)
            app.logger.error("500: %s", original or error)
            return jsonify({"error": "internal server error"}), 500
        return error

    # -- sweep autostart (opt-in via BIDWATCH_SWEEP_AUTOSTART) -----------
    if config.get("SWEEP_AUTOSTART", False):
        app.sweep_thread = start_sweep_thread(app)
    else:
        app.sweep_thread = None

    return app


app = create_app()