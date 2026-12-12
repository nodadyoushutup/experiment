"""Direct unit tests of ``app.sweep.LiveFetcher`` payload handling.

``LiveFetcher.fetch`` promises (its own docstring) that transport or parse
failures yield ``None`` — the listing is left unchanged — rather than raising.
An upstream body that decodes to something which is not a JSON object, or to an
object with no usable price, must therefore be "no data" too: the request path
(``POST /api/watches/check`` / ``POST /api/watches/<id>/check``) reads the
result with plain ``dict`` access, so a raise there is a 500 and a fabricated
``0`` is a bogus price-drop alert.

The transport is a tiny injected fake (``LiveFetcher(client=...)``), so these
tests touch no network and need no Flask app.

Run with::

    python -m pytest tests/test_sweep_live_fetcher.py -v
"""

from __future__ import annotations

import pytest

from app.sweep import LiveFetcher

LISTING = {
    "id": 1,
    "url": "https://market.test/l/1",
    "status": "active",
    "ends_at": None,
}


class _FakeResponse:
    """Minimal ``httpx.Response`` stand-in: ``.text`` plus a no-op status check."""

    def __init__(self, body: str, *, status_error: Exception | None = None):
        self.text = body
        self._status_error = status_error

    def raise_for_status(self) -> None:
        if self._status_error is not None:
            raise self._status_error


class _FakeClient:
    """Callable transport recording every GET; optionally failing one way."""

    def __init__(
        self,
        body: str | None = None,
        *,
        status_error: Exception | None = None,
        get_error: Exception | None = None,
    ):
        self.body = body
        self._status_error = status_error
        self._get_error = get_error
        self.calls: list[str] = []

    def get(self, url: str) -> _FakeResponse:
        self.calls.append(url)
        if self._get_error is not None:
            raise self._get_error
        return _FakeResponse(self.body or "", status_error=self._status_error)


def _fetch(body: str, listing: dict | None = None):
    """Fetch *body* through a ``LiveFetcher`` over the fake transport."""
    client = _FakeClient(body)
    return LiveFetcher(client=client).fetch(listing or LISTING)


# ---------------------------------------------------------------- non-objects


@pytest.mark.parametrize(
    "body",
    ['[{"price": 1}]', '"hello"', "42", "null", "true"],
)
def test_non_object_json_body_yields_none(body: str):
    """A list/string/number/null/bool document is not a listing: ``None``, no raise."""
    assert _fetch(body) is None


# ---------------------------------------------------------------- no price


def test_empty_object_yields_none_not_a_fabricated_price():
    """``{}`` used to fabricate price 0, firing a bogus drop on every watch."""
    assert _fetch("{}") is None


@pytest.mark.parametrize(
    "body",
    [
        '{"price": null}',
        '{"price": "abc"}',
        '{"price": true}',
        '{"price": false}',
        '{"price_cents": null}',
        '{"price_cents": "abc"}',
    ],
)
def test_unusable_price_field_yields_none(body: str):
    """A present-but-garbage price is "no data", not an exception."""
    assert _fetch(body) is None


@pytest.mark.parametrize(
    "body",
    [
        '{"price": Infinity}',
        '{"price": -Infinity}',
        '{"price": 1e400}',
        '{"price_cents": Infinity}',
        '{"price_cents": 1e400}',
    ],
)
def test_non_finite_price_yields_none(body: str):
    """``Infinity``/``1e400`` (i.e. ``float('inf')``) is unusable, not fatal.

    ``json.loads`` accepts the non-standard ``Infinity``/``-Infinity`` literals
    and also parses the valid number ``1e400`` to ``inf``; ``int(inf)`` and
    ``round(inf)`` raise ``OverflowError``, which used to escape ``fetch``.
    """
    assert _fetch(body) is None


# ---------------------------------------------------------------- good payloads


def test_fresh_price_in_whole_units_is_scaled_to_cents():
    """The payload's own ``status``/``ends_at`` win over the listing's."""
    result = _fetch(
        '{"price": 12.5, "status": "ended", "ends_at": "2026-01-01T00:00:00Z"}'
    )
    assert result == {
        "price_cents": 1250,
        "status": "ended",
        "ends_at": "2026-01-01T00:00:00Z",
    }


def test_price_cents_payload_is_kept_and_listing_fields_are_inherited():
    """``price_cents`` is already in cents; absent fields fall back to the listing."""
    result = _fetch('{"price_cents": 999}')
    assert result == {"price_cents": 999, "status": "active", "ends_at": None}


def test_numeric_string_price_is_coerced():
    """A numeric-looking string is usable (``float()`` decides), unlike ``"abc"``."""
    result = _fetch('{"price": "12.5"}')
    assert result == {"price_cents": 1250, "status": "active", "ends_at": None}


# ---------------------------------------------------------------- transport


def test_malformed_json_body_yields_none():
    assert _fetch("not json") is None


def test_http_status_failure_yields_none():
    """``raise_for_status`` blowing up is a transport failure: no data."""
    client = _FakeClient('{"price": 1}', status_error=RuntimeError("500 Server Error"))
    assert LiveFetcher(client=client).fetch(LISTING) is None
    assert client.calls == [LISTING["url"]]


def test_transport_exception_yields_none():
    """A ``get`` that raises (timeout, DNS, connection reset) is swallowed."""
    client = _FakeClient(get_error=OSError("connection reset"))
    assert LiveFetcher(client=client).fetch(LISTING) is None
    assert client.calls == [LISTING["url"]]
