"""``GET /api/watches?since=&until=`` creation-window filters (EXPERIMENT-122).

``since``/``until`` bound ``watch.created_at`` inclusively and reuse the alert
list's parser (``app.alerts._parse_since_until``): every equivalent ISO-8601
spelling (trailing ``Z``, ``+HH:MM``, ``+00:00``, date-only, a space instead of
``T``) denotes the same instant, and an inverted pair is ``400``. The same
window scopes ``GET /api/watches/summary``, so the summary aggregates over
exactly the rows the list would return for the same query.
"""

from __future__ import annotations


def _create(
    client,
    url: str,
    target: float = 10.0,
    currency: str = "USD",
    active: bool = True,
) -> int:
    """Create one watch through the API; return its id."""
    resp = client.post(
        "/api/watches",
        json={
            "url": url,
            "target_price": target,
            "currency": currency,
            "active": active,
        },
    )
    assert resp.status_code == 201, resp.get_json()
    return resp.get_json()["id"]


def _insert(
    conn,
    url: str,
    created_at: str,
    target: float = 10.0,
    currency: str = "USD",
    active: int = 1,
) -> int:
    """Insert one watch directly so ``created_at`` is exactly *created_at*."""
    cur = conn.execute(
        "INSERT INTO watch (url, target_price, currency, active, created_at)"
        " VALUES (?, ?, ?, ?, ?)",
        (url, target, currency, active, created_at),
    )
    conn.commit()
    return cur.lastrowid


def _urls(client, query: str = "") -> list[str]:
    """The bare watch list (still a JSON array) as ``url`` values."""
    resp = client.get(f"/api/watches?{query}")
    assert resp.status_code == 200, resp.get_json()
    body = resp.get_json()
    assert isinstance(body, list)
    return [row["url"] for row in body]


def test_since_in_the_future_excludes_every_watch(client):
    _create(client, "https://ebay.test/w/one")
    _create(client, "https://ebay.test/w/two")
    assert _urls(client, "since=2099-01-01T00:00:00Z") == []


def test_since_in_the_past_includes_every_watch(client):
    _create(client, "https://ebay.test/w/one")
    _create(client, "https://ebay.test/w/two")
    assert set(_urls(client, "since=2000-01-01T00:00:00Z")) == {
        "https://ebay.test/w/one",
        "https://ebay.test/w/two",
    }


# --------------------------------------------------------------------------
# Window boundaries and combinations
# --------------------------------------------------------------------------
# Rows inserted directly so ``created_at`` is exactly the canonical UTC form the
# app stores (``models.create_watch`` -> ``utc_now_iso``); the fixture clock is
# fixed at 2025-06-15T12:00:00Z, i.e. :data:`CANONICAL`.

EARLIER = "2025-06-15T10:00:00Z"
CANONICAL = "2025-06-15T12:00:00Z"
LATER = "2025-06-15T14:00:00Z"


def _three_watches(client, conn) -> None:
    """A watch at 10:00Z, one at 12:00Z (the fixture "now") and one at 14:00Z."""
    _insert(conn, "https://ebay.test/w/earlier", EARLIER)
    _insert(conn, "https://ebay.test/w/canonical", CANONICAL)
    _insert(conn, "https://ebay.test/w/later", LATER)


def test_until_in_the_past_excludes_every_watch(client):
    _create(client, "https://ebay.test/w/one")
    _create(client, "https://ebay.test/w/two")
    # The fixture clock stamps both rows at 12:00Z.
    assert _urls(client, "until=2000-01-01T00:00:00Z") == []


def test_bounds_are_inclusive(client, conn):
    _three_watches(client, conn)
    assert _urls(client, f"since={CANONICAL}&until={CANONICAL}") == [
        "https://ebay.test/w/canonical"
    ]


def test_since_until_window_narrows_the_list(client, conn):
    _three_watches(client, conn)
    assert _urls(client, "since=2025-06-15T11:00:00Z&until=2025-06-15T13:00:00Z") == [
        "https://ebay.test/w/canonical"
    ]
    assert set(_urls(client, "since=2025-06-15T11:00:00Z")) == {
        "https://ebay.test/w/canonical",
        "https://ebay.test/w/later",
    }
    assert set(_urls(client, "until=2025-06-15T13:00:00Z")) == {
        "https://ebay.test/w/earlier",
        "https://ebay.test/w/canonical",
    }


# --------------------------------------------------------------------------
# Spelling equivalence
# --------------------------------------------------------------------------
# ``+`` in a query string decodes to a space, so each offset case is exercised
# twice: once as the raw ``%2B`` form (a literal plus) and once as the raw ``+``
# form (arrives as a space) — both spellings mean the same instant.


def test_since_offset_matches_utc_z_spelling(client, conn):
    _three_watches(client, conn)
    # 15:00+02:00 is 13:00Z, so only the 14:00Z row is at or after the bound.
    expected = ["https://ebay.test/w/later"]
    assert _urls(client, "since=2025-06-15T13:00:00Z") == expected
    assert _urls(client, "since=2025-06-15T15:00:00%2B02:00") == expected
    assert _urls(client, "since=2025-06-15T15:00:00+02:00") == expected


def test_until_offset_matches_utc_z_spelling(client, conn):
    _three_watches(client, conn)
    # 15:00+02:00 is 13:00Z, so only the 10:00Z and 12:00Z rows are before it.
    expected = {"https://ebay.test/w/earlier", "https://ebay.test/w/canonical"}
    assert set(_urls(client, "until=2025-06-15T13:00:00Z")) == expected
    assert set(_urls(client, "until=2025-06-15T15:00:00%2B02:00")) == expected
    assert set(_urls(client, "until=2025-06-15T15:00:00+02:00")) == expected


def test_since_plus_zero_offset_matches_z(client, conn):
    _three_watches(client, conn)
    expected = {"https://ebay.test/w/canonical", "https://ebay.test/w/later"}
    assert set(_urls(client, "since=2025-06-15T12:00:00Z")) == expected
    assert set(_urls(client, "since=2025-06-15T12:00:00%2B00:00")) == expected
    assert set(_urls(client, "since=2025-06-15T12:00:00+00:00")) == expected


def test_since_date_only_matches_midnight_z(client, conn):
    _three_watches(client, conn)
    assert len(_urls(client, "since=2025-06-15T00:00:00Z")) == 3
    assert len(_urls(client, "since=2025-06-15")) == 3
    # A date-only bound outside the day still excludes everything.
    assert _urls(client, "since=2025-06-16") == []


def test_since_space_separated_matches_t_separated(client, conn):
    _three_watches(client, conn)
    expected = {"https://ebay.test/w/canonical", "https://ebay.test/w/later"}
    assert set(_urls(client, "since=2025-06-15T12:00:00Z")) == expected
    assert set(_urls(client, "since=2025-06-15%2012:00:00")) == expected
    assert set(_urls(client, "since=2025-06-15 12:00:00")) == expected


def test_differing_offsets_spanning_pair_accepted(client, conn):
    _three_watches(client, conn)
    # 14:00+02:00 is 12:00Z and 13:00Z follows it: an ordered pair, so the guard
    # must compare instants, not the raw strings.
    for query in (
        "since=2025-06-15T14:00:00%2B02:00&until=2025-06-15T13:00:00Z",
        "since=2025-06-15T14:00:00+02:00&until=2025-06-15T13:00:00Z",
    ):
        assert _urls(client, query) == ["https://ebay.test/w/canonical"]


def test_equal_instants_in_different_spellings_accepted(client, conn):
    _three_watches(client, conn)
    # 13:00Z and 15:00+02:00 are the same instant, so neither ordering of the
    # pair is inverted; the empty window they describe contains no row.
    for query in (
        "since=2025-06-15T13:00:00Z&until=2025-06-15T15:00:00%2B02:00",
        "since=2025-06-15T15:00:00%2B02:00&until=2025-06-15T13:00:00Z",
    ):
        assert _urls(client, query) == []


# --------------------------------------------------------------------------
# Errors (the parser is shared with GET /api/alerts, so bodies are identical)
# --------------------------------------------------------------------------


def test_inverted_window_is_400(client, conn):
    _three_watches(client, conn)
    resp = client.get(
        "/api/watches?since=2025-06-15T13:00:00Z&until=2025-06-15T14:00:00%2B02:00"
    )
    assert resp.status_code == 400
    assert resp.get_json() == {"errors": ["since must be <= until"]}


def test_summary_inverted_window_is_400(client, conn):
    _three_watches(client, conn)
    resp = client.get(
        "/api/watches/summary"
        "?since=2025-06-15T13:00:00Z&until=2025-06-15T14:00:00%2B02:00"
    )
    assert resp.status_code == 400
    assert resp.get_json() == {"errors": ["since must be <= until"]}


def test_invalid_since_and_until_messages_unchanged(client):
    bad_values = (
        "not-a-date",
        "2025-13-45T99:00:00Z",
        "2025-06-15t12:00:00z",
        "2025-13-45T99:00:00%2B02:00",
    )
    for raw in bad_values:
        for param in ("since", "until"):
            for path in ("/api/watches", "/api/watches/summary"):
                resp = client.get(f"{path}?{param}={raw}")
                assert resp.status_code == 400
                assert resp.get_json() == {
                    "errors": [f"{param} must be an ISO-8601 timestamp"]
                }, f"{path}?{param}={raw}"


# --------------------------------------------------------------------------
# The window combines with the other scope params
# --------------------------------------------------------------------------


def test_window_combines_with_active_q_and_currency(client, conn):
    _three_watches(client, conn)
    _insert(
        conn, "https://ebay.test/w/earlier-eur", EARLIER, target=30.0, currency="EUR"
    )
    _insert(conn, "https://ebay.test/w/later-gone", LATER, target=50.0, active=0)

    window = "since=2025-06-15T11:00:00Z&until=2025-06-15T13:00:00Z"
    assert _urls(client, window) == ["https://ebay.test/w/canonical"]
    # ``q`` and ``currency`` narrow within the window: the EUR row is out of it.
    assert _urls(client, f"{window}&q=canonical") == [
        "https://ebay.test/w/canonical"
    ]
    assert _urls(client, "since=2025-06-15T09:00:00Z&currency=eur") == [
        "https://ebay.test/w/earlier-eur"
    ]
    assert _urls(client, f"{window}&currency=eur") == []
    # ``active`` still applies on top of the window.
    assert _urls(client, f"{window}&active=all") == [
        "https://ebay.test/w/canonical"
    ]
    assert _urls(client, "since=2025-06-15T13:00:00Z&active=0") == [
        "https://ebay.test/w/later-gone"
    ]


# --------------------------------------------------------------------------
# Summary aggregates over the same window
# --------------------------------------------------------------------------


def _summary(client, query: str = "") -> dict:
    resp = client.get(f"/api/watches/summary?{query}")
    assert resp.status_code == 200, resp.get_json()
    return resp.get_json()


def test_summary_reflects_only_in_window_rows(client, conn):
    _insert(conn, "https://ebay.test/w/earlier", EARLIER, target=10.0)
    _insert(conn, "https://ebay.test/w/canonical", CANONICAL, target=100.0)
    _insert(conn, "https://ebay.test/w/later", LATER, target=1000.0)

    full = _summary(client)
    assert full["watch_count"] == 3
    assert full["total_target_value"] == 1110.0

    windowed = _summary(
        client, "since=2025-06-15T11:00:00Z&until=2025-06-15T13:00:00Z"
    )
    assert windowed["watch_count"] == 1
    assert windowed["targeted_watch_count"] == 1
    assert windowed["total_target_value"] == 100.0
    assert windowed["priced_watch_count"] == 0
    assert windowed["total_current_value"] == 0.0

    assert _summary(client, "since=2099-01-01T00:00:00Z")["watch_count"] == 0
    assert _summary(client, "until=2000-01-01T00:00:00Z")["watch_count"] == 0
    assert _summary(client, "since=2000-01-01T00:00:00Z")["watch_count"] == 3


def test_summary_window_matches_the_list_window(client, conn):
    _three_watches(client, conn)
    query = "since=2025-06-15T11:00:00Z&until=2025-06-15T13:00:00Z"
    assert _summary(client, query)["watch_count"] == len(_urls(client, query))


# --------------------------------------------------------------------------
# Absent / empty params stay byte-identical to the old response
# --------------------------------------------------------------------------


def test_absent_window_returns_the_same_bare_list(client, conn):
    _three_watches(client, conn)
    baseline = client.get("/api/watches")
    assert baseline.status_code == 200
    body = baseline.get_json()
    assert isinstance(body, list)
    assert len(body) == 3
    # The bare JSON array shape (not an envelope) is unchanged: no window keys
    # leak into the body.
    assert set(body[0]) >= {"id", "url", "target_price", "currency", "active"}
    assert "since" not in body[0] and "until" not in body[0]
    # ...and a window that keeps every row is byte-identical to no window.
    assert (
        client.get("/api/watches?since=2000-01-01T00:00:00Z").get_data()
        == baseline.get_data()
    )


def test_empty_window_params_are_ignored(client, conn):
    _three_watches(client, conn)
    baseline = client.get("/api/watches").get_data()
    assert client.get("/api/watches?since=&until=").get_data() == baseline
    assert (
        client.get("/api/watches/summary?since=&until=").get_json()
        == client.get("/api/watches/summary").get_json()
    )


def test_summary_ignores_paging_and_sort_params(client, conn):
    _three_watches(client, conn)
    body = _summary(client, "limit=1&offset=5&sort=bogus&order=bogus")
    assert body["watch_count"] == 3
    assert body["total_target_value"] == 30.0
