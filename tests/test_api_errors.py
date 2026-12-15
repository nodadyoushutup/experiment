"""JSON 404/405/500 for /api paths, HTML elsewhere (EXPERIMENT-62, -110)."""

from __future__ import annotations


def test_unknown_api_path_is_json_404(client):
    resp = client.get("/api/nope")
    assert resp.status_code == 404
    assert resp.is_json
    assert resp.get_json() == {"error": "not found"}


def test_wrong_method_on_api_is_json_405(client):
    resp = client.put("/api/watches/1", json={})
    assert resp.status_code == 405
    assert resp.is_json
    assert resp.get_json() == {"error": "method not allowed"}
    allow = {m.strip() for m in resp.headers["Allow"].split(",")}
    assert {"GET", "PATCH", "DELETE"} <= allow


def test_unknown_html_path_still_renders_html_404(client):
    resp = client.get("/nope")
    assert resp.status_code == 404
    assert not resp.is_json
    assert "text/html" in resp.content_type


def test_wrong_method_on_html_path_stays_html_405(client):
    resp = client.put("/listings")
    assert resp.status_code == 405
    assert not resp.is_json


# ----------------------------------------------------------------- 500


def _boom(*_args, **_kwargs):
    """A route/dependency that raises — the unhandled-exception repro."""
    raise RuntimeError("boom")


def test_unhandled_error_on_api_route_is_json_500(client, monkeypatch):
    """An exception inside an /api view is the documented JSON 500 body."""
    monkeypatch.setattr("app.models.get_watch", _boom)

    resp = client.get("/api/watches/1")

    assert resp.status_code == 500
    assert resp.is_json
    assert resp.get_json() == {"error": "internal server error"}
    # The exception text is logged, never leaked to the client.
    assert "boom" not in resp.get_data(as_text=True)


def test_unhandled_error_on_html_route_stays_html_500(app, client):
    """A non-/api failure keeps Flask's default HTML error page."""
    app.add_url_rule("/boom", "boom", _boom)

    resp = client.get("/boom")

    assert resp.status_code == 500
    assert not resp.is_json
    assert "text/html" in resp.content_type


def test_api_prefix_root_error_is_json(app, client):
    """The ``/api`` prefix root takes the JSON branch too (same guard)."""
    app.add_url_rule("/api", "api_root_boom", _boom)

    resp = client.get("/api")

    assert resp.status_code == 500
    assert resp.is_json
    assert resp.get_json() == {"error": "internal server error"}
