"""GET /api/watches/quota coverage (EXPERIMENT-30)."""

from __future__ import annotations


def test_quota_empty(client, resolved_config):
    resp = client.get("/api/watches/quota")
    assert resp.status_code == 200
    body = resp.get_json()
    assert body["used"] == 0
    assert body["limit"] == resolved_config["PRO_WATCH_LIMIT"]
    assert body["remaining"] == body["limit"]
    assert body["limit"] > 0


def test_quota_after_create(client, resolved_config):
    assert (
        client.post(
            "/api/watches",
            json={"url": "https://ebay.test/i/Q1", "target_price": 10},
        ).status_code
        == 201
    )
    body = client.get("/api/watches/quota").get_json()
    assert body["used"] == 1
    assert body["limit"] == resolved_config["PRO_WATCH_LIMIT"]
    assert body["remaining"] == body["limit"] - 1
