"""GET /api/alerts?since=&until= timestamp window filters.

``since``/``until`` used to be validated and then bound into SQL as *raw*
strings, compared with ``>=``/``<=`` against canonical UTC stamps
(``%Y-%m-%dT%H:%M:%SZ``), so an offset-bearing bound compared lexicographically
instead of chronologically (and the ``since > until`` guard string-compared
too). The offset-spelling tests below pin the chronological contract: every
spelling of one instant selects exactly the same rows, and only genuinely
inverted instants are rejected.
"""

from __future__ import annotations

import csv
import io


def _seed_price_drop(client, monkeypatch, n: int = 1):
    from tests.test_watches import _StubFetcher

    for i in range(n):
        wid = client.post(
            "/api/watches",
            json={"url": f"https://ebay.test/t{i}", "target_price": 100},
        ).get_json()["id"]
        monkeypatch.setattr(
            "app.watches.make_fetcher",
            lambda *a, **k: _StubFetcher(price_cents=4000),
        )
        assert client.post(f"/api/watches/{wid}/check").status_code == 200


def test_alerts_since_filters(client, monkeypatch):
    _seed_price_drop(client, monkeypatch, 1)
    body = client.get("/api/alerts?type=price_drop").get_json()
    assert body["total"] >= 1
    empty = client.get("/api/alerts?type=price_drop&since=2099-01-01T00:00:00Z").get_json()
    assert empty["total"] == 0
    full = client.get("/api/alerts?type=price_drop&since=2000-01-01T00:00:00Z").get_json()
    assert full["total"] >= 1


def test_alerts_invalid_since_400(client):
    r = client.get("/api/alerts?type=price_drop&since=not-a-date")
    assert r.status_code == 400
    assert "errors" in r.get_json()


# --------------------------------------------------------------------------
# Offset / spelling equivalence
# --------------------------------------------------------------------------
# Two price-drop rows at 12:00Z and 14:00Z, inserted directly so ``created_at``
# is exactly the canonical UTC form the app stores. ``+`` in a query string
# decodes to a space, so each offset case is exercised twice: once as the raw
# ``%2B`` form (a literal plus) and once as the raw ``+`` form (arrives as a
# space) — both spellings mean the same instant.

CANONICAL = "2025-06-15T12:00:00Z"
LATER = "2025-06-15T14:00:00Z"


def _seed_two_price_drops(client, conn) -> tuple[int, list[int]]:
    """One watch with two price-drop rows at :data:`CANONICAL` / :data:`LATER`."""
    wid = client.post(
        "/api/watches",
        json={"url": "https://ebay.test/since-until", "target_price": 100},
    ).get_json()["id"]
    ids = []
    for created_at in (CANONICAL, LATER):
        cur = conn.execute(
            "INSERT INTO watch_alert (watch_id, old_price, new_price, created_at)"
            " VALUES (?, ?, ?, ?)",
            (wid, 100.0, 40.0, created_at),
        )
        ids.append(cur.lastrowid)
    conn.commit()
    return wid, ids


def _alerts(client, query: str) -> tuple[int, list[int]]:
    """``(total, ids)`` for ``GET /api/alerts?type=price_drop&<query>``."""
    body = client.get(f"/api/alerts?type=price_drop&{query}").get_json()
    return body["total"], [a["id"] for a in body["alerts"]]


def _seed_ending_soon(client, conn, fired_at: str) -> int:
    """One watch stamped as a fired ending-soon alert at *fired_at* (UTC)."""
    wid = client.post(
        "/api/watches",
        json={"url": f"https://ebay.test/ending-soon/{fired_at}", "target_price": 100},
    ).get_json()["id"]
    conn.execute(
        "UPDATE watch SET ending_soon_notified_at = ? WHERE id = ?", (fired_at, wid)
    )
    conn.commit()
    return wid


def test_since_offset_matches_utc_z_spelling(client, conn):
    _seed_two_price_drops(client, conn)
    # 15:00+02:00 is 13:00Z, so only the 14:00Z row is at or after the bound.
    z_total, z_ids = _alerts(client, "since=2025-06-15T13:00:00Z")
    assert z_total == 1
    assert _alerts(client, "since=2025-06-15T15:00:00%2B02:00") == (z_total, z_ids)
    assert _alerts(client, "since=2025-06-15T15:00:00+02:00") == (z_total, z_ids)


def test_until_offset_matches_utc_z_spelling(client, conn):
    _seed_two_price_drops(client, conn)
    # 15:00+02:00 is 13:00Z, so only the 12:00Z row is at or before the bound.
    z_total, z_ids = _alerts(client, "until=2025-06-15T13:00:00Z")
    assert z_total == 1
    assert _alerts(client, "until=2025-06-15T15:00:00%2B02:00") == (z_total, z_ids)
    assert _alerts(client, "until=2025-06-15T15:00:00+02:00") == (z_total, z_ids)


def test_since_plus_zero_offset_matches_z(client, conn):
    _seed_two_price_drops(client, conn)
    z_total, z_ids = _alerts(client, "since=2025-06-15T12:00:00Z")
    assert z_total == 2  # the bound is inclusive
    assert _alerts(client, "since=2025-06-15T12:00:00%2B00:00") == (z_total, z_ids)


def test_since_date_only_matches_midnight_z(client, conn):
    _seed_two_price_drops(client, conn)
    z_total, z_ids = _alerts(client, "since=2025-06-15T00:00:00Z")
    assert z_total == 2
    assert _alerts(client, "since=2025-06-15") == (z_total, z_ids)


def test_since_space_separated_matches_t_separated(client, conn):
    _seed_two_price_drops(client, conn)
    z_total, z_ids = _alerts(client, "since=2025-06-15T12:00:00Z")
    assert z_total == 2
    assert _alerts(client, "since=2025-06-15%2012:00:00") == (z_total, z_ids)
    assert _alerts(client, "since=2025-06-15 12:00:00") == (z_total, z_ids)


def test_since_until_differing_offsets_spanning_pair_accepted(client, conn):
    _seed_two_price_drops(client, conn)
    # 14:00+02:00 is 12:00Z and 13:00Z follows it: an ordered pair, so the
    # guard must compare instants, not the raw strings ("...14:00:00 02:00"
    # sorts after "...T13:00:00Z" only by accident of the space).
    for query in (
        "since=2025-06-15T14:00:00%2B02:00&until=2025-06-15T13:00:00Z",
        "since=2025-06-15T14:00:00+02:00&until=2025-06-15T13:00:00Z",
    ):
        r = client.get(f"/api/alerts?type=price_drop&{query}")
        assert r.status_code == 200, r.get_json()
        assert r.get_json()["total"] == 1


def test_inverted_since_until_still_400(client, conn):
    _seed_two_price_drops(client, conn)
    r = client.get(
        "/api/alerts?type=price_drop"
        "&since=2025-06-15T13:00:00Z&until=2025-06-15T14:00:00%2B02:00"
    )
    assert r.status_code == 400
    assert r.get_json() == {"errors": ["since must be <= until"]}


def test_equal_instants_in_different_spellings_accepted(client, conn):
    _seed_two_price_drops(client, conn)
    # 13:00Z and 15:00+02:00 are the same instant, so neither ordering of the
    # pair is inverted: both spellings must be accepted (and the empty window
    # they describe contains neither row).
    for query in (
        "since=2025-06-15T13:00:00Z&until=2025-06-15T15:00:00%2B02:00",
        "since=2025-06-15T15:00:00%2B02:00&until=2025-06-15T13:00:00Z",
    ):
        r = client.get(f"/api/alerts?type=price_drop&{query}")
        assert r.status_code == 200, r.get_json()
        assert r.get_json()["total"] == 0


def test_invalid_since_and_until_messages_unchanged(client):
    bad_values = (
        "not-a-date",
        "2025-13-45T99:00:00Z",
        "2025-06-15t12:00:00z",
        "2025-13-45T99:00:00%2B02:00",
    )
    for raw in bad_values:
        for param in ("since", "until"):
            r = client.get(f"/api/alerts?type=price_drop&{param}={raw}")
            assert r.status_code == 400
            assert r.get_json() == {
                "errors": [f"{param} must be an ISO-8601 timestamp"]
            }, f"{param}={raw}"


# --------------------------------------------------------------------------
# The other call sites share the same parser, so they share the fix
# --------------------------------------------------------------------------


def test_export_csv_since_offset_matches_z_spelling(client, conn):
    _seed_two_price_drops(client, conn)

    def rows(query: str) -> list[list[str]]:
        r = client.get(f"/api/alerts/export.csv?type=price_drop&{query}")
        assert r.status_code == 200, r.get_json()
        reader = csv.reader(io.StringIO(r.get_data(as_text=True)))
        return list(reader)[1:]  # drop the header row

    expected = rows("since=2025-06-15T13:00:00Z")
    assert len(expected) == 1
    assert rows("since=2025-06-15T15:00:00%2B02:00") == expected
    assert rows("since=2025-06-15T15:00:00+02:00") == expected


def test_summary_since_offset_matches_z_spelling(client, conn):
    _seed_two_price_drops(client, conn)

    def total(query: str) -> int:
        r = client.get(f"/api/alerts/summary?type=price_drop&{query}")
        assert r.status_code == 200, r.get_json()
        return r.get_json()["total"]

    assert total("since=2025-06-15T13:00:00Z") == 1
    assert total("since=2025-06-15T15:00:00%2B02:00") == 1
    assert total("since=2025-06-15T15:00:00+02:00") == 1


def test_watch_alerts_since_offset_matches_z_spelling(client, conn):
    wid, _ = _seed_two_price_drops(client, conn)

    def alerts(query: str) -> tuple[int, list[int]]:
        body = client.get(f"/api/watches/{wid}/alerts?{query}").get_json()
        return body["total"], [a["id"] for a in body["alerts"]]

    z_total, z_ids = alerts("since=2025-06-15T13:00:00Z")
    assert z_total == 1
    assert alerts("since=2025-06-15T15:00:00%2B02:00") == (z_total, z_ids)
    assert alerts("since=2025-06-15T15:00:00+02:00") == (z_total, z_ids)


def test_ending_soon_since_offset_matches_z_spelling(client, conn):
    _seed_ending_soon(client, conn, "2025-06-15T12:00:00Z")

    def alerts(query: str) -> tuple[int, list[int]]:
        body = client.get(f"/api/alerts?type=ending_soon&{query}").get_json()
        return body["total"], [a["watch_id"] for a in body["alerts"]]

    # A window that excludes the fire time (12:00Z) under the Z spelling.
    z_total, z_ids = alerts(
        "since=2025-06-15T13:00:00Z&until=2025-06-15T15:00:00Z"
    )
    assert z_total == 0
    assert alerts(
        "since=2025-06-15T15:00:00%2B02:00&until=2025-06-15T17:00:00%2B02:00"
    ) == (z_total, z_ids)
    assert alerts(
        "since=2025-06-15T15:00:00+02:00&until=2025-06-15T17:00:00+02:00"
    ) == (z_total, z_ids)
    # ...and one that includes it, to prove the branch still selects the row.
    included, included_ids = alerts("since=2025-06-15T11:00:00Z")
    assert included == 1
    assert alerts("since=2025-06-15T13:00:00%2B02:00") == (included, included_ids)


def test_ending_soon_until_offset_matches_z_spelling(client, conn):
    _seed_ending_soon(client, conn, "2025-06-15T14:00:00Z")

    def alerts(query: str) -> tuple[int, list[int]]:
        body = client.get(f"/api/alerts?type=ending_soon&{query}").get_json()
        return body["total"], [a["watch_id"] for a in body["alerts"]]

    z_total, z_ids = alerts("until=2025-06-15T13:00:00Z")
    assert z_total == 0
    assert alerts("until=2025-06-15T15:00:00%2B02:00") == (z_total, z_ids)
    assert alerts("until=2025-06-15T15:00:00+02:00") == (z_total, z_ids)
    included, included_ids = alerts("until=2025-06-15T15:00:00Z")
    assert included == 1
    assert alerts("until=2025-06-15T17:00:00%2B02:00") == (included, included_ids)
