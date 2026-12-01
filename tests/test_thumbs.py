"""Thumbnails and content hashes rendered by the library primary."""

from __future__ import annotations

import asyncio
import hashlib
import sqlite3
import threading
import time
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from PIL import Image

from custom_components.samsung_frame_art_director import thumbs
from custom_components.samsung_frame_art_director.const import DOMAIN
from custom_components.samsung_frame_art_director.library_db import (
    prepare_library_database,
)
from custom_components.samsung_frame_art_director.roles import LIBRARY_RUNTIME_KEY
from custom_components.samsung_frame_art_director.thumbs import (
    THUMB_VERSION,
    async_backfill,
    ensure_thumb,
    file_sha256,
    render_thumb,
)


def _jpeg(path, size=(1000, 600), color=(200, 30, 30), exif=None):
    image = Image.new("RGB", size, color)
    kwargs = {"exif": exif} if exif is not None else {}
    image.save(path, "JPEG", **kwargs)
    return path


def _digest(path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _primary(tmp_path, names=("a.jpg", "b.jpg", "c.jpg")):
    library = tmp_path / "library"
    thumbs_dir = tmp_path / ".thumbs"
    library.mkdir()
    db_path = tmp_path / "art_library.db"
    prepare_library_database(str(db_path))
    with closing(sqlite3.connect(db_path)) as conn:
        for index, name in enumerate(names):
            _jpeg(library / name, color=(index * 40, 10, 10))
            conn.execute(
                "INSERT INTO local_art (file_path, tags) VALUES (?, 't')",
                (str(library / name),),
            )
        conn.commit()
    return SimpleNamespace(
        db_path=str(db_path), library_dir=str(library), thumbs_dir=str(thumbs_dir)
    )


def _hashes(primary) -> dict[str, str | None]:
    with closing(sqlite3.connect(primary.db_path)) as conn:
        return dict(conn.execute("SELECT name, sha256 FROM local_art"))


def test_render_is_420_edge(tmp_path):
    src = _jpeg(tmp_path / "wide.jpg", (1000, 600))
    dest = tmp_path / "out" / "wide.jpg"
    assert render_thumb(src, dest) is True
    with Image.open(dest) as image:
        assert image.format == "JPEG"
        assert image.size == (420, 252)
    assert not list((tmp_path / "out").glob("*.part"))


def test_render_applies_exif_orientation(tmp_path):
    exif = Image.Exif()
    exif[0x0112] = 6  # rotate 90 degrees on display
    src = _jpeg(tmp_path / "rot.jpg", (1000, 600), exif=exif)
    dest = tmp_path / "rot_thumb.jpg"
    assert render_thumb(src, dest)
    with Image.open(dest) as image:
        assert image.size == (252, 420)


def test_render_bad_source_returns_false(tmp_path):
    src = tmp_path / "bad.jpg"
    src.write_bytes(b"not an image")
    assert render_thumb(src, tmp_path / "t.jpg") is False
    assert render_thumb(tmp_path / "missing.jpg", tmp_path / "t.jpg") is False
    assert not (tmp_path / "t.jpg").exists()


def test_ensure_thumb_idempotent(tmp_path):
    library = tmp_path / "library"
    library.mkdir()
    _jpeg(library / "a.jpg")
    thumbs_dir = tmp_path / ".thumbs"
    first = ensure_thumb(library, thumbs_dir, "a.jpg")
    assert first == thumbs_dir / "a.jpg"
    assert first.is_file()
    with patch.object(thumbs, "render_thumb") as render:
        assert ensure_thumb(library, thumbs_dir, "a.jpg") == first
        render.assert_not_called()


def test_ensure_thumb_missing_or_bad_source_is_none(tmp_path):
    library = tmp_path / "library"
    library.mkdir()
    (library / "bad.jpg").write_bytes(b"junk")
    thumbs_dir = tmp_path / ".thumbs"
    assert ensure_thumb(library, thumbs_dir, "missing.jpg") is None
    assert ensure_thumb(library, thumbs_dir, "bad.jpg") is None
    assert ensure_thumb(library, thumbs_dir, "../x.jpg") is None


def test_file_sha256_streams(tmp_path):
    path = tmp_path / "big.bin"
    path.write_bytes(b"x" * (3 * 1024 * 1024 + 5))
    assert file_sha256(path) == _digest(path)


def test_thumb_version_constant():
    assert THUMB_VERSION == 1


async def test_backfill_fills_hash_and_thumb(hass, tmp_path):
    primary = _primary(tmp_path)
    assert set(_hashes(primary).values()) == {None}
    await async_backfill(hass, primary)
    library = tmp_path / "library"
    assert _hashes(primary) == {
        name: _digest(library / name) for name in ("a.jpg", "b.jpg", "c.jpg")
    }
    for name in ("a.jpg", "b.jpg", "c.jpg"):
        assert (tmp_path / ".thumbs" / name).is_file()


async def test_backfill_resumes_after_failure(hass, tmp_path):
    primary = _primary(tmp_path)
    real = thumbs.file_sha256

    def flaky(path):
        if path.name == "b.jpg":
            raise OSError("mount hiccup")
        return real(path)

    with patch.object(thumbs, "file_sha256", side_effect=flaky):
        await async_backfill(hass, primary)
    hashes = _hashes(primary)
    assert hashes["b.jpg"] is None
    assert hashes["a.jpg"] and hashes["c.jpg"]

    # A second pass only touches what is left; finished rows are skipped.
    calls: list[str] = []

    def counting(path):
        calls.append(path.name)
        return real(path)

    with patch.object(thumbs, "file_sha256", side_effect=counting):
        await async_backfill(hass, primary)
    assert calls == ["b.jpg"]
    assert _hashes(primary)["b.jpg"] == _digest(tmp_path / "library" / "b.jpg")

    # A deleted thumbnail is rendered again without rehashing.
    (tmp_path / ".thumbs" / "c.jpg").unlink()
    calls.clear()
    with patch.object(thumbs, "file_sha256", side_effect=counting):
        await async_backfill(hass, primary)
    assert calls == []
    assert (tmp_path / ".thumbs" / "c.jpg").is_file()


async def test_backfill_runs_at_most_two_jobs(hass, tmp_path):
    names = tuple(f"{i}.jpg" for i in range(6))
    primary = _primary(tmp_path, names)
    real = thumbs.file_sha256
    lock = threading.Lock()
    state = {"now": 0, "peak": 0}

    def slow(path):
        with lock:
            state["now"] += 1
            state["peak"] = max(state["peak"], state["now"])
        time.sleep(0.05)
        with lock:
            state["now"] -= 1
        return real(path)

    with patch.object(thumbs, "file_sha256", side_effect=slow):
        await async_backfill(hass, primary)
    assert state["peak"] == 2
    assert None not in _hashes(primary).values()


async def test_backfill_stops_on_cancel(hass, tmp_path):
    primary = _primary(tmp_path)
    started = threading.Event()
    release = threading.Event()
    calls: list[str] = []

    def blocking(path):
        calls.append(path.name)
        started.set()
        release.wait(5)
        return "0" * 64

    with patch.object(thumbs, "file_sha256", side_effect=blocking):
        task = hass.async_create_task(async_backfill(hass, primary))
        await hass.async_add_executor_job(started.wait, 5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        release.set()
    # Only the jobs already running were started.
    assert len(calls) <= 2


async def test_curator_import_stores_hash_and_thumb(hass, tmp_path):
    from custom_components.samsung_frame_art_director.api import SamsungFrameClient
    from custom_components.samsung_frame_art_director.curator import ContentCurator

    hass.config.config_dir = str(tmp_path)
    inbox = tmp_path / "inbox"
    library = tmp_path / "library"
    inbox.mkdir()
    library.mkdir()
    api = SamsungFrameClient(hass, "frame.local")
    api.set_db_path(str(tmp_path / "tv.db"))
    api.set_local_db_path(str(tmp_path / "local.db"))
    await api.async_initialize_database()
    thumbs_dir = tmp_path / ".thumbs"
    hass.data.setdefault(DOMAIN, {})[LIBRARY_RUNTIME_KEY] = SimpleNamespace(
        primary=SimpleNamespace(
            db_path=str(tmp_path / "local.db"),
            library_dir=str(library),
            thumbs_dir=str(thumbs_dir),
        )
    )
    entry = SimpleNamespace(
        options={"ai_provider": "none", "inbox_dir": str(inbox), "library_dir": str(library)}
    )
    curator = ContentCurator(hass, entry, api)
    _jpeg(inbox / "new.jpg")
    assert (await curator.async_process_inbox())["count"] == 1
    _jpeg(library / "synced.jpg", color=(1, 2, 3))
    assert (await curator.async_sync_library())["added"] == 1

    with closing(sqlite3.connect(tmp_path / "local.db")) as conn:
        hashes = dict(conn.execute("SELECT name, sha256 FROM local_art"))
    assert hashes == {
        "new.jpg": _digest(library / "new.jpg"),
        "synced.jpg": _digest(library / "synced.jpg"),
    }
    assert (thumbs_dir / "new.jpg").is_file()
    assert (thumbs_dir / "synced.jpg").is_file()
