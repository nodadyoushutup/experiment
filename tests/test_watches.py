"""Watch/alert API tests (REQ-001 .. REQ-004).

Everything runs through the Flask test client on the per-test temp database
built by ``tests/conftest.py`` — no server is started and no marketplace is
contacted (the check route's fetcher is stubbed where the price matters).

This module also carries the JSON watch API coverage: create / list / delete
happy paths, the ``400`` validation paths, the ``404`` delete path, and the
trigger boundary through ``evaluate_watch`` (an equal price fires; a current
price above the target does not).

Run with::

    python -m pytest tests/test_watches.py -v
"""

from __future__ import annotations

import json

import pytest

from app import create_app
from app.models import evaluate_watch


# ---------------------------------------------------------------- helpers


class _StubFetcher:
    """Fetcher returning one fixed price (in cents) for every listing."""

    def __init__(self, price_cents: int | None):
        self.price_cents = price_cents
        self.calls: list = []

    def fetch(self, listing):
        self.calls.append(listing)
        if self.price_cents is None:
            return None
        return {
            "price_cents": self.price_cents,
            "status": "active",
            "ends_at": None,
        }


def _watch_row(conn, url: str) -> dict | None:
    row = conn.execute("SELECT * FROM watch WHERE url = ?", (url,)).fetchone()
    return dict(row) if row is not None else None


def _create(client, url: str = "https://ebay.test/i/W1", target=100, **extra):
    payload = {"url": url, "target_price": target, **extra}
    return client.post("/api/watches", json=payload)


# ---------------------------------------------------------------- create


def test_create_watch_returns_201_with_defaults(client, conn):
    resp = _create(client, url="https://ebay.test/i/CREATE1", target=250.5)

    assert resp.status_code == 201
    body = resp.get_json()
    assert body["id"] > 0
    assert body["url"] == "https://ebay.test/i/CREATE1"
    assert body["target_price"] == 250.5
    assert body["currency"] == "USD"  # defaulted
    assert body["active"] is True  # defaulted, serialized as a bool
    assert body["created_at"]

    row = _watch_row(conn, "https://ebay.test/i/CREATE1")
    assert row is not None
    assert row["active"] == 1  # normalized to 0/1 on disk
    assert row["currency"] == "USD"


def test_create_watch_accepts_currency_and_inactive(client):
    resp = _create(
        client,
        url="https://ebay.test/i/CREATE2",
        target=99,
        currency="EUR",
        active=False,
    )

    assert resp.status_code == 201
    body = resp.get_json()
    assert body["currency"] == "EUR"
    assert body["active"] is False


def test_create_watch_validation_errors_are_400_with_error_list(client):
    resp = client.post("/api/watches", json={"target_price": "not-a-number"})

    assert resp.status_code == 400
    errors = resp.get_json()["errors"]
    assert isinstance(errors, list) and errors
    assert any("url" in message for message in errors)
    assert any("target_price" in message for message in errors)


def test_create_watch_rejects_missing_body(client):
    resp = client.post(
        "/api/watches",
        data="not json",
        content_type="application/json",
    )

    assert resp.status_code == 400
    assert resp.get_json()["errors"]


# ---------------------------------------------------------------- list


def test_list_returns_only_active_watches_newest_first(client):
    assert _create(client, url="https://ebay.test/i/OLD", target=10).status_code == 201
    assert _create(client, url="https://ebay.test/i/NEW", target=20).status_code == 201
    assert (
        _create(client, url="https://ebay.test/i/OFF", target=30, active=False).status_code
        == 201
    )

    resp = client.get("/api/watches")
    assert resp.status_code == 200
    rows = resp.get_json()

    urls = [row["url"] for row in rows]
    assert urls == ["https://ebay.test/i/NEW", "https://ebay.test/i/OLD"]
    assert all(row["active"] is True for row in rows)


def test_list_is_empty_on_a_fresh_app(client):
    assert client.get("/api/watches").get_json() == []


# ---------------------------------------------------------------- delete


def test_delete_watch_returns_204_with_empty_body(client):
    watch_id = _create(client, url="https://ebay.test/i/DEL", target=42).get_json()["id"]

    resp = client.delete(f"/api/watches/{watch_id}")

    assert resp.status_code == 204
    assert resp.get_data(as_text=True) == ""
    assert client.get("/api/watches").get_json() == []


def test_delete_unknown_watch_returns_404(client):
    assert client.delete("/api/watches/424242").status_code == 404


def test_delete_cascades_to_watch_alerts(client, conn, monkeypatch):
    watch_id = _create(client, url="https://ebay.test/i/CASCADE", target=100).get_json()["id"]
    stub = _StubFetcher(price_cents=5000)  # $50.00 < $100 target
    monkeypatch.setattr("app.watches.make_fetcher", lambda *a, **k: stub)

    assert client.post(f"/api/watches/{watch_id}/check").status_code == 200
    assert conn.execute(
        "SELECT COUNT(*) AS n FROM watch_alert WHERE watch_id = ?", (watch_id,)
    ).fetchone()["n"] == 1

    assert client.delete(f"/api/watches/{watch_id}").status_code == 204
    assert conn.execute(
        "SELECT COUNT(*) AS n FROM watch_alert WHERE watch_id = ?", (watch_id,)
    ).fetchone()["n"] == 0


# ---------------------------------------------------------------- check


def test_check_records_alert_when_price_drops_below_target(client, conn, monkeypatch):
    watch_id = _create(client, url="https://ebay.test/i/DROP", target=100).get_json()["id"]
    stub = _StubFetcher(price_cents=8000)
    monkeypatch.setattr("app.watches.make_fetcher", lambda *a, **k: stub)

    resp = client.post(f"/api/watches/{watch_id}/check")

    assert resp.status_code == 200
    body = resp.get_json()
    assert body["target_price"] == 100.0
    assert body["price"] == 80.0
    alert = body["alert"]
    assert alert is not None
    assert alert["watch_id"] == watch_id
    assert alert["new_price"] == 80.0
    assert alert["old_price"] == 100.0
    assert alert["created_at"]

    stored = conn.execute(
        "SELECT COUNT(*) AS n FROM watch_alert WHERE watch_id = ?", (watch_id,)
    ).fetchone()["n"]
    assert stored == 1
    assert stub.calls and stub.calls[0]["url"] == "https://ebay.test/i/DROP"


def test_check_without_a_drop_returns_explicit_no_alert(client, conn, monkeypatch):
    watch_id = _create(client, url="https://ebay.test/i/FLAT", target=100).get_json()["id"]
    stub = _StubFetcher(price_cents=12000)  # above target: no alert
    monkeypatch.setattr("app.watches.make_fetcher", lambda *a, **k: stub)

    resp = client.post(f"/api/watches/{watch_id}/check")

    assert resp.status_code == 200
    body = resp.get_json()
    assert body["price"] == 120.0
    assert "alert" in body
    assert body["alert"] is None

    assert conn.execute(
        "SELECT COUNT(*) AS n FROM watch_alert WHERE watch_id = ?", (watch_id,)
    ).fetchone()["n"] == 0


def test_check_at_exactly_the_target_price_is_not_a_drop(client, conn, monkeypatch):
    watch_id = _create(client, url="https://ebay.test/i/EQUAL", target=100).get_json()["id"]
    stub = _StubFetcher(price_cents=10000)
    monkeypatch.setattr("app.watches.make_fetcher", lambda *a, **k: stub)

    body = client.post(f"/api/watches/{watch_id}/check").get_json()

    assert body["price"] == 100.0
    assert body["alert"] is None
    assert conn.execute(
        "SELECT COUNT(*) AS n FROM watch_alert WHERE watch_id = ?", (watch_id,)
    ).fetchone()["n"] == 0


def test_check_unknown_watch_returns_404(client):
    assert client.post("/api/watches/999999/check").status_code == 404


def test_check_uses_the_seeded_fetcher_by_default(client, monkeypatch):
    """With no stub the route builds the app's configured (offline) fetcher."""
    watch_id = _create(client, url="https://ebay.test/i/SEEDED", target=100).get_json()["id"]
    seen: dict = {}

    import app.watches as watches

    real = watches.make_fetcher

    def _spy(mode, seed=42, *, clock=None):
        seen["mode"] = mode
        seen["seed"] = seed
        seen["clock"] = clock
        return real(mode, seed, clock=clock)

    monkeypatch.setattr("app.watches.make_fetcher", _spy)

    resp = client.post(f"/api/watches/{watch_id}/check")

    assert resp.status_code == 200
    assert seen["mode"] == "seeded"
    assert seen["seed"] == 42
    assert seen["clock"] is not None  # the app's clock seam
    body = resp.get_json()
    assert isinstance(body["price"], float)
    assert body["alert"] is None or body["alert"]["watch_id"] == watch_id


def test_check_payload_is_json_serializable(client, monkeypatch):
    watch_id = _create(client, url="https://ebay.test/i/SERIAL", target=100).get_json()["id"]
    monkeypatch.setattr(
        "app.watches.make_fetcher", lambda *a, **k: _StubFetcher(price_cents=1010)
    )

    resp = client.post(f"/api/watches/{watch_id}/check")

    assert resp.mimetype == "application/json"
    json.dumps(resp.get_json())  # no sqlite3.Row / Decimal leaked through


# ---------------------------------------------------------------- JSON watch API


@pytest.fixture()
def watch_app(tmp_path):
    return create_app(overrides={"DB_PATH": str(tmp_path / "watches.db")})


@pytest.fixture()
def watch_client(watch_app):
    return watch_app.test_client()


def _create_watch(watch_client, name="Vintage Omega Seamaster", target=45000):
    return watch_client.post(
        "/api/watches", json={"item_name": name, "target_price_cents": target}
    )


# ---------------------------------------------------------------- create


def test_create_watch_returns_201_and_the_created_watch(watch_client):
    resp = _create_watch(watch_client, name="  Omega Seamaster  ", target=45000)

    assert resp.status_code == 201
    body = resp.get_json()
    assert body["id"] > 0
    assert body["item_name"] == "Omega Seamaster"  # stripped
    assert body["target_price_cents"] == 45000
    assert "created_at" in body


def test_create_watch_then_list_contains_it(watch_client):
    created = _create_watch(watch_client, name="Rolex Submariner", target=82500).get_json()

    resp = watch_client.get("/api/watches")

    assert resp.status_code == 200
    rows = resp.get_json()
    assert [row["id"] for row in rows] == [created["id"]]
    assert rows[0]["item_name"] == "Rolex Submariner"
    assert "triggered" in rows[0]


# ---------------------------------------------------------------- validation (400)


@pytest.mark.parametrize(
    "payload",
    [
        {},  # nothing at all
        {"item_name": "", "target_price_cents": 1000},
        {"item_name": "   ", "target_price_cents": 1000},
        {"item_name": None, "target_price_cents": 1000},
        {"item_name": 7, "target_price_cents": 1000},
        {"item_name": "Omega"},  # price missing
        {"item_name": "Omega", "target_price_cents": 0},
        {"item_name": "Omega", "target_price_cents": -1},
        {"item_name": "Omega", "target_price_cents": "1000"},
        {"item_name": "Omega", "target_price_cents": 10.5},
        {"item_name": "Omega", "target_price_cents": True},
    ],
)
def test_create_watch_rejects_bad_payloads(watch_client, payload):
    resp = watch_client.post("/api/watches", json=payload)

    assert resp.status_code == 400
    assert "error" in resp.get_json()


def test_bad_payload_creates_nothing(watch_client):
    _create_watch(watch_client, target=0)

    assert watch_client.get("/api/watches").get_json() == []


# ---------------------------------------------------------------- delete


def test_delete_watch_removes_it(watch_client):
    watch_id = _create_watch(watch_client).get_json()["id"]

    resp = watch_client.delete(f"/api/watches/{watch_id}")

    assert resp.status_code == 200
    assert watch_client.get("/api/watches").get_json() == []


def test_delete_unknown_watch_is_404(watch_client):
    resp = watch_client.delete("/api/watches/424242")

    assert resp.status_code == 404
    assert "error" in resp.get_json()


# ---------------------------------------------------------------- trigger boundary


def _set_current(watch_app, watch_id, cents):
    watch_app.db_conn.execute(
        "UPDATE watches SET current_price_cents = ? WHERE id = ?", (cents, watch_id)
    )
    watch_app.db_conn.commit()


def _listed(watch_client, watch_id):
    return next(
        row
        for row in watch_client.get("/api/watches").get_json()
        if row["id"] == watch_id
    )


def test_equal_price_triggers(watch_app, watch_client):
    watch_id = _create_watch(watch_client, target=45000).get_json()["id"]
    _set_current(watch_app, watch_id, 45000)

    assert _listed(watch_client, watch_id)["triggered"] is True


def test_below_target_triggers(watch_app, watch_client):
    watch_id = _create_watch(watch_client, target=45000).get_json()["id"]
    _set_current(watch_app, watch_id, 44999)

    assert _listed(watch_client, watch_id)["triggered"] is True


def test_above_target_does_not_trigger(watch_app, watch_client):
    watch_id = _create_watch(watch_client, target=45000).get_json()["id"]
    _set_current(watch_app, watch_id, 45001)

    assert _listed(watch_client, watch_id)["triggered"] is False


def test_inactive_watch_does_not_trigger_even_at_target(watch_app, watch_client):
    watch_id = _create_watch(watch_client, target=45000).get_json()["id"]
    _set_current(watch_app, watch_id, 45000)
    watch_app.db_conn.execute("UPDATE watches SET active = 0 WHERE id = ?", (watch_id,))
    watch_app.db_conn.commit()

    assert _listed(watch_client, watch_id)["triggered"] is False


def _watch(watch_app, watch_id):
    """Re-read the stored watch row (fresh, post-``UPDATE`` state)."""
    from app.models import get_watch

    return get_watch(watch_app.db_conn, watch_id)


def test_evaluate_watch_true_at_the_target(watch_app, watch_client):
    """``evaluate_watch`` is the pure predicate the API surfaces."""
    watch_id = _create_watch(watch_client, target=45000).get_json()["id"]
    _set_current(watch_app, watch_id, 45000)

    assert evaluate_watch(_watch(watch_app, watch_id)) is True


def test_evaluate_watch_false_above_the_target(watch_app, watch_client):
    watch_id = _create_watch(watch_client, target=45000).get_json()["id"]
    _set_current(watch_app, watch_id, 45001)

    assert evaluate_watch(_watch(watch_app, watch_id)) is False


def test_evaluate_watch_false_when_inactive(watch_app, watch_client):
    watch_id = _create_watch(watch_client, target=45000).get_json()["id"]
    _set_current(watch_app, watch_id, 45000)
    watch_app.db_conn.execute("UPDATE watches SET active = 0 WHERE id = ?", (watch_id,))
    watch_app.db_conn.commit()

    assert evaluate_watch(_watch(watch_app, watch_id)) is False