"""GET /api/watches?currency= filter (EXPERIMENT-47)."""

from __future__ import annotations


def _create(client, url: str, currency: str = "USD", active: bool = True):
    return client.post(
        "/api/watches",
        json={
            "url": url,
            "target_price": 10,
            "currency": currency,
            "active": active,
        },
    )


def test_currency_filters_case_insensitive(client):
    assert _create(client, "https://ebay.test/usd", "USD").status_code == 201
    assert _create(client, "https://ebay.test/eur", "EUR").status_code == 201
    body = client.get("/api/watches?currency=usd").get_json()
    assert len(body) == 1
    assert body[0]["currency"] == "USD"


def test_invalid_currency_400(client):
    r = client.get("/api/watches?currency=US")
    assert r.status_code == 400
    assert "errors" in r.get_json()


def test_currency_with_active_and_limit(client):
    assert _create(client, "https://ebay.test/a", "USD", active=True).status_code == 201
    assert _create(client, "https://ebay.test/b", "USD", active=True).status_code == 201
    assert _create(client, "https://ebay.test/c", "USD", active=False).status_code == 201
    body = client.get("/api/watches?currency=USD&active=true&limit=1&offset=0").get_json()
    assert len(body) == 1
    assert body[0]["currency"] == "USD"
    assert body[0]["active"] is True


def test_absent_currency_unchanged(client):
    assert _create(client, "https://ebay.test/usd2", "USD").status_code == 201
    assert _create(client, "https://ebay.test/eur2", "EUR").status_code == 201
    body = client.get("/api/watches?active=all").get_json()
    assert {row["currency"] for row in body} >= {"USD", "EUR"}
