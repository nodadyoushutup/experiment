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
    """Callable transport recording every GET and every close; optionally failing."""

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
        #: Append-only record of ``close()`` calls; an injected client is the
        #: caller's transport, so the fetcher must leave this list empty unless
        #: the caller closes it itself.
        self.close_calls: list = []

    def get(self, url: str) -> _FakeResponse:
        self.calls.append(url)
        if self._get_error is not None:
            raise self._get_error
        return _FakeResponse(self.body or "", status_error=self._status_error)

    def close(self) -> None:
        self.close_calls.append(self)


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


# ---------------------------------------------------------------- lifecycle


def _stub_httpx(monkeypatch) -> dict:
    """Patch ``httpx.Client`` and record construction + close calls.

    ``LiveFetcher`` imports ``httpx`` inside ``fetch`` and builds
    ``httpx.Client(timeout=...)`` itself when no client is injected, so this
    exercises the *owned* path (and, unlike the injected-caller case, the
    client really is the fetcher's to release).
    """
    import httpx

    stub: dict = {"clients": [], "closed": 0}

    class _RecordingClient:
        def __init__(self, *args, timeout=None, **kwargs):
            self.timeout = timeout
            self.close_calls = 0
            stub["clients"].append(self)

        def get(self, url: str) -> _FakeResponse:
            return _FakeResponse('{"price": 7}')

        def close(self) -> None:
            self.close_calls += 1
            stub["closed"] += 1

    monkeypatch.setattr(httpx, "Client", _RecordingClient)
    return stub


def test_injected_client_is_never_closed_by_the_fetcher():
    """A caller-supplied transport belongs to the caller: ``close()`` skips it."""
    client = _FakeClient('{"price": 3}')
    fetcher = LiveFetcher(client=client)

    assert fetcher.fetch(LISTING) == {
        "price_cents": 300,
        "status": "active",
        "ends_at": None,
    }
    assert client.close_calls == []

    fetcher.close()
    assert client.close_calls == [], "the fetcher must not close an injected client"


def test_owned_client_is_closed_exactly_once_and_idempotently(monkeypatch):
    """The lazily built client is the fetcher's: one close, and only one."""
    stub = _stub_httpx(monkeypatch)
    fetcher = LiveFetcher()

    assert fetcher.fetch(LISTING) is not None
    assert len(stub["clients"]) == 1
    assert stub["closed"] == 0, "fetch() itself must not close anything"

    fetcher.close()
    assert stub["closed"] == 1
    assert stub["clients"][0].close_calls == 1

    fetcher.close()
    assert stub["closed"] == 1, "close() must be idempotent"


def test_close_before_any_fetch_is_a_noop(monkeypatch):
    """Nothing has been built yet, so there is nothing to release."""
    stub = _stub_httpx(monkeypatch)
    LiveFetcher().close()
    assert stub["clients"] == []
    assert stub["closed"] == 0


def test_fetch_after_close_rebuilds_a_fresh_owned_client(monkeypatch):
    """``close()`` drops the client; a later ``fetch()`` may lazily build one."""
    stub = _stub_httpx(monkeypatch)
    fetcher = LiveFetcher()

    fetcher.fetch(LISTING)
    fetcher.close()
    assert stub["closed"] == 1

    assert fetcher.fetch(LISTING) is not None
    assert len(stub["clients"]) == 2
    fetcher.close()
    assert stub["closed"] == 2


def test_context_manager_closes_only_what_it_owns(monkeypatch):
    """``with`` releases an owned client on exit, and leaves an injected one alone."""
    client = _FakeClient('{"price": 9}')
    with LiveFetcher(client=client) as fetcher:
        assert fetcher is not None
        assert fetcher.fetch(LISTING)["price_cents"] == 900
    assert client.close_calls == []

    stub = _stub_httpx(monkeypatch)
    with LiveFetcher() as owned:
        assert owned.fetch(LISTING) is not None
        assert stub["closed"] == 0
    assert stub["closed"] == 1


def test_context_manager_closes_even_when_the_body_raises(monkeypatch):
    """``__exit__`` releases on the exception path and does not swallow it."""
    stub = _stub_httpx(monkeypatch)
    with pytest.raises(RuntimeError, match="boom"):
        with LiveFetcher() as fetcher:
            fetcher.fetch(LISTING)
            raise RuntimeError("boom")
    assert stub["closed"] == 1
