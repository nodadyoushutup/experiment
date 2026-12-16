"""Route-level regression: every check path releases the fetcher it built.

``app.routes.sweep_now``, ``app.watches.check_watches`` and
``app.watches.check_watch`` each build their fetcher through ``make_fetcher``.
A ``live`` fetcher lazily creates an ``httpx.Client`` on its first ``fetch()`` —
a connection pool plus file descriptors — and nothing used to release it, so
every ``FETCH_MODE=live`` request leaked one.

Only the transport is faked (``httpx.Client`` monkeypatched, the same idiom as
``tests/test_watch_check_live_payload.py``), so the real
``app.sweep.LiveFetcher`` runs on all three routes and the stub records the
``close()`` calls the fetcher's cleanup makes. Each request must end with
exactly one close — on the success path *and* on the transport-failure path —
and a failing close must not turn a check into a 500.

Run with::

    python -m pytest tests/test_live_fetcher_close.py -v
"""

from __future__ import annotations

import pytest

WATCH_URL = "https://market.test/i/CLOSE1"


class _FakeResponse:
    """Minimal ``httpx.Response`` stand-in: ``.text`` + a no-op status check."""

    def __init__(self, body: str):
        self.text = body

    def raise_for_status(self) -> None:
        return None


@pytest.fixture
def httpx_stub(monkeypatch) -> dict:
    """Replace ``httpx.Client`` with a recording fake that counts closes.

    ``LiveFetcher`` imports ``httpx`` inside ``fetch`` and constructs
    ``httpx.Client(timeout=...)`` itself when no client is injected, so patching
    the module attribute intercepts the transport the fetcher *owns* — exactly
    the client ``close()`` is supposed to release.
    """

    import httpx

    stub: dict = {"body": '{"price": 40}', "calls": [], "init_calls": [], "closed": 0}
    stub["close_error"] = None

    class _FakeClient:
        def __init__(self, *args, timeout=None, **kwargs):
            stub["init_calls"].append(timeout)

        def get(self, url: str) -> _FakeResponse:
            stub["calls"].append(url)
            return _FakeResponse(stub["body"])

        def close(self) -> None:
            stub["closed"] += 1
            if stub["close_error"] is not None:
                raise stub["close_error"]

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
    created = client.post("/api/watches", json={"url": url, "target_price": target})
    assert created.status_code == 201, created.get_data(as_text=True)
    return created.get_json()["id"]


def test_single_check_closes_the_fetcher(live_client, httpx_stub):
    """``POST /api/watches/<id>/check`` must not leak the owned client."""
    watch_id = _create_watch(live_client)

    resp = live_client.post(f"/api/watches/{watch_id}/check")

    assert resp.status_code == 200, resp.get_data(as_text=True)
    assert httpx_stub["calls"] == [WATCH_URL], "the stub transport was not reached"
    assert httpx_stub["closed"] == 1


def test_bulk_check_closes_the_fetcher(live_client, httpx_stub):
    """``POST /api/watches/check`` releases its fetcher once per request."""
    _create_watch(live_client)

    resp = live_client.post("/api/watches/check")

    assert resp.status_code == 200, resp.get_data(as_text=True)
    assert resp.get_json()["checked"] == 1
    assert httpx_stub["calls"] == [WATCH_URL]
    assert httpx_stub["closed"] == 1


def test_manual_sweep_closes_the_fetcher(live_client, insert_listing, httpx_stub):
    """``POST /sweeps`` releases the worker's fetcher when the pass is over."""
    insert_listing("Closing sweep target", url="https://market.test/i/SWEEPCLOSE")

    resp = live_client.post("/sweeps")

    assert resp.status_code == 200
    assert httpx_stub["calls"], "the sweep fetched nothing, so no client was built"
    assert httpx_stub["closed"] == 1


def test_single_check_closes_the_fetcher_when_the_transport_fails(
    live_client, httpx_stub
):
    """The error path releases too: a fetch failure still ends in one close."""
    watch_id = _create_watch(live_client)
    httpx_stub["body"] = "not json"

    resp = live_client.post(f"/api/watches/{watch_id}/check")

    assert resp.status_code == 200, resp.get_data(as_text=True)
    assert resp.get_json()["price"] is None
    assert httpx_stub["closed"] == 1


def test_bulk_check_survives_a_failing_close(live_client, httpx_stub):
    """A close failure is logged, never a 500 — the check result still ships."""
    _create_watch(live_client)
    httpx_stub["close_error"] = OSError("close exploded")

    resp = live_client.post("/api/watches/check")

    assert resp.status_code == 200, resp.get_data(as_text=True)
    assert resp.get_json()["checked"] == 1
    assert httpx_stub["closed"] == 1, "close was attempted"
