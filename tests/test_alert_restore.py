"""Tests for PATCH /api/alerts/<id> (restore a dismissed alert)."""

from __future__ import annotations

import pytest

from tests.test_watches import _StubFetcher


def _seed_dismissed(client, monkeypatch):
    """Create a watch, fire a price-drop alert, then dismiss it.

    The fetch is stubbed *below* the watch's target so ``POST
    /api/watches/<id>/check`` records a real price-drop alert, which is then
    dismissed via ``DELETE /api/alerts/<id>``. Returns ``(watch_id, alert_id)``.
    """
    monkeypatch.setattr(
        "app.watches.make_fetcher",
        lambda *args, **kwargs: _StubFetcher(price_cents=5000),
    )
    created = client.post(
        "/api/watches",
        json={"url": "https://example.com/listing/1", "target_price": 100.0},
    )
    assert created.status_code == 201
    watch_id = created.get_json()["id"]

    checked = client.post(f"/api/watches/{watch_id}/check")
    assert checked.status_code == 200
    alert_id = checked.get_json()["alert"]["id"]

    dismissed = client.delete(f"/api/alerts/{alert_id}")
    assert dismissed.status_code == 200
    assert dismissed.get_json()["dismissed"] is True
    return watch_id, alert_id


def test_patch_restores_dismissed_alert(client, monkeypatch, conn):
    watch_id, alert_id = _seed_dismissed(client, monkeypatch)

    response = client.patch(f"/api/alerts/{alert_id}", json={"dismissed": False})

    assert response.status_code == 200
    body = response.get_json()
    assert body["id"] == alert_id
    assert body["watch_id"] == watch_id
    assert body["type"] == "price_drop"
    assert body["dismissed"] is False
    assert body["dismissed_at"] is None

    row = conn.execute(
        "SELECT dismissed_at FROM watch_alert WHERE id = ?", (alert_id,)
    ).fetchone()
    assert row["dismissed_at"] is None


def test_patch_unknown_alert_404(client):
    response = client.patch("/api/alerts/999999", json={"dismissed": False})

    assert response.status_code == 404
    assert "999999" in response.get_json()["error"]


@pytest.mark.parametrize(
    "json_body",
    [
        {},
        {"dismissed": True},
        {"dismissed": "false"},
        {"dismissed": None},
    ],
)
def test_patch_invalid_body_400(client, json_body):
    response = client.patch("/api/alerts/1", json=json_body)
    assert response.status_code == 400


def test_patch_missing_body_400(client):
    # No body at all.
    assert client.patch("/api/alerts/1").status_code == 400


def test_patch_non_json_body_400(client):
    response = client.patch(
        "/api/alerts/1", data="not json", content_type="application/json"
    )
    assert response.status_code == 400


def test_patch_restore_relists_alert(client, monkeypatch):
    _, alert_id = _seed_dismissed(client, monkeypatch)

    # While dismissed the alert is hidden from the default price-drop listing,
    # but still visible when dismissed rows are requested.
    hidden = client.get("/api/alerts?type=price_drop")
    assert hidden.status_code == 200
    assert all(alert["id"] != alert_id for alert in hidden.get_json()["alerts"])

    with_dismissed = client.get("/api/alerts?type=price_drop&include_dismissed=true")
    assert with_dismissed.status_code == 200
    before = [a for a in with_dismissed.get_json()["alerts"] if a["id"] == alert_id]
    assert len(before) == 1
    assert before[0]["dismissed"] is True

    response = client.patch(f"/api/alerts/{alert_id}", json={"dismissed": False})
    assert response.status_code == 200

    # Restored: back in the default listing and no longer marked dismissed.
    listed = client.get("/api/alerts?type=price_drop")
    assert listed.status_code == 200
    restored = [a for a in listed.get_json()["alerts"] if a["id"] == alert_id]
    assert len(restored) == 1
    assert restored[0]["dismissed"] is False
    assert restored[0]["dismissed_at"] is None

    all_rows = client.get("/api/alerts?type=price_drop&include_dismissed=true")
    assert all_rows.status_code == 200
    kept = [a for a in all_rows.get_json()["alerts"] if a["id"] == alert_id]
    assert len(kept) == 1
    assert kept[0]["dismissed"] is False
    assert kept[0]["dismissed_at"] is None
