"""LIKE wildcards in search text match literally (EXPERIMENT-65)."""

from __future__ import annotations

import pytest

from app import models


def _titles(conn, workspace_id, search):
    return {r["title"] for r in models.list_listings(conn, workspace_id, search)}


def test_escape_like_helper():
    assert models.escape_like("a%b_c\\d") == "a\\%b\\_c\\\\d"
    assert models.escape_like("plain") == "plain"


@pytest.mark.parametrize(
    "needle, expected",
    [
        ("%", {"100% cotton"}),
        ("_", {"snake_case"}),
        ("100%", {"100% cotton"}),
        ("e_c", {"snake_case"}),
        ("\\", {"back\\slash"}),
    ],
)
def test_listing_search_wildcards_are_literal(
    conn, workspace_id, insert_listing, needle, expected
):
    for title in ("100% cotton", "snake_case", "back\\slash", "plain"):
        insert_listing(title, url=f"https://x.test/{abs(hash(title))}")
    # Seeded rows must not contain the special characters in these fields.
    found = _titles(conn, workspace_id, needle)
    assert expected <= found
    assert "plain" not in found


def test_listing_search_plain_substring_still_works(
    conn, workspace_id, insert_listing
):
    insert_listing("Vintage Omega", url="https://x.test/omega1")
    insert_listing("Casio", url="https://x.test/casio1")
    assert "Vintage Omega" in _titles(conn, workspace_id, "omega")
    assert "Casio" not in _titles(conn, workspace_id, "omega")


def _create_watch(client, url):
    resp = client.post("/api/watches", json={"url": url, "target_price": 10.0})
    assert resp.status_code == 201


def test_watch_q_wildcards_are_literal(client):
    _create_watch(client, "https://ebay.test/i/A_1")
    _create_watch(client, "https://ebay.test/i/AB1")
    _create_watch(client, "https://ebay.test/i/50%25off")
    urls = lambda q: {w["url"] for w in client.get(f"/api/watches?q={q}").get_json()}
    assert urls("_") == {"https://ebay.test/i/A_1"}
    assert urls("%25") == {"https://ebay.test/i/50%25off"}
    assert urls("a_1") == {"https://ebay.test/i/A_1"}
    assert urls("ab1") == {"https://ebay.test/i/AB1"}
