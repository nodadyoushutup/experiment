"""GET /api/alerts?include_dismissed= and GET /api/alerts/export.csv (EXPERIMENT-56).

Covers the listing filter/error contract plus the read-only CSV export route
(header row, row order, dismissed rendering, 400 error contract, and that the
route is registered exactly once).

Both endpoints share the same filter parser, so the export assertions double as
a regression check on the listing query.

The export view is registered on the ``alerts_bp`` blueprint, so it must be
declared exactly once (a duplicate endpoint name breaks blueprint registration).
"""

from __future__ import annotations

# Contract tests for the alerts listing filter and the read-only CSV export route.
# The export rule must be registered exactly once (see
# test_export_csv_route_registered_exactly_once) so that it can neither shadow
# GET /api/alerts/<int:alert_id> nor collide with itself at blueprint
# registration time.


def _seed(client, monkeypatch):
    from tests.test_watches import _StubFetcher

    wid = client.post(
        "/api/watches",
        json={"url": "https://ebay.test/inc", "target_price": 100},
    ).get_json()["id"]
    monkeypatch.setattr(
        "app.watches.make_fetcher",
        lambda *a, **k: _StubFetcher(price_cents=5000),
    )
    assert client.post(f"/api/watches/{wid}/check").status_code == 200
    alerts = client.get("/api/alerts?type=price_drop").get_json()["alerts"]
    assert alerts
    return alerts[0]["id"]


def test_default_hides_dismissed(client, monkeypatch):
    aid = _seed(client, monkeypatch)
    assert client.delete(f"/api/alerts/{aid}").status_code == 200
    body = client.get("/api/alerts?type=price_drop").get_json()["alerts"]
    assert all(a["id"] != aid for a in body)


def test_include_dismissed_true_shows_row(client, monkeypatch):
    aid = _seed(client, monkeypatch)
    assert client.delete(f"/api/alerts/{aid}").status_code == 200
    body = client.get(
        "/api/alerts?type=price_drop&include_dismissed=true"
    ).get_json()["alerts"]
    match = [a for a in body if a["id"] == aid]
    assert match and match[0]["dismissed_at"] and match[0]["dismissed"] is True


def test_include_dismissed_invalid_400(client):
    r = client.get("/api/alerts?type=price_drop&include_dismissed=maybe")
    assert r.status_code == 400
    assert "errors" in r.get_json()


def test_export_csv_has_header_and_price_drop_row(client, monkeypatch):
    aid = _seed(client, monkeypatch)
    r = client.get("/api/alerts/export.csv?type=price_drop")
    assert r.status_code == 200
    assert r.headers["Content-Type"].startswith("text/csv")
    assert 'filename="alerts.csv"' in r.headers["Content-Disposition"]
    lines = [ln for ln in r.get_data(as_text=True).splitlines() if ln]
    assert lines[0] == "id,watch_id,old_price,new_price,dismissed,created_at"
    rows = [ln.split(",") for ln in lines[1:]]
    match = [row for row in rows if row[0] == str(aid)]
    assert match and match[0][4] == "false"


def test_export_csv_zero_matches_header_only(client):
    r = client.get("/api/alerts/export.csv?type=price_drop")
    assert r.status_code == 200
    lines = [ln for ln in r.get_data(as_text=True).splitlines() if ln]
    assert lines == ["id,watch_id,old_price,new_price,dismissed,created_at"]


def test_export_csv_does_not_shadow_alert_detail(client, monkeypatch):
    aid = _seed(client, monkeypatch)
    r = client.get(f"/api/alerts/{aid}?type=price_drop")
    assert r.status_code == 200
    assert r.get_json()["id"] == aid


def test_restore_via_patch_puts_row_back_in_default_listing(client, monkeypatch):
    aid = _seed(client, monkeypatch)
    assert client.delete(f"/api/alerts/{aid}").status_code == 200
    hidden = client.get("/api/alerts?type=price_drop").get_json()["alerts"]
    assert all(a["id"] != aid for a in hidden)

    restored = client.patch(f"/api/alerts/{aid}", json={"dismissed": False})
    assert restored.status_code == 200
    assert restored.get_json()["dismissed"] is False

    visible = client.get("/api/alerts?type=price_drop").get_json()["alerts"]
    shown = [a for a in visible if a["id"] == aid]
    assert shown and shown[0]["dismissed_at"] is None


def test_bulk_restore_puts_row_back_in_default_listing(client, monkeypatch):
    aid = _seed(client, monkeypatch)
    assert client.delete(f"/api/alerts/{aid}").status_code == 200

    restored = client.post("/api/alerts/restore", json={"ids": [aid]})
    assert restored.status_code == 200
    body = restored.get_json()
    assert body["restored"] == 1
    assert aid in body["ids"]

    visible = client.get("/api/alerts?type=price_drop").get_json()["alerts"]
    shown = [a for a in visible if a["id"] == aid]
    assert shown and shown[0]["dismissed_at"] is None


# ------------------------------------------------- GET /api/alerts/export.csv


def _csv_lines(response):
    body = response.get_data(as_text=True)
    return [line for line in body.splitlines() if line.strip() != ""]


def test_export_csv_header_only_when_no_matches(client):
    r = client.get("/api/alerts/export.csv?type=price_drop")
    assert r.status_code == 200
    assert r.headers["Content-Type"] == "text/csv; charset=utf-8"
    assert r.headers["Content-Disposition"] == 'attachment; filename="alerts.csv"'
    assert _csv_lines(r) == ["id,watch_id,old_price,new_price,dismissed,created_at"]


def test_export_csv_row_ascending_with_dismissed_false(client, monkeypatch):
    aid = _seed(client, monkeypatch)
    r = client.get("/api/alerts/export.csv?type=price_drop")
    assert r.status_code == 200
    lines = _csv_lines(r)
    assert lines[0] == "id,watch_id,old_price,new_price,dismissed,created_at"
    assert len(lines) == 2
    fields = lines[1].split(",")
    assert fields[0] == str(aid)
    assert fields[4] == "false"


def test_export_csv_include_dismissed_marks_true(client, monkeypatch):
    aid = _seed(client, monkeypatch)
    assert client.delete(f"/api/alerts/{aid}").status_code == 200

    hidden = client.get("/api/alerts/export.csv?type=price_drop")
    assert len(_csv_lines(hidden)) == 1

    shown = client.get(
        "/api/alerts/export.csv?type=price_drop&include_dismissed=true"
    )
    assert shown.status_code == 200
    lines = _csv_lines(shown)
    assert len(lines) == 2
    assert lines[1].split(",")[0] == str(aid)
    assert lines[1].split(",")[4] == "true"


def test_export_csv_invalid_filter_400(client):
    r = client.get("/api/alerts/export.csv?type=price_drop&include_dismissed=maybe")
    assert r.status_code == 400
    assert "errors" in r.get_json()
    assert not r.get_data(as_text=True).startswith("id,watch_id")


def test_export_csv_route_registered_exactly_once(client):
    rules = [
        rule
        for rule in client.application.url_map.iter_rules()
        if rule.rule == "/api/alerts/export.csv"
    ]
    assert len(rules) == 1


def test_export_csv_watch_id_filter_matches_only_watch(client, monkeypatch):
    aid = _seed(client, monkeypatch)
    listed = client.get("/api/alerts?type=price_drop").get_json()["alerts"]
    wid = listed[0]["watch_id"]
    r = client.get(f"/api/alerts/export.csv?watch_id={wid}")
    assert r.status_code == 200
    lines = _csv_lines(r)
    assert lines[0] == "id,watch_id,old_price,new_price,dismissed,created_at"
    assert len(lines) == 2
    assert lines[1].split(",")[0] == str(aid)


def test_export_csv_without_filters_is_header_only(client):
    r = client.get("/api/alerts/export.csv")
    assert r.status_code == 200
    assert _csv_lines(r) == ["id,watch_id,old_price,new_price,dismissed,created_at"]


def test_export_csv_invalid_since_400(client):
    r = client.get("/api/alerts/export.csv?type=price_drop&since=not-a-timestamp")
    assert r.status_code == 400
    assert "errors" in r.get_json()
    assert not r.get_data(as_text=True).startswith("id,watch_id")


# ---------------------------------------- EXPERIMENT-56: export.csv coverage


def test_export_csv_alert_detail_route_still_resolves(client, monkeypatch):
    """GET /api/alerts/<int:alert_id> must not be shadowed by the export route."""
    aid = _seed(client, monkeypatch)
    r = client.get(f"/api/alerts/{aid}?type=price_drop")
    assert r.status_code == 200
    assert r.get_json()["id"] == aid


def test_export_csv_no_matches_is_header_only_200(client):
    r = client.get("/api/alerts/export.csv?type=price_drop")
    assert r.status_code == 200
    assert _csv_lines(r) == ["id,watch_id,old_price,new_price,dismissed,created_at"]


def test_export_csv_rows_ascending_and_dismissed_false(client, monkeypatch):
    aid = _seed(client, monkeypatch)
    r = client.get("/api/alerts/export.csv?type=price_drop")
    assert r.status_code == 200
    rows = _csv_lines(r)[1:]
    ids = [int(row.split(",")[0]) for row in rows]
    assert ids == sorted(ids)
    match = [row for row in rows if row.split(",")[0] == str(aid)]
    assert match and match[0].split(",")[4] == "false"


def test_export_csv_include_dismissed_marks_row_true(client, monkeypatch):
    aid = _seed(client, monkeypatch)
    assert client.delete(f"/api/alerts/{aid}").status_code == 200
    r = client.get("/api/alerts/export.csv?type=price_drop&include_dismissed=true")
    assert r.status_code == 200
    match = [row for row in _csv_lines(r)[1:] if row.split(",")[0] == str(aid)]
    assert match and match[0].split(",")[4] == "true"


def test_export_csv_invalid_include_dismissed_400_errors_list(client):
    r = client.get("/api/alerts/export.csv?type=price_drop&include_dismissed=maybe")
    assert r.status_code == 400
    assert isinstance(r.get_json()["errors"], list)


def test_export_csv_invalid_since_400_errors_list(client):
    r = client.get("/api/alerts/export.csv?type=price_drop&since=not-a-timestamp")
    assert r.status_code == 400
    assert isinstance(r.get_json()["errors"], list)


def test_export_csv_invalid_sort_400_errors_list(client):
    """Export reuses list_alerts()'s sort/order validation."""
    r = client.get("/api/alerts/export.csv?type=price_drop&sort=bogus")
    assert r.status_code == 400
    assert isinstance(r.get_json()["errors"], list)
    assert not r.get_data(as_text=True).startswith("id,watch_id")


def test_export_csv_is_read_only_get(client):
    """The export route is read-only: a write method must not be accepted."""
    assert client.post("/api/alerts/export.csv").status_code == 405


def test_export_csv_invalid_sort_400(client):
    """An invalid ``sort`` must fail like ``GET /api/alerts`` does."""
    r = client.get("/api/alerts/export.csv?type=price_drop&sort=bogus")
    assert r.status_code == 400
    assert isinstance(r.get_json()["errors"], list)
    assert not r.get_data(as_text=True).startswith("id,watch_id")


def test_export_csv_invalid_order_400(client):
    """An invalid ``order`` must fail like ``GET /api/alerts`` does."""
    r = client.get("/api/alerts/export.csv?type=price_drop&order=bogus")
    assert r.status_code == 400
    assert isinstance(r.get_json()["errors"], list)
    assert not r.get_data(as_text=True).startswith("id,watch_id")


def test_export_csv_invalid_order_400_errors_list(client):
    """Export reuses list_alerts()'s sort/order validation for ``order``."""
    r = client.get("/api/alerts/export.csv?type=price_drop&order=bogus")
    assert r.status_code == 400
    assert isinstance(r.get_json()["errors"], list)
    assert not r.get_data(as_text=True).startswith("id,watch_id")