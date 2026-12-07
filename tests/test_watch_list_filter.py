"""GET /api/watches?active= filter coverage (EXPERIMENT-26)."""

from __future__ import annotations


def _create(client, url: str, target: float = 10.0, active: bool = True):
    return client.post(
        "/api/watches",
        json={"url": url, "target_price": target, "active": active},
    )


def test_default_lists_only_active(client):
    assert _create(client, "https://ebay.test/i/A1", active=True).status_code == 201
    assert _create(client, "https://ebay.test/i/A0", active=False).status_code == 201
    body = client.get("/api/watches").get_json()
    assert len(body) == 1
    assert body[0]["url"] == "https://ebay.test/i/A1"
    assert body[0]["active"] is True


def test_active_0_lists_only_inactive(client):
    assert _create(client, "https://ebay.test/i/B1", active=True).status_code == 201
    assert _create(client, "https://ebay.test/i/B0", active=False).status_code == 201
    body = client.get("/api/watches?active=0").get_json()
    assert len(body) == 1
    assert body[0]["url"] == "https://ebay.test/i/B0"
    assert body[0]["active"] is False


def test_active_all_lists_both(client):
    assert _create(client, "https://ebay.test/i/C1", active=True).status_code == 201
    assert _create(client, "https://ebay.test/i/C0", active=False).status_code == 201
    body = client.get("/api/watches?active=all").get_json()
    urls = {row["url"] for row in body}
    assert urls == {"https://ebay.test/i/C1", "https://ebay.test/i/C0"}


def test_invalid_active_returns_400(client):
    resp = client.get("/api/watches?active=nope")
    assert resp.status_code == 400
    assert isinstance(resp.get_json()["errors"], list)
