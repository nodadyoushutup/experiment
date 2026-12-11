"""JSON 404/405 for /api paths, HTML elsewhere (EXPERIMENT-62)."""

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
