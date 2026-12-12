"""Marketplace fetchers for Bidwatch: seeded fixtures + the live HTTP client.

This module isolates *where listing rows come from* from *what the rest of the
app does with them*.  Both fetchers expose one tiny interface::

    rows = fetcher.fetch(watch)

and both return a list of plain dicts in the canonical marketplace row shape::

    {"id": 1, "title": "Vintage lamp", "url": "https://market.test/l/1",
     "price": 12.5, "ends_at": "2024-01-01T00:00:00Z"}

``id`` is the marketplace's listing id, ``price`` is in whole currency units
(as the marketplace feed reports it), and ``ends_at`` is an ISO-8601 UTC
timestamp (or ``None`` when the listing has no known end).  The key set is
:data:`LISTING_FIELDS`; :func:`normalize_row` coerces a raw feed row into it
(``price_cents`` is accepted as a convenience and converted).

Fetcher modes (``BIDWATCH_FETCH_MODE``):

``seeded``
    :class:`SeededFetcher` — deterministic, offline.  Rows are a pure function
    of ``(seed, watch)``: no network, no wall-clock leak when a clock is
    injected via :meth:`SeededFetcher.set_clock`, so tests stay stable.  Rows
    handed to it (``listings=`` / a ``"listings"`` key on the watch / the
    ``SEEDED_LISTINGS`` config entry) are returned unchanged; otherwise a row
    is synthesized for the watch.
``live``
    :class:`LiveFetcher` — authenticated ``GET
    {BIDWATCH_MARKETPLACE_API_URL}/listings`` with ``Authorization: Bearer
    {BIDWATCH_MARKETPLACE_API_KEY}`` and ``BIDWATCH_FETCH_TIMEOUT`` seconds of
    patience.  Transport uses only the standard library (``urllib``), so no
    third-party dependency is added and no real server is needed to exercise
    it: tests monkeypatch :data:`urlopen` (or ``urllib.request.urlopen``).

:func:`get_fetcher(config)` is the factory the app calls with its resolved
``BIDWATCH`` config mapping.  Misconfiguration — an unknown mode, or ``live``
without a URL/API key — raises :class:`~app.config.ConfigError` at factory
(app-factory) time, while runtime transport/parse problems raise
:class:`FetchError`, which callers such as the sweep worker treat as "no fresh
data" instead of taking the app down.

``app.sweep`` keeps its own per-listing fetcher used by the sweep loop
(``price_cents``/``status``/``ends_at`` for one listing); this module is the
marketplace-row layer.
"""

from __future__ import annotations

import json
import math
import random
import urllib.error
import urllib.request
from collections.abc import Mapping
from datetime import datetime, timedelta, timezone
from typing import Any, Protocol

try:  # pragma: no cover - trivial import guard
    from app.config import (
        DEFAULT_FETCH_TIMEOUT,
        ENV_PREFIX,
        FETCH_MODES,
        ConfigError as _ConfigError,
    )
except Exception:  # pragma: no cover - config module ships with the app
    _ConfigError = None
    ENV_PREFIX = "BIDWATCH_"
    FETCH_MODES = ("seeded", "live")
    DEFAULT_FETCH_TIMEOUT = 10


class ConfigError(_ConfigError or RuntimeError):  # type: ignore[misc,valid-type]
    """Raised for an unusable fetcher configuration.

    Subclasses :class:`app.config.ConfigError`, so callers may catch either
    spelling; ``live`` mode without a marketplace URL/API key and an unknown
    ``BIDWATCH_FETCH_MODE`` both land here.
    """


class FetchError(RuntimeError):
    """A marketplace fetch failed: transport, HTTP status, or bad payload.

    Raised by :class:`LiveFetcher` and deliberately *not* fatal: the sweep
    worker catches failures per listing, so a flaky marketplace degrades to
    "no fresh data" rather than crashing the app.
    """


#: Canonical marketplace row keys, in order.
LISTING_FIELDS = ("id", "title", "url", "price", "ends_at")

#: Timestamp format shared with ``app.db`` (UTC, second precision).
ISO_FMT = "%Y-%m-%dT%H:%M:%SZ"

__all__ = [
    "ConfigError",
    "DEFAULT_FETCH_TIMEOUT",
    "FETCH_MODES",
    "FetchError",
    "Fetcher",
    "LISTING_FIELDS",
    "LiveFetcher",
    "SeededFetcher",
    "get_fetcher",
    "iso",
    "make_fetcher",
    "normalize_row",
    "urlopen",
]


# ------------------------------------------------------------------ helpers


def iso(when: datetime) -> str:
    """Render an aware (or naive) datetime in the app's stored format."""
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return when.astimezone(timezone.utc).strftime(ISO_FMT)


def _urlopen(request, timeout: float | None = None):
    """Indirection over ``urllib.request.urlopen`` (the monkeypatch seam).

    Kept as a module-level callable so tests can patch either
    ``app.fetchers.urlopen`` or ``urllib.request.urlopen``; the lookup happens
    at call time, never at import time.
    """
    import urllib.request as _urllib_request

    return _urllib_request.urlopen(request, timeout=timeout)


#: Transport used by :class:`LiveFetcher` when no client/opener is injected.
urlopen = _urlopen


def _resolved(config: Any) -> dict:
    """Best-effort normalization of *config* into a flat mapping.

    Accepts the resolved ``{"BIDWATCH": {...}}`` wrapper ``create_app`` stores,
    a plain dict of bare/prefixed keys, or ``None``.
    """
    if config is None:
        return {}
    if hasattr(config, "get"):
        nested = config.get("BIDWATCH")
        if isinstance(nested, Mapping):
            return dict(nested)
        if isinstance(config, Mapping):
            return dict(config)
        try:
            return {key: config.get(key) for key in config}
        except Exception:  # pragma: no cover - defensive
            return {}
    return {}


def _cfg(config: Any, name: str, default=None):
    """Read *name* from *config*, tolerating the ``BIDWATCH_`` prefix + case."""
    data = _resolved(config)
    if not data:
        return default
    for probe in (
        name,
        name.upper(),
        name.lower(),
        ENV_PREFIX + name,
        ENV_PREFIX + name.upper(),
        ENV_PREFIX + name.lower(),
    ):
        value = data.get(probe)
        if value is not None:
            return value
    return default


def _as_id(value):
    """Coerce a listing id to ``int`` when possible, else keep it verbatim."""
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return value


def _as_price(row: Mapping):
    """Whole-currency ``price`` for a raw row (``None`` when absent).

    ``price`` wins; ``price_cents`` is accepted and converted.  A present but
    unparseable price is a malformed payload and raises :class:`FetchError`, as
    is a price that parses to a non-finite float (``nan``/``inf``): downstream
    cent conversion cannot represent it, so it is rejected here instead.
    """
    raw = None
    if row.get("price") is not None:
        raw = row["price"]
    elif row.get("price_cents") is not None:
        try:
            cents = float(row["price_cents"])
        except (TypeError, ValueError):
            raise FetchError(
                f"listing price_cents={row.get('price_cents')!r} is not a number"
            ) from None
        if not math.isfinite(cents):
            raise FetchError(
                f"listing price_cents={row.get('price_cents')!r} is not finite"
            ) from None
        return round(cents / 100.0, 2)
    if raw is None:
        return None
    if isinstance(raw, bool):
        raise FetchError(f"listing price={raw!r} is not a number")
    try:
        value = float(raw)
    except (TypeError, ValueError):
        raise FetchError(f"listing price={raw!r} is not a number") from None
    if not math.isfinite(value):
        raise FetchError(f"listing price={raw!r} is not finite") from None
    return value


def normalize_row(row: Mapping) -> dict:
    """Map a raw marketplace row onto :data:`LISTING_FIELDS`.

    Tolerates the common aliases (``listing_id``/``name``/``listing_url``/
    ``end_time``) and ``price_cents``; anything that is not an object raises
    :class:`FetchError` (a malformed payload, not a crash).
    """
    if not isinstance(row, Mapping):
        raise FetchError(f"marketplace listing row is not an object: {row!r}")
    title = row.get("title", row.get("name"))
    url = row.get("url", row.get("listing_url"))
    ends_at = row.get("ends_at", row.get("end_time"))
    return {
        "id": _as_id(row.get("id", row.get("listing_id"))),
        "title": None if title is None else str(title),
        "url": None if url is None else str(url),
        "price": _as_price(row),
        "ends_at": None if ends_at is None else str(ends_at),
    }


def _timeout_seconds(value) -> float:
    """Validate a ``BIDWATCH_FETCH_TIMEOUT`` value into a positive float."""
    if value is None or value == "":
        return float(DEFAULT_FETCH_TIMEOUT)
    if isinstance(value, bool):
        raise ConfigError(f"{ENV_PREFIX}FETCH_TIMEOUT={value!r} is not a valid number")
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        raise ConfigError(f"{ENV_PREFIX}FETCH_TIMEOUT={value!r} is not a valid number")
    if seconds <= 0:
        raise ConfigError(f"{ENV_PREFIX}FETCH_TIMEOUT={value!r} must be positive")
    return seconds


# ------------------------------------------------------------------ protocol


class Fetcher(Protocol):
    """Pluggable marketplace fetcher interface."""

    def fetch(self, watch: Any = None) -> list[dict]:
        """Return fresh listing rows for *watch* (or raise a fetch failure)."""
        ...


# ------------------------------------------------------------------ seeded


class SeededFetcher:
    """Deterministic offline fetcher: rows are a pure function of (seed, watch).

    Row ids/titles/prices/end times are derived from a seeded RNG keyed by the
    watch, so repeated fetches are byte-for-byte identical and the test suite
    needs no network.  ``clock`` (a datetime or a callable returning one, set
    through :meth:`set_clock`) is the "now" used to place synthesized
    ``ends_at`` values; without one the wall clock is used.

    Explicit rows — the ``listings`` argument, the ``SEEDED_LISTINGS`` config
    entry, or a ``"listings"`` list on the watch — are returned **unchanged**
    (shallow-copied), which is what makes seeded mode a faithful stand-in for
    the feed the live fetcher maps.
    """

    def __init__(
        self,
        seed: int | None = None,
        *,
        clock: Any = None,
        listings: Any = None,
        config: Any = None,
    ):
        if isinstance(seed, Mapping) and config is None:
            config, seed = seed, None
        data = _resolved(config)
        if seed is None or seed == "":
            seed = _cfg(data, "FETCH_SEED", 42)
        self.seed = int(seed if seed not in (None, "") else 42)
        if listings is None:
            listings = _cfg(data, "SEEDED_LISTINGS", None)
        self.listings = None if listings is None else list(listings)
        self.clock = clock

    def __repr__(self) -> str:  # pragma: no cover - debug aid
        explicit = None if self.listings is None else len(self.listings)
        return f"SeededFetcher(seed={self.seed!r}, listings={explicit!r})"

    # -- clock -------------------------------------------------------

    def set_clock(self, clock: Any) -> None:
        """Set the clock used for synthesized ``ends_at`` values."""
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

    def fetch(self, watch: Any = None) -> list[dict]:
        """Return the seeded listing rows (never touches the network)."""
        if self.listings is not None:
            return _copy_rows(self.listings)
        watch = watch if isinstance(watch, Mapping) else {}
        supplied = watch.get("listings")
        if isinstance(supplied, list):
            return _copy_rows(supplied)
        return [self._synthesize(watch)]

    def _synthesize(self, watch: Mapping) -> dict:
        ident = _as_id(watch.get("id", watch.get("listing_id")))
        if ident is None:
            ident = 1
        rng = random.Random(f"{self.seed}:{ident}")
        base = _as_price(watch) if ("price" in watch or "price_cents" in watch) else None
        if base is None:
            base = round(rng.uniform(5, 500), 2)
        price = round(base * (1 + rng.uniform(-0.03, 0.03)), 2)
        ends_at = watch.get("ends_at")
        if not ends_at:
            ends_at = iso(self._now() + timedelta(hours=rng.randint(1, 72)))
        return {
            "id": ident,
            "title": str(watch.get("title") or f"Listing {ident}"),
            "url": str(watch.get("url") or f"https://marketplace.test/listings/{ident}"),
            "price": price,
            "ends_at": str(ends_at),
        }


def _copy_rows(rows) -> list:
    """Shallow-copy explicit seeded rows, leaving their shape untouched."""
    return [dict(row) if isinstance(row, Mapping) else row for row in rows]


# ------------------------------------------------------------------ live


def _status_of(response) -> Any:
    """HTTP status of *response*, or ``None`` when the object doesn't say."""
    for attr in ("status", "code"):
        value = getattr(response, attr, None)
        if value is not None:
            return value
    getcode = getattr(response, "getcode", None)
    if callable(getcode):
        try:
            return getcode()
        except Exception:  # pragma: no cover - defensive
            return None
    return None


class LiveFetcher:
    """Authenticated marketplace client over ``urllib`` (standard library only).

    ``fetch(watch)`` GETs ``{base_url}/listings`` with
    ``Authorization: Bearer {api_key}`` and ``Accept: application/json``, then
    maps each row through :func:`normalize_row`.  The response may be a bare
    JSON array or an object with a ``listings``/``rows``/``data``/``items``/
    ``results`` array.

    Every failure mode is a single non-crashing :class:`FetchError`: a
    transport error, an HTTP status other than 200, unreadable bytes, malformed
    JSON, or a payload that isn't a listing array.  Configuration problems
    (no URL, no API key, bad timeout) raise :class:`ConfigError` instead, since
    they are unmistakable at factory time.

    ``opener``/``client`` injects a transport object exposing ``.open(request,
    timeout=...)`` (e.g. a ``urllib.request.OpenerDirector`` or a test fake);
    without one, the module-level :data:`urlopen` is used.
    """

    def __init__(
        self,
        base_url: Any = None,
        api_key: Any = None,
        timeout: Any = None,
        *,
        opener: Any = None,
        client: Any = None,
        config: Any = None,
    ):
        if isinstance(base_url, Mapping) and config is None and api_key is None:
            config, base_url = base_url, None
        data = _resolved(config)
        if base_url is None:
            base_url = _cfg(data, "MARKETPLACE_API_URL", "")
        if api_key is None:
            api_key = _cfg(data, "MARKETPLACE_API_KEY", "")
        if timeout is None:
            timeout = _cfg(data, "FETCH_TIMEOUT", DEFAULT_FETCH_TIMEOUT)
        self.base_url = "" if base_url is None else str(base_url).strip()
        self.api_key = "" if api_key is None else str(api_key).strip()
        self.timeout = _timeout_seconds(timeout)
        self._opener = opener if opener is not None else client

    def __repr__(self) -> str:  # pragma: no cover - debug aid
        # Never echo the API key; the URL and timeout are safe to show.
        return (
            f"LiveFetcher(base_url={self.base_url!r}, "
            f"api_key={'***' if self.api_key else ''!r}, timeout={self.timeout!r})"
        )

    # -- request shape -----------------------------------------------

    def endpoint(self) -> str:
        """The ``/listings`` URL this fetcher GETs (validated)."""
        base = (self.base_url or "").strip()
        if not base:
            raise ConfigError(
                f"{ENV_PREFIX}FETCH_MODE='live' requires "
                f"{ENV_PREFIX}MARKETPLACE_API_URL to be set"
            )
        trimmed = base.rstrip("/")
        if trimmed.endswith("/listings"):
            return trimmed
        return f"{trimmed}/listings"

    def headers(self) -> dict:
        """Request headers, including the bearer credential."""
        if not self.api_key:
            raise ConfigError(
                f"{ENV_PREFIX}FETCH_MODE='live' requires "
                f"{ENV_PREFIX}MARKETPLACE_API_KEY to be set"
            )
        return {
            "Accept": "application/json",
            "Authorization": f"Bearer {self.api_key}",
        }

    # -- fetch -------------------------------------------------------

    def fetch(self, watch: Any = None) -> list[dict]:
        """GET ``{base}/listings`` and return the mapped listing rows."""
        url = self.endpoint()
        request = urllib.request.Request(url, headers=self.headers(), method="GET")

        opener = self._opener
        if opener is None:
            open_request = urlopen
        else:
            open_request = getattr(opener, "open", None) or opener

        try:
            response = open_request(request, timeout=self.timeout)
        except FetchError:
            raise
        except urllib.error.HTTPError as exc:
            raise FetchError(
                f"marketplace GET {url} failed with HTTP {exc.code}"
            ) from exc
        except urllib.error.URLError as exc:
            raise FetchError(
                f"marketplace GET {url} failed: {exc.reason}"
            ) from exc
        except Exception as exc:  # sockets, TLS, test fakes, …
            raise FetchError(f"marketplace GET {url} failed: {exc}") from exc

        try:
            status = _status_of(response)
            try:
                code = int(status) if status is not None else None
            except (TypeError, ValueError):  # pragma: no cover - odd fake
                code = None
            if code is not None and code != 200:
                raise FetchError(f"marketplace GET {url} returned HTTP {code}")
            reader = getattr(response, "read", None)
            if not callable(reader):
                # A monkeypatched transport may hand back the payload itself
                # (bytes/str) instead of a file-like response object.
                payload = response
            else:
                try:
                    payload = reader()
                except FetchError:
                    raise
                except Exception as exc:
                    raise FetchError(
                        f"marketplace GET {url} failed while reading the "
                        f"response: {exc}"
                    ) from exc
        finally:
            closer = getattr(response, "close", None)
            if callable(closer):
                try:  # pragma: no cover - best-effort cleanup
                    closer()
                except Exception:
                    pass

        return self._parse(payload, url)

    def _parse(self, payload, url: str) -> list[dict]:
        if payload is None:
            data = None
        elif isinstance(payload, (bytes, bytearray, str)):
            text = (
                payload.decode("utf-8", "replace")
                if isinstance(payload, (bytes, bytearray))
                else payload
            )
            try:
                data = json.loads(text)
            except (TypeError, ValueError) as exc:
                raise FetchError(
                    f"marketplace GET {url} returned malformed JSON: {exc}"
                ) from exc
        else:
            # A monkeypatched transport may hand back already-decoded JSON.
            data = payload
        return [normalize_row(row) for row in _rows_of(data, url)]


def _rows_of(data, url: str) -> list:
    """Pull the listing array out of a decoded marketplace payload."""
    if isinstance(data, Mapping):
        for key in ("listings", "rows", "data", "items", "results"):
            value = data.get(key)
            if isinstance(value, list):
                return value
        raise FetchError(
            f"marketplace GET {url} response has no 'listings' array"
        )
    if isinstance(data, list):
        return data
    raise FetchError(
        f"marketplace GET {url} response is not a listing array "
        f"(got {type(data).__name__})"
    )


# ------------------------------------------------------------------ factory


def get_fetcher(config: Any = None, *, clock: Any = None) -> Fetcher:
    """Build the fetcher named by ``config["FETCH_MODE"]`` (default ``seeded``).

    *config* is the resolved ``BIDWATCH`` config mapping (or the app's
    ``{"BIDWATCH": {...}}`` wrapper).  ``seeded`` returns a deterministic
    :class:`SeededFetcher`; ``live`` returns a :class:`LiveFetcher` pointed at
    ``MARKETPLACE_API_URL``/``MARKETPLACE_API_KEY`` with ``FETCH_TIMEOUT``.

    An unknown mode — or ``live`` missing either credential — raises
    :class:`ConfigError` here, at app-factory time, rather than mid-sweep.
    """
    data = _resolved(config)
    raw_mode = _cfg(data, "FETCH_MODE", "seeded")
    mode = str(raw_mode if raw_mode not in (None, "") else "seeded").strip().lower()
    if mode not in FETCH_MODES:
        raise ConfigError(
            f"{ENV_PREFIX}FETCH_MODE={raw_mode!r} is unknown "
            f"(expected one of: {', '.join(FETCH_MODES)})"
        )

    if mode == "seeded":
        return SeededFetcher(clock=clock, config=data)

    missing = [
        f"{ENV_PREFIX}{name}"
        for name in ("MARKETPLACE_API_URL", "MARKETPLACE_API_KEY")
        if not _cfg(data, name, "")
    ]
    if missing:
        raise ConfigError(
            f"{ENV_PREFIX}FETCH_MODE='live' requires "
            f"{' and '.join(missing)} to be set"
        )
    return LiveFetcher(config=data)


def make_fetcher(
    mode: str = "seeded",
    seed: int | None = 42,
    *,
    clock: Any = None,
    config: Any = None,
) -> Fetcher:
    """``get_fetcher`` with an explicit *mode* (defaulting to seeded ``42``).

    Mirrors the convenience signature used elsewhere in the app: ``mode``
    selects ``seeded``/``live``, ``seed`` pins the deterministic seeded RNG
    (``42`` unless overridden), ``clock`` is the injected "now" seam, and
    ``config`` supplies the URL/key/timeout for live mode. Validation is
    delegated to :func:`get_fetcher`, so an unknown mode — or ``live`` without
    a URL/API key — raises :class:`ConfigError` here at factory time.
    """
    data = dict(_resolved(config))
    data["FETCH_MODE"] = mode if mode not in (None, "") else "seeded"
    if seed is not None:
        data["FETCH_SEED"] = seed
    return get_fetcher(data, clock=clock)
