"""``dismissed_at`` is stamped through the app clock seam, in the stored format.

EXPERIMENT-101: ``DELETE /api/alerts/<id>`` and ``POST /api/alerts/dismiss``
used to call ``datetime.now(timezone.utc).replace(microsecond=0).isoformat()``
directly. That ignores the injected clock and writes ``...+00:00`` instead of
the canonical ``...Z`` spelling ``app.db`` / ``app.clock`` store everywhere
else, so the value never matched ``app.now_iso_fn()``. Both routes now read
``current_app.now_iso_fn()`` (installed by ``create_app`` /
``app.clock.configure_clock``).

The clock is pinned to :data:`PINNED` — deliberately *not* the suite-wide
``FIXED_NOW`` — so a direct wall-clock read (or a leaked default pin) cannot
pass by accident.
"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

#: A pinned instant that is deliberately not the suite-wide ``FIXED_NOW``.
PINNED = datetime(2024, 3, 4, 5, 6, 7, tzinfo=timezone.utc)

#: The canonical stored spelling of :data:`PINNED` (``app.db``'s format).
PINNED_ISO = "2024-03-04T05:06:07Z"


@pytest.fixture(autouse=True)
def _restore_module_clock():
    """Undo the module-level clock pin the ``NOW`` override installs.

    ``configure_clock`` writes the injected clock to a module global in
    ``app.clock``, so pinning :data:`PINNED` here would otherwise leak into the
    rest of the suite (``tests/test_clock.py`` guards itself the same way).
    """
    from app import clock

    yield
    clock.reset_clock()


def _pinned_app(client_factory, monkeypatch, *, n=1, price_cents=5000):
    """A client whose app clock seam is pinned to :data:`PINNED`, plus *n* alerts.

    The pin comes from the ``NOW`` config override (the same idiom
    ``tests/test_alert_extreme_offset.py`` uses), because that is what
    ``configure_clock`` turns into the clock the app's ``now_iso_fn`` reads.
    Returns ``(app, client, ids)``; the alerts are seeded through the
    production check route with a stubbed fetcher, exactly like
    ``tests/test_alert_dismiss.py::_seed_price_drop``.
    """
    from tests.test_watches import _StubFetcher

    client = client_factory(NOW=PINNED)
    application = client.application
    assert application.now_fn() == PINNED
    monkeypatch.setattr(
        "app.watches.make_fetcher",
        lambda *a, **k: _StubFetcher(price_cents=price_cents),
    )
    for i in range(n):
        wid = client.post(
            "/api/watches",
            json={
                "url": f"https://ebay.test/dismiss-clock-{i}",
                "target_price": 100,
            },
        ).get_json()["id"]
        assert client.post(f"/api/watches/{wid}/check").status_code == 200
    alerts = client.get("/api/alerts?type=price_drop").get_json()["alerts"]
    assert len(alerts) == n
    return application, client, [a["id"] for a in alerts]


def _stored_stamp(application, alert_id: int):
    """The raw ``watch_alert.dismissed_at`` column for *alert_id*."""
    row = application.db_conn.execute(
        "SELECT dismissed_at FROM watch_alert WHERE id = ?", (alert_id,)
    ).fetchone()
    return row["dismissed_at"]


def test_delete_alert_stamps_dismissed_at_from_the_clock_seam(client_factory, monkeypatch):
    """``DELETE /api/alerts/<id>`` stores the seam's canonical instant."""
    application, client, (aid,) = _pinned_app(client_factory, monkeypatch)
    stamp = application.now_iso_fn()
    assert stamp == PINNED_ISO

    resp = client.delete(f"/api/alerts/{aid}")

    assert resp.status_code == 200
    body = resp.get_json()
    assert body["id"] == aid
    assert body["dismissed_at"] == stamp
    assert body["dismissed_at"].endswith("Z")
    assert "+00:00" not in body["dismissed_at"]
    assert _stored_stamp(application, aid) == stamp


def test_bulk_dismiss_single_id_dict_body_uses_the_clock_seam(client_factory, monkeypatch):
    """``POST /api/alerts/dismiss`` with ``{"ids": [...]}`` stamps the seam instant."""
    application, client, (aid,) = _pinned_app(client_factory, monkeypatch)
    stamp = application.now_iso_fn()
    assert stamp == PINNED_ISO

    resp = client.post("/api/alerts/dismiss", json={"ids": [aid]})

    assert resp.status_code == 200
    body = resp.get_json()
    assert body["dismissed"] == 1
    assert body["ids"] == [aid]
    assert body["missing"] == []
    assert _stored_stamp(application, aid) == stamp

    listed = client.get(
        "/api/alerts?type=price_drop&include_dismissed=true"
    ).get_json()["alerts"]
    match = [a for a in listed if a["id"] == aid]
    assert match and match[0]["dismissed_at"] == stamp


def test_bulk_dismiss_list_body_shares_one_canonical_stamp(client_factory, monkeypatch):
    """A list body of two ids: both rows carry the same seam instant."""
    application, client, ids = _pinned_app(client_factory, monkeypatch, n=2)
    stamp = application.now_iso_fn()
    assert stamp == PINNED_ISO

    resp = client.post("/api/alerts/dismiss", json=ids)

    assert resp.status_code == 200
    body = resp.get_json()
    assert body["dismissed"] == 2
    assert sorted(body["ids"]) == sorted(ids)
    stored = {_stored_stamp(application, aid) for aid in ids}
    assert stored == {stamp}
