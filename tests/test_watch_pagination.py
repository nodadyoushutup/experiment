"""GET /api/watches?limit=&offset= pagination."""

from __future__ import annotations


def _create(client, n: int):
    for i in range(n):
        assert (
            client.post(
                "/api/watches",
                json={"url": f"https://ebay.test/{i}", "target_price": i + 1},
            ).status_code
            == 201
        )


def test_limit_returns_page(client):
    _create(client, 5)
    rows = client.get("/api/watches?limit=2").get_json()
    assert len(rows) == 2


def test_offset_skips_rows(client):
    _create(client, 4)
    first = client.get("/api/watches?limit=2&offset=0").get_json()
    second = client.get("/api/watches?limit=2&offset=2").get_json()
    assert len(first) == 2 and len(second) == 2
    assert {r["id"] for r in first}.isdisjoint({r["id"] for r in second})


def test_invalid_limit_and_offset_are_400(client):
    assert client.get("/api/watches?limit=0").status_code == 400
    assert client.get("/api/watches?limit=101").status_code == 400
    assert client.get("/api/watches?offset=-1").get_json()["errors"]
