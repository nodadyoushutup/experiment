"""GET /api/watches honors a lone ``offset`` (no ``limit``) (EXPERIMENT-123).

Contract under test: ``offset`` pages the default ordering (``created_at
DESC, id DESC``) on its own, so ``?offset=N`` returns the default list minus
its first ``N`` rows, in that same order. The clause is opt-in and never
changes the default dump — ``offset=0`` (and an absent ``offset``) add no
``LIMIT``/``OFFSET`` at all, so those two bodies are byte-identical.

``_parse_paging`` still validates the shared ``offset`` range first, so a
negative or oversized value stays ``400`` with an ``errors`` list; an empty
``?offset=`` is an empty string, which fails ``int()`` and is therefore also
``400`` in this repository (verified, not assumed). With both params present
``limit`` wins and ``LIMIT ? OFFSET ?`` is used, so ``?limit=2&offset=2``
keeps returning the second page.

The pure-SQL ``LIMIT -1 OFFSET ?`` spelling mirrors the
``GET /api/alerts/export.csv`` view in ``app.alerts``.
"""

from __future__ import annotations


def _create(client, n: int) -> list[int]:
    """Create ``n`` watches in sequence; return their ids in creation order."""
    ids = []
    for i in range(n):
        resp = client.post(
            "/api/watches",
            json={"url": f"https://ebay.test/{i}", "target_price": i + 1},
        )
        assert resp.status_code == 201
        ids.append(resp.get_json()["id"])
    return ids


def test_lone_offset_skips_newest_rows(client):
    ids = _create(client, 5)
    default = [row["id"] for row in client.get("/api/watches").get_json()]

    resp = client.get("/api/watches?offset=2")
    assert resp.status_code == 200
    assert [row["id"] for row in resp.get_json()] == default[2:]
    # created_at DESC, id DESC: newest first, so the older rows survive.
    assert default == list(reversed(ids))


def test_lone_offset_order_is_preserved(client):
    _create(client, 4)
    default = [row["id"] for row in client.get("/api/watches").get_json()]

    body = client.get("/api/watches?offset=1").get_json()
    assert [row["id"] for row in body] == default[1:]


def test_default_offset_zero_and_no_param_are_byte_identical(client):
    _create(client, 3)

    assert client.get("/api/watches").status_code == 200
    assert client.get("/api/watches?offset=0").status_code == 200
    # No LIMIT/OFFSET clause for either, so the default dump is unchanged.
    assert client.get("/api/watches?offset=0").get_data() == client.get(
        "/api/watches"
    ).get_data()


def test_empty_offset_is_400(client):
    """``?offset=`` is an empty string: ``int("")`` raises in ``_parse_paging``."""
    _create(client, 2)
    resp = client.get("/api/watches?offset=")
    assert resp.status_code == 400
    assert isinstance(resp.get_json()["errors"], list)


def test_offset_past_the_end_returns_empty_list(client):
    _create(client, 3)
    resp = client.get("/api/watches?offset=10")
    assert resp.status_code == 200
    assert resp.get_json() == []


def test_lone_offset_composes_with_active_all(client):
    _create(client, 3)
    assert (
        client.post(
            "/api/watches",
            json={"url": "https://ebay.test/off", "target_price": 9, "active": False},
        ).status_code
        == 201
    )
    default = [row["id"] for row in client.get("/api/watches?active=all").get_json()]

    body = client.get("/api/watches?active=all&offset=1").get_json()
    assert [row["id"] for row in body] == default[1:]


def test_lone_offset_composes_with_q_filter(client):
    for i in range(3):
        assert (
            client.post(
                "/api/watches",
                json={"url": f"https://ebay.test/omega/{i}", "target_price": i + 1},
            ).status_code
            == 201
        )
    assert (
        client.post(
            "/api/watches",
            json={"url": "https://ebay.test/rolex/1", "target_price": 5},
        ).status_code
        == 201
    )
    default = [
        row["id"] for row in client.get("/api/watches?q=omega").get_json()
    ]
    assert len(default) == 3

    body = client.get("/api/watches?q=omega&offset=1").get_json()
    assert [row["id"] for row in body] == default[1:]


def test_lone_offset_composes_with_sort_and_order(client):
    for name in ("c", "a", "b"):
        assert (
            client.post(
                "/api/watches",
                json={"url": f"https://ebay.test/{name}", "target_price": 1},
            ).status_code
            == 201
        )
    default = [
        row["url"] for row in client.get("/api/watches?sort=url&order=asc").get_json()
    ]
    assert default == [
        "https://ebay.test/a",
        "https://ebay.test/b",
        "https://ebay.test/c",
    ]

    body = client.get("/api/watches?sort=url&order=asc&offset=1").get_json()
    assert [row["url"] for row in body] == default[1:]


def test_negative_offset_is_still_400(client):
    _create(client, 2)
    resp = client.get("/api/watches?offset=-1")
    assert resp.status_code == 400
    assert isinstance(resp.get_json()["errors"], list)


def test_limit_with_offset_still_returns_the_second_page(client):
    _create(client, 4)
    first = client.get("/api/watches?limit=2&offset=0").get_json()
    second = client.get("/api/watches?limit=2&offset=2").get_json()
    assert len(first) == 2 and len(second) == 2
    assert {row["id"] for row in first}.isdisjoint({row["id"] for row in second})
    # limit wins over the lone-offset branch.
    default = [row["id"] for row in client.get("/api/watches").get_json()]
    assert [row["id"] for row in first] + [row["id"] for row in second] == default
