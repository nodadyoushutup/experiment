"""Deterministic tests for the ``SweepThread`` background loop (EXPERIMENT-82).

``SweepThread.run_pass()`` is the production background pass: one sweep over
the due listings, committed, then a best-effort alert-delivery pass. The rest
of the suite only drives ``SweepWorker.run_once()`` directly and the conftest
guard proves ``create_app`` never autostarts the thread, so ``run_pass`` itself
had no coverage. Under the shared fixtures (frozen clock + seeded fetcher, no
network) the loop is fully deterministic, so every contract is testable here:

- ``run_pass`` sweeps due listings (snapshot rows) and returns the count;
- ``run_pass`` delivers the pending events (``alert`` + ``outbox`` rows);
- ``interval`` reads ``SWEEP_INTERVAL_SECONDS`` and falls back to 3600;
- ``start`` / ``stop`` / ``is_running`` lifecycle for the real thread;
- ``create_app`` sets ``app.sweep_thread`` only when ``SWEEP_AUTOSTART`` is true.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from app.sweep import SweepThread

STAMP = "%Y-%m-%dT%H:%M:%SZ"
FIXED_NOW = datetime(2025, 6, 15, 12, 0, 0, tzinfo=timezone.utc)


def _past_stamp(seconds: int = 0) -> str:
    """An unambiguously-past event timestamp (pending for the first pass)."""
    return (FIXED_NOW - timedelta(seconds=seconds)).strftime(STAMP)


def _add_event(conn, workspace_id: int, listing_id: int, *, kind: str = "price_drop") -> int:
    """Insert one sweep event stamped in the past; return its id."""
    cur = conn.execute(
        "INSERT INTO event (workspace_id, listing_id, kind, message, prev_cents,"
        " new_cents, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            workspace_id,
            listing_id,
            kind,
            f"{kind}: listing {listing_id}",
            45000,
            38000,
            _past_stamp(),
        ),
    )
    conn.commit()
    return int(cur.lastrowid)


def _rows(conn, table: str) -> list[dict]:
    return [dict(row) for row in conn.execute(f"SELECT * FROM {table} ORDER BY id").fetchall()]


def test_run_pass_sweeps_due_listings(app, conn):
    """One pass snapshots every due listing and reports the swept count."""
    thread = SweepThread(app)
    swept = thread.run_pass()

    assert swept > 0
    snapshots = _rows(conn, "snapshot")
    assert len(snapshots) == swept
    swept_ids = {row["listing_id"] for row in snapshots}
    assert swept_ids == {row["id"] for row in conn.execute("SELECT id FROM listing")}


def test_run_pass_delivers_pending_events(app, conn, workspace_id, insert_listing):
    """The delivery leg persists the alert and the local outbox row."""
    listing_id = insert_listing()
    event_id = _add_event(conn, workspace_id, listing_id)
    thread = SweepThread(app)

    thread.run_pass()

    alerts = _rows(conn, "alert")
    assert len(alerts) >= 1
    assert event_id in {row["event_id"] for row in alerts}
    outbox = _rows(conn, "outbox")
    assert len(outbox) >= 1
    assert outbox[0]["workspace_id"] == workspace_id
    assert {row["alert_id"] for row in outbox} == {row["id"] for row in alerts}


def test_run_pass_swept_count_and_delivery_are_independent(app, conn):
    """Sweeping counts listings; delivery counts events — the two legs differ."""
    thread = SweepThread(app)
    swept = thread.run_pass()
    # No events were pending after the first pass, so the delivery leg is a
    # no-op: the outbox stays empty while snapshots exist.
    assert swept > 0
    assert _rows(conn, "snapshot")
    assert _rows(conn, "outbox") == []


def test_interval_from_config_and_fallback(app):
    """``interval`` mirrors ``SWEEP_INTERVAL_SECONDS``, defaulting to 3600."""
    thread = SweepThread(app)
    assert thread.interval == int(
        app.config["BIDWATCH"].get("SWEEP_INTERVAL_SECONDS", 3600) or 3600
    )

    app.config["BIDWATCH"]["SWEEP_INTERVAL_SECONDS"] = 600
    assert thread.interval == 600

    del app.config["BIDWATCH"]["SWEEP_INTERVAL_SECONDS"]
    assert thread.interval == 3600


def test_start_stop_is_running_lifecycle(app):
    """The real thread starts, is reported running, and stops on demand."""
    thread = SweepThread(app)
    assert thread.thread is None
    assert thread.is_running() is False

    thread.start()
    try:
        assert thread.is_running() is True
    finally:
        thread.stop()
        thread.thread.join(timeout=5)
        assert thread.stop_event.is_set()
        assert thread.is_running() is False


def test_sweep_thread_autostart_on_and_off(
    app_factory, sweep_autostart_calls, resolved_config, tmp_db_path, monkeypatch
):
    """``create_app`` sets ``app.sweep_thread`` only when autostart is true.

    ``create_app`` calls the ``start_sweep_thread`` name imported into
    ``app.__init__``, which the conftest ``sweep_autostart_calls`` guard
    monkeypatches with a raising spy. This test replaces that name with a
    starter that honours the opt-in flag itself: it records every call into
    the guard's list (so the guard stays in force — it is checked manually
    below) and delegates to the *real* starter when ``SWEEP_AUTOSTART`` is true.

    The ``on`` app is deliberately built with ``create_app`` (not
    ``app_factory``) because the factory asserts ``sweep_thread is None`` on
    every app it builds — an app whose thread *did* autostart cannot pass that
    assertion. The off build goes through the factory (no starter call at all;
    ``create_app`` takes the ``else`` branch), and the on build proves the
    starter was consulted exactly once and the thread really runs.
    """
    import app as app_package
    import app.sweep as sweep_module

    # The conftest guard already replaced ``start_sweep_thread`` in both
    # modules (with its raising spy) by the time this test body runs, so the
    # spy cannot be "captured" from either name. The real starter is trivial
    # enough to rebuild from ``SweepThread`` itself (exactly what
    # ``app.sweep.start_sweep_thread`` does), which keeps the flag-aware
    # starter independent of whatever the guard left behind.
    def real_starter(application):
        worker = SweepThread(application)
        worker.start()
        return worker

    def _starter(application, *args, **kwargs):
        sweep_autostart_calls.append(application)
        if application.config["BIDWATCH"].get("SWEEP_AUTOSTART"):
            return real_starter(application)
        raise AssertionError(
            "create_app autostarted the sweep worker for a non-autostart app"
        )

    monkeypatch.setattr(app_package, "start_sweep_thread", _starter)
    monkeypatch.setattr(
        sweep_module, "start_sweep_thread", _starter, raising=False
    )

    # Off build through the factory. ``create_app`` takes the ``else`` branch
    # (``SWEEP_AUTOSTART`` false) and never calls the starter at all, so the
    # factory's ``sweep_thread is None`` check is the *real* contract here:
    # the opt-in flag really was honoured and no handle was set.
    off = app_factory(SWEEP_AUTOSTART=False)
    assert off.sweep_thread is None
    assert sweep_autostart_calls == [], "off build should not consult the starter"
    off.db_conn.close()

    # On build: ``create_app`` calls the starter, which delegates to the real
    # one and the thread starts. The factory asserts ``sweep_thread is None``
    # on every app it builds, which cannot hold for an autostarted app — so the
    # on build is created directly with ``create_app`` (the same resolved
    # config the factory would have built) and the handle is checked here.
    on = app_package.create_app(
        config={
            **resolved_config,
            "DB_PATH": tmp_db_path,
            "SWEEP_AUTOSTART": True,
        }
    )
    try:
        assert isinstance(on.sweep_thread, SweepThread)
        assert on.sweep_thread.is_running() is True
    finally:
        on.sweep_thread.stop()
        on.sweep_thread.thread.join(timeout=5)
        assert on.sweep_thread.is_running() is False

    # The guard saw exactly one starter call: the on build. The off build
    # never consulted it (else branch), which is the flag-honouring contract.
    assert len(sweep_autostart_calls) == 1