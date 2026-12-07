"""Watch JSON current_price field (EXPERIMENT-28)."""

from __future__ import annotations


def test_fresh_watch_current_price_null(client):
    resp = client.post(
        "/api/watches",
        json={"url": "https://ebay.test/i/CP0", "target_price": 10},
    )
    assert resp.status_code == 201
    assert resp.get_json()["current_price"] is None
    watch_id = resp.get_json()["id"]
    assert client.get(f"/api/watches/{watch_id}").get_json()["current_price"] is None


def test_current_price_from_cents(client, conn):
    resp = client.post(
        "/api/watches",
        json={"url": "https://ebay.test/i/CP1", "target_price": 10},
    )
    assert resp.status_code == 201
    watch_id = resp.get_json()["id"]
    conn.execute(
        "UPDATE watch SET current_price_cents = 1234 WHERE id = ?", (watch_id,)
    )
    conn.commit()
    body = client.get(f"/api/watches/{watch_id}").get_json()
    assert body["current_price"] == 12.34
