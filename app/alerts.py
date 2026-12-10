"""Bidwatch alerts: event → alert delivery + quota metering.

Delivery pipeline (per sweep pass, called by the worker):

1. Collect ``event`` rows newer than the workspace's last delivered alert
   (watermark), oldest first.
2. For each event, deliver an alert to the configured channels:
   - **webhook** — ``BIDWATCH_ALERT_WEBHOOK_URL`` via the pluggable transport
     (``RecordingTransport`` in tests, ``httpx`` in production). The POST body
     carries *only* the watch-alert fields ``watch_id``, ``title``,
     ``current_price``, ``threshold`` and ``timestamp`` (prices are numbers,
     the timestamp is ISO-8601 UTC); the outbox/event fields stay local to the
     outbox instead of being merged into the POST. It uses
     ``BIDWATCH_ALERT_WEBHOOK_TIMEOUT`` seconds and is retried **once** on a 5xx
     response; an unset URL or a failing webhook is logged and skipped;
   - **local outbox** — every delivered alert is appended to the ``outbox``
     table (the local outbox is the always-on channel) and keeps the original
     event payload.
3. Meter against the monthly quota (``BIDWATCH_ALERT_QUOTA_MONTHLY`` per
   workspace per month): alerts within quota are free; alerts beyond quota are
   *metered* at ``BIDWATCH_ALERT_UNIT_PRICE`` ($0.005 modeled charge each) and
   counted in the ``usage`` table. The alert is still delivered — usage-based
   metering ties price to actual usage instead of dropping noisy months — but
   the delivered/metered split is recorded so an over-quota month is visible.
   Set ``BIDWATCH_OVER_QUOTA = suppress|meter`` (default ``meter``) to choose.

The delivered-alert count per workspace per period is the metering unit: one
alert per event (channels don't multiply the count).
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta, timezone
from enum import Enum

from app.db import current_period
from app.models import delivered_alerts_in_period

logger = logging.getLogger(__name__)

#: Webhook POST timeout used when the config does not name one (seconds). The
#: resolved config always carries ``ALERT_WEBHOOK_TIMEOUT`` (default ``5``); this
#: is the fallback for direct ``make_transport`` callers.
DEFAULT_WEBHOOK_TIMEOUT = 5.0

#: Two attempts = the initial POST plus one retry. The retry only fires on a
#: 5xx response (a transient server error); 4xx/success return immediately.
MAX_WEBHOOK_ATTEMPTS = 2

#: Alert kinds the delivery pipeline understands. The values are the stored
#: ``event.kind`` / API ``type`` strings, so an enum member compares equal to
#: the plain string.
class AlertType(str, Enum):
    PRICE_DROP = "price_drop"
    ENDING_SOON = "ending_soon"
    STATUS_CHANGE = "status_change"


#: Default lead time for the ending-soon trigger (minutes). The resolved config
#: always carries ``ENDING_SOON_MINUTES`` (default ``60``); this is the fallback
#: for direct :func:`should_fire_ending_soon` callers.
DEFAULT_ENDING_SOON_MINUTES = 60


def should_fire_ending_soon(ends_at, now: datetime, lead_minutes: float) -> bool:
    """True when an ending-soon alert is due for *ends_at*.

    Pure predicate (no I/O, no clock of its own):

    - ``ends_at`` of ``None``/empty/unparseable → ``False`` (nothing to watch);
    - the timestamp is parsed as ISO-8601 UTC (a trailing ``Z`` and a naive
      value are both read as UTC);
    - fires only when ``ends_at`` is *strictly* in the future and within the
      lead window: ``now < ends_at <= now + lead_minutes`` — the upper boundary
      is inclusive.
    """
    ends_dt = _parse_iso_utc(ends_at)
    if ends_dt is None:
        return False
    now_dt = _as_utc(now)
    if ends_dt <= now_dt:
        return False
    try:
        lead = timedelta(minutes=float(lead_minutes))
    except (TypeError, ValueError):  # pragma: no cover — defensive
        return False
    return ends_dt <= now_dt + lead


def _parse_iso_utc(value) -> datetime | None:
    """Parse an ISO-8601 timestamp into an aware UTC datetime (or ``None``)."""
    if value is None or isinstance(value, datetime):
        return _as_utc(value) if isinstance(value, datetime) else None
    text = str(value).strip()
    if not text:
        return None
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        return _as_utc(datetime.fromisoformat(text))
    except (TypeError, ValueError):
        return None


def _as_utc(value: datetime) -> datetime:
    """Read a naive datetime as UTC and normalize aware ones to UTC."""
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


# ---------------------------------------------------------------- transports


def _http_post(url: str, *, json: dict, timeout: float):
    """POST *json* to *url* with the project's HTTP client; return the status code.

    This module-level function is the single overridable HTTP seam: the
    production transport calls it for every webhook POST, and tests monkeypatch
    ``app.alerts._http_post`` to observe the URL/body/timeout (or to simulate a
    status code) without touching the network. It is called with the configured
    timeout on every attempt.
    """
    import httpx

    response = httpx.post(url, json=json, timeout=timeout)
    return response.status_code


class RecordingTransport:
    """Test transport: records every POST body, always succeeds."""

    name = "recording"

    def __init__(self):
        self.sent: list[dict] = []

    def post(self, url: str, payload: dict) -> bool:
        self.sent.append({"url": url, "payload": payload})
        return True


class HttpxTransport:
    """Production transport: real webhook POST via httpx.

    ``post`` returns the HTTP status code (an ``int``) so the deliverer can tell
    a retryable 5xx from a terminal 4xx. Test doubles may keep returning a plain
    ``bool``; :func:`webhook_outcome` normalizes both.
    """

    name = "httpx"

    def __init__(self, client=None, timeout: float = DEFAULT_WEBHOOK_TIMEOUT):
        self.timeout = timeout
        self._client = client

    def post(self, url: str, payload: dict):
        client = self._client
        if client is None:
            # The overridable module seam does the real POST.
            return _http_post(url, json=payload, timeout=self.timeout)
        resp = client.post(url, json=payload, timeout=self.timeout)
        return resp.status_code


def make_transport(url: str, *, timeout: float = DEFAULT_WEBHOOK_TIMEOUT):
    """Pick a transport for *url*: recording when the URL is empty (no webhook
    configured — outbox-only), httpx otherwise.

    *timeout* is the webhook POST timeout in seconds and is applied to the
    production ``HttpxTransport`` (the recording transport ignores it).
    """
    return RecordingTransport() if not url else HttpxTransport(timeout=timeout)


def webhook_outcome(result) -> tuple[bool, bool]:
    """Normalize a transport result into ``(ok, retryable)``.

    ``HttpxTransport`` reports an HTTP status code (``int``): ``< 400`` is a
    success, ``5xx`` is a retryable server error, anything else is a terminal
    failure. A boolean transport double reports ``True``/``False`` directly
    (never retryable). Unknown values are treated as a plain failure.
    """
    if isinstance(result, bool):
        return result, False
    if isinstance(result, int):
        return result < 400, 500 <= result < 600
    if hasattr(result, "status_code"):  # pragma: no cover - duck-typed responses
        code = int(result.status_code)
        return code < 400, 500 <= code < 600
    return bool(result), False


def webhook_error(result) -> str:
    """A human-readable error for a failed :func:`webhook_outcome` result.

    A plain ``bool`` (a test double replying ``False``) is reported as a generic
    failure; ``bool`` is an ``int`` subclass, so it must be checked *before* the
    int branch or a ``False`` would render as "HTTP False".
    """
    if isinstance(result, bool):
        return "webhook transport returned failure"
    if isinstance(result, int):
        return f"webhook transport returned HTTP {result}"
    return "webhook transport returned failure"


# ---------------------------------------------------------------- deliverer


class AlertDeliverer:
    """Deliver events → alerts with webhook + outbox + monthly quota metering.

    Channels are best-effort and independent:

    - the **webhook** sink (``BIDWATCH_ALERT_WEBHOOK_URL``) is optional: when the
      URL is unset nothing is posted, and when a POST fails the error is logged
      and recorded on the outbox row but never drops the alert;
    - the **local outbox** is the always-on channel: every delivered alert is
      appended to the ``outbox`` table with the event payload.
    """

    def __init__(self, conn, config: dict, *, transport=None, now: datetime | None = None):
        self.conn = conn
        self.config = config
        self.webhook_timeout = _coerce_timeout(
            config.get("ALERT_WEBHOOK_TIMEOUT", DEFAULT_WEBHOOK_TIMEOUT)
        )
        self.transport = transport if transport is not None else make_transport(
            config.get("ALERT_WEBHOOK_URL", ""), timeout=self.webhook_timeout
        )
        self._now = now
        self.over_quota_mode = str(
            config.get("OVER_QUOTA", "meter")
        ).lower()

    # -- helpers -----------------------------------------------------

    def _now_dt(self) -> datetime:
        """The deliverer's clock: a passed datetime *or* the app clock seam.

        ``now`` may be a zero-argument callable returning a ``datetime`` (the
        ``app.now_fn`` seam the sweep worker shares), so the quota period, the
        watermark and every stamped row come from one "now". Naive values are
        read as UTC.
        """
        value = self._now() if callable(self._now) else self._now
        if value is None:
            return datetime.now(timezone.utc)
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)

    def period(self) -> str:
        return current_period(self._now_dt())

    def delivered_count(self, workspace_id: int) -> int:
        """Delivered alerts for *workspace_id* in the current metering period."""
        return delivered_alerts_in_period(self.conn, workspace_id, self.period())

    def watermark(self, workspace_id: int) -> str | None:
        row = self.conn.execute(
            "SELECT MAX(created_at) AS w FROM alert WHERE workspace_id = ?",
            (workspace_id,),
        ).fetchone()
        return row["w"] if row and row["w"] is not None else None

    def pending_events(self, workspace_id: int) -> list:
        watermark = self.watermark(workspace_id)
        sql = (
            "SELECT * FROM event WHERE workspace_id = ?"
            + (" AND created_at > ?" if watermark else "")
        )
        params: list = [workspace_id] + ([watermark] if watermark else [])
        sql += " ORDER BY created_at ASC, id ASC"
        return self.conn.execute(sql, params).fetchall()

    # -- webhook ------------------------------------------------------

    def _post_webhook(self, url: str, payload: dict) -> str | None:
        """POST *payload* to *url*; return an error string, or ``None`` on success.

        Best effort: a dead host (exception) is caught, logged and reported so
        the caller can still record the alert in the outbox. A **5xx** response
        is retried **once** (the initial attempt plus a single retry); any other
        failure (4xx, boolean-false double) is terminal. Nothing here ever
        raises out of the delivery loop.
        """
        attempt = 0
        while True:
            attempt += 1
            try:
                result = self.transport.post(url, payload)
            except Exception as exc:  # a dead host is terminal, not retried
                message = f"webhook transport error: {exc}"
                logger.warning("alert webhook delivery failed (%s): %s", url, message)
                return message

            ok, retryable = webhook_outcome(result)
            if ok:
                return None
            if retryable and attempt < MAX_WEBHOOK_ATTEMPTS:
                logger.warning(
                    "alert webhook returned %s; retrying (%d/%d)",
                    result,
                    attempt + 1,
                    MAX_WEBHOOK_ATTEMPTS,
                )
                continue
            message = webhook_error(result)
            logger.warning("alert webhook delivery failed (%s): %s", url, message)
            return message

    # -- main ---------------------------------------------------------

    def deliver_pending(self) -> dict:
        """Deliver all pending events; return a delivery summary."""
        ws_row = self.conn.execute(
            "SELECT * FROM workspace ORDER BY id LIMIT 1"
        ).fetchone()
        if ws_row is None:
            return {"events": 0, "delivered": 0, "metered": 0, "suppressed": 0}
        workspace_id = ws_row["id"]
        events = self.pending_events(workspace_id)
        quota = self.config.get("ALERT_QUOTA_MONTHLY", 1000)
        unit_price = self.config.get("ALERT_UNIT_PRICE", 0.005)
        period = self.period()

        summary = {"events": len(events), "delivered": 0, "metered": 0, "suppressed": 0}
        now_iso = self._now_dt().strftime("%Y-%m-%dT%H:%M:%SZ")
        listing_of = {
            r["id"]: dict(r)
            for r in self.conn.execute("SELECT id, title FROM listing").fetchall()
        }

        for event in events:
            delivered_count = self.conn.execute(
                "SELECT COUNT(*) AS n FROM alert WHERE workspace_id = ? AND period = ?"
                " AND delivered = 1",
                (workspace_id, period),
            ).fetchone()["n"]
            within_quota = delivered_count < quota
            metered = not within_quota
            if metered and self.over_quota_mode == "suppress":
                # Over quota in suppress mode: record but do not deliver.
                alert_id = _insert_alert(
                    self.conn,
                    workspace_id=workspace_id,
                    event_id=event["id"],
                    period=period,
                    channel="outbox",
                    delivered=False,
                    metered=False,
                    created_at=now_iso,
                )
                summary["suppressed"] += 1
                continue

            if not within_quota:
                charge_cents = _cents_from_price(unit_price)
                _bump_usage(self.conn, workspace_id, period, charge_cents)
                summary["metered"] += 1

            if within_quota:
                summary["delivered"] += 1

            alert_id = _insert_alert(
                self.conn,
                workspace_id=workspace_id,
                event_id=event["id"],
                period=period,
                channel="webhook+outbox",
                delivered=True,
                metered=metered,
                created_at=now_iso,
            )

            payload = {
                "alert_id": alert_id,
                "event_id": event["id"],
                "kind": event["kind"],
                "message": event["message"],
                "listing_id": event["listing_id"],
                "listing_title": listing_of.get(event["listing_id"], {}).get("title", ""),
                "workspace_id": workspace_id,
                "period": period,
                "metered": metered,
                "created_at": now_iso,
            }

            # Webhook channel (best effort; failure still lands in outbox).
            webhook_url = self.config.get("ALERT_WEBHOOK_URL", "")
            if webhook_url:
                webhook_payload = _webhook_payload(
                    event=event,
                    listing=listing_of.get(event["listing_id"]),
                    timestamp=now_iso,
                )
                error = self._post_webhook(webhook_url, webhook_payload)

            # Local outbox channel — every delivered alert lands here.
            _insert_outbox(
                self.conn,
                workspace_id=workspace_id,
                alert_id=alert_id,
                event_id=event["id"],
                channel="outbox",
                payload=json.dumps(payload),
                status="sent" if error is None else "error",
                error=error,
                created_at=now_iso,
            )

        self.conn.commit()
        return summary


def _coerce_timeout(value) -> float:
    """Resolve the webhook POST timeout in seconds (default :data:`DEFAULT_WEBHOOK_TIMEOUT`).

    ``BIDWATCH_ALERT_WEBHOOK_TIMEOUT`` arrives as a number (``load_config`` uses
    ``_float``); an empty/``None`` value means "unset" and falls back to the
    default, mirroring how an empty URL disables the webhook. A value that does
    not parse is also treated as unset rather than crashing delivery.
    """
    if value is None or value == "":
        return DEFAULT_WEBHOOK_TIMEOUT
    try:
        return float(value)
    except (TypeError, ValueError):
        logger.warning(
            "invalid ALERT_WEBHOOK_TIMEOUT %r; using %s seconds",
            value,
            DEFAULT_WEBHOOK_TIMEOUT,
        )
        return DEFAULT_WEBHOOK_TIMEOUT


def _cents_to_dollars(cents) -> str | None:
    """Format *cents* as ``$1,234.56`` (or ``None`` when the amount is unknown)."""
    if cents is None:
        return None
    return f"${int(cents) / 100:,.2f}"


def _cents_to_number(cents):
    """Convert *cents* to a JSON number of dollars (``None`` when unknown).

    The webhook body carries prices as numbers, not formatted strings, so this
    returns ``round(cents / 100, 2)`` (a ``float``) and preserves ``None``.
    """
    if cents is None:
        return None
    return round(int(cents) / 100, 2)


def _webhook_payload(event, listing: dict | None, timestamp: str) -> dict:
    """The watch-alert JSON body POSTed to the webhook.

    The POST body carries *exactly* the watch-alert keys — ``watch_id``,
    ``title``, ``current_price``, ``threshold`` and ``timestamp`` — describing
    one watch hitting its alert condition:

    - ``watch_id``     — the watched listing's id (the watch this alert is for);
    - ``title``        — the listing title;
    - ``current_price``— the price that tripped the alert (``new_cents`` when the
      event carries one, else the listing's latest price), in dollars, as a JSON
      number;
    - ``threshold``    — the pre-drop price the alert is measured against
      (``prev_cents``), in dollars, as a JSON number (``None`` when the event
      records none);
    - ``timestamp``    — the alert timestamp (the deliverer's clock, ISO-8601).

    The outbox/event fields stay local to the outbox row instead of leaking into
    the POSTed body.
    """
    listing = listing or {}
    current_cents = event["new_cents"] if event["new_cents"] is not None else listing.get(
        "price_cents"
    )
    return {
        "watch_id": event["listing_id"],
        "title": listing.get("title", "") or "",
        "current_price": _cents_to_number(current_cents),
        "threshold": _cents_to_number(event["prev_cents"]),
        "timestamp": timestamp,
    }


def _cents_from_price(unit_price: float) -> int:
    return int(round(unit_price * 100))


def _insert_alert(conn, *, workspace_id, event_id, period, channel, delivered, metered, created_at=None) -> int:
    cur = conn.execute(
        "INSERT INTO alert (workspace_id, event_id, period, channel, delivered, metered,"
        " created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            workspace_id,
            event_id,
            period,
            channel,
            1 if delivered else 0,
            1 if metered else 0,
            created_at or _now_utc_iso(),
        ),
    )
    return cur.lastrowid


def _insert_outbox(conn, *, workspace_id, alert_id, event_id, channel, payload, status="sent", error=None, created_at=None) -> int:
    cur = conn.execute(
        "INSERT INTO outbox (workspace_id, alert_id, event_id, channel, payload, status,"
        " error, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (workspace_id, alert_id, event_id, channel, payload, status, error, created_at or _now_utc_iso()),
    )
    return cur.lastrowid


def _bump_usage(conn, workspace_id, period, charge_cents) -> None:
    conn.execute(
        """
        INSERT INTO usage (workspace_id, period, metered_count, charge_cents)
        VALUES (?, ?, 1, ?)
        ON CONFLICT(workspace_id, period) DO UPDATE SET
            metered_count = metered_count + 1,
            charge_cents = charge_cents + ?
        """,
        (workspace_id, period, charge_cents, charge_cents),
    )


def _now_utc_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def deliver_pending(conn, config: dict, *, transport=None, now: datetime | None = None) -> dict:
    """Module-level convenience wrapper around :class:`AlertDeliverer`."""
    return AlertDeliverer(conn, config, transport=transport, now=now).deliver_pending()