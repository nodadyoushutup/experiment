"""Bidwatch watch/alert API (REQ-001 .. REQ-004).

``/api/watches`` manages the persisted watches (``app.models``, tables created
by ``init_watch_db`` in the app factory) and can re-check a watch on demand:

- ``POST   /api/watches``                  — create a watch (201 / 400)
- ``GET    /api/watches``                  — active watches, newest first
- ``DELETE /api/watches/<watch_id>``       — delete (204 / 404)
- ``POST   /api/watches/<watch_id>/check`` — fetch the current price now and
  record an alert only when it is *strictly* below the watch's target

The price comes from the pluggable sweep fetcher (``app.sweep.make_fetcher``,
``BIDWATCH_FETCH_MODE`` = ``seeded``/``live``), so tests stay offline while the
route never depends on the marketplace being reachable.

Both the bare and the trailing-slash form of each collection rule are
registered, so clients never have to follow a redirect.
"""

from __future__ import annotations

import math

from flask import Blueprint, current_app, jsonify, request

import app.models as models
from app.sweep import make_fetcher

bp = Blueprint("watches", __name__, url_prefix="/api/watches")


# ---------------------------------------------------------------- helpers


def _watch_json(row) -> dict:
    """Serialize a ``watch`` row (``active`` as a real boolean)."""
    return {
        "id": row["id"],
        "url": row["url"],
        "target_price": row["target_price"],
        "currency": row["currency"],
        "active": bool(row["active"]),
        "created_at": row["created_at"],
    }


def _alert_json(row) -> dict:
    """Serialize a ``watch_alert`` row."""
    return {
        "id": row["id"],
        "watch_id": row["watch_id"],
        "old_price": row["old_price"],
        "new_price": row["new_price"],
        "created_at": row["created_at"],
    }


def _as_number(value):
    """Coerce a JSON number (or numeric string) to float; ``None`` if invalid."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        number = float(value)
    elif isinstance(value, str):
        try:
            number = float(value.strip())
        except ValueError:
            return None
    else:
        return None
    return number if math.isfinite(number) else None


def _validate(body: dict) -> tuple[dict, list[str]]:
    """Validate a create-watch body; return ``(fields, errors)``.

    ``url`` must be a non-empty string and ``target_price`` a finite number;
    ``currency`` defaults to ``USD`` and ``active`` to ``True``.
    """
    errors: list[str] = []
    fields: dict = {}

    url = body.get("url")
    if isinstance(url, str) and url.strip():
        fields["url"] = url.strip()
    else:
        errors.append("url is required and must be a non-empty string")

    target_price = _as_number(body.get("target_price"))
    if target_price is None:
        errors.append("target_price is required and must be a number")
    else:
        fields["target_price"] = target_price

    currency = body.get("currency", "USD")
    if isinstance(currency, str) and currency.strip():
        fields["currency"] = currency.strip()
    else:
        errors.append("currency must be a non-empty string")

    active = body.get("active", True)
    if isinstance(active, bool):
        fields["active"] = active
    else:
        errors.append("active must be a boolean")

    return fields, errors


def _fetchable(watch) -> dict:
    """Shape a watch row so the sweep fetchers accept it as a "listing".

    The seeded fetcher derives its price from the row's ``price_cents``; a watch
    has no stored price, so the seeded drift is centred on its target (``live``
    mode ignores that and uses ``url``).
    """
    return {
        "id": watch["id"],
        "url": watch["url"],
        "status": "active",
        "ends_at": None,
        "price_cents": int(round(float(watch["target_price"]) * 100)),
    }


def _current_price(fetcher, watch):
    """Fetch *watch*; return the price in whole currency units, or ``None``."""
    result = fetcher.fetch(_fetchable(watch))
    if not result or result.get("price_cents") is None:
        return None
    return int(result["price_cents"]) / 100.0


# ---------------------------------------------------------------- routes


@bp.route("", methods=["POST"])
@bp.route("/", methods=["POST"])
def create_watch():
    """Create a watch: 201 with the watch payload, else 400 + error list."""
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        body = {}
    fields, errors = _validate(body)
    if errors:
        return jsonify({"errors": errors}), 400

    conn = current_app.db_conn
    watch = models.create_watch(conn, **fields)
    conn.commit()
    return jsonify(_watch_json(watch)), 201


@bp.route("", methods=["GET"])
@bp.route("/", methods=["GET"])
def list_watches():
    """Active watches only, ``created_at DESC`` then ``id DESC``."""
    rows = models.list_active_watches(current_app.db_conn)
    return jsonify([_watch_json(row) for row in rows])


@bp.route("/<int:watch_id>", methods=["DELETE"])
@bp.route("/<int:watch_id>/", methods=["DELETE"])
def delete_watch(watch_id: int):
    """Delete a watch: 204 with an empty body, or 404 when it is gone."""
    conn = current_app.db_conn
    if not models.delete_watch(conn, watch_id):
        return jsonify({"error": f"watch {watch_id} not found"}), 404
    conn.commit()
    return "", 204


@bp.route("/<int:watch_id>/check", methods=["POST"])
@bp.route("/<int:watch_id>/check/", methods=["POST"])
def check_watch(watch_id: int):
    """Fetch the watch's price now; alert only on a real (strict) drop.

    The response always carries an ``alert`` key: the stored alert payload when
    the fetched price is strictly below ``target_price``, else ``None``.
    """
    conn = current_app.db_conn
    watch = models.get_watch(conn, watch_id)
    if watch is None:
        return jsonify({"error": f"watch {watch_id} not found"}), 404

    config = current_app.config.get("BIDWATCH", {}) or {}
    fetcher = make_fetcher(
        config.get("FETCH_MODE", "seeded"),
        config.get("FETCH_SEED", 42),
        clock=current_app.now_fn,
    )
    target_price = float(watch["target_price"])
    price = _current_price(fetcher, watch)

    if price is None:
        # No usable price (transport/parse failure): nothing to compare.
        return jsonify(
            {
                "watch_id": watch["id"],
                "watch": _watch_json(watch),
                "target_price": target_price,
                "price": None,
                "alert": None,
            }
        )

    alert = None
    if price < target_price:
        row = models.insert_watch_alert(
            conn,
            watch_id=watch["id"],
            old_price=target_price,
            new_price=price,
        )
        conn.commit()
        alert = _alert_json(row)

    return jsonify(
        {
            "watch_id": watch["id"],
            "watch": _watch_json(watch),
            "target_price": target_price,
            "price": price,
            "alert": alert,
        }
    )
