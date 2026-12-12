"""Negative ``target_price`` rejection on the watch JSON API (EXPERIMENT-81).

The HTML listing form path already rejects negative prices (``_parse_price``
in ``app/routes.py`` returns ``None`` for ``value < 0``), but the JSON API's
``_validate`` / ``_validate_patch`` only checked finiteness, so
``target_price: -5`` was accepted and stored. These tests lock the 400
behavior on create and patch, and pin the still-valid boundary (zero and
positive values) so nothing regresses.
"""

from __future__ import annotations


# ---------------------------------------------------------------- create


def test_create_negative_target_price_returns_400(client, conn):
    resp = client.post(
        "/api/watches",
        json={"url": "https://ebay.test/i/NEG1", "target_price": -5},
    )

    assert resp.status_code == 400
    errors = resp.get_json()["errors"]
    assert isinstance(errors, list)
    assert any("negative" in message for message in errors)

    row = conn.execute(
        "SELECT * FROM watch WHERE url = ?", ("https://ebay.test/i/NEG1",)
    ).fetchone()
    assert row is None


def test_create_zero_target_price_still_succeeds(client, conn):
    resp = client.post(
        "/api/watches",
        json={"url": "https://ebay.test/i/ZERO", "target_price": 0},
    )

    assert resp.status_code == 201
    assert resp.get_json()["target_price"] == 0


def test_create_positive_target_price_still_succeeds(client, conn):
    resp = client.post(
        "/api/watches",
        json={"url": "https://ebay.test/i/POS", "target_price": 42.5},
    )

    assert resp.status_code == 201
    assert resp.get_json()["target_price"] == 42.5


# ---------------------------------------------------------------- patch


def test_patch_negative_target_price_returns_400(client, conn):
    created = client.post(
        "/api/watches",
        json={"url": "https://ebay.test/i/NEG2", "target_price": 100},
    )
    assert created.status_code == 201
    watch_id = created.get_json()["id"]

    resp = client.patch(
        f"/api/watches/{watch_id}", json={"target_price": -5}
    )

    assert resp.status_code == 400
    errors = resp.get_json()["errors"]
    assert isinstance(errors, list)
    assert any("negative" in message for message in errors)

    row = conn.execute(
        "SELECT target_price FROM watch WHERE id = ?", (watch_id,)
    ).fetchone()
    assert float(row["target_price"]) == 100.0