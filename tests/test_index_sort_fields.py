"""2.0.5: the card index carries what the card sorts by."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from datetime import UTC, datetime

from custom_components.samsung_frame_art_director import frame_store
from custom_components.samsung_frame_art_director.index import build_index_data
from custom_components.samsung_frame_art_director.replica import apply_changes, ensure_replica_schema


def _replica(path):
    with closing(sqlite3.connect(path)) as conn, conn:
        ensure_replica_schema(conn)
        apply_changes(
            conn,
            {
                "epoch": "e",
                "revision": 1,
                "full": True,
                "rows": [
                    {"name": "a.jpg", "processed_at": "2026-01-02T10:00:00"},
                    {"name": "b.jpg", "processed_at": "2026-03-01T10:00:00"},
                    {"name": "c.jpg"},
                ],
            },
        )


def test_items_carry_processed_at_and_this_frames_last_shown(tmp_path):
    replica_path = tmp_path / "replica.db"
    frame_db = tmp_path / "frame.db"
    _replica(replica_path)
    with closing(sqlite3.connect(frame_db)) as conn, conn:
        frame_store.ensure_frame_schema(conn)
        frame_store.record_shown(conn, "a.jpg", datetime(2026, 5, 1, 8, tzinfo=UTC))
        frame_store.record_shown(conn, "a.jpg", datetime(2026, 6, 1, 8, tzinfo=UTC))
        frame_store.record_shown(conn, "b.jpg", datetime(2026, 4, 1, 8, tzinfo=UTC))
    items, *_ = build_index_data(str(replica_path), str(frame_db), set)
    by = {item["id"]: item for item in items}
    assert by["a.jpg"]["processed_at"] == "2026-01-02T10:00:00"
    assert by["a.jpg"]["last_shown"] == "2026-06-01T08:00:00+00:00", "the latest showing"
    assert by["b.jpg"]["last_shown"] == "2026-04-01T08:00:00+00:00"
    assert by["c.jpg"]["last_shown"] is None, "never shown"
    assert by["c.jpg"]["processed_at"] is None


def test_last_shown_is_none_without_a_history_table(tmp_path):
    replica_path = tmp_path / "replica.db"
    frame_db = tmp_path / "frame.db"
    _replica(replica_path)
    sqlite3.connect(frame_db).close()  # an old frame DB: no ``shown`` table
    items, *_ = build_index_data(str(replica_path), str(frame_db), set)
    assert all(item["last_shown"] is None for item in items)


def test_frame_store_last_shown(tmp_path):
    with closing(sqlite3.connect(tmp_path / "f.db")) as conn, conn:
        frame_store.ensure_frame_schema(conn)
        assert frame_store.last_shown(conn) == {}
        frame_store.record_shown(conn, "x.jpg", datetime(2026, 1, 1, tzinfo=UTC))
        frame_store.record_shown(conn, "x.jpg", datetime(2025, 1, 1, tzinfo=UTC))
        assert frame_store.last_shown(conn) == {"x.jpg": "2026-01-01T00:00:00+00:00"}
