"""GET /api/watches/summary scope filters (EXPERIMENT-99).

``POST /api/watches/check`` auto-deactivates triggered watches, so the summary
must aggregate over the same ``active``/``q``/``currency``/``has_current_price``
scope as ``GET /api/watches`` instead of every ``watch`` row.
"""

from __future__ import annotations


def _create(client, url, target=10.0, currency="USD", active=True):
    resp = client.post(
        "/api/watches",
        json={
            "url": url,
            "target_price": target,
            "currency": currency,
            "active": active,
        },
    )
    assert resp.status_code == 201
    return resp.get_json()["id"]


def _two_watches_one_inactive(client, conn):
    """Two watches; the second is deactivated and priced, mimicking a trigger."""
    keep = _create(client, "https://ebay.test/i/keep", target=100)
    gone = _create(client, "https://ebay.test/i/gone", target=50)
    conn.execute("UPDATE watch SET active = 0 WHERE id = ?", (gone,))
    conn.execute("UPDATE watch SET current_price_cents = 4000 WHERE id = ?", (gone,))
    conn.execute("UPDATE watch SET current_price_cents = 7000 WHERE id = ?", (keep,))
    conn.commit()
    return keep, gone


def test_summary_defaults_to_active_only(client, conn):
    _two_watches_one_inactive(client, conn)
    resp = client.get("/api/watches/summary")
    assert resp.status_code == 200
    body = resp.get_json()
    assert body["watch_count"] == 1
    assert body["priced_watch_count"] == 1
    assert body["total_current_value"] == 70.0
    assert body["targeted_watch_count"] == 1
    assert body["total_target_value"] == 100.0
    assert body["total_savings_vs_target"] == 30.0


def test_summary_active_all_counts_every_watch(client, conn):
    _two_watches_one_inactive(client, conn)
    resp = client.get("/api/watches/summary?active=all")
    assert resp.status_code == 200
    body = resp.get_json()
    assert body["watch_count"] == 2
    assert body["priced_watch_count"] == 2
    assert body["total_current_value"] == 110.0
    assert body["targeted_watch_count"] == 2
    assert body["total_target_value"] == 150.0
    assert body["total_savings_vs_target"] == 40.0


def test_summary_active_false_counts_inactive_only(client, conn):
    _two_watches_one_inactive(client, conn)
    resp = client.get("/api/watches/summary?active=0")
    assert resp.status_code == 200
    body = resp.get_json()
    assert body["watch_count"] == 1
    assert body["priced_watch_count"] == 1
    assert body["total_current_value"] == 40.0
    assert body["total_target_value"] == 50.0
    assert body["total_savings_vs_target"] == 10.0


def test_summary_currency_scopes_totals(client, conn):
    _create(client, "https://ebay.test/i/usd", target=100, currency="USD")
    _create(client, "https://ebay.test/i/eur", target=30, currency="EUR")
    resp = client.get("/api/watches/summary?currency=eur")
    assert resp.status_code == 200
    body = resp.get_json()
    assert body["watch_count"] == 1
    assert body["total_target_value"] == 30.0
    assert body["targeted_watch_count"] == 1


def test_summary_invalid_active_returns_400(client):
    resp = client.get("/api/watches/summary?active=maybe")
    assert resp.status_code == 400
    assert resp.get_json()["errors"] == ["active must be 1, 0, true, false, or all"]


def test_summary_invalid_currency_returns_400(client):
    resp = client.get("/api/watches/summary?currency=eu")
    assert resp.status_code == 400
    assert resp.get_json()["errors"] == [
        "currency must be a 3-letter alphabetic code"
    ]


def test_summary_invalid_has_current_price_returns_400(client):
    resp = client.get("/api/watches/summary?has_current_price=maybe")
    assert resp.status_code == 400
    assert resp.get_json()["errors"] == [
        "has_current_price must be 1, 0, true, or false"
    ]


def test_summary_ignores_paging_and_sort_params(client, conn):
    _two_watches_one_inactive(client, conn)
    resp = client.get(
        "/api/watches/summary?limit=1&offset=5&sort=bogus&order=bogus&active=all"
    )
    assert resp.status_code == 200
    body = resp.get_json()
    # Paging/sort are ignored rather than validated or applied.
    assert body["watch_count"] == 2
    assert body["total_target_value"] == 150.0
