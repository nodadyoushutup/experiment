"""Shared pytest fixtures for the Bidwatch suite (DESIGN.md §5 / §6).

Everything the tests need is built here, so test modules stay short and never
touch the real filesystem paths from the environment:

- ``tmp_db_path``      — per-test SQLite file under pytest's ``tmp_path``
  (``BIDWATCH_DB_PATH`` override; never ``/data/bidwatch.db``).
- ``resolved_config``  — the config dict ``create_app`` would build, with
  ``BIDWATCH_*`` env vars ignored and documented per-tier defaults in force.
- ``app`` / ``client`` — a ``create_app``-built app plus Flask's test client;
  no server is ever started (README ground rule 3).
- ``conn``             — the app's shared SQLite connection (``app.db_conn``),
  so tests and the sweep worker see the same data.
- ``seeded_fetcher``   — a fresh ``SeededFetcher`` per test (deterministic, no
  network; ``BIDWATCH_FETCH_MODE=seeded``).
- ``now`` / ``now_iso`` / ``period`` — a fixed, timezone-aware clock so
  snapshot/event/quota assertions are stable.
- ``sweep_autostart_calls`` + ``assert_no_sweep_thread`` — guard rails proving
  ``create_app`` never autostarts the background sweep worker in tests
  (``BIDWATCH_SWEEP_AUTOSTART=false``); the suite drives
  ``SweepWorker.run_once()`` explicitly instead.

The host environment cannot leak into a test: an autouse fixture deletes every
``BIDWATCH_*`` variable before each test, and the app fixtures pass ``env={}``
to ``load_config``.

The repository checkout cannot be littered either: importing ``app`` runs the
module-level ``app = create_app()`` WSGI entrypoint, so the import below
temporarily points ``BIDWATCH_DB_PATH`` at a throwaway file, and a
session-scoped guard redirects the factory's ``/data`` → ``<repo>/bidwatch.db``
fallback to a session temp dir. No fixture ever writes to the repo root.
"""

from __future__ import annotations

import os
import sqlite3
import sys
import tempfile
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

# ---------------------------------------------------------------------------
# Import-time hygiene
# ---------------------------------------------------------------------------
# ``import app`` executes ``app = create_app()`` (the gunicorn entrypoint). With
# no ``BIDWATCH_DB_PATH`` in the environment that resolves to
# ``/data/bidwatch.db`` and, when ``/data`` is missing, falls back to
# ``<repo>/bidwatch.db`` — importing the package would drop a database file in
# the checkout. Point it at a throwaway path for the duration of the import,
# then restore the environment exactly as it was.
_PREEXISTING_DB_PATH = os.environ.get("BIDWATCH_DB_PATH")
_IMPORT_DB_PATH = Path(tempfile.mkdtemp(prefix="bidwatch-import-")) / "bidwatch-import.db"
os.environ["BIDWATCH_DB_PATH"] = str(_IMPORT_DB_PATH)
# The same import also builds the WSGI app, which would start the background
# sweep thread when the host environment says ``BIDWATCH_SWEEP_AUTOSTART=true``
# (and leak a ``bidwatch-sweep`` thread into every test). Force it off.
_PREEXISTING_AUTOSTART = os.environ.get("BIDWATCH_SWEEP_AUTOSTART")
os.environ["BIDWATCH_SWEEP_AUTOSTART"] = "false"

from app import create_app as _create_app  # noqa: E402
from app.config import load_config, tier_limits  # noqa: E402
from app.db import current_period  # noqa: E402
from app.sweep import SeededFetcher, SweepWorker  # noqa: E402

if _PREEXISTING_DB_PATH is None:
    os.environ.pop("BIDWATCH_DB_PATH", None)
else:  # pragma: no cover - depends on the invoking environment
    os.environ["BIDWATCH_DB_PATH"] = _PREEXISTING_DB_PATH

if _PREEXISTING_AUTOSTART is None:
    os.environ.pop("BIDWATCH_SWEEP_AUTOSTART", None)
else:  # pragma: no cover - depends on the invoking environment
    os.environ["BIDWATCH_SWEEP_AUTOSTART"] = _PREEXISTING_AUTOSTART

#: Fixed clock used by every fixture (deterministic periods, due dates, events).
FIXED_NOW = datetime(2025, 6, 15, 12, 0, 0, tzinfo=timezone.utc)

#: Config overrides every fixture app starts from. ``DB_PATH`` is replaced per
#: test by ``tmp_db_path``; the rest pin deterministic, offline behavior.
BASE_OVERRIDES = {
    "NOW": FIXED_NOW,
    "TIER": "pro",
    "FETCH_MODE": "seeded",
    "FETCH_SEED": 42,
    "SWEEP_AUTOSTART": False,
    "ALERT_WEBHOOK_URL": "",
    "LOG_LEVEL": "warning",
}


class _FrozenDateTime(datetime):
    """``datetime`` whose ``now``/``utcnow`` always return :data:`FIXED_NOW`."""

    @classmethod
    def now(cls, tz=None):
        return FIXED_NOW.astimezone(tz) if tz is not None else FIXED_NOW.replace(tzinfo=None)

    @classmethod
    def utcnow(cls):
        return FIXED_NOW.replace(tzinfo=None)


@pytest.fixture(autouse=True)
def frozen_wall_clock(monkeypatch) -> datetime:
    """Pin module-level ``datetime.now`` inside the app package to ``FIXED_NOW``.

    The app resolves "now" through the clock seam (``app.clock`` / ``app.now_fn``)
    wherever it can, but a few reads still go straight to
    ``datetime.now(timezone.utc)``:

    - ``app.db.current_period`` / ``app.db.utc_now_iso`` — the monthly metering
      period and the timestamps used when seeding the default workspace and
      listings;
    - ``app.routes`` — the value-history window (``now - VALUE_HISTORY_DAYS``);
    - ``app.models`` / ``app.sweep`` / ``app.alerts`` — fallbacks used when no
      clock is injected.

    Patching the ``datetime`` name *inside those modules only* keeps the seeded
    fixture rows, the rendered quota period, and the history window on the same
    deterministic instant as the ``now`` fixture, while leaving pytest's own
    clock untouched. Combined with the ``NOW`` config override (which drives the
    ``app.clock`` seam the sweep worker and the alert meter share), the whole
    suite is independent of wall time.
    """
    import app as app_package
    import app.alerts
    import app.db
    import app.models
    import app.routes
    import app.sweep

    for module in (app_package, app.alerts, app.db, app.models, app.routes, app.sweep):
        if hasattr(module, "datetime"):
            monkeypatch.setattr(module, "datetime", _FrozenDateTime)
    return FIXED_NOW


@pytest.fixture(scope="session", autouse=True)
def _keep_repo_clean(tmp_path_factory) -> Path:
    """Redirect the factory's DB fallback into a session temp dir.

    ``create_app`` falls back to ``<repo>/bidwatch.db`` when
    ``BIDWATCH_DB_PATH``'s parent directory does not exist (the ``/data``
    compose volume on a workstation). Any app built without an explicit
    ``DB_PATH`` would therefore write into the checkout. This session-scoped
    guard keeps the fallback behavior but sends it to a temp directory, so the
    suite can never create ``<repo>/bidwatch.db``.
    """
    import app as app_package

    fallback = tmp_path_factory.mktemp("bidwatch-fallback") / "bidwatch.db"
    original = app_package._resolve_db_path

    def _resolve(db_path: str) -> str:
        if not Path(db_path).parent.exists():
            return str(fallback)
        return str(original(db_path))

    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(app_package, "_resolve_db_path", _resolve)
    try:
        yield fallback
    finally:
        monkeypatch.undo()


@pytest.fixture(autouse=True)
def clean_bidwatch_env(monkeypatch) -> dict:
    """Remove ``BIDWATCH_*`` from the environment so host config can't leak in."""
    for name in sorted(os.environ):
        if name.startswith("BIDWATCH_"):
            monkeypatch.delenv(name, raising=False)
    return {}


@pytest.fixture
def repo_root() -> Path:
    """Repository root (the directory that owns ``app/``)."""
    return REPO_ROOT


@pytest.fixture
def now() -> datetime:
    """A fixed, timezone-aware "current" time (2025-06-15T12:00:00Z)."""
    return FIXED_NOW


@pytest.fixture
def now_iso(now: datetime) -> str:
    """The fixed clock as the app's stored timestamp format."""
    return now.strftime("%Y-%m-%dT%H:%M:%SZ")


@pytest.fixture
def period(now: datetime) -> str:
    """Monthly metering period for the fixed clock, e.g. ``2025-06``."""
    return current_period(now)


def env_from_overrides(overrides: dict) -> dict:
    """Turn ``{"TIER": "free"}`` into ``{"BIDWATCH_TIER": "free"}``.

    Per-tier defaults (listing limit, sweep cadence, monthly alert quota) are
    resolved from ``BIDWATCH_TIER`` *before* overrides are applied, so configs
    built from overrides alone would keep the default tier's numbers. Building
    an env dict keeps ``TIER="free"`` meaning free-tier defaults, exactly as
    ``BIDWATCH_TIER=free`` does for the app (DESIGN.md §6).
    """
    env: dict[str, str] = {}
    for key, value in overrides.items():
        if isinstance(value, bool):
            value = "true" if value else "false"
        env[f"BIDWATCH_{key}"] = str(value)
    return env


@pytest.fixture
def tmp_db_path(tmp_path: Path) -> str:
    """Per-test SQLite path used as the ``BIDWATCH_DB_PATH`` override."""
    return str(tmp_path / "bidwatch-test.db")


@pytest.fixture
def db_path(tmp_db_path: str) -> str:
    """Alias for ``tmp_db_path`` (reads better in tests about the store)."""
    return tmp_db_path


@pytest.fixture
def config_overrides(tmp_db_path: str) -> dict:
    """Bidwatch config overrides: temp DB + deterministic offline mode."""
    return {**BASE_OVERRIDES, "DB_PATH": tmp_db_path}


@pytest.fixture
def resolved_config(config_overrides: dict) -> dict:
    """Fully resolved config with per-tier defaults in force (DESIGN.md §6).

    Built through the documented env-var surface (``load_config``) with the
    host environment cleared, so the ``pro`` defaults apply unless ``TIER`` is
    overridden: listing limit 200, sweep cadence 3600s, monthly alert quota
    1000, alert unit price 0.005.
    """
    return load_config(env=env_from_overrides(config_overrides))


@pytest.fixture
def tier_limits_for():
    """``tier_limits(tier)`` — documented per-tier defaults (§1 / §6)."""
    return tier_limits


@pytest.fixture
def sweep_autostart_calls(monkeypatch) -> list:
    """Spy on the sweep-thread starter; fails if the app autostarts it.

    ``create_app`` calls ``app.sweep.start_sweep_thread`` only when
    ``BIDWATCH_SWEEP_AUTOSTART`` is true. Tests must drive
    ``SweepWorker.run_once()`` themselves, so a call here is a bug: it is
    recorded *and* raised, and no thread is created.
    """
    import app as app_package
    import app.sweep as sweep_module

    calls: list = []

    def _spy(application, *args, **kwargs):
        calls.append(application)
        raise AssertionError(
            "create_app autostarted the sweep worker; tests run with "
            "BIDWATCH_SWEEP_AUTOSTART=false and call SweepWorker.run_once() "
            "explicitly"
        )

    monkeypatch.setattr(app_package, "start_sweep_thread", _spy)
    monkeypatch.setattr(sweep_module, "start_sweep_thread", _spy, raising=False)
    return calls


@pytest.fixture
def assert_no_sweep_thread(app, sweep_autostart_calls: list):
    """Re-check mid-test that no sweep thread ever autostarted."""

    def _check() -> None:
        assert sweep_autostart_calls == [], "sweep thread autostarted"
        assert app.sweep_thread is None, "app.sweep_thread should stay None"
        suspects = [
            t.name
            for t in threading.enumerate()
            if "bidwatch" in t.name.lower() or "sweep" in t.name.lower()
        ]
        assert not suspects, f"sweep-like thread(s) running: {suspects}"

    return _check


@pytest.fixture
def app(sweep_autostart_calls: list, resolved_config: dict):
    """A ``create_app``-built app on a temp DB, with no sweep thread started."""
    threads_before = threading.enumerate()
    application = _create_app(config=dict(resolved_config))

    assert (
        application.config["BIDWATCH"]["DB_PATH"] == resolved_config["DB_PATH"]
    ), "create_app must use the per-test temp DB, not /data or the repo root"
    assert sweep_autostart_calls == [], "sweep thread autostarted during create_app"
    assert application.sweep_thread is None, "app.sweep_thread should be None"
    started = [t for t in threading.enumerate() if t not in threads_before]
    assert not started, f"create_app started unexpected thread(s): {started}"

    try:
        yield application
    finally:
        application.db_conn.close()  # no-op: the connection outlives requests


@pytest.fixture
def app_factory(sweep_autostart_calls: list, config_overrides: dict):
    """Build extra apps (e.g. other tiers/DBs); closes their connections after.

    Overrides go through ``load_config`` on the same ``BIDWATCH_*`` surface as
    the app, so ``TIER="free"`` really means free-tier defaults. Every app is
    checked to have started no sweep thread.

    Usage::

        other = app_factory(TIER="business", DB_PATH=tmp_db_path)
    """
    created: list = []

    def _factory(*, config: dict | None = None, env: dict | None = None, **overrides):
        if config is not None:
            resolved = {**config, **overrides}
        else:
            resolved = load_config(
                env=env
                if env is not None
                else env_from_overrides({**config_overrides, **overrides})
            )
        application = _create_app(config=resolved)
        assert sweep_autostart_calls == [], "sweep thread autostarted during create_app"
        assert application.sweep_thread is None, "app.sweep_thread should be None"
        created.append(application)
        return application

    yield _factory

    for application in created:
        application.db_conn.close()


@pytest.fixture
def client(app):
    """Flask test client — the only request surface the suite uses."""
    return app.test_client()


@pytest.fixture
def client_factory(app_factory):
    """Test client for an app built from overrides (see ``app_factory``)."""
    return lambda **overrides: app_factory(**overrides).test_client()


@pytest.fixture
def conn(app):
    """The app's shared SQLite connection (``app.db_conn``)."""
    return app.db_conn


@pytest.fixture
def raw_conn(tmp_db_path: str):
    """A separate read-only connection to the same SQLite file."""
    connection = sqlite3.connect(tmp_db_path)
    connection.row_factory = sqlite3.Row
    try:
        yield connection
    finally:
        connection.close()


@pytest.fixture
def seeded_fetcher(resolved_config: dict) -> SeededFetcher:
    """A *fresh* deterministic seeded fetcher per test (no network, no state)."""
    return SeededFetcher(seed=resolved_config["FETCH_SEED"])


@pytest.fixture
def make_worker(conn, resolved_config: dict, now: datetime):
    """Factory for a ``SweepWorker`` bound to the app connection and fixed clock."""

    def _make(fetcher=None, *, now_=None, **overrides) -> SweepWorker:
        config = {**resolved_config, **overrides}
        fetcher = fetcher if fetcher is not None else SeededFetcher(seed=config["FETCH_SEED"])
        return SweepWorker(conn, fetcher, config, now=now_ or now)

    return _make


@pytest.fixture
def worker(make_worker, seeded_fetcher: SeededFetcher) -> SweepWorker:
    """A seeded ``SweepWorker`` on the fixed clock (call ``.run_once()``)."""
    return make_worker(seeded_fetcher)


@pytest.fixture
def sweep(make_worker):
    """Run one sweep pass with a fresh fetcher; returns listings swept."""

    def _sweep(fetcher=None, **kwargs) -> int:
        return make_worker(fetcher, **kwargs).run_once()

    return _sweep


@pytest.fixture
def workspace(conn):
    """The seeded default workspace row (``main``, pro tier)."""
    row = conn.execute("SELECT * FROM workspace ORDER BY id LIMIT 1").fetchone()
    assert row is not None, "expected a seeded workspace row"
    return row


@pytest.fixture
def workspace_id(workspace) -> int:
    """Id of the seeded default workspace."""
    return workspace["id"]


@pytest.fixture
def listings(conn, workspace_id: int) -> list:
    """The seeded tracked listings, oldest first."""
    rows = conn.execute(
        "SELECT * FROM listing WHERE workspace_id = ? ORDER BY id", (workspace_id,)
    ).fetchall()
    assert rows, "expected seeded listings"
    return rows


@pytest.fixture
def insert_listing(conn, workspace_id: int, now: datetime):
    """Insert a tracked listing and return its id.

    Defaults are active/ebay with a price and an end time a few hours out, so
    the seeded fetcher's scripted sequence applies.
    """
    ends_default = (now + timedelta(hours=6)).strftime("%Y-%m-%dT%H:%M:%SZ")
    counter = {"n": 0}

    def _insert(
        title: str = "Test listing",
        *,
        marketplace: str = "ebay",
        url: str | None = None,
        status: str = "active",
        price_cents: int = 10000,
        ends_at: str | None = ends_default,
        notes: str = "",
    ) -> int:
        counter["n"] += 1
        url = url or f"https://ebay.test/i/TEST{counter['n']}"
        cursor = conn.execute(
            "INSERT INTO listing (workspace_id, title, marketplace, url, status,"
            " price_cents, ends_at, notes, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                workspace_id,
                title,
                marketplace,
                url,
                status,
                price_cents,
                ends_at,
                notes,
                now.strftime("%Y-%m-%dT%H:%M:%SZ"),
            ),
        )
        conn.commit()
        return int(cursor.lastrowid)

    return _insert


@pytest.fixture
def fetch_rows(conn):
    """Read rows from a table as dicts (``fetch_rows("outbox")``)."""

    def _rows(table: str, where: str = "", params: tuple = ()) -> list[dict]:
        sql = f"SELECT * FROM {table}"
        if where:
            sql += f" WHERE {where}"
        sql += " ORDER BY id"
        return [dict(row) for row in conn.execute(sql, params).fetchall()]

    return _rows


@pytest.fixture
def outbox(fetch_rows):
    """The local outbox (primary alert-delivery surface in tests)."""
    return lambda **_: fetch_rows("outbox")


# ---------------------------------------------------------------------------
# Webhook delivery (DESIGN.md §2)
# ---------------------------------------------------------------------------
# The alert-delivery seam POSTs to ``BIDWATCH_ALERT_WEBHOOK_URL`` through an
# injectable ``httpx``-shaped client. These helpers keep that path fully
# offline: :class:`WebhookClient` records every POST and replies with queued
# status codes (an ``Exception`` in the queue is raised instead), and an unset
# URL must never reach a client at all.
class FakeWebhookResponse:
    """Minimal ``httpx.Response`` stand-in: only ``status_code`` is read."""

    def __init__(self, status_code: int):
        self.status_code = status_code


class WebhookClient:
    """Deterministic fake ``httpx.Client`` for webhook-delivery tests.

    ``responses`` is a queue of status codes; each ``post`` pops the next one
    (defaulting to ``200`` once the queue drains). An ``Exception`` instance in
    the queue is raised instead of returned, so a dead host can be scripted.
    Every call is recorded as ``{"url", "json", "timeout"}`` for assertions.
    """

    def __init__(self, responses=(200,)):
        self.responses = list(responses)
        self.calls: list[dict] = []

    @property
    def attempts(self) -> int:
        return len(self.calls)

    def post(self, url: str, *, json=None, timeout=None):
        self.calls.append({"url": url, "json": json, "timeout": timeout})
        response = self.responses.pop(0) if self.responses else 200
        if isinstance(response, Exception):
            raise response
        return FakeWebhookResponse(int(response))


@pytest.fixture
def webhook_client():
    """Factory building a :class:`WebhookClient` with queued status codes."""
    return WebhookClient


@pytest.fixture
def webhook_url() -> str:
    """A fixed, unreachable-looking webhook URL (tests never call it for real)."""
    return "https://hooks.bidwatch.test/alerts"


@pytest.fixture
def patch_webhook_httpx(monkeypatch, webhook_client):
    """Install a recording :class:`WebhookClient` as the app's webhook transport.

    The delivery seam builds a production ``HttpxTransport`` (``app.alerts``)
    that lazily creates a real ``httpx.Client``; this factory swaps that class
    for one wired to a recording :class:`WebhookClient`, so every POST the
    deliverer makes is captured and replied to from a queued script and the
    network is never touched.

    Usage::

        client = patch_webhook_httpx([500, 200])
        # ... drive the deliverer ...
        assert client.attempts == 2
    """

    def _install(responses=(200,)):
        import app.alerts as alerts_module

        client = webhook_client(responses)
        real_transport = alerts_module.HttpxTransport

        def _transport(*args, **kwargs):
            kwargs.setdefault("client", client)
            return real_transport(*args, **kwargs)

        monkeypatch.setattr(alerts_module, "HttpxTransport", _transport)
        return client

    return _install
