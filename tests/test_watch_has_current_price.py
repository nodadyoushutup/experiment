"""GET /api/watches?has_current_price= filter (EXPERIMENT-85).

``has_current_price=true`` keeps only watches whose ``current_price_cents``
has been set by a sweep (``IS NOT NULL``); ``=false`` keeps only the watches
never priced (``IS NULL``). Absent/empty means no filter; invalid values are
``400`` with an ``errors`` list.
"""

from __future__ import annotations


def _create(client, url: str, **extra):
    return client.post(
        "/api/watches",
        json={"url": url, "target_price": 10, **extra},
    )


def _price_watch(conn, watch_id: int, cents: int) -> None:
    conn.execute(
        "UPDATE watch SET current_price_cents = ? WHERE id = ?", (cents, watch_id)
    )
    conn.commit()


def test_true_returns_only_priced_watches(client, conn):
    r1 = _create(client, "https://ebay.test/priced")
    _create(client, "https://ebay.test/unpriced")
    priced_id = r1.get_json()["id"]
    _price_watch(conn, priced_id, 1234)

    body = client.get("/api/watches?active=all&has_current_price=true").get_json()
    assert len(body) == 1
    assert body[0]["id"] == priced_id
    assert body[0]["current_price"] == 12.34


def test_false_returns_only_never_priced_watches(client, conn):
    r1 = _create(client, "https://ebay.test/priced")
    r2 = _create(client, "https://ebay.test/unpriced")
    unpriced_id = r2.get_json()["id"]
    _price_watch(conn, r1.get_json()["id"], 500)

    body = client.get("/api/watches?active=all&has_current_price=false").get_json()
    assert len(body) == 1
    assert body[0]["id"] == unpriced_id
    assert body[0]["current_price"] is None


def test_absent_filter_is_unchanged(client, conn):
    r1 = _create(client, "https://ebay.test/a")
    _create(client, "https://ebay.test/b")
    _price_watch(conn, r1.get_json()["id"], 900)
    all_rows = client.get("/api/watches?active=all").get_json()
    assert len(all_rows) == 2


def test_empty_filter_is_ignored(client):
    _create(client, "https://ebay.test/a")
    rows = client.get("/api/watches?active=all&has_current_price=").get_json()
    assert len(rows) == 1


def test_combines_with_active_and_limit(client, conn):
    _create(client, "https://ebay.test/inactive-unpriced", active=False)
    r2 = _create(client, "https://ebay.test/inactive-priced", active=False)
    _price_watch(conn, r2.get_json()["id"], 100)
    r3 = _create(client, "https://ebay.test/active-priced")
    _price_watch(conn, r3.get_json()["id"], 200)

    body = client.get(
        "/api/watches?active=false&has_current_price=true"
    ).get_json()
    assert len(body) == 1
    assert body[0]["url"] == "https://ebay.test/inactive-priced"

    limited = client.get(
        "/api/watches?active=all&has_current_price=true&limit=1"
    ).get_json()
    assert len(limited) == 1


def test_invalid_value_is_400(client):
    r = client.get("/api/watches?has_current_price=maybe")
    assert r.status_code == 400
    assert "errors" in r.get_json()