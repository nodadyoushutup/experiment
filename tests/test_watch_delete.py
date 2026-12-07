"""DELETE /api/watches/<id> coverage (EXPERIMENT-22).

AC-001 / AC-002 / AC-003: successful deletion returns 204 and removes the
watch; unknown ids return 404. Uses the Flask test client only.
"""

from __future__ import annotations


def _create(client, url: str = "https://ebay.test/i/DEL1", target: float = 100.0):
    return client.post("/api/watches", json={"url": url, "target_price": target})


def test_delete_watch_returns_204(client, conn):
    created = _create(client)
    assert created.status_code == 201
    watch_id = created.get_json()["id"]

    resp = client.delete(f"/api/watches/{watch_id}")

    assert resp.status_code == 204
    assert resp.get_data(as_text=True) == ""
    assert conn.execute(
        "SELECT COUNT(*) AS n FROM watch WHERE id = ?", (watch_id,)
    ).fetchone()["n"] == 0
    listed = client.get("/api/watches").get_json()
    assert all(row["id"] != watch_id for row in listed)


def test_delete_unknown_watch_returns_404(client):
    resp = client.delete("/api/watches/999")

    assert resp.status_code == 404
    body = resp.get_json()
    assert body is not None
    assert "error" in body


def test_delete_watch_trailing_slash(client, conn):
    created = _create(client, url="https://ebay.test/i/DEL2")
    assert created.status_code == 201
    watch_id = created.get_json()["id"]

    resp = client.delete(f"/api/watches/{watch_id}/")

    assert resp.status_code == 204
    assert conn.execute(
        "SELECT COUNT(*) AS n FROM watch WHERE id = ?", (watch_id,)
    ).fetchone()["n"] == 0