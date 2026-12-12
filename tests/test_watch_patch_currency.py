"""PATCH currency coverage (EXPERIMENT-29)."""

from __future__ import annotations


def test_patch_currency_returns_200(client):
    created = client.post(
        "/api/watches",
        json={"url": "https://ebay.test/i/CUR1", "target_price": 10},
    )
    assert created.status_code == 201
    watch_id = created.get_json()["id"]
    resp = client.patch(f"/api/watches/{watch_id}", json={"currency": "EUR"})
    assert resp.status_code == 200
    assert resp.get_json()["currency"] == "EUR"


def test_patch_blank_currency_returns_400(client):
    created = client.post(
        "/api/watches",
        json={"url": "https://ebay.test/i/CUR0", "target_price": 10},
    )
    watch_id = created.get_json()["id"]
    resp = client.patch(f"/api/watches/{watch_id}", json={"currency": ""})
    assert resp.status_code == 400
    assert isinstance(resp.get_json()["errors"], list)


def _watch(client, url: str) -> str:
    created = client.post("/api/watches", json={"url": url, "target_price": 10})
    assert created.status_code == 201
    return created.get_json()["id"]


def test_patch_word_currency_returns_400(client):
    watch_id = _watch(client, "https://ebay.test/i/CURWORD")
    resp = client.patch(f"/api/watches/{watch_id}", json={"currency": "dollars"})
    assert resp.status_code == 400
    assert isinstance(resp.get_json()["errors"], list)


def test_patch_two_letter_currency_returns_400(client):
    watch_id = _watch(client, "https://ebay.test/i/CUR2")
    resp = client.patch(f"/api/watches/{watch_id}", json={"currency": "US"})
    assert resp.status_code == 400
    assert isinstance(resp.get_json()["errors"], list)


def test_patch_lowercase_currency_returns_200(client):
    watch_id = _watch(client, "https://ebay.test/i/CUREUR")
    resp = client.patch(f"/api/watches/{watch_id}", json={"currency": "eur"})
    assert resp.status_code == 200
    assert resp.get_json()["currency"] == "eur"
