"""Flat JSON export of the library, and restore from it.

The AI tags cost real money, so the primary keeps a plain copy of the
authoritative ``local_art`` rows next to the images: ``library.json`` (always
the latest) and one ``library-YYYYMMDD.json`` per day, the newest
``EXPORT_KEEP`` of them. ``restore_export`` rebuilds a library DB from such a
file and can replace the live table with it.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import sqlite3
from collections.abc import Callable
from contextlib import closing
from datetime import datetime
from pathlib import Path
from typing import Any

from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.event import async_call_later, async_track_time_change
from homeassistant.util import dt as dt_util

from .const import DOMAIN
from .library_db import (
    ROW_FIELDS,
    changes_since,
    prepare_library_database,
    rotate_epoch,
)

_LOGGER = logging.getLogger(__name__)

EXPORT_FORMAT = 1
EXPORT_FILE = "library.json"
EXPORT_KEEP = 30
EXPORT_DEBOUNCE_S = 30
EXPORT_DAILY = (3, 30)  # local hour, minute
RESTORE_CHECK_FILE = "restore-check.db"
PRE_RESTORE_SUFFIX = ".pre-restore"
SAMPLE_DIFF_MAX = 20
ISSUE_EXPORT_FAILED = "export_failed"

_DATED = re.compile(r"^library-\d{8}\.json$")
# Compared by the restore diff. ``revision`` is reassigned by the triggers.
_DIFF_FIELDS = tuple(f for f in ROW_FIELDS if f not in ("name", "revision"))
_INSERT_FIELDS = tuple(f for f in ROW_FIELDS if f != "revision")


class ExportFormatError(ValueError):
    """The file is not a library export this version can read."""


def _write_atomic(path: Path, payload: bytes) -> None:
    part = path.with_name(f"{path.name}.part")
    with open(part, "wb") as handle:
        handle.write(payload)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(part, path)


def _snapshot(db_path: str) -> dict[str, Any]:
    """Read epoch, revision and rows in one read transaction."""
    # mode=rw: a missing DB is an error, not a new empty file.
    uri = Path(db_path).resolve().as_uri() + "?mode=rw"
    conn = sqlite3.connect(uri, uri=True, isolation_level=None)
    with closing(conn):
        conn.execute("BEGIN")
        try:
            change = changes_since(conn, None, None)
        finally:
            conn.execute("ROLLBACK")
    return {"epoch": change.epoch, "revision": change.revision, "rows": change.rows}


def write_export(db_path: str, export_dir: Path, now: datetime) -> Path:
    """Blocking: write ``library.json`` and today's dated copy; prune old copies."""
    export_dir = Path(export_dir)
    snapshot = _snapshot(db_path)
    document = {
        "format": EXPORT_FORMAT,
        "generated": now.isoformat(),
        "epoch": snapshot["epoch"],
        "revision": snapshot["revision"],
        "rows": snapshot["rows"],
    }
    payload = json.dumps(document, ensure_ascii=False, indent=1).encode("utf-8")
    export_dir.mkdir(parents=True, exist_ok=True)
    latest = export_dir / EXPORT_FILE
    _write_atomic(latest, payload)
    _write_atomic(export_dir / now.strftime("library-%Y%m%d.json"), payload)
    dated = sorted(p for p in export_dir.iterdir() if _DATED.match(p.name))
    for old in dated[:-EXPORT_KEEP]:
        try:
            old.unlink()
        except OSError as err:
            _LOGGER.warning("Export: cannot remove %s: %s", old.name, err)
    return latest


def read_export(source: Path) -> dict[str, Any]:
    """Blocking: load and check an export file."""
    with open(source, encoding="utf-8") as handle:
        document = json.load(handle)
    if not isinstance(document, dict) or document.get("format") != EXPORT_FORMAT:
        raise ExportFormatError(f"{source} is not a format {EXPORT_FORMAT} library export")
    rows = document.get("rows")
    if not isinstance(rows, list) or not all(
        isinstance(row, dict)
        and isinstance(row.get("name"), str)
        and row["name"] not in ("", ".", "..")
        and "/" not in row["name"]
        and "\\" not in row["name"]
        for row in rows
    ):
        raise ExportFormatError(f"{source} has malformed rows")
    names = [row["name"] for row in rows]
    if len(set(names)) != len(names):
        raise ExportFormatError(f"{source} names a file twice")
    return document


def sample_diff(export_rows: list[dict], target_rows: list[dict]) -> list[dict]:
    """Up to ``SAMPLE_DIFF_MAX`` differences between two row lists, by name."""
    target = {row["name"]: row for row in target_rows}
    exported = {row["name"]: row for row in export_rows}
    diff: list[dict] = []
    for name in sorted(exported.keys() | target.keys()):
        if len(diff) >= SAMPLE_DIFF_MAX:
            break
        ours, theirs = exported.get(name), target.get(name)
        if ours is None or theirs is None:
            diff.append(
                {
                    "name": name,
                    "field": "row",
                    "export": "present" if ours is not None else "missing",
                    "target": "present" if theirs is not None else "missing",
                }
            )
            continue
        for field_name in _DIFF_FIELDS:
            if ours.get(field_name) != theirs.get(field_name) and len(diff) < SAMPLE_DIFF_MAX:
                diff.append(
                    {
                        "name": name,
                        "field": field_name,
                        "export": ours.get(field_name),
                        "target": theirs.get(field_name),
                    }
                )
    return diff


def _fill(conn: sqlite3.Connection, rows: list[dict], library_dir: str) -> None:
    """Replace every ``local_art`` row; the caller owns the transaction."""
    conn.execute("DELETE FROM local_art")
    columns = ("file_path", *_INSERT_FIELDS)
    sql = (
        f"INSERT INTO local_art ({', '.join(columns)}) "
        f"VALUES ({', '.join('?' for _ in columns)})"
    )
    base = library_dir.rstrip("/")
    for row in rows:
        conn.execute(
            sql,
            (f"{base}/{row['name']}", *(row.get(name) for name in _INSERT_FIELDS)),
        )


def _all_rows(path: Path) -> list[dict]:
    with closing(sqlite3.connect(path)) as conn:
        return changes_since(conn, None, None).rows


def restore_export(
    source: Path,
    target: Path,
    library_dir: str,
    live_db: Path | None = None,
) -> dict[str, Any]:
    """Blocking: rebuild ``target`` from an export; optionally replace the live DB.

    ``target`` is rebuilt from scratch (written beside it, then moved into
    place). With ``live_db``, the live DB is first copied to
    ``<live_db>.pre-restore``; then its ``local_art`` rows are replaced in one
    transaction (schema and triggers stay; the triggers give every row a new
    revision) and the epoch rotates so every replica resyncs fully.
    """
    source, target = Path(source), Path(target)
    document = read_export(source)
    rows = document["rows"]

    target.parent.mkdir(parents=True, exist_ok=True)
    building = target.with_name(f"{target.name}.part")
    building.unlink(missing_ok=True)
    prepare_library_database(str(building))
    with closing(sqlite3.connect(building)) as conn, conn:
        _fill(conn, rows, library_dir)
    os.replace(building, target)
    target_rows = _all_rows(target)
    result = {
        "rows": len(rows),
        "target_rows": len(target_rows),
        "sample_diff": sample_diff(rows, target_rows),
    }

    if live_db is not None:
        live_db = Path(live_db)
        backup = live_db.with_name(f"{live_db.name}{PRE_RESTORE_SUFFIX}")
        with closing(sqlite3.connect(live_db)) as conn:
            with closing(sqlite3.connect(backup)) as copy:
                conn.backup(copy)
            with conn:
                _fill(conn, rows, library_dir)
                rotate_epoch(conn)
        _LOGGER.warning(
            "Library restore: replaced %d live rows from %s (backup %s)",
            len(rows),
            source,
            backup.name,
        )
    return result


class ExportScheduler:
    """Write the export 30 s after the last library change, and nightly."""

    def __init__(self, hass: HomeAssistant, primary: Any) -> None:
        self.hass = hass
        self._primary = primary
        self._pending: CALLBACK_TYPE | None = None
        self._lock = asyncio.Lock()
        self._stopped = True

    @callback
    def async_start(self) -> Callable[[], None]:
        """Start the nightly export; return the stop callback."""
        self._stopped = False
        hour, minute = EXPORT_DAILY
        cancel_daily = async_track_time_change(
            self.hass, self._async_fire, hour=hour, minute=minute, second=0
        )

        @callback
        def _stop() -> None:
            self._stopped = True
            cancel_daily()
            if self._pending is not None:
                self._pending()
                self._pending = None

        return _stop

    @callback
    def async_request(self) -> None:
        """Export after the debounce; a new request restarts the wait."""
        if self._stopped:
            return
        if self._pending is not None:
            self._pending()
        self._pending = async_call_later(self.hass, EXPORT_DEBOUNCE_S, self._async_fire)

    @callback
    def _async_fire(self, _now: datetime | None = None) -> None:
        self._pending = None
        if self._stopped:
            return
        self.hass.async_create_background_task(self.async_export(), f"{DOMAIN} library export")

    async def async_export(self) -> Path | None:
        """Write the export now; a failure is logged and raised as a repair issue."""
        async with self._lock:
            primary = self._primary
            try:
                path = await self.hass.async_add_executor_job(
                    write_export, primary.db_path, Path(primary.export_dir), dt_util.now()
                )
            except (OSError, sqlite3.Error) as err:
                _LOGGER.error("Library export to %s failed: %s", primary.export_dir, err)
                ir.async_create_issue(
                    self.hass,
                    DOMAIN,
                    ISSUE_EXPORT_FAILED,
                    is_fixable=False,
                    severity=ir.IssueSeverity.WARNING,
                    translation_key=ISSUE_EXPORT_FAILED,
                    translation_placeholders={"path": str(primary.export_dir), "error": str(err)},
                )
                return None
            ir.async_delete_issue(self.hass, DOMAIN, ISSUE_EXPORT_FAILED)
            _LOGGER.debug("Library export written to %s", path)
            return path
