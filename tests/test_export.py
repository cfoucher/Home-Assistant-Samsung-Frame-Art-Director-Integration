"""Flat JSON export of the library, restore from it, and the export scheduler."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from homeassistant.exceptions import ServiceValidationError
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)

from custom_components.samsung_frame_art_director import async_setup
from custom_components.samsung_frame_art_director.const import (
    CONF_KIND,
    CONF_ROLE,
    DOMAIN,
    KIND_LIBRARY,
    ROLE_CLIENT,
)
from custom_components.samsung_frame_art_director.export import (
    ExportScheduler,
    restore_export,
    sample_diff,
    write_export,
)
from custom_components.samsung_frame_art_director.library_db import (
    changes_since,
    current_epoch,
    max_revision,
    prepare_library_database,
)

NOW = datetime(2026, 12, 1, 3, 30, tzinfo=UTC)


def _make_db(path: Path, library_dir: str, count: int = 3) -> None:
    prepare_library_database(str(path))
    with closing(sqlite3.connect(path)) as conn, conn:
        for i in range(count):
            conn.execute(
                "INSERT INTO local_art (file_path, tags, description, processed_at,"
                " width, height, file_size, sha256) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    f"{library_dir}/img{i}.jpg",
                    f"tag{i},nature",
                    f"Description {i}",
                    f"2026-11-0{i + 1} 10:00:00",
                    3840,
                    2160,
                    1000 + i,
                    f"{i:064x}",
                ),
            )


def _rows(path: Path) -> list[dict]:
    with closing(sqlite3.connect(path)) as conn:
        return changes_since(conn, None, None).rows


def test_export_round_trip_restore_matches(tmp_path):
    library_dir = str(tmp_path / "FrameArt" / "library")
    db = tmp_path / "art_library.db"
    _make_db(db, library_dir)
    export_dir = tmp_path / "FrameArt" / ".export"  # created on demand

    written = write_export(str(db), export_dir, NOW)

    assert written == export_dir / "library.json"
    data = json.loads(written.read_text(encoding="utf-8"))
    with closing(sqlite3.connect(db)) as conn:
        assert data["epoch"] == current_epoch(conn)
        assert data["revision"] == max_revision(conn)
    assert data["format"] == 1
    assert datetime.fromisoformat(data["generated"]) == NOW
    assert data["rows"] == _rows(db)
    assert len(data["rows"]) == 3
    dated = export_dir / "library-20261201.json"
    assert json.loads(dated.read_text(encoding="utf-8")) == data
    assert not list(export_dir.glob("*.part"))

    target = tmp_path / "check" / "restore-check.db"
    result = restore_export(written, target, library_dir)

    assert result == {"rows": 3, "target_rows": 3, "sample_diff": []}
    rebuilt = _rows(target)
    strip = [{k: v for k, v in row.items() if k != "revision"} for row in rebuilt]
    assert strip == [{k: v for k, v in row.items() if k != "revision"} for row in data["rows"]]
    with closing(sqlite3.connect(target)) as conn:
        paths = sorted(row[0] for row in conn.execute("SELECT file_path FROM local_art"))
    assert paths == [f"{library_dir}/img{i}.jpg" for i in range(3)]

    # The diff reports what differs, capped at 20 entries.
    other = [dict(row) for row in data["rows"]]
    other[0]["tags"] = "changed"
    del other[2]
    diff = sample_diff(data["rows"], other)
    assert {"name": "img0.jpg", "field": "tags", "export": "tag0,nature", "target": "changed"} in diff
    assert {"name": "img2.jpg", "field": "row", "export": "present", "target": "missing"} in diff
    many = [{**row, "name": f"n{i}"} for i, row in enumerate(data["rows"] * 10)]
    assert len(sample_diff(many, [])) == 20

    # A name that is a path never reaches file_path.
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps({**data, "rows": [{**data["rows"][0], "name": "../evil.jpg"}]}))
    with pytest.raises(ValueError, match="malformed"):
        restore_export(bad, tmp_path / "bad.db", library_dir)


def test_export_retention_30(tmp_path):
    db = tmp_path / "art_library.db"
    _make_db(db, "/media/FrameArt/library", count=1)
    export_dir = tmp_path / ".export"
    export_dir.mkdir()
    (export_dir / "unrelated.json").write_text("{}")

    for day in range(35):
        write_export(str(db), export_dir, NOW + timedelta(days=day))
    # A second write the same day replaces that day's copy.
    write_export(str(db), export_dir, NOW + timedelta(days=34, hours=5))

    dated = sorted(p.name for p in export_dir.glob("library-*.json"))
    assert len(dated) == 30
    assert dated[0] == (NOW + timedelta(days=5)).strftime("library-%Y%m%d.json")
    assert dated[-1] == (NOW + timedelta(days=34)).strftime("library-%Y%m%d.json")
    latest = json.loads((export_dir / "library.json").read_text(encoding="utf-8"))
    assert datetime.fromisoformat(latest["generated"]) == NOW + timedelta(days=34, hours=5)
    assert (export_dir / "unrelated.json").exists()
    assert not list(export_dir.glob("*.part"))


def _install_primary(hass, tmp_path):
    config = tmp_path / "config"
    config.mkdir()
    hass.config.config_dir = str(config)
    library_dir = str(config / "FrameArt" / "library")
    db = config / "samsung_frame_director" / "art_library.db"
    db.parent.mkdir()
    _make_db(db, library_dir)
    export_dir = config / "FrameArt" / ".export"
    runtime = hass.data[DOMAIN]["library_runtime"]
    runtime.primary = SimpleNamespace(
        db_path=str(db), library_dir=library_dir, export_dir=str(export_dir)
    )
    return db, export_dir, library_dir


async def test_restore_replace_rotates_epoch(hass, tmp_path):
    db, export_dir, library_dir = _install_primary(hass, tmp_path)
    hass.http = MagicMock()
    assert await async_setup(hass, {})
    await hass.async_add_executor_job(write_export, str(db), export_dir, NOW)
    exported = _rows(db)
    with closing(sqlite3.connect(db)) as conn, conn:
        old_epoch = current_epoch(conn)
        old_revision = max_revision(conn)
        conn.execute("DELETE FROM local_art WHERE name = 'img1.jpg'")
        conn.execute("UPDATE local_art SET tags = 'lost' WHERE name = 'img0.jpg'")

    # A check run leaves the live DB alone.
    check = await hass.services.async_call(
        DOMAIN, "library_restore", {}, blocking=True, return_response=True
    )
    assert check == {"rows": 3, "target_rows": 3, "sample_diff": []}
    assert (Path(hass.config.path("samsung_frame_director", "restore-check.db"))).exists()
    assert len(_rows(db)) == 2

    result = await hass.services.async_call(
        DOMAIN, "library_restore", {"replace_live": True}, blocking=True, return_response=True
    )

    assert result["rows"] == 3 and result["target_rows"] == 3
    assert result["sample_diff"] == []
    backup = db.with_name("art_library.db.pre-restore")
    assert sorted(r["name"] for r in _rows(backup)) == ["img0.jpg", "img2.jpg"]
    restored = _rows(db)
    assert [{k: v for k, v in r.items() if k != "revision"} for r in restored] == [
        {k: v for k, v in r.items() if k != "revision"} for r in exported
    ]
    with closing(sqlite3.connect(db)) as conn:
        assert current_epoch(conn) != old_epoch
        assert min(r["revision"] for r in restored) > old_revision
        triggers = {
            row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='trigger'")
        }
        paths = sorted(row[0] for row in conn.execute("SELECT file_path FROM local_art"))
    assert triggers == {"local_art_rev_ins", "local_art_rev_upd", "local_art_rev_del"}
    assert paths == [f"{library_dir}/img{i}.jpg" for i in range(3)]


async def test_restore_refused_on_client_and_for_live_target(hass, tmp_path):
    db, _export_dir, _library_dir = _install_primary(hass, tmp_path)
    hass.http = MagicMock()
    assert await async_setup(hass, {})
    with pytest.raises(ServiceValidationError, match="live database"):
        await hass.services.async_call(
            DOMAIN, "library_restore", {"target": str(db)}, blocking=True, return_response=True
        )
    MockConfigEntry(
        domain=DOMAIN, data={CONF_KIND: KIND_LIBRARY, CONF_ROLE: ROLE_CLIENT}
    ).add_to_hass(hass)
    with pytest.raises(ServiceValidationError, match="Only available on the library primary"):
        await hass.services.async_call(
            DOMAIN, "library_restore", {}, blocking=True, return_response=True
        )


async def _advance(hass, freezer, seconds: float) -> None:
    freezer.tick(timedelta(seconds=seconds))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()


async def test_export_scheduler_debounces_and_runs_daily(hass, tmp_path, freezer):
    freezer.move_to(dt_util.now().replace(hour=12, minute=0, second=0, microsecond=0))
    primary = SimpleNamespace(db_path=str(tmp_path / "db"), export_dir=str(tmp_path / "x"))
    with patch(
        "custom_components.samsung_frame_art_director.export.write_export"
    ) as write:
        scheduler = ExportScheduler(hass, primary)
        unsub = scheduler.async_start()
        scheduler.async_request()
        await _advance(hass, freezer, 20)
        scheduler.async_request()  # resets the 30 s debounce
        await _advance(hass, freezer, 20)
        assert write.call_count == 0
        await _advance(hass, freezer, 15)
        assert write.call_count == 1
        assert write.call_args.args[:2] == (primary.db_path, Path(primary.export_dir))

        # Nightly at 03:30 local.
        nightly = dt_util.now().replace(hour=3, minute=30, second=0, microsecond=0) + timedelta(days=1)
        freezer.move_to(nightly)
        async_fire_time_changed(hass, nightly)
        await hass.async_block_till_done()
        assert write.call_count == 2

        scheduler.async_request()
        unsub()
        await _advance(hass, freezer, 60)
        assert write.call_count == 2
