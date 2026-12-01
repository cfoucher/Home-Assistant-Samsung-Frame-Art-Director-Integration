"""Tests for authoritative library revisions on local_art."""

from __future__ import annotations

import logging
import sqlite3
from contextlib import closing

import pytest

from custom_components.samsung_frame_art_director.api import SamsungFrameClient
from custom_components.samsung_frame_art_director.library_db import (
    ChangeSet,
    changes_since,
    current_epoch,
    ensure_revision_schema,
    max_revision,
    rotate_epoch,
)

LIB = "/media/FrameArt/library"

_LOCAL_ART_DDL = """
    CREATE TABLE IF NOT EXISTS local_art (
        file_path TEXT PRIMARY KEY,
        tags TEXT,
        description TEXT,
        processed_at TIMESTAMP,
        width INTEGER,
        height INTEGER,
        file_size INTEGER,
        is_favorite INTEGER DEFAULT 0
    )
"""


def _raw(tmp_path) -> sqlite3.Connection:
    conn = sqlite3.connect(tmp_path / "art_library.db")
    conn.row_factory = sqlite3.Row
    conn.execute(_LOCAL_ART_DDL)
    conn.commit()
    return conn


def _db(tmp_path) -> sqlite3.Connection:
    """Create local_art like api.py does, then add the revision schema."""
    conn = _raw(tmp_path)
    ensure_revision_schema(conn)
    conn.commit()
    return conn


def _insert(conn, file_path: str, tags: str) -> None:
    # Mirrors async_add_local_art: only the old columns are written.
    conn.execute(
        "INSERT OR REPLACE INTO local_art (file_path, tags, description, "
        "processed_at, width, height, file_size) VALUES (?, ?, '', "
        "'2026-11-30T00:00:00', 10, 10, 100)",
        (file_path, tags),
    )
    conn.commit()


def epoch_of(conn) -> str:
    return current_epoch(conn)


def test_insert_update_delete_bump_revision(tmp_path):
    conn = _db(tmp_path)
    _insert(conn, f"{LIB}/a.jpg", "red")
    r1 = max_revision(conn)
    assert r1 >= 1
    conn.execute("update local_art set tags='blue' where name='a.jpg'")
    assert max_revision(conn) > r1
    conn.execute("delete from local_art where name='a.jpg'")
    cs = changes_since(conn, r1, epoch_of(conn))
    assert isinstance(cs, ChangeSet)
    assert cs.deleted == ["a.jpg"] and not cs.full
    assert cs.rows == []
    assert cs.revision == max_revision(conn)


def test_outside_writer_is_caught(tmp_path):
    conn = _db(tmp_path)
    _insert(conn, f"{LIB}/b.jpg", "x")
    _insert(conn, f"{LIB}/other.jpg", "x")
    r = max_revision(conn)
    raw = sqlite3.connect(tmp_path / "art_library.db")  # plain, no helper
    raw.execute("update local_art set tags='y' where name='b.jpg'")
    raw.commit()
    raw.close()
    cs = changes_since(conn, r, epoch_of(conn))
    assert [row["name"] for row in cs.rows] == ["b.jpg"]
    assert cs.rows[0]["tags"] == "y"


def test_since_beyond_current_forces_full(tmp_path):
    conn = _db(tmp_path)
    _insert(conn, f"{LIB}/c.jpg", "x")
    cs = changes_since(conn, 10_000, epoch_of(conn))
    assert cs.full
    assert [row["name"] for row in cs.rows] == ["c.jpg"]


def test_epoch_change_forces_full(tmp_path):
    conn = _db(tmp_path)
    _insert(conn, f"{LIB}/c.jpg", "x")
    assert changes_since(conn, 1, "other-epoch").full


def test_since_none_forces_full_with_row_keys(tmp_path):
    conn = _db(tmp_path)
    _insert(conn, f"{LIB}/c.jpg", "x")
    cs = changes_since(conn, None, None)
    assert cs.full and cs.deleted == []
    assert set(cs.rows[0]) == {
        "name",
        "tags",
        "description",
        "processed_at",
        "width",
        "height",
        "file_size",
        "sha256",
        "revision",
    }
    assert cs.epoch == epoch_of(conn)


def test_schema_is_idempotent_and_backfills_names(tmp_path):
    conn = _raw(tmp_path)
    conn.execute(
        "INSERT INTO local_art (file_path, tags) VALUES (?, 'a'), (?, 'b')",
        (f"{LIB}/one.jpg", f"{LIB}/two.png"),
    )
    conn.commit()
    ensure_revision_schema(conn)
    epoch = epoch_of(conn)
    rev = max_revision(conn)
    ensure_revision_schema(conn)
    ensure_revision_schema(conn)
    conn.commit()
    assert [
        tuple(r)
        for r in conn.execute("select name from local_art order by rowid")
    ] == [("one.jpg",), ("two.png",)]
    revisions = [
        r[0] for r in conn.execute("select revision from local_art order by rowid")
    ]
    assert all(r is not None for r in revisions)
    assert len(set(revisions)) == 2
    assert epoch_of(conn) == epoch
    assert max_revision(conn) == rev == max(revisions)


def test_duplicate_basename_does_not_break_schema(tmp_path, caplog):
    conn = _raw(tmp_path)
    conn.execute(
        "INSERT INTO local_art (file_path, tags) VALUES (?, 'a'), (?, 'b')",
        (f"{LIB}/dup.jpg", "/media/elsewhere/dup.jpg"),
    )
    conn.commit()
    with caplog.at_level(logging.WARNING):
        ensure_revision_schema(conn)
    rows = conn.execute(
        "select file_path, name from local_art order by rowid"
    ).fetchall()
    assert [tuple(r) for r in rows] == [
        (f"{LIB}/dup.jpg", "dup.jpg"),
        ("/media/elsewhere/dup.jpg", None),
    ]
    assert any("dup.jpg" in rec.getMessage() for rec in caplog.records)
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        ensure_revision_schema(conn)
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]
    # A later insert with a clashing basename does not fail either.
    _insert(conn, "/media/third/dup.jpg", "c")
    assert (
        conn.execute(
            "select name from local_art where file_path='/media/third/dup.jpg'"
        ).fetchone()[0]
        is None
    )


def test_reinsert_clears_tombstone(tmp_path):
    conn = _db(tmp_path)
    _insert(conn, f"{LIB}/d.jpg", "x")
    conn.execute("delete from local_art where name='d.jpg'")
    conn.commit()
    r = max_revision(conn)
    _insert(conn, f"{LIB}/d.jpg", "x")
    cs = changes_since(conn, r, epoch_of(conn))
    assert cs.deleted == []
    assert [row["name"] for row in cs.rows] == ["d.jpg"]
    assert changes_since(conn, 0, epoch_of(conn)).deleted == []


def test_insert_or_replace_bumps_revision_without_tombstone(tmp_path):
    conn = _db(tmp_path)
    _insert(conn, f"{LIB}/e.jpg", "x")
    r = max_revision(conn)
    _insert(conn, f"{LIB}/e.jpg", "y")
    cs = changes_since(conn, r, epoch_of(conn))
    assert cs.deleted == []
    assert [(row["name"], row["tags"]) for row in cs.rows] == [("e.jpg", "y")]


def test_unrelated_column_update_does_not_bump(tmp_path):
    conn = _db(tmp_path)
    _insert(conn, f"{LIB}/f.jpg", "x")
    r = max_revision(conn)
    conn.execute("update local_art set is_favorite=1 where name='f.jpg'")
    assert max_revision(conn) == r


def test_rename_tombstones_old_name(tmp_path):
    conn = _db(tmp_path)
    _insert(conn, f"{LIB}/old.jpg", "x")
    r = max_revision(conn)
    conn.execute(
        "update local_art set file_path=? where name='old.jpg'",
        (f"{LIB}/new.jpg",),
    )
    cs = changes_since(conn, r, epoch_of(conn))
    assert cs.deleted == ["old.jpg"]
    assert [row["name"] for row in cs.rows] == ["new.jpg"]


@pytest.mark.parametrize("shared", [False, True])
async def test_api_schema_setup_adds_revisions(hass, tmp_path, shared):
    """Both api.py schema paths (same DB and shared local DB) add revisions."""
    client = SamsungFrameClient(hass, "1.2.3.4")
    client.set_db_path(str(tmp_path / "frame.db"))
    local_db = tmp_path / ("shared.db" if shared else "frame.db")
    if shared:
        client.set_local_db_path(str(local_db))
    await client.async_initialize_database()
    await client.async_add_local_art(f"{LIB}/api.jpg", "t", "d", 1, 1, 3)

    with closing(sqlite3.connect(local_db)) as conn:
        cs = changes_since(conn, None, None)
        assert [(r["name"], r["tags"]) for r in cs.rows] == [("api.jpg", "t")]
        assert cs.revision == max_revision(conn) >= 1


def test_rotate_epoch_changes_epoch(tmp_path):
    conn = _db(tmp_path)
    _insert(conn, f"{LIB}/g.jpg", "x")
    old = epoch_of(conn)
    new = rotate_epoch(conn)
    assert new != old and epoch_of(conn) == new
    assert changes_since(conn, 0, old).full
