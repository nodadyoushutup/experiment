"""Tests for the marketplace fetcher layer (``app/fetchers.py``).

Covers the four contracts the live fetcher adds on top of the seeded stub:

1. **Factory selection** — ``get_fetcher(config)`` returns a
   :class:`~app.fetchers.SeededFetcher` for ``seeded`` (the default),
   a :class:`~app.fetchers.LiveFetcher` for ``live``, and raises
   :class:`~app.config.ConfigError` for an unknown mode.
2. **Live mapping** — ``LiveFetcher.fetch`` maps the marketplace's JSON rows
   onto the seeded row shape (``id:int``, ``title:str``, ``url:str``,
   ``price:float``, ``ends_at:str|None``) with a stdlib ``urllib`` transport
   monkeypatched at ``app.fetchers.urlopen`` (no network).
3. **Failure handling** — transport errors, non-200 statuses, malformed JSON,
   and prices that parse to a non-finite float (``nan``/``inf``) surface as a
   single non-crashing :class:`~app.fetchers.FetchError`.
4. **Live-mode config validation** — ``load_config`` and ``get_fetcher`` both
   reject ``live`` mode when the marketplace URL or key is missing.

Only stdlib ``urllib`` monkeypatching is used; the seeded-mode tests reuse the
``tests/conftest.py`` fixtures so they stay green.
"""

from __future__ import annotations

import json
import urllib.error

import pytest

from app.config import ConfigError, load_config
from app.fetchers import (
    LISTING_FIELDS,
    FetchError,
    LiveFetcher,
    SeededFetcher,
    get_fetcher,
    normalize_row,
)

#: Base URL / key handed to every live config in this module.
MARKET_URL = "https://market.test"
MARKET_KEY = "k3y"


def live_config(**overrides) -> dict:
    """A resolved-style config selecting the live fetcher, with credentials."""
    config = {
        "FETCH_MODE": "live",
        "MARKETPLACE_API_URL": MARKET_URL,
        "MARKETPLACE_API_KEY": MARKET_KEY,
    }
    config.update(overrides)
    return config


class FakeResponse:
    """Minimal ``urlopen`` return value: ``read()`` + a status attribute."""

    def __init__(self, payload, status: int = 200):
        self._payload = payload
        self.status = status
        self.closed = False

    def read(self) -> bytes:
        if isinstance(self._payload, bytes):
            return self._payload
        if isinstance(self._payload, str):
            return self._payload.encode("utf-8")
        return json.dumps(self._payload).encode("utf-8")

    def getcode(self) -> int:
        return self.status

    def close(self) -> None:
        self.closed = True


#: Raw marketplace rows as the live feed reports them.
RAW_ROWS = [
    {
        "id": 1,
        "title": "Vintage lamp",
        "url": "https://market.test/l/1",
        "price": 12.5,
        "ends_at": "2024-01-01T00:00:00Z",
    },
    {
        "id": 2,
        "title": "Brass kettle",
        "url": "https://market.test/l/2",
        "price": 3,
        "ends_at": None,
    },
]


# ---------------------------------------------------------------------------
# 1. Factory selection
# ---------------------------------------------------------------------------


def test_get_fetcher_selects_seeded():
    assert isinstance(get_fetcher({"FETCH_MODE": "seeded"}), SeededFetcher)


def test_get_fetcher_defaults_to_seeded():
    assert isinstance(get_fetcher({}), SeededFetcher)
    assert isinstance(get_fetcher(None), SeededFetcher)


def test_get_fetcher_selects_live():
    fetcher = get_fetcher(live_config())
    assert isinstance(fetcher, LiveFetcher)
    assert fetcher.base_url == MARKET_URL
    assert fetcher.api_key == MARKET_KEY


def test_get_fetcher_unknown_mode_raises_config_error():
    with pytest.raises(ConfigError) as excinfo:
        get_fetcher({"FETCH_MODE": "carrier-pigeon"})
    assert "carrier-pigeon" in str(excinfo.value)


def test_get_fetcher_accepts_prefixed_config_keys():
    fetcher = get_fetcher(
        {
            "BIDWATCH_FETCH_MODE": "live",
            "BIDWATCH_MARKETPLACE_API_URL": MARKET_URL,
            "BIDWATCH_MARKETPLACE_API_KEY": MARKET_KEY,
        }
    )
    assert isinstance(fetcher, LiveFetcher)


def test_seeded_fetcher_still_matches_row_shape(seeded_fetcher):
    """The seeded stub keeps producing the row shape ``LiveFetcher`` matches.

    ``tests/conftest.py``'s ``seeded_fetcher`` fixture wires up the app's
    seeded sweep fetcher (``app.sweep.SeededFetcher``); the marketplace-row
    seeded fetcher is the ``app.fetchers`` one exercised through the factory.
    Both come from the same ``BIDWATCH_FETCH_SEED`` and both must stay green.
    """
    assert seeded_fetcher is not None  # conftest fixture wired up cleanly
    rows = get_fetcher({"FETCH_MODE": "seeded", "FETCH_SEED": 42}).fetch(
        {"id": 7, "title": "Widget"}
    )
    assert rows
    for row in rows:
        assert set(row) == set(LISTING_FIELDS)
        assert isinstance(row["id"], int)
        assert isinstance(row["title"], str)
        assert isinstance(row["url"], str)
        assert isinstance(row["price"], float)
        assert row["ends_at"] is None or isinstance(row["ends_at"], str)


# ---------------------------------------------------------------------------
# 2. Live mapping over a monkeypatched urllib transport
# ---------------------------------------------------------------------------


def test_live_fetcher_maps_rows(monkeypatch):
    captured: dict = {}

    def fake_urlopen(request, timeout=None):
        captured["url"] = request.full_url
        captured["headers"] = {k.lower(): v for k, v in request.header_items()}
        captured["timeout"] = timeout
        return FakeResponse(RAW_ROWS)

    monkeypatch.setattr("app.fetchers.urlopen", fake_urlopen)

    rows = get_fetcher(live_config()).fetch({"id": 1})

    assert captured["url"] == f"{MARKET_URL}/listings"
    assert captured["headers"]["authorization"] == f"Bearer {MARKET_KEY}"
    assert captured["headers"]["accept"] == "application/json"

    assert [row["id"] for row in rows] == [1, 2]
    for row in rows:
        assert set(row) == set(LISTING_FIELDS), "live row key set drifted"

    first, second = rows
    assert isinstance(first["id"], int) and first["id"] == 1
    assert isinstance(first["title"], str) and first["title"] == "Vintage lamp"
    assert isinstance(first["url"], str) and first["url"].startswith("https://")
    assert isinstance(first["price"], float) and first["price"] == 12.5
    assert isinstance(first["ends_at"], str)

    # A null end time stays ``None`` rather than becoming the string "None".
    assert second["ends_at"] is None
    # An integer price in the feed is normalized to ``float``.
    assert isinstance(second["price"], float) and second["price"] == 3.0


def test_live_fetcher_reads_wrapped_listings_object(monkeypatch):
    monkeypatch.setattr(
        "app.fetchers.urlopen",
        lambda request, timeout=None: FakeResponse({"listings": RAW_ROWS}),
    )
    rows = get_fetcher(live_config()).fetch()
    assert len(rows) == 2
    assert rows[0]["title"] == "Vintage lamp"


# ---------------------------------------------------------------------------
# 3. Failure handling: non-fatal FetchError, never a crash
# ---------------------------------------------------------------------------


def test_live_fetcher_http_error_is_fetch_error(monkeypatch):
    def boom(request, timeout=None):
        raise urllib.error.HTTPError(request.full_url, 500, "Server Error", {}, None)

    monkeypatch.setattr("app.fetchers.urlopen", boom)
    with pytest.raises(FetchError):
        get_fetcher(live_config()).fetch()


def test_live_fetcher_non_200_status_is_fetch_error(monkeypatch):
    monkeypatch.setattr(
        "app.fetchers.urlopen",
        lambda request, timeout=None: FakeResponse(RAW_ROWS, status=503),
    )
    with pytest.raises(FetchError) as excinfo:
        get_fetcher(live_config()).fetch()
    assert "503" in str(excinfo.value)


def test_live_fetcher_malformed_json_is_fetch_error(monkeypatch):
    monkeypatch.setattr(
        "app.fetchers.urlopen",
        lambda request, timeout=None: FakeResponse(b"{not valid json"),
    )
    with pytest.raises(FetchError):
        get_fetcher(live_config()).fetch()


def test_live_fetcher_non_array_payload_is_fetch_error(monkeypatch):
    monkeypatch.setattr(
        "app.fetchers.urlopen",
        lambda request, timeout=None: FakeResponse({"unexpected": "shape"}),
    )
    with pytest.raises(FetchError):
        get_fetcher(live_config()).fetch()


@pytest.mark.parametrize(
    "price_row",
    [
        {"price": "nan"},
        {"price": "NaN"},
        {"price": "inf"},
        {"price": "-inf"},
        {"price": "Infinity"},
        {"price": "-Infinity"},
        {"price": "1e400"},
        {"price": float("nan")},
        {"price": float("inf")},
        {"price_cents": "inf"},
        {"price_cents": float("inf")},
    ],
    ids=[
        "nan",
        "NaN",
        "inf",
        "-inf",
        "Infinity",
        "-Infinity",
        "1e400",
        "native-nan",
        "native-inf",
        "cents-inf",
        "cents-native-inf",
    ],
)
def test_normalize_row_rejects_non_finite_price(price_row):
    """``nan``/``inf`` parse, but are as malformed as ``"abc"``: ``FetchError``.

    Downstream cent conversion (``int(round(price * 100))``) cannot represent a
    non-finite float, so ``_as_price`` rejects it at the boundary rather than
    letting an ``OverflowError``/``ValueError`` escape at sweep time and
    silently stop the listing updating.
    """
    with pytest.raises(FetchError):
        normalize_row({"id": 1, **price_row})


def test_normalize_row_keeps_finite_prices():
    """Finite prices are untouched: strings and native numbers still convert."""
    assert normalize_row({"id": 1, "price": "12.5"})["price"] == 12.5
    assert normalize_row({"id": 1, "price": 3})["price"] == 3.0


def test_live_fetcher_non_finite_price_is_fetch_error(monkeypatch):
    """A live feed row with a non-finite price fails the whole fetch cleanly."""
    payload = {
        "listings": [
            {
                "id": 1,
                "title": "Ghost lot",
                "url": "https://market.test/l/1",
                "price": "nan",
                "ends_at": None,
            }
        ]
    }
    monkeypatch.setattr(
        "app.fetchers.urlopen",
        lambda request, timeout=None: FakeResponse(payload),
    )
    with pytest.raises(FetchError) as excinfo:
        get_fetcher(live_config()).fetch()
    assert "not finite" in str(excinfo.value)


def test_fetch_error_is_runtime_but_not_config_error():
    """``FetchError`` is a runtime failure the sweep can swallow, not config."""
    assert issubclass(FetchError, RuntimeError)
    assert not issubclass(FetchError, ConfigError)


# ---------------------------------------------------------------------------
# 4. Live-mode config validation at load / factory time
# ---------------------------------------------------------------------------


def test_load_config_live_without_url_or_key_raises():
    with pytest.raises(ConfigError) as excinfo:
        load_config(env={"BIDWATCH_FETCH_MODE": "live"})
    message = str(excinfo.value)
    assert "BIDWATCH_MARKETPLACE_API_URL" in message
    assert "BIDWATCH_MARKETPLACE_API_KEY" in message


def test_load_config_live_missing_key_raises():
    with pytest.raises(ConfigError) as excinfo:
        load_config(
            env={
                "BIDWATCH_FETCH_MODE": "live",
                "BIDWATCH_MARKETPLACE_API_URL": MARKET_URL,
            }
        )
    assert "BIDWATCH_MARKETPLACE_API_KEY" in str(excinfo.value)


def test_load_config_live_missing_url_raises():
    with pytest.raises(ConfigError) as excinfo:
        load_config(
            env={
                "BIDWATCH_FETCH_MODE": "live",
                "BIDWATCH_MARKETPLACE_API_KEY": MARKET_KEY,
            }
        )
    assert "BIDWATCH_MARKETPLACE_API_URL" in str(excinfo.value)


def test_load_config_live_with_url_and_key_builds_live_fetcher():
    config = load_config(
        env={
            "BIDWATCH_FETCH_MODE": "live",
            "BIDWATCH_MARKETPLACE_API_URL": MARKET_URL,
            "BIDWATCH_MARKETPLACE_API_KEY": MARKET_KEY,
        }
    )
    assert config["FETCH_MODE"] == "live"
    assert isinstance(get_fetcher(config), LiveFetcher)


def test_load_config_unknown_fetch_mode_raises():
    with pytest.raises(ConfigError):
        load_config(env={"BIDWATCH_FETCH_MODE": "smoke-signal"})


def test_load_config_seeded_needs_no_marketplace_credentials():
    config = load_config(env={"BIDWATCH_FETCH_MODE": "seeded"})
    assert config["FETCH_MODE"] == "seeded"
    assert isinstance(get_fetcher(config), SeededFetcher)


def test_get_fetcher_live_missing_url_raises():
    config = {"FETCH_MODE": "live", "MARKETPLACE_API_KEY": MARKET_KEY}
    with pytest.raises(ConfigError) as excinfo:
        get_fetcher(config)
    assert "BIDWATCH_MARKETPLACE_API_URL" in str(excinfo.value)


def test_get_fetcher_live_missing_key_raises():
    config = {"FETCH_MODE": "live", "MARKETPLACE_API_URL": MARKET_URL}
    with pytest.raises(ConfigError) as excinfo:
        get_fetcher(config)
    assert "BIDWATCH_MARKETPLACE_API_KEY" in str(excinfo.value)
