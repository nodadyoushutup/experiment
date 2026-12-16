"""A listing whose fetch raises is logged, snapshotted, and retried (EXPERIMENT-113).

``SweepWorker._fetch`` used to swallow a fetcher exception and return ``None``
— indistinguishable from "no data" — so the bad listing was recorded and
stamped like any other and only came due again after the full cadence. These
tests pin the new contract:

- exactly one ``app.sweep`` WARNING naming the listing id and the exception
  message, and never a propagating exception (one bad listing must not kill a
  pass);
- the failed listing still gets its one known-state snapshot for the pass, but
  is **not** stamped, so it stays due (``last_swept_at`` NULL) and a second
  pass — e.g. a manual ``POST /sweeps`` — retries it at the same clock;
- listings whose fetch succeeded keep today's behavior exactly: snapshot,
  events, stamping;
- ``run_once()`` returns only the number of listings it actually stamped.

Everything runs through the shared ``conftest`` fixtures (no network, fixed
clock, temp database). Run with::

    python -m pytest tests/test_sweep_fetch_failure.py -v
"""

from __future__ import annotations

import logging

from app import models
from app.sweep import FETCH_FAILED


class _RaisingFetcher:
    """Returns a valid result for every listing except one, which raises."""

    def __init__(self, failing_id, error=None):
        self.failing_id = failing_id
        self.error = error or RuntimeError("marketplace unreachable")
        self.calls = []

    def fetch(self, listing):
        self.calls.append(listing["id"])
        if listing["id"] == self.failing_id:
            raise self.error
        return {
            "price_cents": 12345,
            "status": "active",
            "ends_at": listing["ends_at"],
        }


# ---------------------------------------------------------------- helpers


def _listing_row(conn, listing_id: int):
    return conn.execute(
        "SELECT * FROM listing WHERE id = ?", (listing_id,)
    ).fetchone()


def _snapshots(conn, listing_id: int) -> list:
    return conn.execute(
        "SELECT * FROM snapshot WHERE listing_id = ? ORDER BY id", (listing_id,)
    ).fetchall()


def _cadence(workspace) -> int:
    return int(workspace["sweep_interval_seconds"] or 3600)


def _due_ids(conn, workspace, now) -> list[int]:
    return [
        row["id"]
        for row in models.due_listings(conn, workspace["id"], _cadence(workspace), now=now)
    ]


def _stamped_ids(conn, now_iso: str) -> list[int]:
    return [
        row["id"]
        for row in conn.execute(
            "SELECT id FROM listing WHERE last_swept_at = ? ORDER BY id", (now_iso,)
        )
    ]


def _sweep_warnings(caplog) -> list:
    return [
        record
        for record in caplog.records
        if record.name == "app.sweep" and record.levelno == logging.WARNING
    ]


def _collect_warnings(caplog, monkeypatch) -> None:
    """Make ``app.sweep`` records visible to ``caplog``.

    ``create_app`` sets ``propagate = False`` on the ``app`` logger, which cuts
    its children like ``app.sweep`` off from the root logger ``caplog`` listens
    on (see ``tests/test_sweep.py``); re-enable propagation on both.
    """
    monkeypatch.setattr(logging.getLogger("app"), "propagate", True)
    monkeypatch.setattr(logging.getLogger("app.sweep"), "propagate", True)


# ------------------------------------------------------ one warning, no raise


def test_raising_fetch_logs_one_warning_and_does_not_raise(
    conn, make_worker, insert_listing, caplog, monkeypatch
):
    """A raising fetcher never escapes ``run_once`` and warns exactly once.

    The record must name the listing id and the exception message, and must be
    the only ``app.sweep`` warning — one bad listing, one log line per pass.
    """
    _collect_warnings(caplog, monkeypatch)
    failing_id = insert_listing("Fetch raises", price_cents=10000)
    fetcher = _RaisingFetcher(failing_id, RuntimeError("marketplace unreachable"))

    with caplog.at_level(logging.WARNING):
        swept = make_worker(fetcher).run_once()  # must not raise

    assert isinstance(swept, int)
    assert fetcher.calls.count(failing_id) == 1, "the bad listing is fetched once"

    warnings = _sweep_warnings(caplog)
    assert len(warnings) == 1, [r.getMessage() for r in warnings]
    message = warnings[0].getMessage()
    assert str(failing_id) in message
    assert "marketplace unreachable" in message

    loud = [
        record
        for record in caplog.records
        if record.name == "app.sweep" and record.levelno >= logging.ERROR
    ]
    assert loud == [], [r.getMessage() for r in loud]


def test_successful_fetches_log_nothing(conn, make_worker, insert_listing, caplog, monkeypatch):
    """The failure warning is the only new log line: a clean pass is silent."""
    _collect_warnings(caplog, monkeypatch)
    insert_listing("Clean A", price_cents=10000)
    insert_listing("Clean B", price_cents=20000)

    with caplog.at_level(logging.WARNING):
        make_worker(_RaisingFetcher(failing_id=-1)).run_once()

    assert _sweep_warnings(caplog) == []


# ------------------------------------------------------ stamped vs. not


def test_failed_listing_stays_unswept_while_sibling_is_stamped(
    conn, make_worker, insert_listing, workspace, now, now_iso, caplog, monkeypatch
):
    """The raised listing keeps ``last_swept_at`` NULL; its sibling is stamped.

    The seeded workspace already holds due listings, so the assertions are
    scoped to the two ids inserted here.
    """
    _collect_warnings(caplog, monkeypatch)
    failing_id = insert_listing("Bad fetch", price_cents=10000)
    sibling_id = insert_listing("Good fetch", price_cents=20000)
    assert _listing_row(conn, failing_id)["last_swept_at"] is None

    with caplog.at_level(logging.WARNING):
        make_worker(_RaisingFetcher(failing_id)).run_once()

    assert _listing_row(conn, failing_id)["last_swept_at"] is None
    assert _listing_row(conn, sibling_id)["last_swept_at"] == now_iso
    assert failing_id not in _stamped_ids(conn, now_iso)
    assert failing_id in _due_ids(conn, workspace, now)


def test_return_value_counts_only_stamped_listings(
    conn, make_worker, insert_listing, now_iso, caplog, monkeypatch
):
    """``run_once`` returns the stamped count, which excludes the failed listing.

    The expected number is read back from the database rather than hardcoded,
    because the seeded workspace contributes due listings of its own.
    """
    _collect_warnings(caplog, monkeypatch)
    failing_id = insert_listing("Bad fetch", price_cents=10000)
    insert_listing("Good fetch A", price_cents=20000)
    insert_listing("Good fetch B", price_cents=30000)

    with caplog.at_level(logging.WARNING):
        swept = make_worker(_RaisingFetcher(failing_id)).run_once()

    stamped = _stamped_ids(conn, now_iso)
    assert swept == len(stamped)
    assert failing_id not in stamped
    assert _listing_row(conn, failing_id)["last_swept_at"] is None


# ------------------------------------------------------ snapshot of the failure


def test_failed_listing_gets_one_known_state_snapshot(
    conn, make_worker, insert_listing, now, now_iso, caplog, monkeypatch
):
    """The failed listing still gets its one snapshot, of its unchanged state.

    The row itself must not be mutated — a pass that failed to fetch must not
    fabricate a new price/status (``_RaisingFetcher`` would otherwise return
    12345 for a successful fetch).
    """
    _collect_warnings(caplog, monkeypatch)
    failing_id = insert_listing("Bad fetch", price_cents=10000, status="active")
    before = dict(_listing_row(conn, failing_id))

    with caplog.at_level(logging.WARNING):
        make_worker(_RaisingFetcher(failing_id)).run_once()

    snapshots = _snapshots(conn, failing_id)
    assert len(snapshots) == 1
    snapshot = snapshots[0]
    assert snapshot["taken_at"] == now_iso
    assert snapshot["price_cents"] == 10000
    assert snapshot["status"] == "active"

    after = dict(_listing_row(conn, failing_id))
    assert after["price_cents"] == before["price_cents"]
    assert after["status"] == before["status"]
    assert after["ends_at"] == before["ends_at"]


def test_successful_listing_keeps_snapshot_events_and_stamp(
    conn, make_worker, insert_listing, now_iso, caplog, monkeypatch
):
    """A successful fetch keeps today's behavior: snapshot, events, stamping.

    ``_RaisingFetcher`` cuts the price from 20000 to 12345, so the pass must
    also raise the usual ``price_drop`` event.
    """
    _collect_warnings(caplog, monkeypatch)
    failing_id = insert_listing("Bad fetch", price_cents=10000)
    sibling_id = insert_listing("Good fetch", price_cents=20000)

    with caplog.at_level(logging.WARNING):
        make_worker(_RaisingFetcher(failing_id)).run_once()

    snapshots = _snapshots(conn, sibling_id)
    assert len(snapshots) == 1
    assert snapshots[0]["taken_at"] == now_iso
    assert snapshots[0]["price_cents"] == 12345
    assert _listing_row(conn, sibling_id)["price_cents"] == 12345
    assert _listing_row(conn, sibling_id)["last_swept_at"] == now_iso

    drops = [
        row
        for row in conn.execute(
            "SELECT * FROM event WHERE listing_id = ? AND kind = 'price_drop'",
            (sibling_id,),
        ).fetchall()
    ]
    assert len(drops) == 1
    assert drops[0]["prev_cents"] == 20000
    assert drops[0]["new_cents"] == 12345


# ------------------------------------------------------ retry at the same clock


def test_second_pass_same_clock_retries_the_failed_listing(
    conn, make_worker, insert_listing, workspace, now, now_iso, caplog, monkeypatch
):
    """An unstamped listing is due again, so a second pass retries and stamps it.

    The retry runs at the *same* ``now`` — which is inside the cadence — to
    prove the listing was left due rather than merely waiting for the clock.
    """
    _collect_warnings(caplog, monkeypatch)
    failing_id = insert_listing("Bad fetch", price_cents=10000)
    sibling_id = insert_listing("Good fetch", price_cents=20000)

    with caplog.at_level(logging.WARNING):
        first = make_worker(_RaisingFetcher(failing_id)).run_once()
    assert first >= 1
    assert failing_id in _due_ids(conn, workspace, now)

    # The marketplace is reachable again: every listing is fetched with the
    # worker's fixed clock (the seeded fetcher, like the route's).
    second = make_worker(now_=now).run_once()

    assert _listing_row(conn, failing_id)["last_swept_at"] == now_iso
    assert _listing_row(conn, sibling_id)["last_swept_at"] == now_iso

    retried = _snapshots(conn, failing_id)
    assert len(retried) == 2, "the failed pass still recorded its one snapshot"
    assert retried[0]["taken_at"] == now_iso
    assert retried[0]["price_cents"] == 10000  # the failed pass stored the known state
    assert retried[1]["taken_at"] == now_iso
    # The retry really fetched: the seeded scripted drift moved the price.
    drifted = _listing_row(conn, failing_id)["price_cents"]
    assert abs(drifted - 10000) <= 300
    assert retried[1]["price_cents"] == drifted

    # The first pass stamped the other listings (seeded ones included), so the
    # second only had to pick up the one left behind.
    assert second >= 1
    assert failing_id not in _due_ids(conn, workspace, now)


# ------------------------------------------------------ "no data" is not a failure


def test_no_data_result_is_still_stamped(conn, make_worker, insert_listing, now_iso):
    """``None`` ("no data") is not a failure: the listing is stamped as before."""

    class _NoDataFetcher:
        def fetch(self, listing):
            return None

    listing_id = insert_listing("No data", price_cents=10000)
    assert _listing_row(conn, listing_id)["last_swept_at"] is None

    make_worker(_NoDataFetcher()).run_once()

    assert _listing_row(conn, listing_id)["last_swept_at"] == now_iso
    snapshot = _snapshots(conn, listing_id)
    assert len(snapshot) == 1
    assert snapshot[0]["taken_at"] == now_iso
    assert snapshot[0]["price_cents"] == 10000


def test_fetch_sentinel_distinguishes_failure_from_no_data(make_worker, insert_listing):
    """``_fetch`` maps raise → ``FETCH_FAILED`` and no-data → ``None``.

    This is the seam the pass keys on, so the two "nothing to record" cases can
    never be confused.
    """
    failing_id = insert_listing("Bad fetch")

    class _NoDataFetcher:
        def fetch(self, listing):
            return None

    worker = make_worker(_NoDataFetcher())
    listing = {"id": failing_id, "ends_at": None}
    assert worker._fetch(listing) is None

    raising = make_worker(_RaisingFetcher(failing_id))
    assert raising._fetch(listing) is FETCH_FAILED

