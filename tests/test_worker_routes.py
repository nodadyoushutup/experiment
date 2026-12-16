"""Route-level tests for the two manual worker actions (EXPERIMENT-83).

``POST /sweeps`` and ``POST /alerts/deliver`` were previously covered only
through the objects they drive (``SweepWorker.run_once`` / ``AlertDeliverer``
directly in ``test_sweep.py`` / ``test_alerts.py``); the HTTP handlers and
their rendered result templates were never exercised. These tests pin the
manual-action contract end to end through Flask's test client:

- ``POST /sweeps`` runs one sweep pass on the app's connection with the
  configured fetcher mode/seed: snapshots are recorded for every due listing,
  ``last_swept_at`` is stamped from the app clock seam, and the result page
  renders the swept count.
- ``GET /sweeps`` is method-gated (405), like ``POST /alerts/deliver``.
- ``POST /alerts/deliver`` delivers every pending event: one ``alert`` row per
  event plus a local outbox row, and the delivery summary rendered on the
  result page (events/delivered/metered/suppressed).
- With a tiny quota on a second app, the route meters instead of delivering
  free (over-quota ``meter`` mode): the first *quota* events ship free, every
  one beyond is delivered, metered, and charged in the ``usage`` row.

Everything runs offline on the fixed clock (``conftest``): the seeded fetcher
never touches the network, the webhook URL is unset (outbox-only delivery),
and the route's fetcher/worker/deliverer fall back to wall time internally —
the frozen ``datetime`` inside ``app.sweep`` / ``app.alerts`` keeps them on
the same deterministic instant as the ``now`` fixture.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta

from app import models
from app.sweep import iso


def _body(response) -> str:
    """Decoded response body (text, not bytes) for readable assertions."""
    return response.get_data(as_text=True)


# ------------------------------------------------------------------ sweeps


def test_sweeps_route_records_a_snapshot_per_due_listing(client, conn, listings):
    """``POST /sweeps`` sweeps every due listing and records snapshots."""
    due = conn.execute(
        "SELECT COUNT(*) AS n FROM listing WHERE last_swept_at IS NULL"
    ).fetchone()["n"]
    assert due == len(listings), "seeded listings should all be due"
    before = conn.execute("SELECT COUNT(*) AS n FROM snapshot").fetchone()["n"]

    response = client.post("/sweeps")

    assert response.status_code == 200
    assert re.search(r">\s*\d+\s+listing\(s\) swept", _body(response))

    after = conn.execute("SELECT COUNT(*) AS n FROM snapshot").fetchone()["n"]
    assert after == before + due
    assert conn.execute(
        "SELECT COUNT(*) AS n FROM listing WHERE last_swept_at IS NULL"
    ).fetchone()["n"] == 0


def test_sweeps_route_stamps_last_swept_at_from_the_app_clock(client, conn, now):
    """The manual pass stamps ``last_swept_at`` with the clock seam's instant."""
    response = client.post("/sweeps")
    assert response.status_code == 200

    swept = conn.execute(
        "SELECT DISTINCT last_swept_at FROM listing WHERE last_swept_at IS NOT NULL"
    ).fetchall()
    assert swept
    assert {row["last_swept_at"] for row in swept} == {iso(now)}


def test_sweeps_route_renders_the_swept_count(client, conn):
    """The result page reports the number of listings swept."""
    listing_id = conn.execute(
        "SELECT id FROM listing ORDER BY id LIMIT 1"
    ).fetchone()["id"]

    response = client.post("/sweeps")

    assert response.status_code == 200
    body = _body(response)
    match = re.search(r">\s*(\d+)\s+listing\(s\) swept", body)
    assert match is not None, "swept count should render as a plain number"
    assert int(match.group(1)) >= 1
    assert conn.execute(
        "SELECT COUNT(*) AS n FROM snapshot WHERE listing_id = ?", (listing_id,)
    ).fetchone()["n"] >= 1


def test_sweeps_route_rejects_get(client):
    """The manual sweep action is a POST-only route."""
    response = client.get("/sweeps")
    assert response.status_code == 405


# ------------------------------------------------------------- deliver


def test_deliver_route_delivers_pending_events(
    client, conn, workspace_id, listings, insert_listing, period
):
    """``POST /alerts/deliver`` delivers every pending event to the outbox."""
    listing_id = insert_listing("Delivery route watch")
    event_id = models.insert_event(
        conn,
        workspace_id=workspace_id,
        listing_id=listing_id,
        kind="price_drop",
        message="price_drop: delivery route",
        prev_cents=45000,
        new_cents=38000,
        created_at="2024-01-01T00:00:00Z",
    )
    conn.commit()
    assert conn.execute("SELECT COUNT(*) AS n FROM alert").fetchone()["n"] == 0

    response = client.post("/alerts/deliver")

    assert response.status_code == 200
    alerts = conn.execute("SELECT * FROM alert").fetchall()
    assert len(alerts) == 1
    assert alerts[0]["event_id"] == event_id
    assert alerts[0]["delivered"] == 1
    assert alerts[0]["period"] == period
    outbox = conn.execute("SELECT * FROM outbox").fetchall()
    assert len(outbox) == 1
    assert outbox[0]["event_id"] == event_id


def test_deliver_route_renders_the_delivery_summary(client, conn, listings):
    """The result page shows the summary counters of the delivery pass."""
    response = client.post("/alerts/deliver")

    assert response.status_code == 200
    body = _body(response)
    assert "Alert delivery complete" in body
    for label in ("Events considered", "Delivered", "Metered (over quota)"):
        assert label in body

    summary_rows = conn.execute("SELECT COUNT(*) AS n FROM event").fetchone()["n"]
    delivered = conn.execute(
        "SELECT COUNT(*) AS n FROM alert WHERE delivered = 1"
    ).fetchone()["n"]
    assert str(summary_rows) in body
    assert str(delivered) in body


def test_deliver_route_meters_when_quota_is_exhausted(
    app_factory, conn, workspace_id, listings, insert_listing, now, period
):
    """Over quota in ``meter`` mode: the first *quota* events ship free and
    every one beyond it is delivered, metered, and charged.

    The second app is built through ``app_factory`` (the same resolved config
    plus ``ALERT_QUOTA_MONTHLY=3``) and shares the per-test DB file with the
    fixture ``conn``, so its delivery pass is visible in both connections.

    The deliverer's ``now`` defaults to the app's clock seam (the same fixed
    instant as the ``now`` fixture); the event-id cursor advances on every
    inserted event, so the alerts of one pass can never swallow the next one.
    """
    quota = 3
    listing_id = insert_listing("Metered route watch")
    for offset in range(quota + 2):
        models.insert_event(
            conn,
            workspace_id=workspace_id,
            listing_id=listing_id,
            kind="price_drop",
            message=f"price_drop: metered route {offset}",
            prev_cents=45000,
            new_cents=38000,
            created_at=iso(now + timedelta(seconds=offset)),
        )
    conn.commit()
    assert conn.execute("SELECT COUNT(*) AS n FROM alert").fetchone()["n"] == 0

    # ``ALERT_UNIT_PRICE=0.25`` ($0.25 per over-quota alert) is an explicit
    # whole-cent rate, so the modeled charge is exactly 25 cents per metered
    # alert and the usage row's accumulated charge is exact. (The pro default
    # $0.005 is charged too — at the 1¢ minimum, see ``_cents_from_price`` —
    # but naming the rate here keeps the route test's arithmetic obvious.)
    metered_app = app_factory(
        ALERT_QUOTA_MONTHLY=quota, ALERT_UNIT_PRICE=0.25
    )
    response = metered_app.test_client().post("/alerts/deliver")

    assert response.status_code == 200
    rows = conn.execute(
        "SELECT delivered, metered FROM alert ORDER BY id"
    ).fetchall()
    assert [r["delivered"] for r in rows] == [1] * (quota + 2)
    # The first *quota* alerts ship free; every one beyond them is metered.
    assert [r["metered"] for r in rows] == [0] * quota + [1] * 2

    usage = models.usage_row(conn, workspace_id, period)
    assert usage is not None
    assert usage["metered_count"] == 2
    # 2 metered alerts × 25 cents each (the $0.25 per-alert unit price above).
    assert usage["charge_cents"] == 50


def test_deliver_route_rejects_get(client):
    """The manual delivery action is a POST-only route."""
    response = client.get("/alerts/deliver")
    assert response.status_code == 405