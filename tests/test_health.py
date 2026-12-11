"""GET /api/health liveness endpoint (EXPERIMENT-63)."""

from __future__ import annotations


def test_health_ok(client):
    resp = client.get("/api/health")
    assert resp.status_code == 200
    assert resp.is_json
    assert resp.get_json() == {"status": "ok", "tier": "pro"}


def test_health_trailing_slash_alias(client):
    resp = client.get("/api/health/")
    assert resp.status_code == 200
    assert resp.get_json()["status"] == "ok"


def test_health_db_failure_is_503(app, client, monkeypatch):
    class _BrokenConn:
        def execute(self, *args, **kwargs):
            raise RuntimeError("db down")

        def close(self):  # fixture teardown calls app.db_conn.close()
            pass

    monkeypatch.setattr(app, "db_conn", _BrokenConn())
    resp = client.get("/api/health")
    assert resp.status_code == 503
    assert resp.get_json() == {"status": "error"}


def test_health_post_is_json_405(client):
    resp = client.post("/api/health")
    assert resp.status_code == 405
    assert resp.is_json
    assert resp.get_json() == {"error": "method not allowed"}
