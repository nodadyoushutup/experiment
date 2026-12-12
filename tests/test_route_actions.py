"""Route tests for the HTML action routes (EXPERIMENT-84).

``test_routes.py`` covers the read-only page surface (dashboard, listing
list/create/detail, events). These tests cover the five action routes it does
not touch:

- ``GET  /listings/<id>/edit``     edit form pre-filled from the listing
- ``POST /listings/<id>``          update (redirect + flash + persist, or
                                    validation re-render)
- ``POST /listings/<id>/delete``   delete (flash + row gone)
- ``POST /sweeps``                 manual sweep pass (swept listings,
                                    snapshots)
- ``POST /alerts/deliver``         manual alert-delivery pass (events moved
                                    into alert + outbox)

Everything runs through Flask's test client against a ``create_app``-built app
on a temp SQLite file, like the rest of the suite. Flashes are read with
``client.session_transaction()`` because redirects are followed to the flash
message, not through the session cookie.
"""

from __future__ import annotations

import json
import re

from app import models


def _body(response) -> str:
    """Decoded response body (text, not bytes) for readable assertions."""
    return response.get_data(as_text=True)


def _flashes(client) -> list[str]:
    """Consume the session flash messages as plain strings."""
    with client.session_transaction() as session:
        raw = session.get("_flashes", [])
    messages = []
    for message in raw:
        # Flask stores flashes as [category, message] or a Flash dict.
        if isinstance(message, dict):
            messages.append(message.get("message", ""))
        elif isinstance(message, (list, tuple)):
            messages.append(str(message[-1]))
        else:
            messages.append(str(message))
    return messages


# ------------------------------------------------------ listing edit form


def test_listing_edit_renders_form_prefilled(client, insert_listing):
    """``GET /listings/<id>/edit`` renders the form pre-filled from the row."""
    listing_id = insert_listing(
        "Vintage Omega",
        marketplace="ebay",
        price_cents=12550,
        ends_at="2025-06-20T18:00:00Z",
        notes="JDM omega.",
    )
    response = client.get(f"/listings/{listing_id}/edit")
    assert response.status_code == 200
    body = _body(response)
    assert "Edit listing" in body
    assert 'value="Vintage Omega"' in body
    assert 'value="125.50"' in body  # cents rendered back to a price string
    assert "2025-06-20T18:00:00Z" in body
    assert "JDM omega." in body


def test_listing_edit_form_submits_to_update(client, insert_listing):
    """The edit form posts back to ``listing_update`` for the same listing."""
    listing_id = insert_listing("Form target")
    body = _body(client.get(f"/listings/{listing_id}/edit"))
    assert f'action="/listings/{listing_id}"' in body
    assert f'action="/listings/{listing_id}/delete"' in body


def test_listing_edit_missing_listing_404(client):
    """Editing an unknown listing id renders the 404 page."""
    response = client.get("/listings/999999/edit")
    assert response.status_code == 404


# ------------------------------------------------------ listing update


def test_listing_update_valid_persists_and_redirects(client, conn, insert_listing):
    """A valid ``POST /listings/<id>`` updates the row and redirects to detail."""
    listing_id = insert_listing("Before update", price_cents=10000)
    response = client.post(
        f"/listings/{listing_id}",
        data={
            "title": "After update",
            "marketplace": "ebay",
            "url": "https://ebay.test/i/UPDATED",
            "price": "88.00",
            "ends_at": "",
            "notes": "updated.",
        },
    )
    assert response.status_code == 302
    assert response.headers["Location"] == f"/listings/{listing_id}"

    row = models.get_listing(conn, listing_id)
    assert row["title"] == "After update"
    assert row["price_cents"] == 8800
    assert row["url"] == "https://ebay.test/i/UPDATED"
    assert row["notes"] == "updated."

    assert "Listing updated." in _flashes(client)


def test_listing_update_invalid_rerenders_form(client, conn, insert_listing):
    """An invalid ``POST /listings/<id>`` re-renders the edit form (200)."""
    listing_id = insert_listing("Keep me")
    response = client.post(
        f"/listings/{listing_id}",
        data={"title": "", "marketplace": "", "url": "no-scheme", "price": "abc"},
    )
    assert response.status_code == 200
    body = _body(response)
    assert "Title is required." in body
    assert "Marketplace is required." in body
    assert "URL must include a scheme" in body
    assert "Price must be a number" in body

    row = models.get_listing(conn, listing_id)
    assert row["title"] == "Keep me"  # nothing was written


def test_listing_update_missing_listing_404(client):
    """Updating an unknown listing id renders the 404 page."""
    response = client.post(
        "/listings/999999",
        data={"title": "x", "marketplace": "ebay", "url": "https://x.test", "price": "1.00"},
    )
    assert response.status_code == 404


# ------------------------------------------------------ listing delete


def test_listing_delete_removes_row_and_redirects(client, conn, insert_listing):
    """``POST /listings/<id>/delete`` deletes the row and flashes the title."""
    listing_id = insert_listing("Doomed listing")
    response = client.post(f"/listings/{listing_id}/delete")
    assert response.status_code == 302
    assert response.headers["Location"] == "/listings"

    assert models.get_listing(conn, listing_id) is None
    assert "Doomed listing" in _flashes(client)[0]


def test_listing_delete_missing_listing_404(client):
    """Deleting an unknown listing id renders the 404 page."""
    response = client.post("/listings/999999/delete")
    assert response.status_code == 404


# ------------------------------------------------------ manual sweep pass


def test_sweeps_runs_a_pass_and_records_snapshots(client, conn, insert_listing, now):
    """``POST /sweeps`` sweeps the due listings and snapshots them."""
    listing_id = insert_listing("Sweep target", price_cents=10000)
    assert models.listing_snapshots(conn, listing_id) == []

    response = client.post("/sweeps")
    assert response.status_code == 200
    assert "listing(s) swept" in _body(response)

    assert models.listing_snapshots(conn, listing_id), "sweep should record a snapshot"
    # The worker stamped ``last_swept_at``; the listing is no longer due.
    row = models.get_listing(conn, listing_id)
    assert row["last_swept_at"]


def test_sweeps_count_counts_non_ended_listings(client, conn, insert_listing):
    """The rendered sweep count equals the number of never-swept, non-ended
    listings in the whole workspace (seeded rows are due too).

    Note: the route builds its worker with ``make_fetcher`` and no clock seam,
    so the pass runs on the wall clock (unlike the ``sweep`` fixture, which
    injects ``FIXED_NOW``). Only the count is asserted here.
    """
    insert_listing("Counted listing A")
    insert_listing("Counted listing B")
    insert_listing("Ended listing", status="ended")
    never_swept = [
        dict(row)
        for row in conn.execute(
            "SELECT id, status, last_swept_at FROM listing"
        )
    ]
    expected = sum(
        1
        for row in never_swept
        if row["status"] != "ended" and row["last_swept_at"] is None
    )

    response = client.post("/sweeps")
    assert response.status_code == 200
    assert f"{expected} listing(s) swept" in _body(response)


# ------------------------------------------------------ manual deliver pass


def test_deliver_alerts_inserts_alerts_and_outbox(client, conn, workspace_id, insert_listing):
    """``POST /alerts/deliver`` moves pending events into alert + outbox."""
    listing_id = insert_listing("Alert source", price_cents=10000)
    conn.execute(
        "INSERT INTO event (workspace_id, listing_id, kind, message, created_at)"
        " VALUES (?, ?, ?, ?, ?)",
        (workspace_id, listing_id, "price_drop",
         "Price dropped.", "2025-06-15T11:00:00Z"),
    )
    conn.commit()

    response = client.post("/alerts/deliver")
    assert response.status_code == 200
    assert "Events considered" in _body(response)

    alerts = [dict(r) for r in conn.execute("SELECT * FROM alert")]
    outbox = [dict(r) for r in conn.execute("SELECT * FROM outbox")]
    assert len(alerts) >= 1
    assert len(outbox) >= 1
    payload = json.loads(outbox[0]["payload"])
    assert payload["kind"] == "price_drop"
    assert payload["event_id"] == alerts[0]["event_id"]


def test_deliver_alerts_with_no_events_is_clean(client, conn):
    """A deliver pass with no pending events renders a zero summary."""
    conn.execute("DELETE FROM event")
    conn.commit()
    response = client.post("/alerts/deliver")
    assert response.status_code == 200
    body = _body(response)
    assert "Events considered" in body
    assert ">0</td>" in body


def test_deliver_alerts_counts_events(client, conn, workspace_id, insert_listing):
    """The summary counts every pending event considered (two events)."""
    listing_id = insert_listing("Counted alerts")
    for kind, message in (
        ("price_drop", "Price dropped."),
        ("status_change", "Status changed."),
    ):
        conn.execute(
            "INSERT INTO event (workspace_id, listing_id, kind, message, created_at)"
            " VALUES (?, ?, ?, ?, ?)",
            (workspace_id, listing_id, kind, message, "2025-06-15T11:00:00Z"),
        )
    conn.commit()

    response = client.post("/alerts/deliver")
    assert response.status_code == 200
    body = _body(response)
    # The summary table renders one row per counter; both events were
    # considered, so "Events considered" must be 2.
    rows = dict(
        re.findall(r"<th[^>]*>([^<]*)</th>\s*<td[^>]*>(\d+)</td>", body)
    )
    assert rows.get("Events considered") == "2"
    assert rows.get("Delivered") == "2"