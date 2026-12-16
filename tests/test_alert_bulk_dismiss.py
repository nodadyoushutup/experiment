"""Tests for POST /api/alerts/dismiss (bulk dismiss), listing, and CSV export.

Also covers the read-only ``GET /api/alerts/export.csv`` CSV export route.

Covers the bulk-dismiss route added to the alerts blueprint in app/watches.py:
multi-id dismissal, idempotent re-posts, 400 validation failures, and the
``dismissed_at`` round-trip through ``GET /api/alerts`` (default excludes
dismissed rows; ``include_dismissed=true`` shows their ``dismissed_at``).

The trailing section covers the read-only ``GET /api/alerts/export.csv``
route: header/row shape, ascending ``created_at`` ordering, the ``dismissed``
column, ``watch_id`` filtering, 400 validation, and precedence over the
``GET /api/alerts/<id>`` detail route.

The export route must be reachable at exactly ``/api/alerts/export.csv``
(i.e. registered on the already-mounted alerts blueprint with the ``/alerts``
prefix), not under any additional prefix, and it must be declared exactly once
(a duplicate rule/endpoint on the blueprint makes the whole app fail to build;
a single view function may be registered for both the bare and trailing-slash
path, but it must not be decorated twice with the same rule/endpoint pair).
"""

from __future__ import annotations


def _seed(client, monkeypatch, n=1, price_cents=5000):
    """Create *n* alerts via the watch-check path; return their ids oldest first."""
    from tests.test_watches import _StubFetcher

    monkeypatch.setattr(
        "app.watches.make_fetcher",
        lambda *a, **k: _StubFetcher(price_cents=price_cents),
    )
    for i in range(n):
        wid = client.post(
            "/api/watches",
            json={"url": f"https://ebay.test/bulk-{i}", "target_price": 100},
        ).get_json()["id"]
        assert client.post(f"/api/watches/{wid}/check").status_code == 200
    alerts = client.get("/api/alerts?type=price_drop").get_json()["alerts"]
    assert len(alerts) == n
    return [a["id"] for a in alerts]


def test_bulk_dismiss_multiple_ids(client, monkeypatch):
    ids = _seed(client, monkeypatch, n=3)
    r = client.post("/api/alerts/dismiss", json={"ids": ids})
    assert r.status_code == 200
    body = r.get_json()
    assert body["dismissed"] == 3
    assert sorted(body["ids"]) == sorted(ids)
    assert body["missing"] == []

    listed = client.get("/api/alerts?type=price_drop").get_json()["alerts"]
    assert all(a["id"] not in ids for a in listed)


def test_bulk_dismiss_reports_missing_ids(client, monkeypatch):
    (aid,) = _seed(client, monkeypatch, n=1)
    r = client.post("/api/alerts/dismiss", json={"ids": [aid, 99999]})
    assert r.status_code == 200
    body = r.get_json()
    assert body["dismissed"] == 1
    assert body["ids"] == [aid]
    assert body["missing"] == [99999]


def test_bulk_dismiss_is_idempotent(client, monkeypatch):
    ids = _seed(client, monkeypatch, n=2)
    first = client.post("/api/alerts/dismiss", json={"ids": ids}).get_json()
    assert first["dismissed"] == 2
    second = client.post("/api/alerts/dismiss", json={"ids": ids})
    assert second.status_code == 200
    body = second.get_json()
    # ``missing`` keeps request order (duplicates removed), not sorted order.
    assert body == {"dismissed": 0, "ids": [], "missing": ids}


def test_bulk_dismiss_collapses_duplicate_ids(client, monkeypatch):
    (aid,) = _seed(client, monkeypatch, n=1)
    body = client.post("/api/alerts/dismiss", json={"ids": [aid, aid]}).get_json()
    assert body["dismissed"] == 1
    assert body["ids"] == [aid]


def test_bulk_dismiss_non_json_400(client):
    r = client.post(
        "/api/alerts/dismiss", data="not json", content_type="application/json"
    )
    assert r.status_code == 400
    assert "errors" in r.get_json()


def test_bulk_dismiss_missing_ids_key_400(client):
    r = client.post("/api/alerts/dismiss", json={"id": [1]})
    assert r.status_code == 400
    assert "errors" in r.get_json()


def test_bulk_dismiss_empty_ids_400(client):
    r = client.post("/api/alerts/dismiss", json={"ids": []})
    assert r.status_code == 400
    assert "errors" in r.get_json()


def test_bulk_dismiss_non_list_ids_400(client):
    r = client.post("/api/alerts/dismiss", json={"ids": 7})
    assert r.status_code == 400
    assert "errors" in r.get_json()


def test_bulk_dismiss_non_integer_ids_400(client):
    for bad in (["1"], [1.5], [True], [None]):
        r = client.post("/api/alerts/dismiss", json={"ids": bad})
        assert r.status_code == 400, bad
        assert "errors" in r.get_json()


def test_dismissed_alert_hidden_by_default_shown_with_include_dismissed(client, monkeypatch):
    (aid,) = _seed(client, monkeypatch, n=1)
    assert client.post("/api/alerts/dismiss", json={"ids": [aid]}).status_code == 200

    default = client.get("/api/alerts?type=price_drop").get_json()["alerts"]
    assert all(a["id"] != aid for a in default)

    included = client.get(
        "/api/alerts?type=price_drop&include_dismissed=true"
    ).get_json()["alerts"]
    match = [a for a in included if a["id"] == aid]
    assert match and match[0]["dismissed_at"] and match[0]["dismissed"] is True


# ---------------------------------------------------------------- export.csv
# The route itself lives in app/watches.py and must be registered ahead of the
# GET /api/alerts/<id> detail route so the literal "export.csv" path wins.
# Invalid filters (including a bad ``sort``) must be rejected with the same
# 400 + ``{"errors": [...]}`` JSON shape the listing endpoint uses.

_CSV_HEADER = ["id", "watch_id", "old_price", "new_price", "dismissed", "created_at"]


def _csv_rows(response):
    """Parse a CSV response body into a list of string rows."""
    import csv
    import io

    return list(csv.reader(io.StringIO(response.data.decode("utf-8"))))


def test_export_csv_header_and_rows(client, monkeypatch):
    ids = _seed(client, monkeypatch, n=2)
    r = client.get("/api/alerts/export.csv?type=price_drop")
    assert r.status_code == 200
    assert r.headers["Content-Type"].startswith("text/csv; charset=utf-8")
    assert r.headers["Content-Disposition"] == 'attachment; filename="alerts.csv"'
    rows = _csv_rows(r)
    assert rows[0] == _CSV_HEADER
    assert sorted(int(row[0]) for row in rows[1:]) == sorted(ids)
    assert all(row[4] == "false" for row in rows[1:])


def test_export_csv_rows_ascending_created_at(client, monkeypatch):
    _seed(client, monkeypatch, n=3)
    rows = _csv_rows(client.get("/api/alerts/export.csv?type=price_drop"))
    stamps = [row[5] for row in rows[1:]]
    assert stamps == sorted(stamps)


def test_export_csv_header_only_when_no_matches(client):
    r = client.get("/api/alerts/export.csv?type=price_drop")
    assert r.status_code == 200
    assert r.headers["Content-Type"].startswith("text/csv; charset=utf-8")
    assert r.headers["Content-Disposition"] == 'attachment; filename="alerts.csv"'
    rows = _csv_rows(r)
    assert rows == [_CSV_HEADER]


def test_export_csv_unknown_type_header_only(client, monkeypatch):
    """An unknown ``type`` matches no rows even when price-drop rows exist."""
    _seed(client, monkeypatch, n=3)
    r = client.get("/api/alerts/export.csv?type=bogus")
    assert r.status_code == 200
    # The body is exactly the header row: a stray data row cannot slip through.
    assert r.get_data(as_text=True) == ",".join(_CSV_HEADER) + "\r\n"
    assert _csv_rows(r) == [_CSV_HEADER]


def test_export_csv_ending_soon_type_header_only(client, monkeypatch):
    """``type=ending_soon`` is not the export's collection: header only."""
    _seed(client, monkeypatch, n=3)
    r = client.get("/api/alerts/export.csv?type=ending_soon")
    assert r.status_code == 200
    assert r.headers["Content-Type"].startswith("text/csv; charset=utf-8")
    assert r.headers["Content-Disposition"] == 'attachment; filename="alerts.csv"'
    assert _csv_rows(r) == [_CSV_HEADER]


def test_export_csv_price_drop_type_is_case_insensitive(client, monkeypatch):
    """``price_drop`` in any casing still dumps every matching row."""
    ids = _seed(client, monkeypatch, n=2)
    for value in ("price_drop", "PRICE_DROP", "Price_Drop"):
        r = client.get(f"/api/alerts/export.csv?type={value}")
        assert r.status_code == 200, value
        rows = _csv_rows(r)
        assert rows[0] == _CSV_HEADER, value
        assert sorted(int(row[0]) for row in rows[1:]) == sorted(ids), value


def test_export_csv_empty_type_defaults_to_price_drop(client, monkeypatch):
    """An empty ``type=`` keeps the price-drop dump (default collection)."""
    ids = _seed(client, monkeypatch, n=2)
    r = client.get("/api/alerts/export.csv?type=")
    assert r.status_code == 200
    rows = _csv_rows(r)
    assert rows[0] == _CSV_HEADER
    assert sorted(int(row[0]) for row in rows[1:]) == sorted(ids)


def test_export_csv_absent_type_defaults_to_price_drop(client, monkeypatch):
    """Regression guard: no ``type`` at all still dumps price-drop rows."""
    ids = _seed(client, monkeypatch, n=2)
    r = client.get("/api/alerts/export.csv")
    assert r.status_code == 200
    rows = _csv_rows(r)
    assert rows[0] == _CSV_HEADER
    assert sorted(int(row[0]) for row in rows[1:]) == sorted(ids)


def test_export_csv_unknown_type_still_validates_filters(client):
    """An unknown ``type`` must not short-circuit filter validation."""
    r = client.get("/api/alerts/export.csv?type=bogus&sort=bogus")
    assert r.status_code == 400
    assert "errors" in r.get_json()
    r = client.get("/api/alerts/export.csv?type=bogus&offset=-1")
    assert r.status_code == 400
    assert "errors" in r.get_json()


def test_export_csv_since_filter_excludes_older_rows(client, monkeypatch):
    _seed(client, monkeypatch, n=1)
    rows = _csv_rows(
        client.get(
            "/api/alerts/export.csv?type=price_drop&since=2999-01-01T00:00:00Z"
        )
    )
    assert rows == [_CSV_HEADER]


def test_export_csv_until_filter_excludes_newer_rows(client, monkeypatch):
    _seed(client, monkeypatch, n=1)
    rows = _csv_rows(
        client.get(
            "/api/alerts/export.csv?type=price_drop&until=2000-01-01T00:00:00Z"
        )
    )
    assert rows == [_CSV_HEADER]


def test_export_csv_include_dismissed_false_matches_default(client, monkeypatch):
    (aid,) = _seed(client, monkeypatch, n=1)
    assert client.post("/api/alerts/dismiss", json={"ids": [aid]}).status_code == 200
    for value in ("false", "0"):
        rows = _csv_rows(
            client.get(
                f"/api/alerts/export.csv?type=price_drop&include_dismissed={value}"
            )
        )
        assert rows == [_CSV_HEADER], value


def test_export_csv_dismissed_column_and_include_dismissed(client, monkeypatch):
    (aid,) = _seed(client, monkeypatch, n=1)
    assert client.post("/api/alerts/dismiss", json={"ids": [aid]}).status_code == 200

    default = _csv_rows(client.get("/api/alerts/export.csv?type=price_drop"))
    assert default == [_CSV_HEADER]

    included = _csv_rows(
        client.get("/api/alerts/export.csv?type=price_drop&include_dismissed=true")
    )
    assert len(included) == 2
    assert included[1][0] == str(aid)
    assert included[1][4] == "true"


def test_export_csv_watch_id_filter(client, monkeypatch):
    _seed(client, monkeypatch, n=2)
    alerts = client.get("/api/alerts?type=price_drop").get_json()["alerts"]
    wid = alerts[0]["watch_id"]
    rows = _csv_rows(
        client.get(f"/api/alerts/export.csv?type=price_drop&watch_id={wid}")
    )
    assert len(rows) == 2
    assert rows[1][0] == str(alerts[0]["id"])


def test_export_csv_invalid_filters_400(client):
    for query in (
        "type=price_drop&watch_id=abc",
        "type=price_drop&include_dismissed=maybe",
        "type=price_drop&since=not-a-date",
        "type=price_drop&sort=bogus",
    ):
        r = client.get(f"/api/alerts/export.csv?{query}")
        assert r.status_code == 400, query
        assert "errors" in r.get_json()
        assert r.headers["Content-Type"].startswith("application/json")


def test_export_csv_invalid_sort_400(client):
    """Invalid ``sort``/``order`` reuse the list endpoint's validation."""
    for query in (
        "type=price_drop&sort=bogus",
        "type=price_drop&order=sideways",
    ):
        r = client.get(f"/api/alerts/export.csv?{query}")
        assert r.status_code == 400, query
        assert "errors" in r.get_json()


def test_export_csv_since_after_until_400(client):
    r = client.get(
        "/api/alerts/export.csv?type=price_drop"
        "&since=2025-06-02T00:00:00Z&until=2025-06-01T00:00:00Z"
    )
    assert r.status_code == 400
    assert "errors" in r.get_json()
    assert r.headers["Content-Type"].startswith("application/json")


def test_export_csv_does_not_shadow_detail_route(client):
    assert client.get("/api/alerts/999999?type=price_drop").status_code == 404


def test_export_csv_route_registered_once(client):
    """Regression: the export route must be served by one view, and GET-only.

    The literal ``/api/alerts/export.csv`` path must be registered on exactly
    one rule, and every rule for that path (bare and trailing-slash form alike)
    must map to the *same* endpoint function — a second, distinct view for the
    export path would be a real duplicate registration.
    """
    rules = [
        r
        for r in client.application.url_map.iter_rules()
        if r.rule == "/api/alerts/export.csv"
    ]
    assert len(rules) == 1
    assert "GET" in rules[0].methods
    endpoints = {
        r.endpoint
        for r in client.application.url_map.iter_rules()
        if r.rule.rstrip("/") == "/api/alerts/export.csv"
    }
    assert len(endpoints) == 1