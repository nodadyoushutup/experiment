"""Listing ``ending_soon`` events are emitted once per ending window (EXPERIMENT-73)."""

from __future__ import annotations

from datetime import timedelta

from app.sweep import iso


class _StubFetcher:
    """Returns a scripted ``ends_at`` (price/status unchanged) per call."""

    def __init__(self, ends_values, listing_id=None):
        self.ends_values = list(ends_values)
        self.listing_id = listing_id

    def fetch(self, listing):
        # Other seeded listings are swept too; script only the target one.
        if self.listing_id is not None and listing["id"] != self.listing_id:
            return {
                "price_cents": listing["price_cents"],
                "status": listing["status"],
                "ends_at": listing["ends_at"],
            }
        ends = self.ends_values.pop(0) if self.ends_values else listing["ends_at"]
        return {
            "price_cents": listing["price_cents"],
            "status": listing["status"],
            "ends_at": ends,
        }


def _count(conn, listing_id: int) -> int:
    return conn.execute(
        "SELECT COUNT(*) FROM event WHERE listing_id = ? AND kind = 'ending_soon'",
        (listing_id,),
    ).fetchone()[0]


def _step(now, config, n):
    cadence = int(config.get("SWEEP_INTERVAL_SECONDS", 3600) or 3600)
    return now + timedelta(seconds=(cadence + 60) * n)


def test_repeated_sweeps_in_window_emit_one_event(
    conn, insert_listing, make_worker, resolved_config, now
):
    ends = iso(now + timedelta(hours=10))
    listing_id = insert_listing("Dedupe", ends_at=ends)
    fetcher = _StubFetcher([ends, ends, ends], listing_id)

    for n in range(3):
        make_worker(fetcher, now_=_step(now, resolved_config, n)).run_once()

    assert _count(conn, listing_id) == 1


def test_new_window_after_ends_at_extended_emits_again(
    conn, insert_listing, make_worker, resolved_config, now
):
    first_end = iso(now + timedelta(hours=10))
    far_end = iso(now + timedelta(days=10))
    new_end = iso(now + timedelta(days=10, hours=5))
    listing_id = insert_listing("Relaunch", ends_at=first_end)
    fetcher = _StubFetcher([first_end, far_end, new_end], listing_id)

    make_worker(fetcher, now_=now).run_once()
    assert _count(conn, listing_id) == 1

    # ends_at extended well beyond the window: no event, outside the window.
    make_worker(fetcher, now_=_step(now, resolved_config, 1)).run_once()
    assert _count(conn, listing_id) == 1

    # Time passes until the new end is inside its own window: a fresh event.
    later = now + timedelta(days=10)
    make_worker(fetcher, now_=later).run_once()
    assert _count(conn, listing_id) == 2
