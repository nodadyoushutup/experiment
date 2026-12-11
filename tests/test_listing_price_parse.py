"""Listing form price parsing: non-finite values are validation errors, not 500s."""

import pytest

from app.routes import _parse_price


@pytest.mark.parametrize("raw", ["nan", "NaN", "inf", "-inf", "Infinity", "1e999"])
def test_parse_price_rejects_non_finite(raw):
    assert _parse_price(raw) is None


@pytest.mark.parametrize(
    "raw,cents", [("45.00", 4500), ("45", 4500), (" 0 ", 0), ("0.99", 99)]
)
def test_parse_price_valid(raw, cents):
    assert _parse_price(raw) == cents


def _form(price):
    return {
        "title": "Camera",
        "marketplace": "ebay",
        "url": "https://example.com/1",
        "price": price,
    }


def _count(app):
    return app.db_conn.execute("SELECT COUNT(*) FROM listing").fetchone()[0]


@pytest.mark.parametrize("price", ["nan", "inf"])
def test_create_with_non_finite_price_shows_error(app, client, price):
    before = _count(app)
    resp = client.post("/listings", data=_form(price))
    assert resp.status_code == 200
    assert "Price must be a number" in resp.get_data(as_text=True)
    assert _count(app) == before


def test_update_with_inf_price_shows_error_and_keeps_listing(app, client):
    client.post("/listings", data=_form("10.00"))
    row = app.db_conn.execute(
        "SELECT id, price_cents FROM listing ORDER BY id DESC LIMIT 1"
    ).fetchone()
    resp = client.post(f"/listings/{row['id']}", data=_form("inf"))
    assert resp.status_code == 200
    assert "Price must be a number" in resp.get_data(as_text=True)
    after = app.db_conn.execute(
        "SELECT price_cents FROM listing WHERE id = ?", (row["id"],)
    ).fetchone()
    assert after["price_cents"] == row["price_cents"] == 1000
