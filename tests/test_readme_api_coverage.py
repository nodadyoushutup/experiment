"""README.md must document every registered /api route (EXPERIMENT-72)."""

from __future__ import annotations

import re
from pathlib import Path

README = Path(__file__).resolve().parent.parent / "README.md"
_METHODS = {"GET", "POST", "PATCH", "PUT", "DELETE"}


def registered_api_routes(app) -> set[tuple[str, str]]:
    """``(METHOD, path)`` for every /api rule, without trailing-slash aliases
    and with converters reduced to ``<name>`` (``<int:id>`` -> ``<id>``)."""
    routes = set()
    for rule in app.url_map.iter_rules():
        if not rule.rule.startswith("/api"):
            continue
        path = re.sub(r"<[^:>]+:", "<", rule.rule)
        if len(path) > 1:
            path = path.rstrip("/")
        for method in rule.methods & _METHODS:
            routes.add((method, path))
    return routes


def undocumented(routes, text: str) -> list[str]:
    return sorted(
        f"{method} {path}"
        for method, path in routes
        if f"`{method} {path}`" not in text
    )


def test_readme_documents_every_api_route(app):
    routes = registered_api_routes(app)
    assert routes, "expected /api routes to be registered"
    missing = undocumented(routes, README.read_text(encoding="utf-8"))
    assert not missing, f"routes missing from README.md: {missing}"


def test_detects_undocumented_route(app):
    routes = registered_api_routes(app) | {("GET", "/api/not-documented")}
    assert undocumented(routes, README.read_text(encoding="utf-8")) == [
        "GET /api/not-documented"
    ]


def test_route_extraction_covers_known_routes(app):
    routes = registered_api_routes(app)
    assert ("GET", "/api/health") in routes
    assert ("PATCH", "/api/alerts/<alert_id>") in routes
    assert ("POST", "/api/watches/<watch_id>/check") in routes
    assert ("POST", "/api/alerts/dismiss") in routes
