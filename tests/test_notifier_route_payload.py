"""Route-level webhook payload check for the price-drop alert path (EXPERIMENT-87).

``POST /api/watches/<id>/check`` builds its alert through
``app.models.insert_watch_alert`` (a ``sqlite3.Row``) and hands that row to the
notifier. This test drives the real route with the app fixtures from
``tests/conftest.py`` and asserts the outbound webhook body carries the stored
``id``/``watch_id`` and a numeric ``price`` taken from the row's ``new_price``
column — i.e. not the all-null body production was sending.
"""

from __future__ import annotations

import json
import urllib.request


class _StubFetcher:
    """Return a fixed price (in cents) for every listing.

    Installed through ``app.watches.make_fetcher`` so the route's price fetch
    is deterministic and offline (the same seam ``tests/test_watch_check.py``
    uses).
    """

    def __init__(self, price_cents):
        self.price_cents = price_cents
        self.calls: list = []

    def fetch(self, listing):
        self.calls.append(listing)
        return {"price_cents": self.price_cents, "status": "active", "ends_at": None}


class _FakeResponse:
    """Minimal 2xx ``urlopen`` result."""

    def __init__(self, status=200, body=b"{}"):
        self.status = status
        self._body = body

    def read(self):
        return self._body

    def getcode(self):
        return self.status

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def test_route_price_drop_webhook_body_is_not_all_null(client, conn, monkeypatch):
    """A real price-drop alert from the route POSTs real values, not nulls."""
    created = client.post(
        "/api/watches",
        json={"url": "https://ebay.test/i/WH87", "target_price": 100},
    )
    assert created.status_code == 201
    watch_id = created.get_json()["id"]

    # $50.00 is strictly below the $100.00 target: the route records an alert.
    stub = _StubFetcher(price_cents=5000)
    monkeypatch.setattr("app.watches.make_fetcher", lambda *a, **k: stub)

    monkeypatch.setenv("BIDWATCH_WEBHOOK_URL", "https://example.test/hook")
    captured: dict = {}

    def fake_urlopen(request, *args, **kwargs):
        captured["request"] = request
        return _FakeResponse(status=200)

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)

    resp = client.post(f"/api/watches/{watch_id}/check")

    assert resp.status_code == 200
    alert = resp.get_json()["alert"]
    assert alert is not None
    assert alert["new_price"] == 50.0
    assert stub.calls and stub.calls[0]["url"] == "https://ebay.test/i/WH87"

    assert "request" in captured, "the notifier never reached the webhook transport"
    body = json.loads(captured["request"].data.decode("utf-8"))
    assert set(body) == {"id", "watch_id", "type", "price", "created"}
    assert body["id"] == alert["id"]
    assert body["watch_id"] == watch_id
    assert body["price"] == 50.0
    assert body["id"] is not None
    assert body["watch_id"] is not None
    assert body["price"] is not None
    assert body["created"] is not None
    assert body["created"] == alert["created_at"]


def test_route_price_drop_webhook_honors_documented_env_name(client, conn, monkeypatch):
    """Only the documented ``BIDWATCH_ALERT_WEBHOOK_URL`` needs to be set.

    The notifier reads ``os.environ`` (not the Flask ``ALERT_WEBHOOK_URL``
    config pinned to ``""`` by ``tests/conftest.py``), so the documented
    variable alone must produce the same outbound body as the legacy alias.
    """
    created = client.post(
        "/api/watches",
        json={"url": "https://ebay.test/i/WH118", "target_price": 100},
    )
    assert created.status_code == 201
    watch_id = created.get_json()["id"]

    # $50.00 is strictly below the $100.00 target: the route records an alert.
    stub = _StubFetcher(price_cents=5000)
    monkeypatch.setattr("app.watches.make_fetcher", lambda *a, **k: stub)

    monkeypatch.delenv("BIDWATCH_WEBHOOK_URL", raising=False)
    monkeypatch.setenv("BIDWATCH_ALERT_WEBHOOK_URL", "https://example.test/documented")
    captured: dict = {}

    def fake_urlopen(request, *args, **kwargs):
        captured["request"] = request
        return _FakeResponse(status=200)

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)

    resp = client.post(f"/api/watches/{watch_id}/check")

    assert resp.status_code == 200
    alert = resp.get_json()["alert"]
    assert alert is not None
    assert alert["new_price"] == 50.0
    assert stub.calls and stub.calls[0]["url"] == "https://ebay.test/i/WH118"

    assert "request" in captured, "the notifier never reached the webhook transport"
    assert captured["request"].full_url == "https://example.test/documented"
    body = json.loads(captured["request"].data.decode("utf-8"))
    assert set(body) == {"id", "watch_id", "type", "price", "created"}
    assert body["id"] == alert["id"]
    assert body["watch_id"] == watch_id
    assert body["price"] == 50.0
    assert body["id"] is not None
    assert body["watch_id"] is not None
    assert body["price"] is not None
    assert body["created"] is not None
    assert body["created"] == alert["created_at"]
