"""Unit tests for the legacy ``watches`` table helpers in ``app/models.py``.

The ``watches`` table (``item_name`` / ``target_price_cents`` /
``current_price_cents`` / ``active``) is the storage behind the :class:`Watch`
dataclass view — distinct from the ``watch`` table the watch/alert API uses.
Its helpers (:func:`insert_watch`, :func:`list_watches`,
:func:`get_tracked_watch`, :func:`delete_tracked_watch` and the pure trigger
predicate :func:`evaluate_watch`) had zero direct test coverage.

Everything runs against a temp SQLite file built by ``app.db.init_db`` (the
seeded workspace schema) plus ``app.models.init_watch_db`` (the watch
schemas). No Flask app, no HTTP, no network.
"""

from __future__ import annotations

from app.db import init_db
from app.models import (
    Watch,
    delete_tracked_watch,
    evaluate_watch,
    get_tracked_watch,
    init_watch_db,
    insert_watch,
    list_watches,
)


# ---------------------------------------------------------------- fixtures


def _conn(tmp_path):
    """A bare SQLite connection: app schema (init_db) + watch schemas."""
    connection = init_db(tmp_path / "watches-table.db")
    init_watch_db(connection)
    return connection


# ---------------------------------------------------------------- insert/list


def test_insert_watch_defaults_current_price_to_target(tmp_path):
    conn = _conn(tmp_path)
    watch_id = insert_watch(
        conn, item_name="Kettle", target_price_cents=1000
    )
    row = conn.execute(
        "SELECT * FROM watches WHERE id = ?", (watch_id,)
    ).fetchone()
    assert row is not None
    assert row["current_price_cents"] == 1000
    assert row["created_at"]


def test_insert_watch_keeps_explicit_current_price(tmp_path):
    conn = _conn(tmp_path)
    watch_id = insert_watch(
        conn,
        item_name="Kettle",
        target_price_cents=1000,
        current_price_cents=850,
    )
    row = conn.execute(
        "SELECT * FROM watches WHERE id = ?", (watch_id,)
    ).fetchone()
    assert row["current_price_cents"] == 850


def test_insert_watch_accepts_explicit_created_at(tmp_path):
    conn = _conn(tmp_path)
    watch_id = insert_watch(
        conn,
        item_name="Kettle",
        target_price_cents=1000,
        created_at="2025-01-02T03:04:05Z",
    )
    row = conn.execute(
        "SELECT created_at FROM watches WHERE id = ?", (watch_id,)
    ).fetchone()
    assert row["created_at"] == "2025-01-02T03:04:05Z"


def test_list_watches_empty_table(tmp_path):
    conn = _conn(tmp_path)
    assert list_watches(conn) == []


def test_list_watches_orders_by_id_ascending(tmp_path):
    conn = _conn(tmp_path)
    insert_watch(conn, item_name="A", target_price_cents=10)
    insert_watch(conn, item_name="B", target_price_cents=20)
    insert_watch(conn, item_name="C", target_price_cents=30)
    watches = list_watches(conn)
    assert [w.item_name for w in watches] == ["A", "B", "C"]
    assert all(isinstance(w, Watch) for w in watches)


def test_list_watches_returns_dataclass_views(tmp_path):
    conn = _conn(tmp_path)
    insert_watch(
        conn, item_name="Kettle", target_price_cents=1000,
        current_price_cents=900,
    )
    (watch,) = list_watches(conn)
    assert watch.to_dict() == {
        "id": watch.id,
        "item_name": "Kettle",
        "target_price_cents": 1000,
        "current_price_cents": 900,
        "active": True,
        "created_at": watch.created_at,
        "triggered": True,  # 900 <= 1000: the price reached its target
    }


# ---------------------------------------------------------------- get/delete


def test_get_tracked_watch_missing_returns_none(tmp_path):
    conn = _conn(tmp_path)
    assert get_tracked_watch(conn, 999) is None


def test_get_tracked_watch_returns_dataclass(tmp_path):
    conn = _conn(tmp_path)
    watch_id = insert_watch(
        conn, item_name="Kettle", target_price_cents=1000,
        current_price_cents=1000,
    )
    watch = get_tracked_watch(conn, watch_id)
    assert isinstance(watch, Watch)
    assert watch.item_name == "Kettle"
    assert watch.active is True


def test_delete_tracked_watch_removes_row(tmp_path):
    conn = _conn(tmp_path)
    watch_id = insert_watch(
        conn, item_name="Kettle", target_price_cents=1000
    )
    assert delete_tracked_watch(conn, watch_id) is True
    assert get_tracked_watch(conn, watch_id) is None


def test_delete_tracked_watch_unknown_id_returns_false(tmp_path):
    conn = _conn(tmp_path)
    assert delete_tracked_watch(conn, 999) is False


def test_delete_tracked_watch_keeps_other_rows(tmp_path):
    conn = _conn(tmp_path)
    first = insert_watch(conn, item_name="A", target_price_cents=10)
    insert_watch(conn, item_name="B", target_price_cents=20)
    assert delete_tracked_watch(conn, first) is True
    assert [w.item_name for w in list_watches(conn)] == ["B"]


# ---------------------------------------------------------------- evaluate_watch


def test_evaluate_watch_fires_when_price_reaches_target():
    watch = Watch(
        id=1, item_name="Kettle", target_price_cents=1000,
        current_price_cents=1000, active=True, created_at="",
    )
    assert evaluate_watch(watch) is True


def test_evaluate_watch_does_not_fire_above_target():
    watch = Watch(
        id=1, item_name="Kettle", target_price_cents=1000,
        current_price_cents=1001, active=True, created_at="",
    )
    assert evaluate_watch(watch) is False


def test_evaluate_watch_inactive_never_fires():
    watch = Watch(
        id=1, item_name="Kettle", target_price_cents=1000,
        current_price_cents=10, active=False, created_at="",
    )
    assert evaluate_watch(watch) is False


def test_evaluate_watch_accepts_dicts():
    assert evaluate_watch(
        {"active": True, "current_price_cents": 500,
         "target_price_cents": 1000}
    ) is True


def test_triggered_property_reflects_evaluate_watch():
    watch = Watch(
        id=1, item_name="Kettle", target_price_cents=1000,
        current_price_cents=500, active=True, created_at="",
    )
    assert watch.triggered is True
    assert watch.to_dict()["triggered"] is True