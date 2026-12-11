"""GET /api/watches/quota coverage (EXPERIMENT-30)."""

from __future__ import annotations


def test_quota_empty(client, resolved_config):
    resp = client.get("/api/watches/quota")
    assert resp.status_code == 200
    body = resp.get_json()
    assert body["used"] == 0
    assert body["limit"] == resolved_config["PRO_WATCH_LIMIT"]
    assert body["remaining"] == body["limit"]
    assert body["limit"] > 0


def test_quota_after_create(client, resolved_config):
    assert (
        client.post(
            "/api/watches",
            json={"url": "https://ebay.test/i/Q1", "target_price": 10},
        ).status_code
        == 201
    )
    body = client.get("/api/watches/quota").get_json()
    assert body["used"] == 1
    assert body["limit"] == resolved_config["PRO_WATCH_LIMIT"]
    assert body["remaining"] == body["limit"] - 1


# -- enforcement (EXPERIMENT-67) -------------------------------------------


def _free_client(client_factory, limit=2):
    return client_factory(TIER="free", FREE_WATCH_LIMIT=limit)


def _create(client, n, **extra):
    return client.post(
        "/api/watches",
        json={"url": f"https://ebay.test/i/E{n}", "target_price": 10, **extra},
    )


def test_create_below_limit_ok(client_factory):
    c = _free_client(client_factory)
    assert _create(c, 1).status_code == 201
    assert _create(c, 2).status_code == 201


def test_create_at_limit_refused_402(client_factory):
    c = _free_client(client_factory)
    assert _create(c, 1).status_code == 201
    assert _create(c, 2).status_code == 201
    resp = _create(c, 3)
    assert resp.status_code == 402
    body = resp.get_json()
    assert body["tier"] == "free"
    assert body["limit"] == 2
    assert body["current"] == 2
    assert body["error"]
    assert c.get("/api/watches/quota").get_json()["used"] == 2


def test_inactive_create_allowed_at_limit(client_factory):
    c = _free_client(client_factory, limit=1)
    assert _create(c, 1).status_code == 201
    assert _create(c, 2, active=False).status_code == 201


def test_patch_reactivate_refused_at_limit(client_factory):
    c = _free_client(client_factory, limit=1)
    inactive_id = _create(c, 1, active=False).get_json()["id"]
    assert _create(c, 2).status_code == 201
    resp = c.patch(f"/api/watches/{inactive_id}", json={"active": True})
    assert resp.status_code == 402
    assert resp.get_json()["limit"] == 1
    assert c.get(f"/api/watches/{inactive_id}").get_json()["active"] is False


def test_patch_active_on_active_watch_not_refused(client_factory):
    c = _free_client(client_factory, limit=1)
    wid = _create(c, 1).get_json()["id"]
    resp = c.patch(f"/api/watches/{wid}", json={"active": True, "target_price": 5})
    assert resp.status_code == 200


def test_patch_reactivate_below_limit_ok(client_factory):
    c = _free_client(client_factory, limit=2)
    wid = _create(c, 1, active=False).get_json()["id"]
    assert _create(c, 2).status_code == 201
    assert c.patch(f"/api/watches/{wid}", json={"active": True}).status_code == 200
