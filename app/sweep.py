"""Bidwatch sweep worker: due-listing cadence + pluggable fetchers.

The worker walks *due* listings (last swept at least the workspace tier's
``sweep_interval_seconds`` ago), fetches fresh state through a pluggable
fetcher, records one ``snapshot`` row per swept listing, and raises ``event``
rows for price drops, ending-soon windows, and status changes (ended/relaunched).

Fetchers are chosen by ``BIDWATCH_FETCH_MODE``:

- ``seeded`` — deterministic fake driven by ``BIDWATCH_FETCH_SEED`` (default
  ``42``). Every fetch is a pure function of (listing id, fetch index, seed) and
  the worker's clock, so tests get stable price/status/``ends_at`` values with no
  network. The per-listing script is:

  ===== ======================================================================
  index listed state returned
  ===== ======================================================================
  1     small price drift (±3%)
  2     enters the ending-soon window (``ends_at`` = clock + 1..20h, price flat)
  3     meaningful price cut (-25%..-35%) → ``price_drop`` event
  4     status change (``active`` → ``ended``, or ``ended`` → ``active``)
  5     relaunch of an ended listing, otherwise mild drift
  6+    mild seeded drift
  ===== ======================================================================

  ``fetch`` never touches the network and never returns ``None``. The clock it
  uses for ``ends_at`` is the sweep worker's (``set_clock``), so results stay
  stable under the test suite's fixed clock instead of leaking wall time.
- ``live`` — real HTTP client (``httpx``) that GETs the listing URL and parses
  a small JSON document (``price`` in whole currency units, ``status``,
  ``ends_at``); any transport/parse failure falls back to "no change".

Entry points: ``SweepWorker.run_once()`` (one pass over due listings, used by
the tests and the worker thread), ``sweep_once()`` (module-level convenience),
and ``start_sweep_thread()`` (background thread started with the app).
"""

from __future__ import annotations

import json
import logging
import random
import threading
from datetime import datetime, timedelta, timezone
from typing import Any, Protocol

import app.models as models
from app import notifier
from app.db import utc_now_iso

FetchResult = dict

#: Timestamp format shared with ``app.db`` (UTC, second precision).
ISO_FMT = "%Y-%m-%dT%H:%M:%SZ"

logger = logging.getLogger(__name__)

#: Default ending-soon window (hours) used when the configured one is bad.
DEFAULT_WINDOW_HOURS = 24.0

#: Sentinel returned by ``SweepWorker._fetch`` when the fetcher *raised*, which
#: is not the same thing as ``None`` ("no data"): the listing keeps its one
#: snapshot but is deliberately left un-stamped, so the next pass retries it.
FETCH_FAILED = object()


def iso(when: datetime) -> str:
    """Render an aware (or naive) datetime in the app's stored format."""
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return when.astimezone(timezone.utc).strftime(ISO_FMT)


class Fetcher(Protocol):
    """Pluggable listing-state fetcher interface."""

    def fetch(self, listing: Any) -> FetchResult | None:
        """Return ``{"price_cents", "status", "ends_at"}`` or ``None`` (no data)."""
        ...


class _ClosableFetcher:
    """Mixin for fetchers that own no transport, but are released like one.

    Call sites release the fetcher ``make_fetcher`` handed them without knowing
    which mode it is (``try``/``finally`` + ``close()``, or a ``with`` block), so
    the offline fetchers carry the same lifecycle surface as
    :class:`LiveFetcher` while having nothing to release.
    """

    def close(self) -> None:
        """No-op: this fetcher owns no transport to release."""

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
        return False


class NoopFetcher(_ClosableFetcher):
    """Fetcher that always reports "no data" (listing left unchanged).

    The worker still records a snapshot of the listing's current state and
    still evaluates the ending-soon window against ``listing["ends_at"]``.
    """

    def fetch(self, listing):
        return None


# ---------------------------------------------------------------- seeded


class SeededFetcher(_ClosableFetcher):
    """Deterministic fake fetcher: pure function of (listing id, index, seed).

    The per-listing fetch counter lives on the instance, so the scripted
    sequence continues across successive ``run_once()`` calls. ``clock`` is the
    "now" used to place ``ends_at`` inside the ending-soon window; the sweep
    worker injects its own clock through ``set_clock`` so seeded runs are
    reproducible under a fixed test clock.
    """

    def __init__(self, seed: int = 42, *, clock: Any = None):
        self.seed = int(seed)
        self.clock = clock
        self._counts: dict[int, int] = {}
        self._lock = threading.Lock()

    # -- clock -------------------------------------------------------

    def set_clock(self, clock: Any) -> None:
        """Set the clock used for ``ends_at`` (datetime or callable → datetime)."""
        self.clock = clock

    def _now(self) -> datetime:
        clock = self.clock
        value = clock() if callable(clock) else clock
        if value is None:
            value = datetime.now(timezone.utc)
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value

    # -- fetch -------------------------------------------------------

    def _next_index(self, listing_id: int) -> int:
        with self._lock:
            idx = self._counts.get(listing_id, 0) + 1
            self._counts[listing_id] = idx
        return idx

    def fetch(self, listing) -> FetchResult:
        listing_id = int(listing["id"])
        idx = self._next_index(listing_id)
        rng = random.Random(f"{self.seed}:{listing_id}:{idx}")

        price = int(listing["price_cents"] or 0)
        status = listing["status"] or "active"
        ends_at = listing["ends_at"]

        if idx == 1:
            # Small price drift, direction seeded. Price and status are
            # otherwise untouched; a drift downwards becomes a price_drop event.
            drifted = int(round(price * (1 + rng.uniform(-0.03, 0.03))))
            return {"price_cents": drifted, "status": status, "ends_at": ends_at}

        if idx == 2 and status != "ended":
            # Enter the ending-soon window: price flat, end time soon. The
            # offset comes from the injected clock, never from wall time.
            soon = self._now() + timedelta(hours=rng.uniform(1, 20))
            return {"price_cents": price, "status": status, "ends_at": iso(soon)}

        if idx == 3 and price > 0:
            # Meaningful price drop on a live listing.
            return {
                "price_cents": int(round(price * rng.uniform(0.65, 0.75))),
                "status": status,
                "ends_at": ends_at,
            }

        if idx == 4:
            # Status change: end a live listing, or relaunch an ended one.
            if status == "ended":
                return {
                    "price_cents": int(round(price * 0.9)),
                    "status": "active",
                    "ends_at": iso(self._now() + timedelta(hours=6)),
                }
            return {"price_cents": price, "status": "ended", "ends_at": ends_at}

        if idx == 5 and status == "ended":
            # Seller relaunches the listing.
            return {
                "price_cents": int(round(price * 0.9)),
                "status": "active",
                "ends_at": iso(self._now() + timedelta(hours=6)),
            }

        # Beyond the scripted sequence: mild seeded drift.
        drifted = int(round(price * (1 + rng.uniform(-0.02, 0.02))))
        return {"price_cents": drifted, "status": status, "ends_at": ends_at}


# ---------------------------------------------------------------- live


def _coerce_price_cents(data: dict) -> int | None:
    """Coerce a live JSON payload's price to cents; ``None`` when unusable.

    ``price_cents`` (already cents) wins over ``price`` (whole currency units),
    which is scaled by 100. ``None`` and ``bool`` are rejected outright —
    ``True`` is not a price — as is anything ``int``/``float`` cannot parse
    (``"abc"``), so a garbage field fails like malformed JSON instead of
    raising. Non-finite values (``Infinity``/``-Infinity``, which JSON's
    non-standard literals and the valid number ``1e400`` both decode to) are
    unusable and yield ``None`` too: ``int(inf)``/``round(inf)`` raise
    ``OverflowError``, so that is caught alongside the type/value failures.
    """
    if "price_cents" in data:
        raw = data["price_cents"]
        if raw is None or isinstance(raw, bool):
            return None
        try:
            return int(raw)
        except (TypeError, ValueError, OverflowError):
            return None
    if "price" not in data:
        return None
    raw = data["price"]
    if raw is None or isinstance(raw, bool):
        return None
    try:
        return int(round(float(raw) * 100))
    except (TypeError, ValueError, OverflowError):
        return None


class LiveFetcher:
    """Real HTTP fetcher using httpx.

    GETs the listing URL; expects a tiny JSON document:
    ``{"price": <whole units>, "status": "active"|"ended", "ends_at": iso}``.
    ``price`` may also be given as ``price_cents``. Transport or parse failures
    yield ``None`` (listing left unchanged) rather than raising — and so does a
    decoded payload that is not a JSON object or carries neither price field,
    so a bad upstream body can never fabricate a price or 500 the request.

    Lifecycle: ``close()`` releases only the client this fetcher created
    itself — a caller-injected client belongs to the caller and is never
    closed — and the fetcher also works as a context manager.
    """

    def __init__(self, client=None, timeout: float = 10.0):
        self.timeout = timeout
        self._client = client
        self._owns_client = client is None

    def close(self) -> None:
        """Release the lazily created HTTP client, if this fetcher owns it.

        Idempotent: the client is taken off the instance first, so a second
        call (or a call after nothing was ever fetched) is a no-op. An
        injected client is the caller's transport and is deliberately left
        open. A later ``fetch()`` may lazily build a fresh owned client.
        """
        client, self._client = self._client, None
        if client is not None and self._owns_client:
            client.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
        return False

    def fetch(self, listing) -> FetchResult | None:
        client = self._client
        if client is None:
            import httpx

            client = self._client = httpx.Client(timeout=self.timeout)
        try:
            resp = client.get(listing["url"])
            resp.raise_for_status()
            data = json.loads(resp.text)
        except Exception:
            return None
        if not isinstance(data, dict):
            # A list/string/number/null body is not a listing document.
            return None
        price_cents = _coerce_price_cents(data)
        if price_cents is None:
            # No usable price ("{}", ``null``/``bool``, non-numeric): no data,
            # rather than a fabricated 0 that would fire a bogus price drop.
            return None
        return {
            "price_cents": price_cents,
            "status": str(data.get("status", listing["status"])),
            "ends_at": data.get("ends_at", listing["ends_at"]),
        }


def make_fetcher(mode: str, seed: int = 42, *, clock: Any = None) -> Fetcher:
    mode = (mode or "seeded").lower()
    if mode == "seeded":
        return SeededFetcher(seed=seed, clock=clock)
    if mode == "live":
        return LiveFetcher()
    raise ValueError(f"unknown fetch mode {mode!r} (expected 'seeded' or 'live')")


# ---------------------------------------------------------------- worker


def parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (ValueError, TypeError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _field(row, name, default=None):
    """Read *name* from a sqlite3.Row/dict, tolerating missing columns."""
    try:
        value = row[name]
    except (IndexError, KeyError, TypeError):
        return default
    return default if value is None and default is not None else value


# Invoked once per newly persisted alert row by the sweep alert-creation path.
def _notify_new_alert(alert) -> None:
    """Best-effort webhook for one newly created alert.

    ``app.notifier.send_alert_webhook`` already logs and swallows every
    delivery failure, so a missing or unreachable webhook never disturbs the
    sweep; the call is made exactly once per alert row the pass persists, and
    the notifier itself no-ops when no webhook URL is configured.
    """
    try:
        notifier.send_alert_webhook(alert)
    except Exception:  # pragma: no cover — notifier swallows; belt and braces
        pass


class _RowFetcherAdapter:
    """Adapt an ``app.fetchers`` marketplace fetcher to the sweep contract.

    ``app.fetchers`` answers one call with *every* listing row for a watch in
    the canonical marketplace shape (``id``/``title``/``url``/``price``/
    ``ends_at``, price in whole currency units), while :class:`SweepWorker`
    asks for one listing at a time and expects ``{"price_cents", "status",
    "ends_at"}`` (or ``None`` for "no fresh data").  The adapter refreshes the
    row set once per pass (``begin_pass``) and serves each listing from it.

    A fetcher that already speaks the per-listing interface is passed straight
    through, so the worker keeps working with either kind.
    """

    def __init__(self, fetcher):
        self.fetcher = fetcher
        self._clock = None
        self._rows: dict | None = None
        self._per_listing = False

    def __repr__(self) -> str:  # pragma: no cover — debug aid
        return f"<_RowFetcherAdapter {self.fetcher!r}>"

    # -- worker hooks ------------------------------------------------

    def set_clock(self, clock) -> None:
        """Share the worker's clock, forwarding it to the fetcher if it wants it."""
        self._clock = clock
        setter = getattr(self.fetcher, "set_clock", None)
        if callable(setter):
            setter(clock)

    def begin_pass(self) -> None:
        """Drop cached rows so the next ``fetch`` re-reads the marketplace."""
        self._rows = None

    def _now(self) -> datetime:
        clock = self._clock
        value = clock() if callable(clock) else clock
        if value is None:
            value = datetime.now(timezone.utc)
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value

    # -- fetch -------------------------------------------------------

    def fetch(self, listing) -> FetchResult | None:
        if self._rows is not None:
            # Rows already refreshed this pass: serve the listing from cache.
            row = self._rows.get(listing["id"])
            return None if row is None else self._listing_result(row, listing)
        if self._per_listing:
            rows = self.fetcher.fetch(listing)
            return rows if isinstance(rows, dict) else None
        rows = self.fetcher.fetch(listing)
        if rows is None:
            return None
        if isinstance(rows, dict):
            # Already a per-listing result: the fetcher speaks our contract.
            self._per_listing = True
            return rows
        self._rows = {}
        for row in rows:
            if not isinstance(row, dict):
                continue
            key = row.get("id")
            if key is None:
                continue
            self._rows[key] = row
            try:
                self._rows[int(key)] = row
            except (TypeError, ValueError):
                pass
        row = self._rows.get(listing["id"])
        return None if row is None else self._listing_result(row, listing)

    def _listing_result(self, row, listing) -> FetchResult:
        """Map one canonical marketplace row onto the per-listing result shape.

        The marketplace row carries no ``status``, so the listing's own status
        is kept (the worker then derives ``ending_soon`` from ``ends_at``);
        a fetcher that does supply ``status`` overrides it.
        """
        old_ends = _field(listing, "ends_at")
        price = row.get("price")
        if price is None:
            price_cents = int(_field(listing, "price_cents", 0) or 0)
        else:
            price_cents = int(round(float(price) * 100))
        status = row.get("status") or _field(listing, "status", "active") or "active"
        return {
            "price_cents": price_cents,
            "status": status,
            "ends_at": row.get("ends_at") or old_ends,
        }


class SweepWorker:
    """One sweep pass: due listings → fetch → snapshot → events."""

    def __init__(self, conn, fetcher: Fetcher, config: dict, *, now: datetime | None = None):
        self.conn = conn
        self.fetcher = fetcher
        self.config = config
        self._now = now
        raw = config.get("ENDING_SOON_WINDOW_HOURS", 24)
        if raw is None:
            raw = 24
        try:
            window = float(raw)
        except (TypeError, ValueError):  # pragma: no cover — defensive
            self.window_hours = DEFAULT_WINDOW_HOURS
        else:
            if window <= 0:
                # A non-positive window would silently disable every
                # ``ending_soon`` event (the check is ``0 <= left <= window``),
                # so fall back to the default and say so once.
                logger.warning(
                    "ENDING_SOON_WINDOW_HOURS=%r is not positive; using %s hours",
                    raw,
                    DEFAULT_WINDOW_HOURS,
                )
                window = DEFAULT_WINDOW_HOURS
            self.window_hours = window

    # -- helpers -----------------------------------------------------

    def _now_dt(self) -> datetime:
        if self._now is not None:
            value = self._now
            return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
        return datetime.now(timezone.utc)

    def _sync_fetcher_clock(self) -> None:
        """Let a deterministic fetcher share the worker's clock (no wall time).

        Also opens a fresh pass on fetchers that batch their reads (the
        marketplace-row adapter caches one row set per pass).
        """
        setter = getattr(self.fetcher, "set_clock", None)
        if callable(setter):
            setter(self._now_dt)
        starter = getattr(self.fetcher, "begin_pass", None)
        if callable(starter):
            starter()

    def run_once(self) -> int:
        """Run one pass; return the number of listings stamped as swept.

        A listing whose fetcher raises is logged once, still gets its
        known-state snapshot, and is *not* stamped — so the next pass (or a
        manual ``POST /sweeps``) picks it up again instead of waiting out the
        cadence.
        """
        ws = models.get_workspace(self.conn)
        if ws is None:
            return 0
        self._sync_fetcher_clock()

        now_dt = self._now_dt()
        now_iso = iso(now_dt)
        workspace_id = ws["id"]
        cadence = ws["sweep_interval_seconds"] or self.config.get(
            "SWEEP_INTERVAL_SECONDS", 3600
        )

        due = models.due_listings(self.conn, workspace_id, cadence, now=now_dt)
        swept_ids: list[int] = []
        for listing in due:
            result = self._fetch(listing)
            failed = result is FETCH_FAILED
            self._record(
                ws,
                listing,
                None if failed else result,
                now_dt=now_dt,
                now_iso=now_iso,
            )
            if not failed:
                swept_ids.append(listing["id"])

        if swept_ids:
            # Stamp with the worker's clock, not wall time, so the cadence
            # calculation stays consistent with ``due_listings(now=...)``.
            models.mark_swept(self.conn, swept_ids, when=now_iso)
        self.conn.commit()
        return len(swept_ids)

    def _fetch(self, listing) -> FetchResult | object:
        """Fetch fresh state for *listing*.

        Returns the fetcher's result, ``None`` when the fetcher had no data, or
        :data:`FETCH_FAILED` when it raised. One bad listing must never kill a
        pass, so the exception is logged (once, naming the listing and the
        error) and swallowed here.
        """
        try:
            result = self.fetcher.fetch(listing)
        except Exception as exc:
            logger.warning(
                "sweep fetch failed for listing %s: %s", listing["id"], exc
            )
            return FETCH_FAILED
        if not result:
            return None
        return result

    # -- record ------------------------------------------------------

    def _record(
        self,
        ws,
        listing,
        result: FetchResult | None,
        *,
        now_dt: datetime,
        now_iso: str,
    ) -> None:
        workspace_id = ws["id"]
        listing_id = listing["id"]

        old_price = int(_field(listing, "price_cents", 0) or 0)
        old_status = _field(listing, "status", "active") or "active"
        old_ends = _field(listing, "ends_at")

        if result is None:
            # No fresh data: still snapshot the known state (one snapshot per
            # swept listing) and leave the listing row untouched.
            new_price, new_status, new_ends = old_price, old_status, old_ends
        else:
            raw_price = result.get("price_cents")
            new_price = old_price if raw_price is None else int(raw_price)
            new_status = result.get("status") or old_status
            new_ends = result.get("ends_at") or old_ends

        changed = (
            new_price != old_price
            or new_status != old_status
            or (new_ends or "") != (old_ends or "")
        )
        if changed:
            models.update_listing(
                self.conn,
                listing_id,
                price_cents=new_price,
                status=new_status,
                ends_at=new_ends,
            )

        models.insert_snapshot(
            self.conn,
            workspace_id=workspace_id,
            listing_id=listing_id,
            price_cents=new_price,
            status=new_status,
            taken_at=now_iso,
        )

        # -- events ----------------------------------------------------
        if new_price < old_price:
            models.insert_event(
                self.conn,
                workspace_id=workspace_id,
                listing_id=listing_id,
                kind="price_drop",
                message=(
                    f"Price dropped from ${old_price / 100:.2f}"
                    f" to ${new_price / 100:.2f}"
                ),
                prev_cents=old_price,
                new_cents=new_price,
                created_at=now_iso,
            )

        if new_status != old_status:
            if new_status == "ended":
                message = f"Listing ended (was {old_status})"
            elif old_status == "ended":
                message = f"Listing relaunched (was ended, now {new_status})"
            else:
                message = f"Status changed from {old_status} to {new_status}"
            models.insert_event(
                self.conn,
                workspace_id=workspace_id,
                listing_id=listing_id,
                kind="status_change",
                message=message,
                prev_cents=old_price,
                new_cents=new_price,
                created_at=now_iso,
            )

        if new_status != "ended":
            ends_dt = parse_iso(new_ends)
            if ends_dt is not None:
                hours_left = (ends_dt - now_dt).total_seconds() / 3600.0
                window_start = iso(ends_dt - timedelta(hours=self.window_hours))
                already = self.conn.execute(
                    "SELECT 1 FROM event WHERE listing_id = ? AND kind = 'ending_soon'"
                    " AND created_at >= ? LIMIT 1",
                    (listing_id, window_start),
                ).fetchone()
                if 0 <= hours_left <= self.window_hours and already is None:
                    models.insert_event(
                        self.conn,
                        workspace_id=workspace_id,
                        listing_id=listing_id,
                        kind="ending_soon",
                        message=f"Ending soon — {hours_left:.1f}h left",
                        created_at=now_iso,
                    )


def sweep_once(conn, fetcher: Fetcher, config: dict, *, now: datetime | None = None) -> int:
    """Run a single sweep pass over due listings."""
    worker = SweepWorker(conn, fetcher, config, now=now)
    return worker.run_once()


# ---------------------------------------------------------------- thread


def _app_config(app: Any) -> dict:
    """The resolved ``BIDWATCH`` config dict for *app*.

    ``create_app`` stores the resolved config on ``app.config["BIDWATCH"]`` and
    mirrors every key onto the app object; the sweep thread reads that mapping
    (never Flask's own ``app.config``) so it uses the same
    ``BIDWATCH_FETCH_MODE`` / ``BIDWATCH_SWEEP_INTERVAL_SECONDS`` values as the
    request handlers. A bare mapping (e.g. a stub app in tests) is tolerated.
    """
    mapping = getattr(app, "config", None)
    if mapping is not None and hasattr(mapping, "get"):
        resolved = mapping.get("BIDWATCH")
        if resolved:
            return dict(resolved)
        # No ``BIDWATCH`` mapping: fall back to a plain dict-like config.
        return {key: mapping.get(key) for key in mapping}
    return {}


def _app_clock(app: Any):
    """The app's injected clock callable (``app.now_fn``), or ``None``.

    The background worker passes this into the seeded fetcher so its
    ``ends_at`` values follow the same pinned clock the request handlers and
    the alert meter use (no wall-time leak); without a seam the worker falls
    back to the wall clock.
    """
    for name in ("now_fn", "clock", "clock_now_fn"):
        fn = getattr(app, name, None)
        if callable(fn):
            return fn
    mapping = getattr(app, "config", None)
    if mapping is not None and hasattr(mapping, "get"):
        resolved = mapping.get("BIDWATCH") or {}
        fn = resolved.get("NOW") if hasattr(resolved, "get") else None
        if callable(fn):
            return fn
    return None


class SweepThread:
    """Background sweep loop started with the app (``BIDWATCH_SWEEP_AUTOSTART``).

    One pass sweeps due listings and then delivers the events the pass raised
    (webhook + local outbox, metered against the monthly quota), so the
    background worker behaves exactly like the manual ``POST /sweeps`` +
    ``POST /alerts/deliver`` actions. The thread is a daemon and is *never*
    started by ``create_app`` unless ``BIDWATCH_SWEEP_AUTOSTART`` is true — the
    test suite drives ``SweepWorker.run_once()`` instead.
    """

    #: Longest idle wait before re-checking for a stop request (safety cap).
    MAX_TICK_SECONDS = 300

    def __init__(self, app):
        self.app = app
        self.stop_event = threading.Event()
        self.thread: threading.Thread | None = None

    @property
    def interval(self) -> int:
        config = _app_config(self.app)
        return int(config.get("SWEEP_INTERVAL_SECONDS", 3600) or 3600)

    def start(self):
        self.thread = threading.Thread(target=self._run, name="bidwatch-sweep", daemon=True)
        self.thread.start()
        return self

    def stop(self):
        self.stop_event.set()

    def is_running(self) -> bool:
        return self.thread is not None and self.thread.is_alive()

    def run_pass(self) -> int:
        """One full background pass: sweep due listings, then deliver alerts.

        Returns the number of listings swept. Runs inside an app context on the
        app's shared SQLite connection; the fetcher's clock follows the app's
        clock seam so a pinned clock stays deterministic in tests. Alert
        delivery is best-effort — a delivery failure must not stop sweeping.
        """
        from app.alerts import deliver_pending
        from app.fetchers import get_fetcher

        with self.app.app_context():
            conn = self.app.db_conn
            config = _app_config(self.app)
            # ``app.fetchers.get_fetcher`` resolves the mode (seeded|live) plus
            # the marketplace URL/API key/timeout from the same resolved config
            # the request handlers use. It answers with canonical marketplace
            # rows, so it is wrapped in the per-listing adapter below.
            fetcher = _RowFetcherAdapter(get_fetcher(config))
            clock = _app_clock(self.app)
            if clock is not None and callable(getattr(fetcher, "set_clock", None)):
                fetcher.set_clock(clock)
            swept = sweep_once(conn, fetcher, config)
            conn.commit()
            try:
                deliver_pending(conn, config, now=_app_clock(self.app))
            except Exception:  # pragma: no cover — delivery must not kill the loop
                self.app.logger.exception("alert delivery failed")
            return swept

    def _run(self):
        interval = self.interval
        tick = min(interval, self.MAX_TICK_SECONDS)
        while not self.stop_event.wait(tick):
            try:
                self.run_pass()
            except Exception:  # pragma: no cover — worker must not kill the app
                self.app.logger.exception("sweep pass failed")


def start_sweep_thread(app) -> SweepThread:
    """Start (and return) the daemon sweep thread for *app*."""
    worker = SweepThread(app)
    worker.start()
    return worker
