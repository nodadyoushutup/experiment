"""Extreme UTC offsets in ``since``/``until`` are 400, never a 500.

An offset-bearing timestamp near ``datetime``'s representable range (e.g.
``0001-01-01T00:00:00+23:59``) parses fine, but normalizing its instant to UTC
overflows the range, so ``app.alerts._as_utc`` raises ``OverflowError`` inside
``_parse_since_until``. ``OverflowError`` is not a ``ValueError``, so the
parser's per-separator ``except ValueError`` let it escape the ``for`` loop and
the request turned into a 500 text/html page. The fix treats an unrepresentable
instant exactly like an unparseable one: the existing
``{"errors": ["<label> must be an ISO-8601 timestamp"]}`` 400.

``_parse_since_until`` is shared, so ``GET /api/alerts``,
``GET /api/alerts/export.csv``, ``GET /api/alerts/summary`` and
``GET /api/watches/<id>/alerts`` all regressed the same way. The instants that
are *just* inside the range (``0001-01-01T00:00:00+00:00``,
``9999-12-31T23:59:59+00:00``) and the spellings that already worked
(``Z``/``+00:00``/date-only) must keep parsing.

The same narrow ``except`` sat in ``app.alerts._parse_iso_utc``, which is the
listing-timestamp parser behind the ending-soon trigger:
``POST /api/watches/check`` -> ``check_watches()`` ->
``should_fire_ending_soon(new_ends, ...)`` -> ``_parse_iso_utc(ends_at)`` ->
``_as_utc(...).astimezone(timezone.utc)``. ``new_ends`` comes from the fetched
listing payload, so in live fetch mode it is remote-controlled and the path is
unauthenticated; the poisoned ``ends_at`` is also persisted, so every later
check re-raised. ``_parse_iso_utc`` already documents "or ``None``" for an
unparseable timestamp, and its callers read ``None`` as "not a valid
timestamp" (``should_fire_ending_soon`` returns ``False``), so the fix widens
that ``except`` too and the route keeps answering 200.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from app.alerts import _parse_iso_utc


#: Smallest / largest instants ``datetime`` can represent in UTC: accepted.
SMALLEST = "0001-01-01T00:00:00+00:00"
LARGEST = "9999-12-31T23:59:59+00:00"

#: Offsets that shift the instant past the representable range: rejected.
#: ``+00:01`` is the minimal such offset; ``+23:59``/``-23:59`` the maximal.
OVERFLOW_SINCE = "0001-01-01T00:00:00+23:59"
OVERFLOW_SINCE_MINIMAL = "0001-01-01T00:00:00+00:01"
OVERFLOW_UNTIL = "9999-12-31T23:59:59-23:59"
OVERFLOW_UNTIL_MINIMAL = "9999-12-31T23:59:59-00:01"


def _seed_price_drop(client, monkeypatch) -> int:
    """Create one watch and record one price-drop alert; return the watch id.

    Same idiom as ``tests/test_alert_since_until.py::_seed_price_drop``: the
    production check route is driven with a stubbed fetcher, so the stored
    ``created_at`` is the frozen clock (2025-06-15T12:00:00Z) and every
    in-range bound below matches exactly one row.
    """
    from tests.test_watches import _StubFetcher

    wid = client.post(
        "/api/watches",
        json={"url": "https://ebay.test/extreme-offset", "target_price": 100},
    ).get_json()["id"]
    monkeypatch.setattr(
        "app.watches.make_fetcher",
        lambda *a, **k: _StubFetcher(price_cents=4000),
    )
    assert client.post(f"/api/watches/{wid}/check").status_code == 200
    return wid


def _assert_rejected(resp, label: str) -> None:
    """The documented 400 JSON — never a 500, never an HTML error page."""
    assert resp.status_code == 400, (
        resp.status_code,
        resp.headers.get("Content-Type"),
        resp.get_data(as_text=True)[:200],
    )
    assert resp.is_json, resp.headers.get("Content-Type")
    assert resp.get_json() == {
        "errors": [f"{label} must be an ISO-8601 timestamp"]
    }


def _percent_encoded(raw: str) -> str:
    """The ``%2B`` spelling of an offset-bearing bound."""
    return raw.replace("+", "%2B")


# --------------------------------------------------------------------------
# The reported bug: an unrepresentable instant is bad input, not a 500
# --------------------------------------------------------------------------


def test_since_extreme_offset_is_400_in_both_spellings(client):
    """``since=0001-01-01T00:00:00+23:59`` is 400 for ``%2B`` and a literal ``+``."""
    for raw in (OVERFLOW_SINCE, _percent_encoded(OVERFLOW_SINCE)):
        _assert_rejected(client.get(f"/api/alerts?type=price_drop&since={raw}"), "since")


def test_until_extreme_offset_is_400_in_both_spellings(client):
    """``until=9999-12-31T23:59:59-23:59`` is 400 for both spellings."""
    for raw in (OVERFLOW_UNTIL, _percent_encoded(OVERFLOW_UNTIL)):
        _assert_rejected(client.get(f"/api/alerts?type=price_drop&until={raw}"), "until")


def test_minimal_overflowing_offsets_are_400_too(client):
    """One minute of offset is enough to overflow: the guard is not size-based."""
    for label, raw in (
        ("since", OVERFLOW_SINCE_MINIMAL),
        ("until", OVERFLOW_UNTIL_MINIMAL),
    ):
        for spelling in (raw, _percent_encoded(raw)):
            resp = client.get(f"/api/alerts?type=price_drop&{label}={spelling}")
            _assert_rejected(resp, label)


def test_both_bounds_overflowing_is_400_not_500(client):
    """Both bounds extreme: still the documented 400 (not the ordering 400)."""
    resp = client.get(
        "/api/alerts?type=price_drop"
        f"&since={_percent_encoded(OVERFLOW_SINCE)}"
        f"&until={_percent_encoded(OVERFLOW_UNTIL)}"
    )
    _assert_rejected(resp, "since")


def test_extreme_offset_also_400_on_the_shared_endpoints(client, monkeypatch):
    """``_parse_since_until`` is shared: summary/export/watch-scoped regressed too."""
    wid = _seed_price_drop(client, monkeypatch)

    for label, raw in (("since", OVERFLOW_SINCE), ("until", OVERFLOW_UNTIL)):
        query = f"{label}={_percent_encoded(raw)}"

        _assert_rejected(client.get(f"/api/alerts/summary?type=price_drop&{query}"), label)

        csv_resp = client.get(f"/api/alerts/export.csv?type=price_drop&{query}")
        assert csv_resp.status_code == 400, csv_resp.get_data(as_text=True)[:200]
        assert csv_resp.is_json, csv_resp.headers.get("Content-Type")
        assert csv_resp.get_json() == {
            "errors": [f"{label} must be an ISO-8601 timestamp"]
        }

        _assert_rejected(client.get(f"/api/watches/{wid}/alerts?{query}"), label)


# --------------------------------------------------------------------------
# Boundary regression: inside the range still parses (and still filters)
# --------------------------------------------------------------------------


def test_smallest_and_largest_representable_instants_are_accepted(client, monkeypatch):
    """A bound just inside the range parses and matches the seeded row."""
    _seed_price_drop(client, monkeypatch)

    # Both extrema are valid instants and bracket the seeded 2025-06-15T12:00:00Z.
    for query in (f"since={SMALLEST}", f"until={LARGEST}"):
        resp = client.get(f"/api/alerts?type=price_drop&{query}")
        assert resp.status_code == 200, resp.get_data(as_text=True)[:200]
        assert resp.is_json
        assert resp.get_json()["total"] == 1, query

    # ...and offset spellings that stay inside the range parse the same way
    # (``0001-01-02T00:00:00+00:00`` and ``9999-12-30T00:00:00+00:00`` are the
    # documented "just inside" values; ``+00:01``/``-23:59`` also stay legal
    # when the wall-clock field has room to absorb the shift).
    for query in (
        "since=0001-01-02T00:00:00+00:00",
        "since=0001-01-01T00:00:00-23:59",
        "since=0001-01-01T00:01:00%2B00:01",
        "until=9999-12-30T00:00:00+00:00",
        "until=9999-12-31T23:59:59%2B00:00",
        "until=9999-12-31T23:59:59+00:00",
    ):
        resp = client.get(f"/api/alerts?type=price_drop&{query}")
        assert resp.status_code == 200, (query, resp.get_data(as_text=True)[:200])
        assert resp.get_json()["total"] == 1, query


def test_already_working_spellings_still_parse(client, monkeypatch):
    """``Z``, ``+00:00`` and date-only keep behaving exactly as before."""
    _seed_price_drop(client, monkeypatch)
    baseline = client.get("/api/alerts?type=price_drop&since=2025-06-15T12:00:00Z")
    assert baseline.status_code == 200
    assert baseline.get_json()["total"] == 1

    for spelling in (
        "since=2025-06-15T12:00:00Z",
        "since=2025-06-15T12:00:00%2B00:00",
        "since=2025-06-15T12:00:00+00:00",
        "since=2025-06-15",  # date-only = midnight
        "until=2025-06-15T12:00:00Z",
        "until=2025-06-15",
    ):
        resp = client.get(f"/api/alerts?type=price_drop&{spelling}")
        assert resp.status_code == 200, (spelling, resp.get_data(as_text=True)[:200])
        expected = 1 if spelling != "until=2025-06-15" else 0
        assert resp.get_json()["total"] == expected, spelling


# --------------------------------------------------------------------------
# Unchanged behaviour
# --------------------------------------------------------------------------


def test_unparseable_since_is_still_400(client):
    """``since=not-a-date`` is unchanged: 400 with the same ``errors`` body."""
    _assert_rejected(client.get("/api/alerts?type=price_drop&since=not-a-date"), "since")


def test_inverted_since_until_is_still_400(client, monkeypatch):
    """Genuinely inverted instants keep their own 400 message."""
    _seed_price_drop(client, monkeypatch)
    resp = client.get(
        "/api/alerts?type=price_drop"
        "&since=2025-06-15T13:00:00Z&until=2025-06-15T12:00:00Z"
    )
    assert resp.status_code == 400
    assert resp.is_json
    assert resp.get_json() == {"errors": ["since must be <= until"]}


def test_extreme_offset_is_not_confused_with_an_inverted_pair(client, monkeypatch):
    """An overflowing ``since`` never reaches the ``since > until`` guard."""
    _seed_price_drop(client, monkeypatch)
    resp = client.get(
        "/api/alerts?type=price_drop"
        f"&since={_percent_encoded(OVERFLOW_SINCE)}&until=2025-06-15T12:00:00Z"
    )
    _assert_rejected(resp, "since")


# --------------------------------------------------------------------------
# The same root cause in ``_parse_iso_utc`` (``ends_at`` from a fetched listing)
# --------------------------------------------------------------------------
#
# ``POST /api/watches/check`` -> ``check_watches()`` ->
# ``should_fire_ending_soon(new_ends, ...)`` -> ``_parse_iso_utc(ends_at)`` ->
# ``_as_utc(...).astimezone(timezone.utc)``. ``new_ends`` is the timestamp of
# the *fetched listing*, so in live fetch mode it is remote-controlled (an
# unauthenticated caller cannot set it, but the marketplace can) and the
# poisoned value is persisted, so every later check re-raised. ``_parse_iso_utc``
# documents "or ``None``" for an unusable timestamp, and ``should_fire_ending_soon``
# reads ``None`` as "nothing to watch", so the fix is the same widened ``except``
# — no new exception, no HTTP response, no change of return type.

#: The offending fetched timestamp: same shape as ``OVERFLOW_SINCE``, but
#: arriving as a *listing* field rather than a query bound.
OVERFLOW_ENDS_AT = OVERFLOW_SINCE

#: Fixed clock and stored-timestamp format (conftest ``FIXED_NOW``); every route
#: below reads "now" through the ``app.now_fn`` seam, so the 60-minute
#: ending-soon window is deterministic.
NOW = datetime(2025, 6, 15, 12, 0, 0, tzinfo=timezone.utc)
STAMP = "%Y-%m-%dT%H:%M:%SZ"


class _ListingFetcher:
    """Fetcher returning one fixed result, ``ends_at`` included.

    ``tests.test_watches._StubFetcher`` hardcodes ``"ends_at": None``, so the
    fetched-timestamp path needs its own stub; otherwise this is the same idiom
    (installed through ``app.watches.make_fetcher``, the single seam both check
    routes call). The price sits *above* the watch target so no price-drop alert
    fires and the ending-soon branch is the only one exercised.
    """

    def __init__(self, *, ends_at, price_cents: int = 15000):
        self.ends_at = ends_at
        self.price_cents = price_cents
        self.calls: list = []

    def fetch(self, listing):
        self.calls.append(listing)
        return {
            "price_cents": self.price_cents,
            "status": "active",
            "ends_at": self.ends_at,
        }


def _stub_listing(monkeypatch, ends_at, *, price_cents: int = 15000) -> "_ListingFetcher":
    """Install a listing stub whose fetched ``ends_at`` is *ends_at*."""
    stub = _ListingFetcher(ends_at=ends_at, price_cents=price_cents)
    monkeypatch.setattr("app.watches.make_fetcher", lambda *a, **k: stub)
    return stub


def _create_watch(client, url: str = "https://ebay.test/i/ENDS-OFFSET", target=100) -> int:
    resp = client.post("/api/watches", json={"url": url, "target_price": target})
    assert resp.status_code == 201, resp.get_data(as_text=True)[:200]
    return resp.get_json()["id"]


def _assert_check_ok(resp) -> dict:
    """A check is a 200 JSON document — never the 500 text/html error page."""
    assert resp.status_code == 200, (
        resp.status_code,
        resp.headers.get("Content-Type"),
        resp.get_data(as_text=True)[:200],
    )
    assert resp.is_json, resp.headers.get("Content-Type")
    return resp.get_json()


# ------------------------------------------------------------- unit level


def test_parse_iso_utc_returns_none_for_an_unrepresentable_instant():
    """The documented "or ``None``" covers an out-of-range instant (no raise)."""
    for raw in (
        OVERFLOW_ENDS_AT,
        OVERFLOW_UNTIL,
        OVERFLOW_SINCE_MINIMAL,
        OVERFLOW_UNTIL_MINIMAL,
    ):
        assert _parse_iso_utc(raw) is None, raw


def test_parse_iso_utc_still_parses_the_ordinary_forms():
    """The widened ``except`` must not cost any working spelling."""
    assert _parse_iso_utc("2025-01-01T00:00:00Z") == datetime(
        2025, 1, 1, tzinfo=timezone.utc
    )
    # ``Z``, a literal ``+00:00``, an offset and a date-only value all resolve
    # to the same aware UTC instant; naive input is read as UTC.
    for spelling, expected in (
        ("2025-01-01T00:00:00+00:00", datetime(2025, 1, 1, tzinfo=timezone.utc)),
        ("2025-01-01T02:00:00+02:00", datetime(2025, 1, 1, tzinfo=timezone.utc)),
        ("2025-01-01T00:00:00", datetime(2025, 1, 1, tzinfo=timezone.utc)),
        ("2025-01-01", datetime(2025, 1, 1, tzinfo=timezone.utc)),
        (SMALLEST, datetime(1, 1, 1, tzinfo=timezone.utc)),
        (LARGEST, datetime(9999, 12, 31, 23, 59, 59, tzinfo=timezone.utc)),
    ):
        assert _parse_iso_utc(spelling) == expected, spelling

    # The pre-existing "unusable input is None" contract is unchanged.
    for empty in (None, "", "   ", "not-a-date"):
        assert _parse_iso_utc(empty) is None, empty


# ------------------------------------------------------- the real check route


def test_check_all_watches_extreme_ends_at_is_200_not_500(client, conn, app, monkeypatch):
    """``POST /api/watches/check`` with a remote-controlled ``ends_at``: 200 JSON."""
    watch_id = _create_watch(client)
    stub = _stub_listing(monkeypatch, OVERFLOW_ENDS_AT)
    app.now_fn = lambda: NOW

    body = _assert_check_ok(client.post("/api/watches/check"))

    assert stub.calls, "the check route never reached the fetcher"
    assert body["checked"] == 1
    assert body["ending_soon"] == []
    assert body["triggered"] == []

    # Nothing fired, so nothing is marked as notified...
    row = conn.execute("SELECT * FROM watch WHERE id = ?", (watch_id,)).fetchone()
    assert row["ending_soon_notified_at"] is None
    # ...but the offending value is persisted (that is what made every later
    # check 500 as well), which now must stay harmless.
    assert row["ends_at"] == OVERFLOW_ENDS_AT
    assert _assert_check_ok(client.post("/api/watches/check"))["checked"] == 1


def test_check_one_watch_extreme_ends_at_is_200_not_500(client, app, monkeypatch):
    """``POST /api/watches/<id>/check`` on the same poisoned listing: 200 JSON."""
    watch_id = _create_watch(client, url="https://ebay.test/i/ENDS-OFFSET-ONE")
    _stub_listing(monkeypatch, OVERFLOW_ENDS_AT)
    app.now_fn = lambda: NOW

    body = _assert_check_ok(client.post(f"/api/watches/{watch_id}/check"))

    assert body["watch_id"] == watch_id
    assert body["price"] == 150.0
    assert body["alert"] is None


# ------------------------------------- boundary: legitimate alerts still fire


def test_ordinary_ends_at_inside_the_window_still_fires(client, conn, app, monkeypatch):
    """The guard silences only unusable timestamps — not a real ending-soon."""
    watch_id = _create_watch(client, url="https://ebay.test/i/ENDS-SOON")
    ends = (NOW + timedelta(minutes=30)).strftime(STAMP)
    _stub_listing(monkeypatch, ends)
    app.now_fn = lambda: NOW

    body = _assert_check_ok(client.post("/api/watches/check"))

    assert body["checked"] == 1
    assert body["ending_soon"] == [{"id": watch_id, "item_name": "ENDS-SOON"}]
    row = conn.execute("SELECT * FROM watch WHERE id = ?", (watch_id,)).fetchone()
    assert row["ends_at"] == ends
    assert row["ending_soon_notified_at"]

    # ...and the alert is visible through the ending-soon list endpoint.
    listed = client.get("/api/alerts?type=ending_soon")
    assert listed.status_code == 200
    assert listed.get_json()["total"] == 1


def test_ends_at_outside_the_window_behaves_as_before(client, conn, app, monkeypatch):
    """Far past / far future timestamps: parsed, but outside the lead window."""
    for url, ends in (
        ("https://ebay.test/i/ENDS-FUTURE", "2099-01-01T00:00:00Z"),
        ("https://ebay.test/i/ENDS-PAST", "2001-01-01T00:00:00Z"),
    ):
        watch_id = _create_watch(client, url=url)
        _stub_listing(monkeypatch, ends)
        app.now_fn = lambda: NOW

        body = _assert_check_ok(client.post("/api/watches/check"))

        assert body["checked"] == 1, ends
        assert body["ending_soon"] == [], ends
        row = conn.execute("SELECT * FROM watch WHERE id = ?", (watch_id,)).fetchone()
        assert row["ends_at"] == ends
        assert row["ending_soon_notified_at"] is None
        # Leave no active watch behind for the next iteration's count.
        assert client.delete(f"/api/watches/{watch_id}").status_code == 204


def test_extreme_ends_at_does_not_displace_a_later_legitimate_alert(
    client, conn, app, monkeypatch
):
    """A poisoned fetch is inert; a sane ``ends_at`` still fires the alert."""
    watch_id = _create_watch(client, url="https://ebay.test/i/ENDS-RECOVER")
    app.now_fn = lambda: NOW

    _stub_listing(monkeypatch, OVERFLOW_ENDS_AT)
    assert _assert_check_ok(client.post("/api/watches/check"))["ending_soon"] == []

    ends = (NOW + timedelta(minutes=10)).strftime(STAMP)
    _stub_listing(monkeypatch, ends)
    body = _assert_check_ok(client.post("/api/watches/check"))

    assert body["ending_soon"] == [{"id": watch_id, "item_name": "ENDS-RECOVER"}]
    row = conn.execute("SELECT * FROM watch WHERE id = ?", (watch_id,)).fetchone()
    assert row["ends_at"] == ends
    assert row["ending_soon_notified_at"]
