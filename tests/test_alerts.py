"""Alert-delivery tests (DESIGN.md §4 / §6).

Covers the delivery pipeline in ``app.alerts``:

- the delivered-alert **cursor** (``MAX(alert.event_id)``): empty until the
  first pass, then every already-delivered event is skipped by event id;
- **one alert per event** — the webhook and the outbox are channels of a single
  metering unit, so repeated passes never duplicate alerts;
- **outbox rows** — every delivered alert lands in the local outbox with its
  JSON payload, status and error;
- the **stubbed webhook transport** (``RecordingTransport``) plus recorded
  failures and the **watch-alert payload** it posts — the required keys
  ``watch_id``, ``title``, ``current_price``, ``threshold`` and ``timestamp``;
- the **int-status normalization** (``webhook_outcome``): one retry on a 5xx
  response, no retry on a 4xx or on a raising transport, and the configured
  ``BIDWATCH_ALERT_WEBHOOK_TIMEOUT`` seconds (5s by default). No URL configured
  means nothing is posted and the production ``HttpxTransport`` is only
  *selected* (never constructed/called);
- the **per-period quota boundary** in both over-quota modes — ``meter``
  (deliver anyway, count the overage, accumulate ``usage.charge_cents``) and
  ``suppress`` (record, do not deliver, do not charge) — including the
  month rollover that resets the delivered count.

No test reaches the network and none starts a server: alert delivery is driven
directly through ``AlertDeliverer``/``deliver_pending`` with a recording
transport, exactly like the sweep worker calls it.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

from app.alerts import (
    DEFAULT_WEBHOOK_TIMEOUT,
    MAX_WEBHOOK_ATTEMPTS,
    AlertDeliverer,
    HttpxTransport,
    RecordingTransport,
    _cents_from_price,
    _coerce_timeout,
    _webhook_payload,
    make_transport,
    webhook_error,
    webhook_outcome,
)
from app.alerts import deliver_pending as deliver_pending_module
from app.models import delivered_alerts_in_period, insert_event, usage_row

STAMP = "%Y-%m-%dT%H:%M:%SZ"

#: Events are stamped well in the past so they are pending for the *first*
#: pass whatever the wall clock says. Alert rows are stamped by the deliverer's
#: clock (``_insert_alert``'s default) — irrelevant to the cursor now: the
#: watermark is the highest delivered ``event_id``, so seeded events with low
#: ids are behind it and a same-second stamp cannot hide a newer event.
EVENT_EPOCH = datetime(2024, 1, 1, 0, 0, 0, tzinfo=timezone.utc)

#: The webhook URL used by the stubbed-transport tests (never dialed).
WEBHOOK_URL = "https://hooks.bidwatch.test/alerts"

#: A unit price with a whole-cent modeled charge ($0.25/alert over quota).
UNIT_PRICE = 0.25


# ------------------------------------------------------------------ helpers


def summary(events: int = 0, delivered: int = 0, metered: int = 0, suppressed: int = 0) -> dict:
    """The exact delivery summary ``deliver_pending`` returns."""
    return {"events": events, "delivered": delivered, "metered": metered, "suppressed": suppressed}


def event_time(offset_seconds: int = 0) -> str:
    """A deterministic, unambiguously-past event timestamp."""
    return (EVENT_EPOCH + timedelta(seconds=offset_seconds)).strftime(STAMP)


def iso_plus(iso: str, seconds: int = 1) -> str:
    """*iso* shifted by *seconds*, to mint an event strictly newer than a
    watermark."""
    shifted = datetime.strptime(iso, STAMP).replace(tzinfo=timezone.utc) + timedelta(seconds=seconds)
    return shifted.strftime(STAMP)


def add_event(
    conn,
    workspace_id: int,
    listing_id: int,
    *,
    offset: int = 0,
    kind: str = "price_drop",
    message: str | None = None,
    prev_cents: int | None = 45000,
    new_cents: int | None = 38000,
    created_at: str | None = None,
) -> int:
    """Insert one sweep event and return its id (committed, so delivery sees it)."""
    event_id = insert_event(
        conn,
        workspace_id=workspace_id,
        listing_id=listing_id,
        kind=kind,
        message=message or f"{kind}: listing {listing_id}",
        prev_cents=prev_cents,
        new_cents=new_cents,
        created_at=created_at or event_time(offset),
    )
    conn.commit()
    return event_id


_AUTO_TRANSPORT = object()


def make_deliverer(conn, config: dict, now, *, url: str = "", transport=_AUTO_TRANSPORT, **overrides):
    """An ``AlertDeliverer`` on the fixed clock, with a recording transport.

    ``transport=_AUTO_TRANSPORT`` lets ``AlertDeliverer`` pick its own transport
    from the URL (used by the transport-selection test).
    """
    merged = {**config, "ALERT_WEBHOOK_URL": url, **overrides}
    if transport is _AUTO_TRANSPORT:
        return AlertDeliverer(conn, merged, now=now)
    return AlertDeliverer(conn, merged, transport=transport, now=now)


def alert_rows(conn) -> list[dict]:
    return [dict(row) for row in conn.execute("SELECT * FROM alert ORDER BY id").fetchall()]


class FailingTransport:
    """Records the payload, then reports a non-2xx webhook response (bool)."""

    name = "failing"

    def __init__(self) -> None:
        self.attempts: list[dict] = []

    def post(self, url: str, payload: dict) -> bool:
        self.attempts.append({"url": url, "payload": payload})
        return False


class ExplodingTransport:
    """Raises from ``post`` to mimic a dead webhook host (attempts recorded)."""

    name = "exploding"

    def __init__(self) -> None:
        self.attempts: list[dict] = []

    def post(self, url: str, payload: dict) -> bool:
        self.attempts.append({"url": url, "payload": payload})
        raise RuntimeError("connection refused")


class StatusTransport:
    """Reports **HTTP status codes** like the production ``HttpxTransport``.

    Records every attempt and answers with *statuses* in order; the last status
    repeats once the script is exhausted, so a retried POST still gets an answer.
    """

    name = "status"

    def __init__(self, *statuses: int) -> None:
        self.statuses = list(statuses) or [200]
        self.attempts: list[dict] = []

    def post(self, url: str, payload: dict):
        self.attempts.append({"url": url, "payload": payload})
        return self.statuses[min(len(self.attempts) - 1, len(self.statuses) - 1)]

    @property
    def payloads(self) -> list[dict]:
        return [a["payload"] for a in self.attempts]


# ------------------------------------------------------------------ watermark


def test_watermark_starts_empty_and_first_pass_delivers_nothing(conn, resolved_config, workspace_id, now):
    deliverer = make_deliverer(conn, resolved_config, now)
    assert deliverer.watermark(workspace_id) is None
    assert deliverer.pending_events(workspace_id) == []
    assert deliverer.deliver_pending() == summary()
    assert deliverer.watermark(workspace_id) is None


def test_watermark_advances_and_suppresses_already_delivered_events(
    conn, resolved_config, workspace_id, listings, now
):
    listing_id = listings[0]["id"]
    deliverer = make_deliverer(conn, resolved_config, now)

    first = add_event(conn, workspace_id, listing_id, offset=0)
    second = add_event(conn, workspace_id, listing_id, offset=60, kind="ending_soon")
    assert [e["id"] for e in deliverer.pending_events(workspace_id)] == [first, second]

    assert deliverer.deliver_pending() == summary(events=2, delivered=2)

    # The watermark is the highest delivered *event id*, not the newest alert
    # stamp: ``alert.created_at`` is a second-resolution string that every event
    # of one sweep pass can share.
    watermark = deliverer.watermark(workspace_id)
    assert watermark == second
    assert isinstance(watermark, int)
    assert deliverer.pending_events(workspace_id) == []

    # An event stamped exactly at the newest alert's stamp *is* pending and is
    # delivered — its id is above the cursor even though its timestamp is not.
    newest_stamp = conn.execute(
        "SELECT MAX(created_at) AS w FROM alert WHERE workspace_id = ?", (workspace_id,)
    ).fetchone()["w"]
    third = add_event(conn, workspace_id, listing_id, created_at=newest_stamp)
    assert [e["id"] for e in deliverer.pending_events(workspace_id)] == [third]
    assert deliverer.deliver_pending() == summary(events=1, delivered=1)

    # ... and a strictly later stamped event is still delivered.
    fourth = add_event(
        conn, workspace_id, listing_id, kind="status_change", created_at=iso_plus(newest_stamp)
    )
    assert [e["id"] for e in deliverer.pending_events(workspace_id)] == [fourth]
    assert deliverer.deliver_pending() == summary(events=1, delivered=1)

    assert deliverer.pending_events(workspace_id) == []
    assert [r["event_id"] for r in alert_rows(conn)] == [first, second, third, fourth]
    assert len(alert_rows(conn)) == 4


def test_missing_workspace_is_a_no_op(conn, resolved_config, now):
    conn.execute("DELETE FROM workspace")
    conn.commit()
    deliverer = make_deliverer(conn, resolved_config, now)
    assert deliverer.deliver_pending() == summary()
    assert alert_rows(conn) == []


# ----------------------------------------------------- one alert per event


def test_one_alert_per_event_no_matter_how_many_passes(conn, resolved_config, workspace_id, listings, now):
    listing_id = listings[0]["id"]
    deliverer = make_deliverer(conn, resolved_config, now)
    event_ids = [
        add_event(conn, workspace_id, listing_id, offset=i * 30, kind=kind)
        for i, kind in enumerate(("price_drop", "ending_soon", "status_change"))
    ]

    assert deliverer.deliver_pending() == summary(events=3, delivered=3)
    # Re-running the pass delivers nothing new: the events are behind the watermark.
    assert deliverer.deliver_pending() == summary()
    assert deliverer.deliver_pending() == summary()

    rows = alert_rows(conn)
    assert [r["event_id"] for r in rows] == event_ids
    assert len({r["event_id"] for r in rows}) == len(event_ids)  # never per channel
    assert all(r["delivered"] == 1 and r["metered"] == 0 for r in rows)
    assert len({r["period"] for r in rows}) == 1
    assert delivered_alerts_in_period(conn, workspace_id, deliverer.period()) == 3


def test_one_alert_per_event_with_a_webhook_configured(conn, resolved_config, workspace_id, listings, now):
    transport = RecordingTransport()
    deliverer = make_deliverer(conn, resolved_config, now, url=WEBHOOK_URL, transport=transport)
    event_ids = [
        add_event(conn, workspace_id, listings[0]["id"], offset=i * 30)
        for i in range(3)
    ]

    assert deliverer.deliver_pending() == summary(events=3, delivered=3)

    # Two channels were hit (webhook + outbox) but the metering unit stayed 1:1.
    assert len(transport.sent) == 3
    rows = alert_rows(conn)
    assert [r["channel"] for r in rows] == ["webhook+outbox"] * 3
    assert [r["event_id"] for r in rows] == event_ids
    assert len([dict(r) for r in conn.execute("SELECT * FROM outbox")]) == 3
    assert delivered_alerts_in_period(conn, workspace_id, deliverer.period()) == 3


# ------------------------------------------------------------------ outbox


def test_outbox_row_per_delivered_alert_with_json_payload(
    conn, resolved_config, workspace_id, listings, now, now_iso, period, fetch_rows
):
    listing = dict(listings[0])
    deliverer = make_deliverer(conn, resolved_config, now)
    event_id = add_event(
        conn,
        workspace_id,
        listing["id"],
        offset=0,
        kind="price_drop",
        message="Price dropped $450.00 → $380.00",
        prev_cents=45000,
        new_cents=38000,
    )

    assert deliverer.deliver_pending() == summary(events=1, delivered=1)

    alert = alert_rows(conn)[0]
    rows = fetch_rows("outbox")
    assert len(rows) == 1
    row = rows[0]
    assert row["workspace_id"] == workspace_id
    assert row["alert_id"] == alert["id"]
    assert row["event_id"] == event_id
    assert row["channel"] == "outbox"
    assert row["status"] == "sent"
    assert row["error"] is None
    assert row["created_at"] == now_iso  # the deliverer's clock

    payload = json.loads(row["payload"])
    assert payload == {
        "alert_id": alert["id"],
        "event_id": event_id,
        "kind": "price_drop",
        "message": "Price dropped $450.00 → $380.00",
        "listing_id": listing["id"],
        "listing_title": listing["title"],
        "workspace_id": workspace_id,
        "period": period,
        "metered": False,
        "created_at": now_iso,
    }


def test_outbox_holds_only_delivered_alerts(conn, resolved_config, workspace_id, listings, now, fetch_rows):
    event_ids = [
        add_event(conn, workspace_id, listings[0]["id"], offset=i * 30)
        for i in range(2)
    ]
    deliverer = make_deliverer(conn, resolved_config, now)
    deliverer.deliver_pending()

    rows = fetch_rows("outbox")
    assert len(rows) == 2
    assert [r["event_id"] for r in rows] == event_ids
    assert {r["status"] for r in rows} == {"sent"}
    assert all(json.loads(r["payload"])["alert_id"] == r["alert_id"] for r in rows)


# ------------------------------------------------------- webhook transport


def test_stubbed_webhook_transport_receives_the_alert_payload(
    conn, resolved_config, workspace_id, listings, now, now_iso, period, fetch_rows
):
    listing = dict(listings[0])
    transport = RecordingTransport()
    deliverer = make_deliverer(conn, resolved_config, now, url=WEBHOOK_URL, transport=transport)
    event_id = add_event(
        conn, workspace_id, listing["id"], offset=0, kind="ending_soon", message="Ending in 2 hours"
    )

    assert deliverer.deliver_pending() == summary(events=1, delivered=1)

    assert len(transport.sent) == 1
    sent = transport.sent[0]
    assert sent["url"] == WEBHOOK_URL
    payload = sent["payload"]
    # The POST body is exactly the watch-alert contract (EXPERIMENT-58).
    assert set(payload) == {"watch_id", "title", "current_price", "threshold", "timestamp"}
    assert payload["watch_id"] == listing["id"]
    assert payload["title"] == listing["title"]
    assert payload["timestamp"] == now_iso

    # The webhook does not replace the outbox: every delivered alert is stored,
    # and the outbox row keeps the full local event payload.
    alert = alert_rows(conn)[0]
    assert alert["channel"] == "webhook+outbox"
    rows = fetch_rows("outbox")
    assert len(rows) == 1
    assert rows[0]["alert_id"] == alert["id"] and rows[0]["status"] == "sent"
    stored = json.loads(rows[0]["payload"])
    assert stored["event_id"] == event_id
    assert stored["kind"] == "ending_soon"
    assert stored["message"] == "Ending in 2 hours"
    assert stored["listing_id"] == listing["id"]
    assert stored["listing_title"] == listing["title"]
    assert stored["workspace_id"] == workspace_id
    assert stored["period"] == period
    assert stored["metered"] is False
    assert stored["created_at"] == now_iso


def test_no_webhook_configured_uses_the_recording_transport(conn, resolved_config, now):
    deliverer = AlertDeliverer(conn, {**resolved_config, "ALERT_WEBHOOK_URL": ""}, now=now)
    assert isinstance(deliverer.transport, RecordingTransport)
    assert not isinstance(deliverer.transport, HttpxTransport)


def test_make_transport_selects_production_httpx_only_for_a_url():
    assert isinstance(make_transport(""), RecordingTransport)
    # Selecting the httpx transport builds no client and sends nothing; the
    # suite never calls it because the recording transport is injected.
    assert isinstance(make_transport(WEBHOOK_URL), HttpxTransport)


def test_status_transport_5xx_then_ok_retries_exactly_once_and_succeeds(
    conn, resolved_config, workspace_id, listings, now, now_iso, fetch_rows
):
    """A 5xx is transient: one retry, and the retried success is recorded clean.

    ``StatusTransport`` answers with real HTTP status codes like the production
    ``HttpxTransport``, so ``webhook_outcome`` takes the ``int`` branch (a 503 is
    retryable, a 200 is a success). The initial POST is retried **exactly once**
    (``MAX_WEBHOOK_ATTEMPTS``) and the second attempt's 200 ends the loop, so the
    outbox row is ``sent`` with no error.
    """
    transport = StatusTransport(503, 200)
    deliverer = make_deliverer(conn, resolved_config, now, url=WEBHOOK_URL, transport=transport)
    event_id = add_event(conn, workspace_id, listings[0]["id"], offset=0, kind="price_drop")

    assert deliverer.deliver_pending() == summary(events=1, delivered=1)

    # Exactly two attempts: the failing 503 plus one (and only one) retry.
    assert len(transport.attempts) == MAX_WEBHOOK_ATTEMPTS == 2
    assert [a["url"] for a in transport.attempts] == [WEBHOOK_URL, WEBHOOK_URL]
    # The retry re-sends the very same watch-alert body.
    assert transport.payloads[0] == transport.payloads[1]
    posted = transport.payloads[0]
    assert posted["watch_id"] == listings[0]["id"]
    assert posted["title"] == listings[0]["title"]
    assert posted["current_price"] == 380.0  # the price that tripped the alert
    assert posted["threshold"] == 450.0  # the pre-drop price
    assert posted["timestamp"] == now_iso
    assert "event_id" not in posted  # outbox/event fields stay local

    # The alert shipped: the retried 200 leaves the outbox row clean.
    assert alert_rows(conn)[0]["delivered"] == 1
    row = fetch_rows("outbox")[0]
    assert row["event_id"] == event_id
    assert row["status"] == "sent"
    assert row["error"] is None
    assert json.loads(row["payload"])["event_id"] == event_id


def test_unset_webhook_url_posts_nothing_but_still_writes_the_outbox(
    conn, resolved_config, workspace_id, listings, now, fetch_rows
):
    """No URL configured → the webhook channel is a no-op, the outbox is not.

    ``make_transport("")`` selects ``RecordingTransport``, so with an empty
    ``ALERT_WEBHOOK_URL`` the deliverer never constructs the production transport
    and never posts: the recording transport stays silent. The local outbox
    remains the always-on channel and still stores the delivered alert.
    """
    assert isinstance(make_transport(""), RecordingTransport)

    deliverer = make_deliverer(conn, resolved_config, now, url="")
    assert isinstance(deliverer.transport, RecordingTransport)
    assert not isinstance(deliverer.transport, HttpxTransport)
    transport = deliverer.transport

    event_id = add_event(conn, workspace_id, listings[0]["id"], offset=0, kind="price_drop")

    assert deliverer.deliver_pending() == summary(events=1, delivered=1)

    # Nothing was posted anywhere (the URL is unset).
    assert transport.sent == []

    # The alert and its outbox row are unaffected by the skipped webhook.
    alert = alert_rows(conn)[0]
    assert alert["delivered"] == 1
    row = fetch_rows("outbox")[0]
    assert row["event_id"] == event_id
    assert row["status"] == "sent"
    assert row["error"] is None
    assert json.loads(row["payload"])["event_id"] == event_id


@pytest.mark.parametrize(
    "transport_cls, expected_error",
    [
        (FailingTransport, "webhook transport returned failure"),
        (ExplodingTransport, "webhook transport error"),
    ],
)
def test_webhook_failure_is_recorded_and_the_outbox_row_is_kept(
    conn, resolved_config, workspace_id, listings, now, fetch_rows, transport_cls, expected_error
):
    transport = transport_cls()
    deliverer = make_deliverer(conn, resolved_config, now, url=WEBHOOK_URL, transport=transport)
    event_id = add_event(conn, workspace_id, listings[0]["id"], offset=0, kind="status_change")

    assert deliverer.deliver_pending() == summary(events=1, delivered=1)

    alert = alert_rows(conn)[0]
    assert alert["delivered"] == 1  # best-effort webhook never drops the alert

    row = fetch_rows("outbox")[0]
    assert row["event_id"] == event_id
    assert row["status"] == "error"
    assert expected_error in row["error"]
    assert json.loads(row["payload"])["event_id"] == event_id


# -------------------------------------------------------------- quota metering


def test_pro_defaults_for_quota_and_unit_price(resolved_config):
    assert resolved_config["ALERT_QUOTA_MONTHLY"] == 1000
    assert resolved_config["ALERT_UNIT_PRICE"] == 0.005
    assert _cents_from_price(UNIT_PRICE) == 25
    assert _cents_from_price(0.5) == 50


def test_over_quota_mode_defaults_to_meter(conn, resolved_config, now):
    deliverer = AlertDeliverer(conn, resolved_config, now=now)
    assert deliverer.over_quota_mode == "meter"


def test_no_usage_row_while_everything_fits_the_quota(conn, resolved_config, workspace_id, listings, now, period):
    deliverer = make_deliverer(conn, resolved_config, now, ALERT_QUOTA_MONTHLY=2, ALERT_UNIT_PRICE=UNIT_PRICE)
    for i in range(2):
        add_event(conn, workspace_id, listings[0]["id"], offset=i * 30)

    assert deliverer.deliver_pending() == summary(events=2, delivered=2)

    assert usage_row(conn, workspace_id, period) is None
    assert [r["metered"] for r in alert_rows(conn)] == [0, 0]
    assert delivered_alerts_in_period(conn, workspace_id, period) == 2


def test_quota_boundary_meters_beyond_quota_and_accumulates_charge(
    conn, resolved_config, workspace_id, listings, now, period, fetch_rows
):
    quota = 3
    deliverer = make_deliverer(
        conn,
        resolved_config,
        now,
        ALERT_QUOTA_MONTHLY=quota,
        ALERT_UNIT_PRICE=UNIT_PRICE,
        OVER_QUOTA="meter",
    )
    event_ids = [
        add_event(conn, workspace_id, listings[0]["id"], offset=i * 30)
        for i in range(quota + 2)
    ]

    result = deliverer.deliver_pending()
    assert result == summary(events=quota + 2, delivered=quota, metered=2, suppressed=0)

    rows = alert_rows(conn)
    assert [r["event_id"] for r in rows] == event_ids  # oldest first, 1:1
    assert [r["delivered"] for r in rows] == [1] * (quota + 2)  # metered alerts still ship
    # Alerts 1..quota are free; the first over-quota alert starts the metering.
    assert [r["metered"] for r in rows] == [0, 0, 0, 1, 1]

    # ``delivered_alerts_in_period`` counts every alert row with delivered = 1
    # (metered alerts included — over-quota months still ship), while the
    # ``delivered`` summary key counts only the within-quota deliveries.
    assert delivered_alerts_in_period(conn, workspace_id, period) == quota + 2
    assert sum(1 for r in rows if r["delivered"] == 1 and r["metered"] == 0) == quota
    assert delivered_alerts_in_period(conn, workspace_id, "2025-05") == 0

    usage = usage_row(conn, workspace_id, period)
    assert usage["metered_count"] == 2
    assert usage["charge_cents"] == 2 * _cents_from_price(UNIT_PRICE)  # 50¢ modeled

    # Over-quota alerts are priced, not dropped: all five reach the outbox.
    outbox_rows = fetch_rows("outbox")
    assert len(outbox_rows) == quota + 2
    assert [json.loads(r["payload"])["metered"] for r in outbox_rows] == [False, False, False, True, True]

    # A second pass finds nothing pending, so the charge does not grow.
    assert deliverer.deliver_pending() == summary()
    assert usage_row(conn, workspace_id, period)["charge_cents"] == 50


def test_usage_charges_accumulate_across_metered_passes(conn, resolved_config, workspace_id, listings, now, period):
    deliverer = make_deliverer(
        conn, resolved_config, now, ALERT_QUOTA_MONTHLY=1, ALERT_UNIT_PRICE=UNIT_PRICE
    )
    first = add_event(conn, workspace_id, listings[0]["id"], offset=0)
    second = add_event(conn, workspace_id, listings[1]["id"], offset=30, kind="status_change")

    assert deliverer.deliver_pending() == summary(events=2, delivered=1, metered=1)
    usage = usage_row(conn, workspace_id, period)
    assert (usage["metered_count"], usage["charge_cents"]) == (1, 25)

    # A later sweep keeps metering (the quota is already spent this period).
    third = add_event(conn, workspace_id, listings[0]["id"], kind="price_drop", offset=90)
    assert deliverer.deliver_pending() == summary(events=1, delivered=0, metered=1)

    usage = usage_row(conn, workspace_id, period)
    assert (usage["metered_count"], usage["charge_cents"]) == (2, 50)

    rows = alert_rows(conn)
    assert [r["event_id"] for r in rows] == [first, second, third]
    assert [r["delivered"] for r in rows] == [1, 1, 1]
    assert [r["metered"] for r in rows] == [0, 1, 1]


def test_quota_is_counted_per_period(conn, resolved_config, workspace_id, listings, now, period):
    june = now
    july = datetime(2025, 7, 5, 12, 0, 0, tzinfo=timezone.utc)
    config = {**resolved_config, "ALERT_QUOTA_MONTHLY": 1, "ALERT_UNIT_PRICE": UNIT_PRICE}

    june_deliverer = make_deliverer(conn, config, june)
    assert june_deliverer.period() == period == "2025-06"
    add_event(conn, workspace_id, listings[0]["id"], offset=0)
    add_event(conn, workspace_id, listings[1]["id"], offset=30)
    assert june_deliverer.deliver_pending() == summary(events=2, delivered=1, metered=1)

    # A new month starts with a fresh quota: the same metered alert is free.
    july_deliverer = make_deliverer(conn, config, july)
    assert july_deliverer.period() == "2025-07"
    add_event(conn, workspace_id, listings[0]["id"], offset=45)
    assert july_deliverer.deliver_pending() == summary(events=1, delivered=1, metered=0)

    # June: one free alert plus one metered-but-still-delivered alert.
    assert delivered_alerts_in_period(conn, workspace_id, "2025-06") == 2
    assert delivered_alerts_in_period(conn, workspace_id, "2025-07") == 1
    assert usage_row(conn, workspace_id, "2025-06")["metered_count"] == 1
    assert usage_row(conn, workspace_id, "2025-07") is None
    assert [r["period"] for r in alert_rows(conn)] == ["2025-06", "2025-06", "2025-07"]


def test_suppress_mode_records_over_quota_alerts_without_delivering_or_charging(
    conn, resolved_config, workspace_id, listings, now, period, fetch_rows
):
    deliverer = make_deliverer(
        conn,
        resolved_config,
        now,
        ALERT_QUOTA_MONTHLY=1,
        ALERT_UNIT_PRICE=UNIT_PRICE,
        OVER_QUOTA="suppress",
    )
    assert deliverer.over_quota_mode == "suppress"
    event_ids = [
        add_event(conn, workspace_id, listings[0]["id"], offset=i * 30)
        for i in range(3)
    ]

    assert deliverer.deliver_pending() == summary(events=3, delivered=1, metered=0, suppressed=2)

    rows = alert_rows(conn)
    assert [r["event_id"] for r in rows] == event_ids
    assert [r["delivered"] for r in rows] == [1, 0, 0]
    assert [r["metered"] for r in rows] == [0, 0, 0]
    assert [r["channel"] for r in rows] == ["webhook+outbox", "outbox", "outbox"]

    # Suppression means no outbox entry and no charge, but the delivered count
    # stays pinned at the quota so later events keep being suppressed.
    assert len(fetch_rows("outbox")) == 1
    assert usage_row(conn, workspace_id, period) is None
    assert delivered_alerts_in_period(conn, workspace_id, period) == 1


# ------------------------------------------------------------------ wrapper


def test_module_level_deliver_pending_wrapper_delivers_through_the_transport(
    conn, resolved_config, workspace_id, listings, now
):
    transport = RecordingTransport()
    event_id = add_event(conn, workspace_id, listings[0]["id"], offset=0)

    result = deliver_pending_module(
        conn,
        {**resolved_config, "ALERT_WEBHOOK_URL": WEBHOOK_URL},
        transport=transport,
        now=now,
    )

    assert result == summary(events=1, delivered=1)
    assert len(transport.sent) == 1
    assert set(transport.sent[0]["payload"]) == {
        "watch_id",
        "title",
        "current_price",
        "threshold",
        "timestamp",
    }
    assert alert_rows(conn)[0]["event_id"] == event_id
