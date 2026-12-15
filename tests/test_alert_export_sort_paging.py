"""GET /api/alerts/export.csv sort/order/limit/offset.

The export handler used to parse ``sort``/``order``/``limit``/``offset`` (and
reject invalid values with the same ``400`` payloads as ``GET /api/alerts``)
and then throw the values away: it always ran a hardcoded
``ORDER BY created_at ASC, id ASC`` with no ``LIMIT``/``OFFSET``. These tests
pin the now-applied semantics, plus the compatibility rule that a paramless
export stays the *unpaged, oldest-first* dump — the shared parser defaults
``order`` to ``desc`` for the listing endpoint, and that default must not leak
into the export.
"""

from __future__ import annotations

import csv
import io

#: The fixed header row every export body starts with.
HEADER = ["id", "watch_id", "old_price", "new_price", "dismissed", "created_at"]

#: Three rows whose ``created_at`` order is the reverse of their
#: ``new_price`` order, so a price sort cannot pass by accident.
ROWS = (
    ("2025-06-15T12:00:00Z", 10.0),  # oldest, cheapest
    ("2025-06-15T13:00:00Z", 20.0),  # middle
    ("2025-06-15T14:00:00Z", 30.0),  # newest, dearest
)


def _seed(client, conn) -> list[int]:
    """Insert :data:`ROWS` and return their ids in seed (oldest-first) order."""
    watch_id = client.post(
        "/api/watches",
        json={"url": "https://ebay.test/export-sort-paging", "target_price": 100},
    ).get_json()["id"]
    ids = []
    for created_at, new_price in ROWS:
        cur = conn.execute(
            "INSERT INTO watch_alert (watch_id, old_price, new_price, created_at)"
            " VALUES (?, ?, ?, ?)",
            (watch_id, 100.0, new_price, created_at),
        )
        ids.append(cur.lastrowid)
    conn.commit()
    return ids


def _export(client, query: str = ""):
    """Fetch the export; return ``(response, data rows)`` without the header."""
    url = "/api/alerts/export.csv"
    resp = client.get(f"{url}?{query}" if query else url)
    assert resp.status_code == 200, resp.get_json()
    rows = list(csv.reader(io.StringIO(resp.get_data(as_text=True))))
    assert rows[0] == HEADER
    return resp, rows[1:]


def test_no_params_is_full_oldest_first_unpaged_dump(client, conn):
    ids = _seed(client, conn)
    resp, rows = _export(client)
    assert resp.mimetype == "text/csv"
    assert resp.headers["Content-Type"] == "text/csv; charset=utf-8"
    assert resp.headers["Content-Disposition"] == 'attachment; filename="alerts.csv"'
    assert [int(row[0]) for row in rows] == ids
    assert [row[5] for row in rows] == [r[0] for r in ROWS]


def test_limit_pages_from_the_oldest_row(client, conn):
    ids = _seed(client, conn)
    _, rows = _export(client, "limit=1")
    assert [int(row[0]) for row in rows] == ids[:1]


def test_limit_and_offset_take_the_second_oldest_row(client, conn):
    ids = _seed(client, conn)
    _, rows = _export(client, "limit=1&offset=1")
    assert [int(row[0]) for row in rows] == ids[1:2]


def test_offset_without_limit_returns_every_row_except_the_first(client, conn):
    ids = _seed(client, conn)
    _, rows = _export(client, "offset=1")
    assert [int(row[0]) for row in rows] == ids[1:]


def test_sort_price_desc_orders_by_new_price(client, conn):
    _seed(client, conn)
    _, rows = _export(client, "sort=price&order=desc")
    prices = [float(row[3]) for row in rows]
    assert prices == sorted(prices, reverse=True)
    # Descending price is exactly the reverse of the seed's created_at order,
    # which proves the ordering came from ``new_price`` and not from the
    # default ``created_at`` sort.
    assert [row[5] for row in rows] == [r[0] for r in reversed(ROWS)]


def test_explicit_sort_without_order_keeps_oldest_first(client, conn):
    """The parser's ``order`` default of "desc" must not leak into the export."""
    ids = _seed(client, conn)
    _, rows = _export(client, "sort=created_at")
    assert [int(row[0]) for row in rows] == ids
    assert [row[5] for row in rows] == [r[0] for r in ROWS]


def test_order_desc_reverses_created_at(client, conn):
    ids = _seed(client, conn)
    _, rows = _export(client, "order=desc")
    assert [int(row[0]) for row in rows] == list(reversed(ids))


def test_invalid_sort_order_limit_and_offset_still_400(client, conn):
    _seed(client, conn)
    for query in ("sort=bogus", "order=sideways", "limit=0", "limit=101", "offset=-1"):
        resp = client.get(f"/api/alerts/export.csv?{query}")
        assert resp.status_code == 400, query
        errors = resp.get_json()["errors"]
        assert isinstance(errors, list) and errors, query
