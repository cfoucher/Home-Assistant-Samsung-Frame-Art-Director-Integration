"""Thumbnails and content hashes kept by the library primary.

Each library image gets a 420 px JPEG thumbnail under the thumbs directory,
named like the image itself, and its sha256 in ``local_art.sha256`` so clients
can verify their downloads. New imports are indexed as they arrive; a one-time
background pass (``async_backfill``) catches up existing rows. That pass keeps
no progress file: the database and the thumbnail files are its state, so a
restart simply resumes with what is still missing.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import sqlite3
import threading
from contextlib import closing
from pathlib import Path
from typing import Any

from homeassistant.core import HomeAssistant

from .const import DOMAIN
from .library_db import library_schema
from .roles import LIBRARY_RUNTIME_KEY

_LOGGER = logging.getLogger(__name__)

THUMB_EDGE = 420
THUMB_QUALITY = 80
# Part of the thumbnail ETag. Bump it whenever the edge or quality change so
# clients drop thumbnails rendered with the old settings.
THUMB_VERSION = 1

BACKFILL_CONCURRENCY = 2
_PROGRESS_EVERY = 100
_CHUNK = 1024 * 1024


def thumb_etag(sha256: str) -> str:
    """The thumbnail's ETag value (unquoted); distinct from the image's."""
    return f"{sha256}-t{THUMB_VERSION}"


def file_sha256(path: Path) -> str:
    """Blocking: the file's sha256, read in 1 MiB chunks."""
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        while chunk := handle.read(_CHUNK):
            digest.update(chunk)
    return digest.hexdigest()


def render_thumb(
    src: Path, dest: Path, edge: int = THUMB_EDGE, quality: int = THUMB_QUALITY
) -> bool:
    """Blocking: write a JPEG thumbnail of ``src`` to ``dest``; False on failure.

    The file appears under its final name only when complete.
    """
    from PIL import Image, ImageOps

    # Per thread: the view and the backfill may render the same name at once.
    tmp = Path(dest).with_name(
        f"{Path(dest).name}.{os.getpid()}.{threading.get_ident()}.part"
    )
    try:
        with Image.open(src) as opened:
            image = ImageOps.exif_transpose(opened)
            image = image.convert("RGB")
            image.thumbnail((edge, edge), Image.LANCZOS)
            Path(dest).parent.mkdir(parents=True, exist_ok=True)
            image.save(tmp, "JPEG", quality=quality, optimize=True)
        os.replace(tmp, dest)
        return True
    except Exception as err:  # noqa: BLE001 - a bad image must never raise
        _LOGGER.debug("Thumbnail: cannot render %s: %s", src, err)
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        return False


def ensure_thumb(library_dir: Path, thumbs_dir: Path, name: str) -> Path | None:
    """Blocking: the thumbnail for ``name``, rendered if missing.

    Returns None when the name is not a plain file name or the source image
    is missing or unreadable.
    """
    if not name or name != os.path.basename(name) or name in (".", ".."):
        return None
    dest = Path(thumbs_dir) / name
    if dest.is_file():
        return dest
    src = Path(library_dir) / name
    if not src.is_file():
        _LOGGER.debug("Thumbnail: source missing for %s", name)
        return None
    if not render_thumb(src, dest):
        # Another thread may have finished the same thumbnail meanwhile.
        return dest if dest.is_file() else None
    return dest


def store_sha256(
    db_path: str, name: str, sha256: str, file_path: str | None = None
) -> None:
    """Blocking: record ``sha256`` on the row named ``name``.

    With ``file_path`` the row must also have that path, so a fresh import
    whose name was taken by another row never writes onto that other row.
    Rows whose hash is already this value are left alone, so the revision
    trigger fires only on a real change.
    """
    sql = "WHERE name = ? AND sha256 IS NOT ?"
    params: tuple = (sha256, name, sha256)
    if file_path is not None:
        sql += " AND file_path = ?"
        params += (file_path,)
    with closing(sqlite3.connect(db_path)) as conn, conn:
        schema = '"' + library_schema(conn).replace('"', '""') + '"'
        conn.execute(f"UPDATE {schema}.local_art SET sha256 = ? {sql}", params)


def index_file(db_path: str, library_dir: str, thumbs_dir: str, name: str,
               known_sha256: str | None = None, file_path: str | None = None) -> str:
    """Blocking: hash (unless known) and thumbnail one library image.

    Raises OSError/sqlite3.Error when the image cannot be read or the hash
    cannot be stored; a thumbnail that cannot be rendered is only logged.
    """
    if not name or name != os.path.basename(name) or name in (".", ".."):
        raise ValueError(f"not a plain file name: {name!r}")
    sha256 = known_sha256
    if sha256 is None:
        sha256 = file_sha256(Path(library_dir) / name)
        store_sha256(db_path, name, sha256, file_path)
    ensure_thumb(Path(library_dir), Path(thumbs_dir), name)
    return sha256


def _primary_state(hass: HomeAssistant) -> Any | None:
    runtime = hass.data.get(DOMAIN, {}).get(LIBRARY_RUNTIME_KEY)
    primary = getattr(runtime, "primary", None)
    if primary is None:
        return None
    paths = (
        getattr(primary, "db_path", None),
        getattr(primary, "thumbs_dir", None),
    )
    if not all(isinstance(path, str) for path in paths):
        return None
    return primary


async def async_index_new_file(hass: HomeAssistant, file_path: str) -> None:
    """Hash and thumbnail a file just added to the library (primary only).

    Never raises: anything missed here is picked up by the image view or the
    next backfill.
    """
    primary = _primary_state(hass)
    if primary is None:
        return
    path = Path(file_path)
    try:
        await hass.async_add_executor_job(
            index_file,
            primary.db_path,
            str(path.parent),
            primary.thumbs_dir,
            path.name,
            None,
            file_path,
        )
    except Exception as err:  # noqa: BLE001
        _LOGGER.warning("Thumbnail: cannot index %s: %s", path.name, err)


def _pending_rows(db_path: str, thumbs_dir: str) -> list[tuple[str, str | None]]:
    """Blocking: (name, sha256) of rows lacking a hash or a thumbnail."""
    with closing(sqlite3.connect(db_path)) as conn:
        schema = '"' + library_schema(conn).replace('"', '""') + '"'
        rows = conn.execute(
            f"SELECT name, sha256 FROM {schema}.local_art "
            "WHERE name IS NOT NULL ORDER BY name"
        ).fetchall()
    try:
        # One listing instead of a stat per row over the network mount.
        have = set(os.listdir(thumbs_dir))
    except OSError:
        have = set()
    return [(name, sha) for name, sha in rows if sha is None or name not in have]


async def async_backfill(hass: HomeAssistant, primary: Any) -> None:
    """One pass over rows without a hash or thumbnail.

    At most ``BACKFILL_CONCURRENCY`` executor jobs run at once. A failing row
    is logged and skipped; cancelling stops the pass at once (jobs already in
    the executor finish on their own).
    """
    try:
        pending = await hass.async_add_executor_job(
            _pending_rows, primary.db_path, primary.thumbs_dir
        )
    except (OSError, sqlite3.Error) as err:
        _LOGGER.warning("Thumbnail backfill: cannot read the library: %s", err)
        return
    total = len(pending)
    if not total:
        return
    _LOGGER.info("Thumbnail backfill: %d images need a hash or thumbnail", total)

    semaphore = asyncio.Semaphore(BACKFILL_CONCURRENCY)
    done = 0
    failed = 0

    async def _one(name: str, sha256: str | None) -> None:
        nonlocal done, failed
        try:
            await hass.async_add_executor_job(
                index_file,
                primary.db_path,
                primary.library_dir,
                primary.thumbs_dir,
                name,
                sha256,
            )
        except Exception as err:  # noqa: BLE001 - one bad row must not stop the pass
            failed += 1
            _LOGGER.warning("Thumbnail backfill: %s failed: %s", name, err)
        finally:
            semaphore.release()
        done += 1
        if done % _PROGRESS_EVERY == 0:
            _LOGGER.info("Thumbnail backfill: %d/%d done", done, total)

    tasks: set[asyncio.Task] = set()
    try:
        for name, sha256 in pending:
            await semaphore.acquire()
            task = asyncio.create_task(_one(name, sha256))
            tasks.add(task)
            task.add_done_callback(tasks.discard)
        if tasks:
            await asyncio.gather(*tasks)
    except asyncio.CancelledError:
        for task in list(tasks):
            task.cancel()
        raise
    _LOGGER.info(
        "Thumbnail backfill: finished, %d done, %d failed", total - failed, failed
    )
