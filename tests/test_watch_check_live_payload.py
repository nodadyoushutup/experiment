"""Route-level regression: a bad *live* upstream body must not 500 a check.

``app.watches`` builds its fetcher with ``app.sweep.make_fetcher``, so
``FETCH_MODE=live`` drives the REAL ``app.sweep.LiveFetcher`` from both check
routes — unlike ``tests/test_watch_check.py``, which stubs ``make_fetcher`` and
therefore never sees the upstream payload. A body such as ``'[{"price": 3}]'``
used to escape the fetcher's ``try`` block (``AttributeError``/``TypeError``)
and turn both routes into a 500; an empty object used to fabricate a price of
``0`` and fire a bogus price-drop alert.

Only the transport is faked: ``httpx.Client`` is monkeypatched (``LiveFetcher``
does its ``import httpx`` inside ``fetch``), so the request, the JSON decoding,
the fetcher's own guards, and the alert decision all run for real. The fake
records every call so a test cannot pass because the stub was never reached.

Run with::

    python -m pytest tests/test_watch_check_live_payload.py -v
"""

from __future__ import annotations

import pytest

WATCH_URL = "https://market.test/i/BADPAYLOAD1"


class _FakeResponse:
    """Minimal ``httpx.Response`` stand-in: ``.text`` + a no-op status check."""

    def __init__(self, body: str):
        self.text = body

    def raise_for_status(self) -> None:
        return None


@pytest.fixture
def httpx_stub(monkeypatch) -> dict:
    """Replace ``httpx.Client`` with a recording fake over a settable body.

    ``LiveFetcher`` imports ``httpx`` inside ``fetch`` and constructs
    ``httpx.Client(timeout=...)`` when no client is injected, so patching the
    module attribute is enough to intercept the transport on the request path.
    """

    import httpx

    stub: dict = {"body": "{}", "calls": [], "init_calls": []}

    class _FakeClient:
        def __init__(self, *args, timeout=None, **kwargs):
            stub["init_calls"].append(timeout)

        def get(self, url: str) -> _FakeResponse:
            stub["calls"].append(url)
            return _FakeResponse(stub["body"])

        def close(self) -> None:
            return None

        def __enter__(self):  # pragma: no cover - the fetcher never uses a with block
            return self

        def __exit__(self, *exc):  # pragma: no cover - see above
            return False

    monkeypatch.setattr(httpx, "Client", _FakeClient)
    return stub


@pytest.fixture
def live_client(client_factory, httpx_stub) -> object:
    """Test client for a ``live``-mode app; requires marketplace credentials."""
    return client_factory(
        FETCH_MODE="live",
        MARKETPLACE_API_URL="https://market.test",
        MARKETPLACE_API_KEY="test-key",
    )


def _create_watch(client, *, url: str = WATCH_URL, target: float = 100) -> int:
    """Create a watch through the API; returns its id."""
    created = client.post(
        "/api/watches", json={"url": url, "target_price": target}
    )
    assert created.status_code == 201, created.get_data(as_text=True)
    return created.get_json()["id"]


def _watch_row(conn, watch_id: int):
    return conn.execute("SELECT * FROM watch WHERE id = ?", (watch_id,)).fetchone()


def _alert_count(conn) -> int:
    return conn.execute("SELECT COUNT(*) AS n FROM watch_alert").fetchone()["n"]


def test_httpx_stub_is_really_used(live_client, httpx_stub):
    """Guard: the live route must reach the patched transport, not a stub fetcher."""
    watch_id = _create_watch(live_client)
    httpx_stub["body"] = '{"price": 5}'

    resp = live_client.post(f"/api/watches/{watch_id}/check")

    assert resp.status_code == 200
    assert httpx_stub["calls"] == [WATCH_URL]
    assert httpx_stub["init_calls"] and httpx_stub["init_calls"][0] > 0


def test_bulk_check_ignores_non_object_live_payload(live_client, conn, httpx_stub):
    """``'[{"price": 3}]'`` is not a listing: 200, no alert, watch untouched."""
    watch_id = _create_watch(live_client)
    httpx_stub["body"] = '[{"price": 3}]'

    resp = live_client.post("/api/watches/check")

    assert resp.status_code == 200, resp.get_data(as_text=True)
    body = resp.get_json()
    assert body["checked"] == 1
    assert body["triggered"] == []
    assert httpx_stub["calls"] == [WATCH_URL]

    assert _alert_count(conn) == 0
    row = _watch_row(conn, watch_id)
    assert row["active"] == 1
    assert row["current_price_cents"] is None


def test_single_check_ignores_non_object_live_payload(live_client, conn, httpx_stub):
    """The per-watch route returns a null price for the same bad body, not 500."""
    watch_id = _create_watch(live_client)
    httpx_stub["body"] = '[{"price": 3}]'

    resp = live_client.post(f"/api/watches/{watch_id}/check")

    assert resp.status_code == 200, resp.get_data(as_text=True)
    body = resp.get_json()
    assert body["price"] is None
    assert body["alert"] is None
    assert httpx_stub["calls"] == [WATCH_URL]

    assert _alert_count(conn) == 0
    listed = live_client.get(f"/api/watches/{watch_id}/alerts")
    assert listed.get_json() == {"alerts": [], "total": 0}
    row = _watch_row(conn, watch_id)
    assert row["active"] == 1
    assert row["current_price_cents"] is None


def test_live_object_body_below_target_alerts(live_client, conn, httpx_stub):
    """Positive control: a usable ``{"price": 5}`` still prices and alerts."""
    watch_id = _create_watch(live_client, target=100)
    httpx_stub["body"] = '{"price": 5}'

    resp = live_client.post(f"/api/watches/{watch_id}/check")

    assert resp.status_code == 200, resp.get_data(as_text=True)
    body = resp.get_json()
    assert body["price"] == 5.0
    assert body["alert"]["new_price"] == 5.0
    assert httpx_stub["calls"] == [WATCH_URL]

    assert _watch_row(conn, watch_id)["current_price_cents"] == 500
    listed = live_client.get(f"/api/watches/{watch_id}/alerts").get_json()
    assert listed["total"] == 1
    assert listed["alerts"][0]["new_price"] == 5.0
