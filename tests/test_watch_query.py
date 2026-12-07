"""GET /api/watches?q= substring filter on url."""

from __future__ import annotations


def _create(client, url: str, target: float = 10, **extra):
    return client.post(
        "/api/watches", json={"url": url, "target_price": target, **extra}
    )


def test_q_filters_url_substring_case_insensitive(client):
    assert _create(client, "https://ebay.test/omega/1").status_code == 201
    assert _create(client, "https://ebay.test/rolex/2").status_code == 201

    resp = client.get("/api/watches?q=OmEgA")
    assert resp.status_code == 200
    urls = [row["url"] for row in resp.get_json()]
    assert urls == ["https://ebay.test/omega/1"]


def test_empty_q_ignored(client):
    assert _create(client, "https://ebay.test/a").status_code == 201
    assert _create(client, "https://ebay.test/b").status_code == 201

    resp = client.get("/api/watches?q=")
    assert resp.status_code == 200
    assert len(resp.get_json()) == 2


def test_q_combines_with_active_all(client):
    assert _create(client, "https://ebay.test/keep").status_code == 201
    assert (
        _create(client, "https://ebay.test/off", active=False).status_code == 201
    )

    active_only = client.get("/api/watches?q=ebay.test").get_json()
    assert [r["url"] for r in active_only] == ["https://ebay.test/keep"]

    both = client.get("/api/watches?active=all&q=ebay.test").get_json()
    assert {r["url"] for r in both} == {
        "https://ebay.test/keep",
        "https://ebay.test/off",
    }
