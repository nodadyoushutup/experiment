"""GET /api/watches/<id> coverage (EXPERIMENT-24).

AC-001 / AC-002 / AC-003: known id returns 200 with list-item JSON shape;
unknown id returns 404 with an error key. Flask test client only.
"""

from __future__ import annotations


def test_get_watch_returns_200(client):
    created = client.post(
        "/api/watches",
        json={"url": "https://ebay.test/i/GET1", "target_price": 42.5, "currency": "EUR"},
    )
    assert created.status_code == 201
    watch_id = created.get_json()["id"]

    resp = client.get(f"/api/watches/{watch_id}")

    assert resp.status_code == 200
    body = resp.get_json()
    assert body["id"] == watch_id
    assert body["url"] == "https://ebay.test/i/GET1"
    assert body["target_price"] == 42.5
    assert body["currency"] == "EUR"
    assert body["active"] is True
    assert body["created_at"]


def test_get_unknown_watch_returns_404(client):
    resp = client.get("/api/watches/999")

    assert resp.status_code == 404
    body = resp.get_json()
    assert body is not None
    assert "error" in body
