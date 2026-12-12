"""Oversized money values are validation errors, not ``sqlite3.OverflowError`` 500s.

A price scaled to cents above SQLite's signed 64-bit INTEGER bound cannot be
bound into ``price_cents`` / ``current_price_cents``: the statement raises
``sqlite3.OverflowError`` and the request becomes a 500 instead of the
documented 400 (form re-render) / 400 JSON error. These tests lock the bound
reuse of :data:`app.db.MAX_SQLITE_INT` on both write paths (listing form,
watch JSON API) plus the defensive bound at the two watch price-bind sites, so
a fetched out-of-range price degrades to "no usable price" instead of 500.
"""

from __future__ import annotations

from app.db import MAX_SQLITE_INT
from app.routes import _parse_price
from app.watches import _validate, _validate_patch

#: Far past the bound (``1e30 * 100`` cents), still a finite float.
_OVER = 1e30

#: Comfortably inside / outside the bound, used for the boundary assertions.
#: ``MAX_SQLITE_INT / 100`` as a float is one cent past the bound, so the
#: accepted value is pulled back by :data:`_MARGIN` cents.
_MARGIN = 2**20
_AT_BOUND = (MAX_SQLITE_INT - _MARGIN) / 100
_PAST_BOUND = (MAX_SQLITE_INT + _MARGIN) / 100


def _listing_form(price: str, url: str = "https://example.com/1") -> dict:
    return {
        "title": "Camera",
        "marketplace": "ebay",
        "url": url,
        "price": price,
    }


def _watch_row(conn, url: str):
    return conn.execute("SELECT * FROM watch WHERE url = ?", (url,)).fetchone()


# ---------------------------------------------------------------- parse unit


def test_parse_price_rejects_oversized_value():
    assert _parse_price("1e30") is None


def test_parse_price_keeps_valid_values():
    assert _parse_price("45.00") == 4500
    assert _parse_price(str(_AT_BOUND)) == int(round(_AT_BOUND * 100))


# ---------------------------------------------------------------- listing form


def _count_listings(app) -> int:
    return app.db_conn.execute("SELECT COUNT(*) FROM listing").fetchone()[0]


def test_create_listing_oversized_price_shows_error_and_writes_nothing(app, client):
    before = _count_listings(app)

    resp = client.post("/listings", data=_listing_form("1e30"))

    assert resp.status_code == 200
    assert "Price must be a number" in resp.get_data(as_text=True)
    assert _count_listings(app) == before


def test_update_listing_oversized_price_shows_error_and_keeps_price(app, client):
    client.post("/listings", data=_listing_form("10.00", url="https://example.com/u"))
    row = app.db_conn.execute(
        "SELECT id, price_cents FROM listing WHERE url = ?", ("https://example.com/u",)
    ).fetchone()
    assert row["price_cents"] == 1000

    resp = client.post(
        f"/listings/{row['id']}",
        data=_listing_form("1e30", url="https://example.com/u"),
    )

    assert resp.status_code == 200
    assert "Price must be a number" in resp.get_data(as_text=True)
    after = app.db_conn.execute(
        "SELECT price_cents FROM listing WHERE id = ?", (row["id"],)
    ).fetchone()
    assert after["price_cents"] == 1000


def test_create_listing_valid_price_still_stores_cents(client, conn):
    resp = client.post(
        "/listings", data=_listing_form("45.00", url="https://example.com/v")
    )

    assert resp.status_code == 302  # success redirects to the listing detail
    row = conn.execute(
        "SELECT price_cents FROM listing WHERE url = ?", ("https://example.com/v",)
    ).fetchone()
    assert row is not None
    assert row["price_cents"] == 4500


# ---------------------------------------------------------------- watch API


def test_create_watch_oversized_target_price_returns_400(client, conn):
    resp = client.post(
        "/api/watches", json={"url": "https://ebay.test/i/BIG1", "target_price": _OVER}
    )

    assert resp.status_code == 400
    errors = resp.get_json()["errors"]
    assert isinstance(errors, list)
    assert any("target_price" in message for message in errors)
    assert _watch_row(conn, "https://ebay.test/i/BIG1") is None


def test_patch_watch_oversized_target_price_returns_400(client, conn):
    created = client.post(
        "/api/watches", json={"url": "https://ebay.test/i/BIG2", "target_price": 100}
    )
    assert created.status_code == 201
    watch_id = created.get_json()["id"]

    resp = client.patch(f"/api/watches/{watch_id}", json={"target_price": _OVER})

    assert resp.status_code == 400
    errors = resp.get_json()["errors"]
    assert isinstance(errors, list)
    assert any("target_price" in message for message in errors)
    row = _watch_row(conn, "https://ebay.test/i/BIG2")
    assert float(row["target_price"]) == 100.0


def test_create_watch_valid_target_prices_still_succeed(client):
    resp = client.post(
        "/api/watches", json={"url": "https://ebay.test/i/OK1", "target_price": 42.5}
    )
    assert resp.status_code == 201
    assert resp.get_json()["target_price"] == 42.5

    zero = client.post(
        "/api/watches", json={"url": "https://ebay.test/i/OK2", "target_price": 0}
    )
    assert zero.status_code == 201
    assert zero.get_json()["target_price"] == 0


# ---------------------------------------------------------------- boundary


def test_validate_accepts_at_bound_and_rejects_past_bound():
    fields, errors = _validate(
        {"url": "https://ebay.test/i/BOUND", "target_price": _AT_BOUND}
    )
    assert errors == []
    assert int(round(fields["target_price"] * 100)) <= MAX_SQLITE_INT

    _fields, errors = _validate(
        {"url": "https://ebay.test/i/BOUND", "target_price": _PAST_BOUND}
    )
    assert errors == ["target_price is too large"]


def test_validate_patch_accepts_at_bound_and_rejects_past_bound():
    fields, errors = _validate_patch({"target_price": _AT_BOUND})
    assert errors == []
    assert int(round(fields["target_price"] * 100)) <= MAX_SQLITE_INT

    _fields, errors = _validate_patch({"target_price": _PAST_BOUND})
    assert errors == ["target_price is too large"]


# ---------------------------------------------------------------- price binds


def test_check_never_500s_for_a_watch_at_the_bound(client, conn):
    created = client.post(
        "/api/watches",
        json={"url": "https://ebay.test/i/CHECK-BOUND", "target_price": _AT_BOUND},
    )
    assert created.status_code == 201
    watch_id = created.get_json()["id"]

    resp = client.post(f"/api/watches/{watch_id}/check")

    assert resp.status_code < 500
    stored = conn.execute(
        "SELECT current_price_cents FROM watch WHERE id = ?", (watch_id,)
    ).fetchone()
    if stored["current_price_cents"] is not None:
        assert stored["current_price_cents"] <= MAX_SQLITE_INT


def test_check_watches_never_500s_for_a_watch_at_the_bound(client):
    created = client.post(
        "/api/watches",
        json={"url": "https://ebay.test/i/SWEEP-BOUND", "target_price": _AT_BOUND},
    )
    assert created.status_code == 201

    resp = client.post("/api/watches/check")

    assert resp.status_code == 200


def test_check_with_oversized_fetched_price_reports_no_price(client, conn, monkeypatch):
    from tests.test_watches import _StubFetcher

    created = client.post(
        "/api/watches",
        json={"url": "https://ebay.test/i/FETCH-BIG", "target_price": 100},
    )
    watch_id = created.get_json()["id"]
    monkeypatch.setattr(
        "app.watches.make_fetcher",
        lambda *a, **k: _StubFetcher(price_cents=MAX_SQLITE_INT + 1),
    )

    resp = client.post(f"/api/watches/{watch_id}/check")

    assert resp.status_code == 200
    body = resp.get_json()
    assert body["price"] is None
    assert body["alert"] is None
    stored = conn.execute(
        "SELECT current_price_cents FROM watch WHERE id = ?", (watch_id,)
    ).fetchone()
    assert stored["current_price_cents"] is None


def test_check_watches_with_oversized_fetched_price_reports_no_price(
    client, conn, monkeypatch
):
    from tests.test_watches import _StubFetcher

    created = client.post(
        "/api/watches",
        json={"url": "https://ebay.test/i/SWEEP-BIG", "target_price": 100},
    )
    watch_id = created.get_json()["id"]
    monkeypatch.setattr(
        "app.watches.make_fetcher",
        lambda *a, **k: _StubFetcher(price_cents=MAX_SQLITE_INT + 1),
    )

    resp = client.post("/api/watches/check")

    assert resp.status_code == 200
    assert resp.get_json()["triggered"] == []
    stored = conn.execute(
        "SELECT current_price_cents FROM watch WHERE id = ?", (watch_id,)
    ).fetchone()
    assert stored["current_price_cents"] is None
    assert (
        conn.execute(
            "SELECT COUNT(*) FROM watch_alert WHERE watch_id = ?", (watch_id,)
        ).fetchone()[0]
        == 0
    )
