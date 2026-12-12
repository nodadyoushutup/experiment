"""A JSON int too large for ``float`` is a 400, not an ``OverflowError`` 500.

``_as_number`` used to coerce the numeric branch unconditionally
(``float(value)``). A JSON int literal is arbitrary precision, so
``{"target_price": 10**400}`` raised ``OverflowError: int too large to convert
to float`` inside the view and the request became a 500 ``text/html`` error page
instead of the documented 400 + ``{"errors": [...]}`` body. A huge *string*
(``"9"*400`` / ``"1e400"``) never hit this: ``float()`` on a string yields
``inf``, which the existing ``math.isfinite`` guard already rejected.

The same helper backs :func:`app.watches._validate` (``POST /api/watches``) and
:func:`app.watches._validate_patch` (``PATCH /api/watches/<id>``), so the
uncoercible-int case must degrade to ``None`` on both paths — i.e. behave like
any other invalid value, with the callers' existing messages unchanged.
"""

from __future__ import annotations

from app.watches import _as_number, _validate, _validate_patch

#: An int far beyond ``sys.float_info.max`` (``~1.8e308``), so ``float()``
#: raises ``OverflowError``. 400 nines, as in the original bug report.
_HUGE_INT = int("9" * 400)

#: Far past the SQLite INTEGER bound (``1e30 * 100`` cents), still finite.
_OVER = 1e30


def _watch_row(conn, url: str):
    return conn.execute("SELECT * FROM watch WHERE url = ?", (url,)).fetchone()


# ---------------------------------------------------------------- unit level


def test_as_number_rejects_int_too_large_for_float():
    assert _as_number(_HUGE_INT) is None
    assert _as_number(-_HUGE_INT) is None


def test_as_number_keeps_the_finite_and_invalid_contract():
    assert _as_number(42) == 42.0
    assert _as_number("45.5") == 45.5
    # Unchanged: a huge *string* is ``inf`` (dropped by the isfinite guard),
    # not an OverflowError, and is treated like any other invalid value.
    assert _as_number("9" * 400) is None
    assert _as_number("1e400") is None
    # Unchanged: a finite-but-oversized float still survives ``_as_number``
    # and is rejected later by the caller's SQLite-bound check.
    assert _as_number(_OVER) == _OVER


def test_validate_treats_huge_int_like_any_other_invalid_value():
    # ``_validate`` still fills url/currency/active (their defaults apply), so
    # only the rejected ``target_price`` is asserted absent here.
    fields, errors = _validate({"url": "https://e.test/v", "target_price": _HUGE_INT})
    assert "target_price" not in fields
    assert errors == ["target_price is required and must be a number"]

    fields, errors = _validate_patch({"target_price": _HUGE_INT})
    assert fields == {}
    assert errors == ["target_price must be a number"]


# ---------------------------------------------------------------- create path


def test_create_watch_huge_int_target_price_returns_400(client, conn):
    resp = client.post(
        "/api/watches", json={"url": "https://e.test/HUGE1", "target_price": _HUGE_INT}
    )

    assert resp.status_code == 400
    assert resp.is_json, resp.get_data(as_text=True)[:200]
    assert resp.mimetype == "application/json"
    assert resp.get_json()["errors"] == [
        "target_price is required and must be a number"
    ]
    assert _watch_row(conn, "https://e.test/HUGE1") is None


def test_create_watch_huge_negative_int_target_price_returns_400(client, conn):
    resp = client.post(
        "/api/watches", json={"url": "https://e.test/HUGE2", "target_price": -_HUGE_INT}
    )

    assert resp.status_code == 400
    assert resp.is_json, resp.get_data(as_text=True)[:200]
    assert resp.get_json()["errors"] == [
        "target_price is required and must be a number"
    ]
    assert _watch_row(conn, "https://e.test/HUGE2") is None


# ----------------------------------------------------------------- patch path


def test_patch_watch_huge_int_target_price_returns_400(client, conn):
    created = client.post(
        "/api/watches", json={"url": "https://e.test/HUGE3", "target_price": 100}
    )
    assert created.status_code == 201
    watch_id = created.get_json()["id"]

    resp = client.patch(f"/api/watches/{watch_id}", json={"target_price": _HUGE_INT})

    assert resp.status_code == 400
    assert resp.is_json, resp.get_data(as_text=True)[:200]
    assert resp.get_json()["errors"] == ["target_price must be a number"]
    row = _watch_row(conn, "https://e.test/HUGE3")
    assert float(row["target_price"]) == 100.0


def test_patch_missing_watch_huge_int_is_400_not_500(client):
    """Validation runs before the row lookup, so this is a 400 (no 500 page)."""
    resp = client.patch("/api/watches/9999", json={"target_price": _HUGE_INT})

    assert resp.status_code == 400
    assert resp.is_json, resp.get_data(as_text=True)[:200]
    assert resp.get_json()["errors"] == ["target_price must be a number"]

    # ... and the 404 contract for a valid body is untouched.
    missing = client.patch("/api/watches/9999", json={"target_price": 12.5})
    assert missing.status_code == 404


# ------------------------------------------------------- boundary / unchanged


def test_create_watch_normal_target_price_still_works(client):
    resp = client.post(
        "/api/watches", json={"url": "https://e.test/HUGE4", "target_price": 42.5}
    )

    assert resp.status_code == 201
    assert resp.get_json()["target_price"] == 42.5


def test_patch_watch_normal_target_price_still_works(client):
    created = client.post(
        "/api/watches", json={"url": "https://e.test/HUGE5", "target_price": 10}
    )
    assert created.status_code == 201
    watch_id = created.get_json()["id"]

    resp = client.patch(f"/api/watches/{watch_id}", json={"target_price": 7})

    assert resp.status_code == 200
    assert resp.get_json()["target_price"] == 7


def test_create_watch_finite_float_past_bound_is_too_large(client):
    resp = client.post(
        "/api/watches", json={"url": "https://e.test/HUGE6", "target_price": _OVER}
    )

    assert resp.status_code == 400
    assert resp.is_json, resp.get_data(as_text=True)[:200]
    assert resp.get_json()["errors"] == ["target_price is too large"]


def test_create_watch_huge_numeric_strings_stay_invalid(client):
    for value in ("9" * 400, "1e400"):
        resp = client.post(
            "/api/watches", json={"url": "https://e.test/HUGE7", "target_price": value}
        )

        assert resp.status_code == 400, value[:8]
        assert resp.is_json, resp.get_data(as_text=True)[:200]
        assert resp.get_json()["errors"] == [
            "target_price is required and must be a number"
        ]
