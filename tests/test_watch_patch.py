"""PATCH /api/watches/<id> coverage (EXPERIMENT-25)."""

from __future__ import annotations


def _create(client, url: str = "https://ebay.test/i/PATCH1", target: float = 100.0):
    return client.post("/api/watches", json={"url": url, "target_price": target})


def test_patch_target_price_returns_200(client, conn):
    created = _create(client)
    assert created.status_code == 201
    watch_id = created.get_json()["id"]

    resp = client.patch(f"/api/watches/{watch_id}", json={"target_price": 55})

    assert resp.status_code == 200
    body = resp.get_json()
    assert body["id"] == watch_id
    assert body["target_price"] == 55
    row = conn.execute("SELECT target_price FROM watch WHERE id = ?", (watch_id,)).fetchone()
    assert float(row["target_price"]) == 55.0


def test_patch_active_false(client):
    watch_id = _create(client, url="https://ebay.test/i/PATCH2").get_json()["id"]
    resp = client.patch(f"/api/watches/{watch_id}", json={"active": False})
    assert resp.status_code == 200
    assert resp.get_json()["active"] is False


def test_patch_unknown_returns_404(client):
    resp = client.patch("/api/watches/999", json={"target_price": 10})
    assert resp.status_code == 404
    assert "error" in resp.get_json()


def test_patch_empty_body_returns_400(client):
    watch_id = _create(client, url="https://ebay.test/i/PATCH3").get_json()["id"]
    resp = client.patch(f"/api/watches/{watch_id}", json={})
    assert resp.status_code == 400
    assert isinstance(resp.get_json()["errors"], list)


def test_patch_invalid_target_price_returns_400(client):
    watch_id = _create(client, url="https://ebay.test/i/PATCH4").get_json()["id"]
    resp = client.patch(f"/api/watches/{watch_id}", json={"target_price": "nope"})
    assert resp.status_code == 400
    assert isinstance(resp.get_json()["errors"], list)
