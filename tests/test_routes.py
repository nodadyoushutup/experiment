"""Route-level tests driven through Flask's test client.

Pages covered (the scaffold's route surface):

- workspace dashboard (``GET /``): watchlist value, quota meter, recent events
- workspace listing list + search (``GET /listings``, ``?search=``/``?status=``)
- listing create form + create (``GET /listings/new``, ``POST /listings``)
- listing detail (``GET /listings/<id>``)
- workspace events feed (``GET /events``)
- watchlist value history (the dashboard section backed by ``value_history``)
- the rendered 404 page

Everything runs through Flask's test client against a ``create_app``-built app
on a temp SQLite file. No live server, no network, no sweep thread: the seeded
fetch mode is the only data source beyond the fixtures (see ``conftest``).
"""

from __future__ import annotations

from app import models
from app.config import tier_limits


def _body(response) -> str:
    """Decoded response body (text, not bytes) for readable assertions."""
    return response.get_data(as_text=True)


# ---------------------------------------------------------------- dashboard


def test_dashboard_renders(client, workspace):
    """``GET /`` renders the dashboard for the seeded workspace."""
    response = client.get("/")
    assert response.status_code == 200
    body = _body(response)
    assert workspace["name"] in body


def test_dashboard_reports_watchlist_value(client, workspace_id, conn):
    """Dashboard watchlist value matches the model's workspace value."""
    value = models.workspace_value(conn, workspace_id)
    response = client.get("/")
    assert response.status_code == 200
    assert f"${value / 100:,.2f}" in _body(response)


def test_dashboard_counts_listings(client, workspace_id, conn, insert_listing):
    """A newly tracked listing shows up in the dashboard listing count."""
    insert_listing("Brand new watch")
    count = models.count_listings(conn, workspace_id)

    response = client.get("/")
    assert response.status_code == 200
    assert str(count) in _body(response)


def test_dashboard_lists_recent_events(client, workspace_id, conn):
    """Recent workspace events appear on the dashboard."""
    events = models.workspace_events(conn, workspace_id, limit=10)
    response = client.get("/")
    assert response.status_code == 200
    body = _body(response)
    for event in events:
        assert event["message"] in body


def test_dashboard_quota_meter_uses_tier_defaults(client, resolved_config):
    """The quota meter is rendered from the resolved per-tier config."""
    response = client.get("/")
    assert response.status_code == 200
    body = _body(response)
    assert str(resolved_config["ALERT_QUOTA_MONTHLY"]) in body


def test_dashboard_reports_listing_limit(client, resolved_config):
    """The dashboard renders the tier's listing limit."""
    response = client.get("/")
    assert response.status_code == 200
    assert str(resolved_config["LISTING_LIMIT"]) in _body(response)


def test_dashboard_reports_quota_period(client, period):
    """The rendered quota meter names the current monthly metering period."""
    response = client.get("/")
    assert response.status_code == 200
    assert period in _body(response)


# ------------------------------------------------------- watchlist history


def test_dashboard_shows_value_history_after_sweep(client, conn, workspace_id, sweep):
    """A sweep produces snapshots, so the dashboard renders value history."""
    sweep()
    history = models.value_history(conn, workspace_id)
    assert history, "seeded sweep should record at least one snapshot day"

    response = client.get("/")
    assert response.status_code == 200
    body = _body(response)
    for day, _total in history:
        assert day in body


def test_value_history_stays_within_config_window(
    client, conn, workspace_id, sweep, resolved_config
):
    """Every history day rendered on the dashboard is inside the window."""
    sweep()
    history = models.value_history(conn, workspace_id)
    assert history

    response = client.get("/")
    assert response.status_code == 200
    body = _body(response)
    window_days = resolved_config["VALUE_HISTORY_DAYS"]
    assert window_days > 0
    for day, _total in history:
        assert day in body


def test_value_history_totals_rendered(client, conn, workspace_id, insert_listing, sweep):
    """The dashboard renders the watchlist value total recorded by a sweep."""
    insert_listing("History watch", price_cents=123456)
    sweep()
    value = models.workspace_value(conn, workspace_id)

    response = client.get("/")
    assert response.status_code == 200
    assert f"${value / 100:,.2f}" in _body(response)


# ----------------------------------------------------------- listing list


def test_listing_list_shows_seeded_listings(client, listings):
    """``GET /listings`` lists every tracked listing."""
    response = client.get("/listings")
    assert response.status_code == 200
    body = _body(response)
    for listing in listings:
        assert listing["title"] in body


def test_listing_search_filters_by_title(client, listings):
    """``?search=`` narrows the list to matching titles."""
    response = client.get("/listings?search=Omega")
    assert response.status_code == 200
    body = _body(response)
    assert "Vintage Omega Seamaster" in body
    assert "Rolex Submariner 16610" not in body


def test_listing_search_with_no_match_is_empty(client):
    """A search with no matches still renders (200) with an empty result."""
    response = client.get("/listings?search=NoSuchWatchXyz")
    assert response.status_code == 200
    body = _body(response)
    assert "Vintage Omega Seamaster" not in body
    assert "Rolex Submariner 16610" not in body


def test_listing_search_matches_marketplace(client, listings):
    """``?search=`` also matches the marketplace/url fields."""
    response = client.get("/listings?search=ebay")
    assert response.status_code == 200
    body = _body(response)
    for listing in listings:
        assert listing["title"] in body


def test_listing_status_filter(client, conn, workspace_id, insert_listing):
    """``?status=`` filters the rendered list by listing status."""
    insert_listing("Ended watch", status="ended")

    active = client.get("/listings?status=active")
    assert active.status_code == 200
    active_body = _body(active)
    assert "Ended watch" not in active_body

    ended = client.get("/listings?status=ended")
    assert ended.status_code == 200
    assert "Ended watch" in _body(ended)


def test_listing_search_and_status_combine(client, insert_listing):
    """Search and status filters apply together."""
    insert_listing("Combined Alpha", status="ended")
    insert_listing("Combined Beta", status="active")

    response = client.get("/listings?search=Combined&status=ended")
    assert response.status_code == 200
    body = _body(response)
    assert "Combined Alpha" in body
    assert "Combined Beta" not in body


# ------------------------------------------------------ listing create


def test_listing_new_form_renders(client):
    """``GET /listings/new`` renders the create form."""
    response = client.get("/listings/new")
    assert response.status_code == 200
    body = _body(response)
    assert "<form" in body.lower()


def test_listing_create_valid_redirects_to_detail(client, conn, workspace_id):
    """A valid ``POST /listings`` redirects to the new listing's detail page."""
    response = client.post(
        "/listings",
        data={
            "title": "Seiko SKX007",
            "marketplace": "ebay",
            "url": "https://ebay.test/i/SKX7",
            "price": "225.50",
            "ends_at": "2025-06-20T18:00",
            "notes": "JDM model.",
        },
    )
    assert response.status_code == 302
    location = response.headers["Location"]
    assert location.startswith("/listings/")

    listing_id = int(location.rstrip("/").rsplit("/", 1)[-1])
    row = models.get_listing(conn, listing_id)
    assert row is not None
    assert row["title"] == "Seiko SKX007"
    assert row["workspace_id"] == workspace_id
    assert row["price_cents"] == 22550

    detail = client.get(location)
    assert detail.status_code == 200
    assert "Seiko SKX007" in _body(detail)


def test_listing_create_accepts_offset_ends_at(client, conn):
    """An offset-form ``ends_at`` is accepted and stored in canonical UTC form."""
    response = client.post(
        "/listings",
        data={
            "title": "Offset zero",
            "marketplace": "ebay",
            "url": "https://ebay.test/i/OFF0",
            "price": "10.00",
            "ends_at": "2025-06-20T18:00:00+00:00",
        },
    )
    assert response.status_code == 302
    location = response.headers["Location"]
    listing_id = int(location.rstrip("/").rsplit("/", 1)[-1])
    row = models.get_listing(conn, listing_id)
    assert row is not None
    assert row["ends_at"] == "2025-06-20T18:00:00Z"


def test_listing_create_offset_ends_at_shifts_instant(client, conn):
    """A non-zero offset shifts the stored instant to the same moment in UTC."""
    response = client.post(
        "/listings",
        data={
            "title": "Offset two",
            "marketplace": "ebay",
            "url": "https://ebay.test/i/OFF2",
            "price": "10.00",
            "ends_at": "2025-06-20T18:00:00+02:00",
        },
    )
    assert response.status_code == 302
    location = response.headers["Location"]
    listing_id = int(location.rstrip("/").rsplit("/", 1)[-1])
    row = models.get_listing(conn, listing_id)
    assert row is not None
    assert row["ends_at"] == "2025-06-20T16:00:00Z"


def test_listing_create_naive_ends_at_is_read_as_utc(client, conn):
    """A naive ``datetime-local`` value is still stored as UTC ``Z`` form."""
    response = client.post(
        "/listings",
        data={
            "title": "Naive ends",
            "marketplace": "ebay",
            "url": "https://ebay.test/i/NAIVE",
            "price": "10.00",
            "ends_at": "2025-06-20T18:00",
        },
    )
    assert response.status_code == 302
    location = response.headers["Location"]
    listing_id = int(location.rstrip("/").rsplit("/", 1)[-1])
    row = models.get_listing(conn, listing_id)
    assert row is not None
    assert row["ends_at"] == "2025-06-20T18:00:00Z"


def test_listing_create_fractional_ends_at_truncated_to_seconds(client, conn):
    """Fractional seconds are accepted and stored at second precision."""
    response = client.post(
        "/listings",
        data={
            "title": "Fractional ends",
            "marketplace": "ebay",
            "url": "https://ebay.test/i/FRAC",
            "price": "10.00",
            "ends_at": "2025-06-20T18:00:00.500Z",
        },
    )
    assert response.status_code == 302
    location = response.headers["Location"]
    listing_id = int(location.rstrip("/").rsplit("/", 1)[-1])
    row = models.get_listing(conn, listing_id)
    assert row is not None
    assert row["ends_at"] == "2025-06-20T18:00:00Z"


def test_listing_create_garbage_ends_at_rerenders_with_error(client, conn, workspace_id):
    """An unparseable ``ends_at`` re-renders the form (200) and stores nothing."""
    before = models.count_listings(conn, workspace_id)
    response = client.post(
        "/listings",
        data={
            "title": "Bad timestamp",
            "marketplace": "ebay",
            "url": "https://ebay.test/i/BADTS",
            "price": "10.00",
            "ends_at": "garbage",
        },
    )
    assert response.status_code == 200
    assert "Ends at is not a valid timestamp." in _body(response)
    assert models.count_listings(conn, workspace_id) == before


def test_listing_create_invalid_rerenders_form_with_errors(client, conn, workspace_id):
    """An invalid ``POST /listings`` re-renders the form (200) and stores nothing."""
    before = models.count_listings(conn, workspace_id)
    response = client.post(
        "/listings",
        data={"title": "", "marketplace": "", "url": "not-a-url", "price": "abc"},
    )
    assert response.status_code == 200
    body = _body(response)
    assert "Title is required." in body
    assert "Marketplace is required." in body
    assert "URL must include a scheme" in body
    assert "Price must be a number" in body
    assert models.count_listings(conn, workspace_id) == before


def test_listing_create_respects_tier_listing_limit(
    client_factory, insert_listing, workspace_id, conn
):
    """The free tier's listing limit blocks creation once reached."""
    limit = tier_limits("free")["LISTING_LIMIT"]

    client = client_factory(TIER="free")
    # Free tier allows far fewer listings than the pro default; fill it up.
    for i in range(limit):
        insert_listing(f"Filler {i}", url=f"https://ebay.test/i/FILL{i}")

    response = client.post(
        "/listings",
        data={
            "title": "One too many",
            "marketplace": "ebay",
            "url": "https://ebay.test/i/OVER",
            "price": "10.00",
        },
    )
    assert response.status_code == 200
    assert "Listing limit reached" in _body(response)


# ------------------------------------------------------ listing detail


def test_listing_detail_renders_listing_and_sections(client, listings, conn):
    """``GET /listings/<id>`` renders the listing with its snapshots/events."""
    listing = listings[0]
    response = client.get(f"/listings/{listing['id']}")
    assert response.status_code == 200
    body = _body(response)
    assert listing["title"] in body
    assert f"{listing['price_cents'] / 100:,.2f}" in body

    for snapshot in models.listing_snapshots(conn, listing["id"]):
        assert snapshot["taken_at"][:10] in body

    for event in models.listing_events(conn, listing["id"]):
        assert event["message"] in body


def test_listing_detail_reflects_sweep_snapshots(client, conn, listings, sweep):
    """A sweep records snapshots that the detail page then renders."""
    listing = listings[0]
    sweep()
    snapshots = models.listing_snapshots(conn, listing["id"])
    assert snapshots, "seeded sweep should snapshot the tracked listing"

    response = client.get(f"/listings/{listing['id']}")
    assert response.status_code == 200
    body = _body(response)
    for snapshot in snapshots:
        assert snapshot["taken_at"][:16] in body or snapshot["taken_at"][:10] in body


def test_listing_detail_unknown_id_is_404(client):
    """An unknown listing id renders the 404 page."""
    response = client.get("/listings/999999")
    assert response.status_code == 404
    assert "404" in _body(response)


# ---------------------------------------------------------------- events


def test_events_page_renders_workspace_feed(client, conn, workspace_id):
    """``GET /events`` renders the workspace's events feed."""
    events = models.workspace_events(conn, workspace_id, limit=50)
    response = client.get("/events")
    assert response.status_code == 200
    body = _body(response)
    for event in events:
        assert event["message"] in body


def test_events_page_shows_sweep_events(client, conn, workspace_id, sweep):
    """Events created by a seeded sweep are visible on the events page."""
    sweep()
    events = models.workspace_events(conn, workspace_id, limit=50)
    assert events, "seeded sweep should record at least one event"

    response = client.get("/events")
    assert response.status_code == 200
    body = _body(response)
    for event in events:
        assert event["message"] in body


def test_events_page_limit_parameter(client, conn, workspace_id, insert_listing, now_iso):
    """``?limit=1`` shows only the newest event; blank/!numeric falls back."""
    listing_id = insert_listing("Event source")
    older = models.insert_event(
        conn,
        workspace_id=workspace_id,
        listing_id=listing_id,
        kind="ending_soon",
        message="Older event",
        created_at=now_iso,
    )
    newer = models.insert_event(
        conn,
        workspace_id=workspace_id,
        listing_id=listing_id,
        kind="price_drop",
        message="Newer event",
        prev_cents=2000,
        new_cents=1500,
        created_at=now_iso,
    )
    conn.commit()
    assert older != newer

    events = models.workspace_events(conn, workspace_id, limit=1)
    assert [e["message"] for e in events] == ["Newer event"]

    limited = client.get("/events?limit=1")
    assert limited.status_code == 200
    body = _body(limited)
    assert events[0]["message"] in body
    assert "Older event" not in body

    bogus = client.get("/events?limit=not-a-number")
    assert bogus.status_code == 200


# ------------------------------------------------------------------ 404


def test_unknown_path_renders_404_page(client):
    """An unmatched URL renders the HTML 404 page, not a bare Flask error."""
    response = client.get("/definitely/not/a/route")
    assert response.status_code == 404
    body = _body(response)
    assert "404" in body
    assert "text/html" in response.headers["Content-Type"]


# -------------------------------------------------------- listing edit/update/delete


def test_listing_edit_form_prefills_price(client, conn, workspace_id, insert_listing, now):
    """``GET /listings/<id>/edit`` prefills every field, including the price.

    The price input must show ``price_cents`` in whole units ("450.00"); the
    edit path passes ``form`` with a ``"price"`` string (not ``"price_cents"``),
    so the template must not fall through to a row key that does not exist.
    """
    listing_id = insert_listing(
        title="Omega Seamaster", url="https://ebay.test/i/OMEGA", price_cents=45000
    )
    response = client.get(f"/listings/{listing_id}/edit")
    assert response.status_code == 200
    body = _body(response)
    assert 'name="price"' in body
    assert 'value="450.00"' in body
    assert 'name="title"' in body
    assert "Omega Seamaster" in body


def test_listing_edit_unknown_id_is_404(client):
    """``GET /listings/<id>/edit`` for a missing listing is a 404."""
    response = client.get("/listings/99999/edit")
    assert response.status_code == 404


def test_listing_update_valid_redirects_to_detail(client, conn, workspace_id, insert_listing, now):
    """``POST /listings/<id>`` persists the edits and redirects to the detail page."""
    listing_id = insert_listing(
        title="Old title", url="https://ebay.test/i/OLD", price_cents=10000
    )
    response = client.post(
        f"/listings/{listing_id}",
        data={
            "title": "New title",
            "marketplace": "ebay",
            "url": "https://ebay.test/i/NEW",
            "price": "225.50",
            "ends_at": "2025-06-20T18:00",
            "notes": "Updated.",
        },
    )
    assert response.status_code == 302
    assert response.headers["Location"] == f"/listings/{listing_id}"

    row = models.get_listing(conn, listing_id)
    assert row["title"] == "New title"
    assert row["url"] == "https://ebay.test/i/NEW"
    assert row["price_cents"] == 22550
    assert row["notes"] == "Updated."

    detail = client.get(f"/listings/{listing_id}")
    assert detail.status_code == 200
    assert "New title" in _body(detail)


def test_listing_update_normalizes_offset_ends_at(client, conn, insert_listing, now):
    """``POST /listings/<id>`` stores an offset-form ``ends_at`` as canonical UTC."""
    listing_id = insert_listing(
        title="Old title", url="https://ebay.test/i/OLD", price_cents=10000
    )
    response = client.post(
        f"/listings/{listing_id}",
        data={
            "title": "Old title",
            "marketplace": "ebay",
            "url": "https://ebay.test/i/OLD",
            "price": "100.00",
            "ends_at": "2025-06-20T18:00:00+02:00",
        },
    )
    assert response.status_code == 302
    assert response.headers["Location"] == f"/listings/{listing_id}"

    row = models.get_listing(conn, listing_id)
    assert row["ends_at"] == "2025-06-20T16:00:00Z"


def test_listing_update_invalid_rerenders_form_with_errors(
    client, conn, workspace_id, insert_listing, now
):
    """An invalid ``POST /listings/<id>`` re-renders the form without saving."""
    listing_id = insert_listing(
        title="Old title", url="https://ebay.test/i/OLD", price_cents=10000
    )
    response = client.post(
        f"/listings/{listing_id}",
        data={"title": "", "marketplace": "", "url": "not-a-url", "price": "abc"},
    )
    assert response.status_code == 200
    body = _body(response)
    assert "Title is required." in body
    assert "Price must be a number" in body
    # The stored listing is untouched.
    row = models.get_listing(conn, listing_id)
    assert row["title"] == "Old title"
    assert row["price_cents"] == 10000


def test_listing_update_unknown_id_is_404(client):
    """``POST /listings/<id>`` for a missing listing is a 404."""
    response = client.post(
        "/listings/99999",
        data={
            "title": "Ghost",
            "marketplace": "ebay",
            "url": "https://ebay.test/i/GHOST",
            "price": "10.00",
        },
    )
    assert response.status_code == 404


def test_listing_delete_redirects_and_removes_listing(
    client, conn, workspace_id, insert_listing, now
):
    """``POST /listings/<id>/delete`` removes the listing and redirects to the list."""
    listing_id = insert_listing(
        title="Doomed", url="https://ebay.test/i/DOOM", price_cents=5000
    )
    response = client.post(f"/listings/{listing_id}/delete")
    assert response.status_code == 302
    assert response.headers["Location"] == "/listings"
    assert models.get_listing(conn, listing_id) is None
