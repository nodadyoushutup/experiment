"""GET /api/alerts?type=ending_soon filter/pagination params (EXPERIMENT-75).

The ``ending_soon`` branch of ``list_alerts`` used to raise ``NameError``
(``since``/``direction``/``conn`` were undefined locals after the filter
parsing moved into ``_price_drop_filter_args``), so every
``?type=ending_soon`` request 500'd instead of returning the envelope.
EXPERIMENT-74's ``_price_drop_query`` extraction repaired that incidentally;
these tests lock the repaired behavior so it cannot regress: the default type
returns the ``{alerts, total}`` envelope and ``since``/``until``/``sort``/
``order``/``limit``/``offset`` keep working on the ``ending_soon`` branch.
"""

from __future__ import annotations


def _seed(client, url: str, fired_at: str, price_cents: int) -> int:
    """Create a watch and stamp it as a fired ending-soon alert."""
    return client.post(
        "/api/watches", json={"url": url, "target_price": 100}
    ).get_json()["id"]


def _stamp(conn, wid: int, fired_at: str) -> None:
    conn.execute(
        "UPDATE watch SET ending_soon_notified_at = ? WHERE id = ?",
        (fired_at, wid),
    )
    conn.commit()


def _seeded(client, conn):
    """Three fired ending-soon alerts with distinct times and prices."""
    rows = [
        ("https://ebay.test/early", "2024-01-01T00:00:00", 30000),
        ("https://ebay.test/mid", "2024-06-15T00:00:00", 10000),
        ("https://ebay.test/late", "2024-11-30T00:00:00", 20000),
    ]
    ids = []
    for url, fired_at, price_cents in rows:
        wid = _seed(client, url, fired_at, price_cents)
        conn.execute(
            "UPDATE watch SET current_price_cents = ? WHERE id = ?",
            (price_cents, wid),
        )
        _stamp(conn, wid, fired_at)
        ids.append(wid)
    return ids


def test_ending_soon_returns_envelope(client, conn):
    _seeded(client, conn)
    r = client.get("/api/alerts?type=ending_soon")
    assert r.status_code == 200
    body = r.get_json()
    assert body["total"] == 3
    assert len(body["alerts"]) == 3


def test_ending_soon_since_and_until_filter_by_fire_time(client, conn):
    _seeded(client, conn)
    body = client.get(
        "/api/alerts?type=ending_soon"
        "&since=2024-05-01T00:00:00&until=2024-07-01T00:00:00"
    ).get_json()
    assert body["total"] == 1
    assert len(body["alerts"]) == 1
    assert body["alerts"][0]["fired_at"] == "2024-06-15T00:00:00"


def test_ending_soon_sort_order(client, conn):
    _seeded(client, conn)
    newest_first = client.get(
        "/api/alerts?type=ending_soon&sort=created_at&order=desc"
    ).get_json()
    assert [a["fired_at"] for a in newest_first["alerts"]] == [
        "2024-11-30T00:00:00",
        "2024-06-15T00:00:00",
        "2024-01-01T00:00:00",
    ]
    oldest_first = client.get(
        "/api/alerts?type=ending_soon&sort=created_at&order=asc"
    ).get_json()
    assert [a["fired_at"] for a in oldest_first["alerts"]] == [
        "2024-01-01T00:00:00",
        "2024-06-15T00:00:00",
        "2024-11-30T00:00:00",
    ]


def test_ending_soon_sort_price(client, conn):
    _seeded(client, conn)
    body = client.get(
        "/api/alerts?type=ending_soon&sort=price&order=asc"
    ).get_json()
    assert [a["current_price"] for a in body["alerts"]] == [100.0, 200.0, 300.0]


def test_ending_soon_limit_offset_paginate(client, conn):
    _seeded(client, conn)
    body = client.get(
        "/api/alerts?type=ending_soon&limit=2&offset=1"
    ).get_json()
    assert body["total"] == 3
    assert len(body["alerts"]) == 2


def test_ending_soon_default_type_still_works(client, conn):
    _seeded(client, conn)
    r = client.get("/api/alerts")
    assert r.status_code == 200
    assert r.get_json()["total"] == 3


def test_ending_soon_invalid_limit_400(client, conn):
    r = client.get("/api/alerts?type=ending_soon&limit=abc")
    assert r.status_code == 400
    assert "errors" in r.get_json()