"""EXPERIMENT-125: the webhook body's ``current_price`` fallback.

``_webhook_payload`` documents ``current_price`` as *the price that tripped the
alert — ``new_cents`` when the event carries one, else the listing's latest
price*. ``AlertDeliverer.deliver_pending`` used to build its listing map from
``SELECT id, title FROM listing``, which omits ``price_cents``: the documented
fallback was therefore unreachable and every event with a NULL ``new_cents``
(all ``ending_soon`` events — ``app/sweep.py`` inserts them without a
``new_cents``) POSTed ``"current_price": null``.

These tests drive alert delivery through the recording transport (no network),
exactly like ``tests/test_alerts.py``, whose helpers are reused rather than
duplicated.
"""

from __future__ import annotations

from app.alerts import _webhook_payload
from app.models import insert_event
from tests.test_alerts import (
    RecordingTransport,
    WEBHOOK_URL,
    add_event,
    event_time,
    make_deliverer,
    summary,
)

#: The documented watch-alert body (DESIGN.md §4; EXPERIMENT-58) — no more, no less.
WEBHOOK_KEYS = {"watch_id", "title", "current_price", "threshold", "timestamp"}

#: A listing id with no ``listing`` row, used for the "no listed row" case.
#: There is deliberately no ``listing`` row with this id.
MISSING_LISTING_ID = 987654321


def _sent_payloads(transport) -> list[dict]:
    return [attempt["payload"] for attempt in transport.sent]


def test_ending_soon_event_posts_the_listings_latest_price(conn, resolved_config, workspace_id, now, insert_listing):
    """A NULL ``new_cents`` falls back to the listing's latest price."""
    listing_id = insert_listing("Ending soon watch", price_cents=2750)
    transport = RecordingTransport()
    deliverer = make_deliverer(conn, resolved_config, now, url=WEBHOOK_URL, transport=transport)
    add_event(
        conn,
        workspace_id,
        listing_id,
        offset=0,
        kind="ending_soon",
        message="Ending soon — 2.0h left",
        prev_cents=None,
        new_cents=None,
    )

    assert deliverer.deliver_pending() == summary(events=1, delivered=1)

    payloads = _sent_payloads(transport)
    assert len(payloads) == 1
    payload = payloads[0]
    assert set(payload) == WEBHOOK_KEYS
    assert payload["watch_id"] == listing_id
    assert payload["title"] == "Ending soon watch"
    assert payload["current_price"] == 27.5  # the listing's price_cents, not None
    assert payload["threshold"] is None


def test_price_drop_event_still_posts_the_events_new_price(conn, resolved_config, workspace_id, listings, now):
    """A non-NULL ``new_cents`` keeps winning over the listing's latest price."""
    listing = dict(listings[0])
    assert listing["price_cents"] != 38000, "the listing price must differ from the event's price"
    transport = RecordingTransport()
    deliverer = make_deliverer(conn, resolved_config, now, url=WEBHOOK_URL, transport=transport)
    add_event(
        conn,
        workspace_id,
        listing["id"],
        offset=0,
        kind="price_drop",
        prev_cents=45000,
        new_cents=38000,
    )

    assert deliverer.deliver_pending() == summary(events=1, delivered=1)

    payloads = _sent_payloads(transport)
    assert len(payloads) == 1
    payload = payloads[0]
    assert set(payload) == WEBHOOK_KEYS
    assert payload["watch_id"] == listing["id"]
    assert payload["current_price"] == 380.0  # the price that tripped the alert
    assert payload["threshold"] == 450.0


def test_null_new_cents_without_a_listing_row_posts_null_current_price(
    conn, raw_conn, resolved_config, workspace_id, now
):
    """No listed row at all: ``current_price`` is ``None`` and delivery does not raise.

    ``raw_conn`` opens the same SQLite file without ``PRAGMA foreign_keys = ON``
    (FK enforcement is per connection), so the orphan event below — which names
    a listing the ``listing`` table does not have — can be inserted. The
    deliverer's own connection only *reads* the row, so its listing map has no
    entry for the event: the payload builder sees ``listing=None``.
    """
    insert_event(
        raw_conn,
        workspace_id=workspace_id,
        listing_id=MISSING_LISTING_ID,
        kind="ending_soon",
        message="Ending soon — 1.0h left",
        prev_cents=None,
        new_cents=None,
        created_at=event_time(0),
    )
    raw_conn.commit()
    transport = RecordingTransport()
    deliverer = make_deliverer(conn, resolved_config, now, url=WEBHOOK_URL, transport=transport)

    assert deliverer.deliver_pending() == summary(events=1, delivered=1)

    payloads = _sent_payloads(transport)
    assert len(payloads) == 1
    payload = payloads[0]
    assert set(payload) == WEBHOOK_KEYS
    assert payload["watch_id"] == MISSING_LISTING_ID
    assert payload["title"] == ""
    assert payload["current_price"] is None
    assert payload["threshold"] is None


def test_payload_builder_falls_back_to_a_listing_without_a_price(listings, now_iso):
    """``_webhook_payload`` keeps ``None`` when neither source has a price."""
    event = {
        "listing_id": listings[0]["id"],
        "kind": "ending_soon",
        "new_cents": None,
        "prev_cents": None,
    }

    payload = _webhook_payload(event=event, listing=None, timestamp=now_iso)
    assert set(payload) == WEBHOOK_KEYS
    assert payload["current_price"] is None

    priced = _webhook_payload(event=event, listing={"title": "T", "price_cents": 2750}, timestamp=now_iso)
    assert priced["current_price"] == 27.5
