"""GET /api/watches?sort=&order= whitelist ordering."""

from __future__ import annotations


def _create(client, url: str, target: float):
    return client.post("/api/watches", json={"url": url, "target_price": target})


def test_default_sort_is_created_at_desc(client):
    assert _create(client, "https://ebay.test/a", 10).status_code == 201
    assert _create(client, "https://ebay.test/b", 20).status_code == 201
    urls = [r["url"] for r in client.get("/api/watches").get_json()]
    assert urls == ["https://ebay.test/b", "https://ebay.test/a"]


def test_sort_target_price_asc(client):
    assert _create(client, "https://ebay.test/hi", 90).status_code == 201
    assert _create(client, "https://ebay.test/lo", 10).status_code == 201
    rows = client.get("/api/watches?sort=target_price&order=asc").get_json()
    assert [r["target_price"] for r in rows] == [10.0, 90.0]


def test_sort_url_asc(client):
    assert _create(client, "https://ebay.test/z", 1).status_code == 201
    assert _create(client, "https://ebay.test/a", 1).status_code == 201
    urls = [
        r["url"]
        for r in client.get("/api/watches?sort=url&order=asc").get_json()
    ]
    assert urls == ["https://ebay.test/a", "https://ebay.test/z"]


def test_invalid_sort_and_order_are_400(client):
    assert client.get("/api/watches?sort=bogus").status_code == 400
    assert client.get("/api/watches?order=sideways").get_json()["errors"]


def test_sort_combines_with_q(client):
    assert _create(client, "https://ebay.test/omega-hi", 50).status_code == 201
    assert _create(client, "https://ebay.test/omega-lo", 5).status_code == 201
    assert _create(client, "https://ebay.test/other", 1).status_code == 201
    rows = client.get(
        "/api/watches?q=omega&sort=target_price&order=asc"
    ).get_json()
    assert [r["url"] for r in rows] == [
        "https://ebay.test/omega-lo",
        "https://ebay.test/omega-hi",
    ]
