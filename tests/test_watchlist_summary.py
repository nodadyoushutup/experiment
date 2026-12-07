"""GET /api/watches/summary aggregate tests (EXPERIMENT-21)."""

from __future__ import annotations


def test_summary_empty(client, conn):
    resp = client.get("/api/watches/summary")
    assert resp.status_code == 200
    assert resp.get_json() == {
        "watch_count": 0,
        "priced_watch_count": 0,
        "total_current_value": 0.0,
        "targeted_watch_count": 0,
        "total_target_value": 0.0,
        "total_savings_vs_target": 0.0,
    }


def test_summary_mixed_priced_and_null(client, conn):
    # priced + targeted
    r1 = client.post("/api/watches", json={"url": "https://ebay.test/i/A", "target_price": 100})
    assert r1.status_code == 201
    wid1 = r1.get_json()["id"]
    conn.execute("UPDATE watch SET current_price_cents = 8000 WHERE id = ?", (wid1,))
    # target only (null current)
    r2 = client.post("/api/watches", json={"url": "https://ebay.test/i/B", "target_price": 50})
    assert r2.status_code == 201
    # leave current_price_cents null
    conn.commit()

    resp = client.get("/api/watches/summary")
    assert resp.status_code == 200
    body = resp.get_json()
    assert body["watch_count"] == 2
    assert body["priced_watch_count"] == 1
    assert body["total_current_value"] == 80.0
    assert body["targeted_watch_count"] == 2
    assert body["total_target_value"] == 150.0
    assert body["total_savings_vs_target"] == 70.0


def test_summary_all_priced(client, conn):
    for i, (target, cents) in enumerate(((40, 3000), (60, 4500)), start=1):
        r = client.post(
            "/api/watches",
            json={"url": f"https://ebay.test/i/P{i}", "target_price": target},
        )
        assert r.status_code == 201
        conn.execute(
            "UPDATE watch SET current_price_cents = ? WHERE id = ?",
            (cents, r.get_json()["id"]),
        )
    conn.commit()
    body = client.get("/api/watches/summary").get_json()
    assert body["watch_count"] == 2
    assert body["priced_watch_count"] == 2
    assert body["total_current_value"] == 75.0
    assert body["targeted_watch_count"] == 2
    assert body["total_target_value"] == 100.0
    assert body["total_savings_vs_target"] == 25.0
