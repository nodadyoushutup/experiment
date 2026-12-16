"""EXPERIMENT-126 regression: alert delivery cursors on ``alert.event_id``.

``AlertDeliverer.watermark()`` used to return ``MAX(alert.created_at)`` and
``pending_events()`` compared it with a strict ``created_at > ?``. Both sides are
second-resolution strings (``utc_now_iso`` / ``strftime``) and every event of one
sweep pass shares a single stamp (``app/sweep.py``), so an event stamped in the
same second as the newest delivered alert was skipped *forever*: a sweep could
write an event that alert delivery then silently dropped.

The contract these tests pin:

- ``watermark()`` is the highest delivered **event id** for the workspace, and
  ``None`` before the first delivery;
- ``pending_events()`` lists the events with a *higher id*, oldest first — the
  event id, never the timestamp, is the cursor, and ``alert.event_id`` is
  ``INTEGER NOT NULL``, so the cursor cannot regress on a same-second stamp.

Cases: the same-second event, the int watermark, no re-delivery across passes,
an older-stamped-but-higher-id event, and a suppressed over-quota event that
must still advance the cursor.

The helpers come from ``tests/test_alerts.py`` (``tests/`` has no
``__init__.py``: the namespace-package import below is the pattern
``tests/test_paging_bounds.py`` and ``tests/test_webhook_current_price_fallback.py``
already use), so this module only spells out what is new.
"""

from __future__ import annotations

from tests.test_alerts import (
    RecordingTransport,
    WEBHOOK_URL,
    add_event,
    alert_rows,
    event_time,
    make_deliverer,
    summary,
)


# ------------------------------------------------------------------- cursor


def test_same_second_event_is_delivered_after_a_pass(
    conn, resolved_config, workspace_id, listings, now
):
    """An event stamped at the newest alert's stamp is still delivered.

    The alert row is stamped by the deliverer's clock, so event B carries
    exactly the stamp the old ``MAX(alert.created_at)`` watermark returned: the
    strict ``created_at > ?`` comparison used to hide it (``summary()`` /
    ``pending_events() == []``) even though its id is higher.
    """
    listing_id = listings[0]["id"]
    transport = RecordingTransport()
    deliverer = make_deliverer(
        conn, resolved_config, now, url=WEBHOOK_URL, transport=transport
    )

    first = add_event(conn, workspace_id, listing_id, offset=0)
    assert deliverer.deliver_pending() == summary(events=1, delivered=1)
    assert [r["event_id"] for r in alert_rows(conn)] == [first]
    assert len(transport.sent) == 1

    stamp = conn.execute(
        "SELECT MAX(created_at) AS w FROM alert WHERE workspace_id = ?",
        (workspace_id,),
    ).fetchone()["w"]
    second = add_event(
        conn, workspace_id, listing_id, kind="ending_soon", created_at=stamp
    )

    pending = deliverer.pending_events(workspace_id)
    assert [e["id"] for e in pending] == [second]
    assert pending[0]["created_at"] == stamp  # the tie the old cursor lost

    assert deliverer.deliver_pending() == summary(events=1, delivered=1)
    assert [r["event_id"] for r in alert_rows(conn)] == [first, second]
    assert len(transport.sent) == 2
    assert transport.sent[1]["url"] == WEBHOOK_URL
    assert transport.sent[1]["payload"]["watch_id"] == listing_id


def test_watermark_is_the_highest_delivered_event_id(
    conn, resolved_config, workspace_id, listings, now
):
    """The watermark is an ``int`` event id, not a timestamp string."""
    deliverer = make_deliverer(conn, resolved_config, now)
    assert deliverer.watermark(workspace_id) is None

    first = add_event(conn, workspace_id, listings[0]["id"], offset=0)
    second = add_event(conn, workspace_id, listings[0]["id"], offset=60, kind="ending_soon")
    assert deliverer.deliver_pending() == summary(events=2, delivered=2)

    watermark = deliverer.watermark(workspace_id)
    assert watermark == max(first, second)
    assert watermark == second  # insertion order: the last event delivered
    assert isinstance(watermark, int)


def test_not_re_delivered_across_many_passes(conn, resolved_config, workspace_id, listings, now):
    """Repeated passes are no-ops: one alert row per event, never per pass."""
    event_ids = [
        add_event(conn, workspace_id, listings[0]["id"], offset=i * 30)
        for i in range(3)
    ]
    deliverer = make_deliverer(conn, resolved_config, now)

    assert deliverer.deliver_pending() == summary(events=3, delivered=3)
    assert deliverer.watermark(workspace_id) == max(event_ids)

    assert deliverer.deliver_pending() == summary()
    assert deliverer.deliver_pending() == summary()

    rows = alert_rows(conn)
    assert len(rows) == 3  # exactly one alert per event, not one per pass
    assert {r["event_id"] for r in rows} == set(event_ids)
    assert [r["event_id"] for r in rows] == event_ids  # oldest first, 1:1
    assert all(r["delivered"] == 1 for r in rows)
    assert deliverer.watermark(workspace_id) == max(event_ids)


def test_event_inserted_with_an_older_stamp_but_higher_id_is_still_delivered(
    conn, resolved_config, workspace_id, listings, now
):
    """The cursor is the event id, not the timestamp.

    A row inserted with a stamp *older* than the delivered events (a backfill,
    or a clock that stepped backwards) still has a higher id and must be
    delivered; under the old ``created_at > ?`` cursor it would be lost.
    """
    listing_id = listings[0]["id"]
    deliverer = make_deliverer(conn, resolved_config, now)

    first = add_event(conn, workspace_id, listing_id, offset=0)
    second = add_event(conn, workspace_id, listing_id, offset=60, kind="ending_soon")
    assert deliverer.deliver_pending() == summary(events=2, delivered=2)
    assert deliverer.watermark(workspace_id) == second

    backfilled = add_event(
        conn, workspace_id, listing_id, kind="status_change", created_at=event_time(0)
    )
    assert backfilled > second
    # ... its stamp is the *oldest* event stamp in the table ...
    oldest = conn.execute(
        "SELECT MIN(created_at) AS w FROM event WHERE workspace_id = ?", (workspace_id,)
    ).fetchone()["w"]
    assert oldest == event_time(0)
    # ... yet it is pending, because the cursor is the id.
    assert [e["id"] for e in deliverer.pending_events(workspace_id)] == [backfilled]
    assert deliverer.deliver_pending() == summary(events=1, delivered=1)
    assert [r["event_id"] for r in alert_rows(conn)] == [first, second, backfilled]


def test_suppressed_over_quota_event_still_advances_the_cursor(
    conn, resolved_config, workspace_id, listings, now
):
    """A recorded-but-suppressed alert advances the cursor like a delivered one.

    The alert row (``delivered=False``) still carries the event id, so the next
    pass must not pick the suppressed event up again — otherwise a suppress-mode
    workspace would re-count (and re-record) the same event forever.
    """
    deliverer = make_deliverer(
        conn,
        resolved_config,
        now,
        ALERT_QUOTA_MONTHLY=1,
        OVER_QUOTA="suppress",
    )
    first = add_event(conn, workspace_id, listings[0]["id"], offset=0)
    second = add_event(conn, workspace_id, listings[0]["id"], offset=30, kind="status_change")

    assert deliverer.deliver_pending() == summary(events=2, delivered=1, suppressed=1)
    assert deliverer.watermark(workspace_id) == second

    rows = alert_rows(conn)
    assert [r["event_id"] for r in rows] == [first, second]
    assert [r["delivered"] for r in rows] == [1, 0]
    assert [r["metered"] for r in rows] == [0, 0]

    # The suppressed event is behind the id cursor: it is never re-delivered.
    assert deliverer.pending_events(workspace_id) == []
    assert deliverer.deliver_pending() == summary()
    assert len(alert_rows(conn)) == 2
