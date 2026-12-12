"""Deterministic seeded-sweep tests (DESIGN.md §4 / §6).

Pins the offline sweep contract that ``BIDWATCH_FETCH_MODE=seeded`` promises:

- ``SeededFetcher`` is a pure function of ``(seed, listing id, fetch index)``:
  two fetchers built with the documented seed 42 replay the exact same script,
  and the seed really selects the script.
- every swept listing yields exactly one ``snapshot`` row per sweep pass, and
  the cadence gate stops a second pass at the same clock.
- the scripted sequence raises ``price_drop``, ``ending_soon``, and
  ``status_change`` events at the documented indices.

Everything is driven through the shared ``conftest`` fixtures on the fixed
clock; the worker runs only via an explicit ``SweepWorker.run_once()`` and the
autostart guard proves ``create_app`` never spawns a sweep thread.
"""

from __future__ import annotations

import logging
from datetime import timedelta

import pytest

from app.sweep import SeededFetcher, SweepWorker, iso, parse_iso

ISO_FMT = "%Y-%m-%dT%H:%M:%SZ"


# ---------------------------------------------------------------- helpers


def _script(fetcher: SeededFetcher, listing, count: int) -> list:
    """Run *count* fetches of *listing* and return the results in order."""
    return [fetcher.fetch(listing) for _ in range(count)]


def _listing_row(conn, listing_id: int):
    return conn.execute("SELECT * FROM listing WHERE id = ?", (listing_id,)).fetchone()


def _cadence(config: dict) -> int:
    return int(config.get("SWEEP_INTERVAL_SECONDS", 3600) or 3600)


def _later(now, config: dict, steps: int):
    """The worker clock *steps* sweep passes past *now* (cadence assured)."""
    return now + timedelta(seconds=(_cadence(config) + 60) * steps)


def _events(conn, listing_id: int, kind: str | None = None) -> list:
    rows = conn.execute(
        "SELECT * FROM event WHERE listing_id = ? ORDER BY id", (listing_id,)
    ).fetchall()
    return [r for r in rows if kind is None or r["kind"] == kind]


def _snapshots(conn, listing_id: int) -> list:
    return conn.execute(
        "SELECT * FROM snapshot WHERE listing_id = ? ORDER BY id", (listing_id,)
    ).fetchall()


# ---------------------------------------------------------------- fetcher


def test_seeded_fetcher_replays_identical_script(listings):
    """Two seed-42 fetchers produce byte-identical scripts for every listing."""
    first = SeededFetcher(seed=42)
    second = SeededFetcher(seed=42)
    for listing in listings:
        assert _script(first, listing, 8) == _script(second, listing, 8)


def test_seeded_fetcher_script_depends_on_seed(listings):
    """A different seed selects a different script (the seed is load-bearing)."""
    a = SeededFetcher(seed=42)
    b = SeededFetcher(seed=7)
    differs = any(
        _script(a, listing, 8) != _script(b, listing, 8) for listing in listings
    )
    assert differs, "seed 42 and seed 7 produced identical scripts"


def test_seeded_fetcher_counter_restarts_per_instance(listings):
    """The fetch counter lives on the instance, so a fresh fetcher starts at 1.

    Calling ``fetch`` twice must advance to index 2 (the ending-soon script
    step, which differs from index 1), while a brand-new instance replays index
    1 exactly — the script is a function of the instance's own call count.
    """
    listing = listings[0]
    used = SeededFetcher(seed=42)
    first = used.fetch(listing)  # idx 1
    second = used.fetch(listing)  # idx 2 (advances)
    assert second != first
    assert SeededFetcher(seed=42).fetch(listing) == first


def test_seeded_mode_uses_documented_seed(resolved_config, seeded_fetcher):
    """The fixtures pin ``BIDWATCH_FETCH_SEED`` to the documented default 42."""
    assert resolved_config["FETCH_SEED"] == 42
    assert seeded_fetcher.seed == 42


def test_seeded_fetcher_scripted_sequence(now, listings):
    """The documented index-by-index script (drift → soon → drop → ended).

    The fetcher is a pure function of the *row it is handed*, so the same row
    is reused for every index (the worker persists the new state between
    passes; the fetcher itself never mutates).
    """
    row = {
        "id": 4242,
        "price_cents": 10000,
        "status": "active",
        "ends_at": iso(now + timedelta(days=5)),
    }
    fetcher = SeededFetcher(seed=42, clock=lambda: now)

    drift = fetcher.fetch(row)
    assert abs(drift["price_cents"] - 10000) <= 300  # ±3%
    assert drift["status"] == "active"

    soon = fetcher.fetch(row)
    assert soon["price_cents"] == 10000  # price flat while entering the window
    hours_left = (parse_iso(soon["ends_at"]) - now).total_seconds() / 3600.0
    assert 1 <= hours_left <= 20

    drop = fetcher.fetch(row)
    assert 6500 <= drop["price_cents"] <= 7500  # -25%..-35%

    ended = fetcher.fetch(row)
    assert ended["status"] == "ended"


def test_seeded_fetcher_relaunches_ended_listing(now):
    """Index 4 flips an ``ended`` row back to ``active`` (relaunch branch)."""
    row = {
        "id": 4243,
        "price_cents": 8000,
        "status": "ended",
        "ends_at": iso(now - timedelta(hours=2)),
    }
    fetcher = SeededFetcher(seed=42, clock=lambda: now)
    fetcher.fetch(row)  # idx 1: drift
    fetcher.fetch(row)  # idx 2: skipped (already ended)
    fetcher.fetch(row)  # idx 3: price drop
    relaunch = fetcher.fetch(row)  # idx 4: ended -> active
    assert relaunch["status"] == "active"
    assert parse_iso(relaunch["ends_at"]) is not None


# ---------------------------------------------------------------- snapshots


def test_one_snapshot_per_listing_per_sweep(
    conn, insert_listing, make_worker, seeded_fetcher, now
):
    """A single sweep records exactly one snapshot for each swept listing."""
    listing_id = insert_listing("Solo snapshot watch", price_cents=10000)

    swept = make_worker(seeded_fetcher, now_=now).run_once()
    assert swept >= 1

    rows = _snapshots(conn, listing_id)
    assert len(rows) == 1
    assert rows[0]["taken_at"] == iso(now)
    assert rows[0]["price_cents"] == _listing_row(conn, listing_id)["price_cents"]


def test_snapshot_count_matches_swept_listings(conn, make_worker, seeded_fetcher, now):
    """Total snapshots == listings returned by ``run_once`` (no duplicates)."""
    swept = make_worker(seeded_fetcher, now_=now).run_once()
    assert swept >= 1

    snapshot_rows = conn.execute("SELECT * FROM snapshot").fetchall()
    assert len(snapshot_rows) == swept
    assert len({row["listing_id"] for row in snapshot_rows}) == swept


def test_second_sweep_adds_one_snapshot_per_listing(
    conn, make_worker, seeded_fetcher, resolved_config, now
):
    """A later pass adds exactly one more snapshot per listing."""
    make_worker(seeded_fetcher, now_=now).run_once()
    after_first = conn.execute("SELECT COUNT(*) AS n FROM snapshot").fetchone()["n"]
    assert after_first >= 1

    make_worker(seeded_fetcher, now_=_later(now, resolved_config, 1)).run_once()
    after_second = conn.execute("SELECT COUNT(*) AS n FROM snapshot").fetchone()["n"]
    assert after_second == after_first * 2

    per_listing = conn.execute(
        "SELECT listing_id, COUNT(*) AS n FROM snapshot GROUP BY listing_id"
    ).fetchall()
    assert per_listing
    assert all(row["n"] == 2 for row in per_listing)


def test_sweep_is_cadence_gated(make_worker, seeded_fetcher, now):
    """A second pass at the same clock finds nothing due (no extra snapshots)."""
    first = make_worker(seeded_fetcher, now_=now).run_once()
    assert first >= 1
    assert make_worker(seeded_fetcher, now_=now).run_once() == 0


def test_sweep_marks_listings_swept(conn, insert_listing, make_worker, seeded_fetcher, now):
    """``run_once`` stamps ``last_swept_at`` with the worker's fixed clock."""
    listing_id = insert_listing("Swept stamp watch", price_cents=10000)
    assert _listing_row(conn, listing_id)["last_swept_at"] is None

    make_worker(seeded_fetcher, now_=now).run_once()
    assert _listing_row(conn, listing_id)["last_swept_at"] == iso(now)


# ---------------------------------------------------------------- events


def test_seeded_sweep_emits_ending_soon_event(
    conn, insert_listing, make_worker, seeded_fetcher, resolved_config, now
):
    """The second pass pulls ``ends_at`` into the ending-soon window."""
    window = float(resolved_config.get("ENDING_SOON_WINDOW_HOURS", 24) or 24)
    listing_id = insert_listing(
        "Ending soon watch",
        price_cents=20000,
        ends_at=iso(now + timedelta(days=10)),
    )
    fetcher = seeded_fetcher

    make_worker(fetcher, now_=now).run_once()  # idx 1: drift
    second_clock = _later(now, resolved_config, 1)
    make_worker(fetcher, now_=second_clock).run_once()  # idx 2: ending soon

    events = _events(conn, listing_id, "ending_soon")
    assert len(events) == 1
    assert events[0]["created_at"] == iso(second_clock)
    assert len(_snapshots(conn, listing_id)) == 2

    listing = _listing_row(conn, listing_id)
    hours_left = (parse_iso(listing["ends_at"]) - second_clock).total_seconds() / 3600.0
    assert 0 <= hours_left <= window
    assert listing["status"] == "active"


def test_seeded_sweep_emits_price_drop_event(
    conn, insert_listing, make_worker, seeded_fetcher, resolved_config, now
):
    """The third pass cuts the price by 25-35% and raises ``price_drop``."""
    listing_id = insert_listing(
        "Price drop watch",
        price_cents=10000,
        ends_at=iso(now + timedelta(days=10)),
    )
    fetcher = seeded_fetcher

    make_worker(fetcher, now_=now).run_once()  # idx 1: drift
    make_worker(fetcher, now_=_later(now, resolved_config, 1)).run_once()  # idx 2
    price_before = _listing_row(conn, listing_id)["price_cents"]
    third_clock = _later(now, resolved_config, 2)
    make_worker(fetcher, now_=third_clock).run_once()  # idx 3: price drop

    drops = _events(conn, listing_id, "price_drop")
    assert drops, "expected a price_drop event"
    # The scripted drop is the one that moved a quarter or more.
    meaningful = [
        e
        for e in drops
        if e["prev_cents"] == price_before and e["new_cents"] <= int(price_before * 0.8)
    ]
    assert meaningful, f"no meaningful drop from {price_before}: {[dict(e) for e in drops]}"
    event = meaningful[-1]
    assert event["new_cents"] < event["prev_cents"]
    assert event["created_at"] == iso(third_clock)
    assert _listing_row(conn, listing_id)["price_cents"] == event["new_cents"]
    assert len(_snapshots(conn, listing_id)) == 3


def test_seeded_sweep_emits_status_change_event(
    conn, insert_listing, make_worker, seeded_fetcher, resolved_config, now
):
    """The fourth pass ends the listing and raises ``status_change``."""
    listing_id = insert_listing(
        "Status change watch",
        status="active",
        price_cents=5000,
        ends_at=iso(now + timedelta(days=10)),
    )
    fetcher = seeded_fetcher

    for step in range(4):
        make_worker(fetcher, now_=_later(now, resolved_config, step)).run_once()

    changes = _events(conn, listing_id, "status_change")
    assert len(changes) == 1
    event = changes[0]
    assert event["new_cents"] >= 0
    assert event["prev_cents"] >= 0

    listing = _listing_row(conn, listing_id)
    assert listing["status"] == "ended"
    assert "ended" in event["message"].lower()
    assert len(_snapshots(conn, listing_id)) == 4


def test_ended_listing_drops_out_of_due_set(
    conn, insert_listing, make_worker, seeded_fetcher, resolved_config, now
):
    """Once the script ends a listing, later passes stop sweeping it."""
    listing_id = insert_listing(
        "Retires after ending",
        status="active",
        price_cents=5000,
        ends_at=iso(now + timedelta(days=10)),
    )
    fetcher = seeded_fetcher
    for step in range(4):
        make_worker(fetcher, now_=_later(now, resolved_config, step)).run_once()
    assert _listing_row(conn, listing_id)["status"] == "ended"

    snapshots_before = len(_snapshots(conn, listing_id))
    make_worker(fetcher, now_=_later(now, resolved_config, 4)).run_once()
    assert len(_snapshots(conn, listing_id)) == snapshots_before


# ---------------------------------------------------------------- threads


def test_run_once_starts_no_sweep_thread(worker, assert_no_sweep_thread):
    """Driving a pass explicitly never autostarts the background worker."""
    worker.run_once()
    assert_no_sweep_thread()


# ------------------------------------------------- ending-soon window hours


@pytest.mark.parametrize("raw", [0, 0.0, -5, -1.5])
def test_non_positive_window_hours_clamp_to_default(
    conn, make_worker, seeded_fetcher, raw, caplog, monkeypatch
):
    """A zero or negative window would silently disable every ending_soon
    event, so it falls back to the 24-hour default with one warning."""
    # ``create_app`` sets ``propagate = False`` on the ``app`` logger (see
    # test_notifier.py), which cuts off its children like ``app.sweep`` from
    # the root logger; re-enable propagation on the ``app`` logger AND on
    # ``app.sweep`` itself so ``caplog`` sees the clamp warning.
    monkeypatch.setattr(logging.getLogger("app"), "propagate", True)
    monkeypatch.setattr(logging.getLogger("app.sweep"), "propagate", True)
    config = {"ENDING_SOON_WINDOW_HOURS": raw}
    with caplog.at_level(logging.WARNING):
        worker = SweepWorker(conn, seeded_fetcher, config)
    assert worker.window_hours == 24.0
    assert any(
        record.name == "app.sweep" and record.levelno == logging.WARNING
        for record in caplog.records
    )
    assert "not positive" in caplog.text


def test_positive_window_hours_kept_as_is(conn, make_worker, seeded_fetcher):
    """A valid positive window is honored verbatim, with no warning."""
    worker = SweepWorker(conn, seeded_fetcher, {"ENDING_SOON_WINDOW_HOURS": 12})
    assert worker.window_hours == 12.0


def test_non_numeric_window_hours_still_falls_back(
    conn, make_worker, seeded_fetcher, caplog
):
    """The pre-existing TypeError/ValueError guard is unchanged."""
    worker = SweepWorker(conn, seeded_fetcher, {"ENDING_SOON_WINDOW_HOURS": "wide"})
    assert worker.window_hours == 24.0
