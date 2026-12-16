"""``models.value_history`` / ``models.listing_snapshots`` tie-breaks (EXPERIMENT-111).

``taken_at`` is stored at whole-second granularity (``app.db.utc_now_iso``), and
``SweepWorker._record`` inserts exactly one snapshot per listing per pass, so two
snapshots for the same listing can legitimately share a ``taken_at``.

- ``models.value_history`` must contribute **one** snapshot per (listing, UTC
  day): the row with the greatest ``(taken_at, id)`` pair. Before the fix the
  correlated subquery matched on ``MAX(taken_at)`` alone, so every same-second
  row survived and the listing was summed twice (the day total was inflated).
- ``models.listing_snapshots`` orders by ``taken_at`` and must break the tie on
  ``id`` ascending, like its sibling queries in ``app/models.py``.

Every assertion uses explicit literal timestamps — no wall-clock dependence.
"""

from __future__ import annotations

from app import models

#: Two snapshots of the same listing taken in the *same* whole second.
SAME_SECOND_A = "2025-06-15T12:00:00Z"
SAME_SECOND_B = "2025-06-15T12:00:00Z"


def _snapshot(conn, workspace_id, listing_id, price_cents, taken_at, status="active"):
    """Record one snapshot at an explicit timestamp and return its id."""
    snapshot_id = models.insert_snapshot(
        conn,
        workspace_id=workspace_id,
        listing_id=listing_id,
        price_cents=price_cents,
        status=status,
        taken_at=taken_at,
    )
    conn.commit()
    return snapshot_id


def test_value_history_counts_same_second_snapshot_once(
    conn, workspace_id, insert_listing
):
    """One listing snapshotted twice in one second counts once — the newest row."""
    listing_id = insert_listing("Same-second watch", price_cents=1000)
    _snapshot(conn, workspace_id, listing_id, 1000, SAME_SECOND_A)
    _snapshot(conn, workspace_id, listing_id, 2000, SAME_SECOND_B)

    # The highest id of the tied rows wins: 2000, not 1000 + 2000.
    assert models.value_history(conn, workspace_id) == [("2025-06-15", 2000)]


def test_value_history_sums_one_snapshot_per_listing_per_day(
    conn, workspace_id, insert_listing
):
    """Two listings snapshotted on the same day both contribute exactly once."""
    first = insert_listing("First watch", price_cents=1000)
    second = insert_listing("Second watch", price_cents=2500)
    _snapshot(conn, workspace_id, first, 1000, SAME_SECOND_A)
    _snapshot(conn, workspace_id, second, 2500, SAME_SECOND_B)

    assert models.value_history(conn, workspace_id) == [("2025-06-15", 3500)]


def test_value_history_keeps_one_point_per_day_ascending(
    conn, workspace_id, insert_listing
):
    """Different days stay separate days, ascending, latest snapshot per day."""
    listing_id = insert_listing("Multi-day watch", price_cents=1000)
    _snapshot(conn, workspace_id, listing_id, 1000, "2025-06-15T12:00:00Z")
    _snapshot(conn, workspace_id, listing_id, 1500, "2025-06-16T09:00:00Z")
    _snapshot(conn, workspace_id, listing_id, 1500, "2025-06-16T09:00:00Z")
    _snapshot(conn, workspace_id, listing_id, 1750, "2025-06-17T23:59:59Z")

    assert models.value_history(conn, workspace_id) == [
        ("2025-06-15", 1000),
        ("2025-06-16", 1500),
        ("2025-06-17", 1750),
    ]


def test_listing_snapshots_break_same_second_ties_on_id(
    conn, workspace_id, insert_listing
):
    """Same-``taken_at`` snapshots come back in ascending id order."""
    listing_id = insert_listing("Tie-break watch", price_cents=1000)
    first = _snapshot(conn, workspace_id, listing_id, 1000, SAME_SECOND_A)
    second = _snapshot(conn, workspace_id, listing_id, 2000, SAME_SECOND_B)
    third = _snapshot(conn, workspace_id, listing_id, 3000, "2025-06-15T12:00:01Z")

    rows = models.listing_snapshots(conn, listing_id)
    assert [row["id"] for row in rows] == [first, second, third]
    assert [row["price_cents"] for row in rows] == [1000, 2000, 3000]
