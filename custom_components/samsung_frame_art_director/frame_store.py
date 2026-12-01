"""Per-frame playlist state stored in the frame DB (``art_library_<entry>.db``).

Tables: ``playlist`` (dense positions), ``frame_state`` (``cursor``, ``rule``),
``frame_favorite`` and ``shown``. ``art_library`` gains a ``name`` column, the
basename of ``source_file``, so uploads can be matched to library names.
Callers own the connection and commit; ``save_playlist`` uses a savepoint so
the rewrite is atomic whether or not a transaction is already open.
"""

from __future__ import annotations

import os
import sqlite3
from datetime import datetime

from .playlist import Playlist

_SAVEPOINT = "frame_playlist_save"


def ensure_frame_schema(conn: sqlite3.Connection) -> None:
    """Create the frame tables and add ``art_library.name``. Idempotent."""
    conn.execute(
        "CREATE TABLE IF NOT EXISTS playlist (position INT PRIMARY KEY, name TEXT UNIQUE)"
    )
    conn.execute("CREATE TABLE IF NOT EXISTS frame_state (key TEXT PRIMARY KEY, value TEXT)")
    conn.execute("CREATE TABLE IF NOT EXISTS frame_favorite (name TEXT PRIMARY KEY)")
    conn.execute("CREATE TABLE IF NOT EXISTS shown (name TEXT, shown_at TEXT)")

    columns = [row[1] for row in conn.execute("PRAGMA table_info(art_library)")]
    if not columns:
        return
    if "name" not in columns:
        conn.execute("ALTER TABLE art_library ADD COLUMN name TEXT")
    missing = conn.execute(
        "SELECT content_id, source_file FROM art_library "
        "WHERE name IS NULL AND source_file IS NOT NULL AND source_file != ''"
    ).fetchall()
    conn.executemany(
        "UPDATE art_library SET name = ? WHERE content_id = ?",
        [(os.path.basename(source), content_id) for content_id, source in missing],
    )


def _state(conn: sqlite3.Connection, key: str) -> str | None:
    row = conn.execute("SELECT value FROM frame_state WHERE key = ?", (key,)).fetchone()
    return row[0] if row else None


def _set_state(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute(
        "INSERT OR REPLACE INTO frame_state (key, value) VALUES (?, ?)", (key, value)
    )


def load_playlist(conn: sqlite3.Connection) -> Playlist:
    """Read the playlist; a missing or out-of-range cursor resets to the start."""
    names = [row[0] for row in conn.execute("SELECT name FROM playlist ORDER BY position")]
    if not names:
        return Playlist([], -1)
    try:
        cursor = int(_state(conn, "cursor"))
    except (TypeError, ValueError):
        cursor = 0
    if not 0 <= cursor < len(names):
        cursor = 0
    return Playlist(names, cursor)


def save_playlist(conn: sqlite3.Connection, p: Playlist) -> None:
    """Rewrite the playlist densely (0..n-1) and its cursor in one transaction."""
    cursor = p.cursor if p.names else -1
    conn.execute(f"SAVEPOINT {_SAVEPOINT}")
    try:
        conn.execute("DELETE FROM playlist")
        conn.executemany(
            "INSERT INTO playlist (position, name) VALUES (?, ?)",
            list(enumerate(p.names)),
        )
        _set_state(conn, "cursor", str(cursor))
    except BaseException:
        conn.execute(f"ROLLBACK TO {_SAVEPOINT}")
        conn.execute(f"RELEASE {_SAVEPOINT}")
        raise
    conn.execute(f"RELEASE {_SAVEPOINT}")


def get_rule(conn: sqlite3.Connection) -> str:
    """Return the frame's rotation rule ('' when unset)."""
    return _state(conn, "rule") or ""


def set_rule(conn: sqlite3.Connection, rule: str) -> None:
    """Store the frame's rotation rule."""
    _set_state(conn, "rule", rule)


def favorites(conn: sqlite3.Connection) -> set[str]:
    """Return this frame's favourite names."""
    return {row[0] for row in conn.execute("SELECT name FROM frame_favorite")}


def toggle_favorite(conn: sqlite3.Connection, name: str) -> bool:
    """Flip ``name``'s favourite flag; return True when it is now a favourite."""
    deleted = conn.execute("DELETE FROM frame_favorite WHERE name = ?", (name,)).rowcount
    if deleted:
        return False
    conn.execute("INSERT INTO frame_favorite (name) VALUES (?)", (name,))
    return True


def record_shown(conn: sqlite3.Connection, name: str, when: datetime) -> None:
    """Append a history row for ``name`` shown at ``when`` (ISO 8601)."""
    conn.execute(
        "INSERT INTO shown (name, shown_at) VALUES (?, ?)", (name, when.isoformat())
    )


def uploaded_by_name(conn: sqlite3.Connection) -> dict[str, str]:
    """Map name -> content_id for the integration's uploads still on the TV.

    Only rows with a name (derived from ``source_file``) count; manual uploads
    have no source file and are never returned.
    """
    return {
        name: content_id
        for name, content_id in conn.execute(
            "SELECT name, content_id FROM art_library "
            "WHERE on_tv = 1 AND name IS NOT NULL "
            "ORDER BY created_at, content_id"
        )
    }
