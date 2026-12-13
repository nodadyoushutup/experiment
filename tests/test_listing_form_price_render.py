"""The listing form keeps the typed price when an error re-renders it.

Both error paths (``POST /listings`` and ``POST /listings/<id>``) hand the
template the dict built by ``app.routes._listing_form_fields()``. That dict
carried only the parsed ``price_cents`` and no raw ``price`` text, so the
template's ``form['price']`` lookup fell through to Jinja's undefined and the
input re-rendered empty: typing ``225.50`` and mistyping the URL lost the price
on the way back. These tests pin the raw text on both error paths and guard the
edit form's prefill, which builds its own ``form`` dict and already worked.

Assertions are scoped to the rendered ``name="price"`` input so a stray value
elsewhere on the page cannot make them pass.
"""

from __future__ import annotations

import re

from app import models


def _body(response) -> str:
    """Decoded response body (text, not bytes) for readable assertions."""
    return response.get_data(as_text=True)


_PRICE_INPUT_RE = re.compile(r'<input[^>]*name="price"[^>]*>')


def _price_input(body: str) -> str:
    """The rendered ``name="price"`` input tag (the price lives on one line)."""
    match = _PRICE_INPUT_RE.search(body)
    assert match, 'the form should render a name="price" input'
    return match.group(0)


def _price_value(body: str) -> str | None:
    """The ``value`` attribute of the price input; ``None`` when absent."""
    match = re.search(r'value="([^"]*)"', _price_input(body))
    return match.group(1) if match else None


def _form(**overrides) -> dict:
    """An otherwise fully valid listing form body, with per-test overrides."""
    data = {
        "title": "Seiko SKX007",
        "marketplace": "ebay",
        "url": "https://ebay.test/i/SKX7",
        "price": "225.50",
        "ends_at": "",
        "notes": "",
    }
    data.update(overrides)
    return data


# ------------------------------------------------------ create re-render


def test_create_keeps_typed_price_when_url_is_invalid(client, conn, workspace_id):
    """A schemeless URL re-renders the form with the typed price intact."""
    before = models.count_listings(conn, workspace_id)
    response = client.post("/listings", data=_form(url="ebay.test/i/X", price="225.50"))
    assert response.status_code == 200
    body = _body(response)
    assert "URL must include a scheme" in body
    assert _price_value(body) == "225.50"
    assert models.count_listings(conn, workspace_id) == before


def test_create_keeps_unparsable_price_text(client, conn, workspace_id):
    """A price that does not parse round-trips as the text the user typed."""
    before = models.count_listings(conn, workspace_id)
    response = client.post("/listings", data=_form(price="abc"))
    assert response.status_code == 200
    body = _body(response)
    assert "Price must be a number" in body
    assert _price_value(body) == "abc"
    assert models.count_listings(conn, workspace_id) == before


def test_create_empty_price_rerenders_empty_input(client, conn, workspace_id):
    """An empty price stays empty in the re-rendered form."""
    before = models.count_listings(conn, workspace_id)
    response = client.post("/listings", data=_form(price=""))
    assert response.status_code == 200
    body = _body(response)
    assert "Price must be a number" in body
    assert _price_value(body) == ""
    assert 'name="price"' in body
    assert models.count_listings(conn, workspace_id) == before


# ------------------------------------------------------ update re-render


def test_update_keeps_typed_price_and_leaves_listing_unchanged(
    client, conn, insert_listing
):
    """An invalid edit re-renders with the new price text and writes nothing."""
    listing_id = insert_listing(
        "Keep me", url="https://ebay.test/i/KEEP", price_cents=45000
    )
    response = client.post(
        f"/listings/{listing_id}",
        data=_form(title="Keep me", url="ebay.test/i/X", price="999.99"),
    )
    assert response.status_code == 200
    body = _body(response)
    assert "URL must include a scheme" in body
    assert _price_value(body) == "999.99"

    row = models.get_listing(conn, listing_id)
    assert row["price_cents"] == 45000
    assert row["url"] == "https://ebay.test/i/KEEP"
    assert row["title"] == "Keep me"


# ------------------------------------------------------ edit prefill guard


def test_edit_prefill_still_shows_price_cents_in_whole_units(client, insert_listing):
    """``GET /listings/<id>/edit`` still prefills ``price_cents`` as a price."""
    listing_id = insert_listing(
        "Omega Seamaster", url="https://ebay.test/i/OMEGA", price_cents=45000
    )
    response = client.get(f"/listings/{listing_id}/edit")
    assert response.status_code == 200
    assert _price_value(_body(response)) == "450.00"
