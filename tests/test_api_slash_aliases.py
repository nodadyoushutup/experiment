"""Every /api rule must answer at its trailing-slash twin (EXPERIMENT-100).

README.md promises that "All routes also answer at a trailing-slash alias
(e.g. ``/api/watches/``)", but ``POST /api/watches/check`` was the one
registered ``/api`` rule whose bare form had no twin: the slash form 404'd.

``test_api_slash_aliases_cover_every_rule`` locks the invariant for the whole
url map, ``test_check_all_watches_trailing_slash_alias`` pins the route that
regressed, and ``test_missing_slash_twins_detects_gap`` proves the invariant
helper can actually see a gap.

Run with::

    python -m pytest tests/test_api_slash_aliases.py -v
"""

from __future__ import annotations

#: Methods the trailing-slash contract applies to (HEAD/OPTIONS are automatic).
_METHODS = {"GET", "POST", "PATCH", "PUT", "DELETE"}


def api_route_pairs(app) -> set[tuple[str, str]]:
    """``(METHOD, rule)`` for every registered ``/api`` rule, as written.

    Both forms are kept (unlike ``tests/test_readme_api_coverage.py``, which
    normalizes the alias away) because the alias is exactly what is under test.
    """
    pairs = set()
    for rule in app.url_map.iter_rules():
        if not rule.rule.startswith("/api"):
            continue
        for method in rule.methods & _METHODS:
            pairs.add((method, rule.rule))
    return pairs


def missing_slash_twins(pairs: set[tuple[str, str]]) -> list[str]:
    """Bare ``(METHOD, rule)`` pairs whose ``rule + "/"`` twin is not registered.

    ``/api`` itself is exempt (the API root need not answer at ``/api/``).
    """
    return sorted(
        f"{method} {rule}"
        for method, rule in pairs
        if rule != "/api" and not rule.endswith("/") and (method, rule + "/") not in pairs
    )


# ---------------------------------------------------------------- specific


def test_check_all_watches_trailing_slash_alias(client):
    """``POST /api/watches/check/`` is the same view with the same JSON body."""
    bare = client.post("/api/watches/check")
    assert bare.status_code == 200
    assert bare.is_json

    resp = client.post("/api/watches/check/")
    assert resp.status_code == 200
    assert resp.is_json
    assert resp.get_json() == bare.get_json()


# ---------------------------------------------------------------- invariant


def test_api_slash_aliases_cover_every_rule(app):
    """Every bare ``/api`` rule also answers at its trailing-slash twin."""
    pairs = api_route_pairs(app)
    assert pairs, "expected /api rules to be registered"
    assert missing_slash_twins(pairs) == []


def test_missing_slash_twins_detects_gap(app):
    """The invariant helper actually reports a bare rule with no twin."""
    gap = "/api/watches/check"
    pairs = {(m, r) for m, r in api_route_pairs(app) if r not in {gap, gap + "/"}}
    pairs.add(("POST", gap))
    assert missing_slash_twins(pairs) == ["POST /api/watches/check"]
