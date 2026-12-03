"""Smart-crop back-fill: a subject box for library images tagged before 2.0.4.

Runs on the library primary only (clients receive ``focus`` through the
share API). It works through ``local_art`` rows that have no ``focus`` and are
not 16:9 (those never need one), oldest first, one request at a time with a
pause in between. Provider errors back off exponentially; a row the AI gives
no usable box for is skipped until the next start. There is no other state:
"rows without focus" is the queue, so a restart simply resumes.
"""

from __future__ import annotations

import asyncio
import logging
import sqlite3
from collections.abc import Awaitable, Callable
from contextlib import closing
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from homeassistant.core import HomeAssistant

from . import library_db
from .crop import RATIO_TOLERANCE, TARGET_RATIO

_LOGGER = logging.getLogger(__name__)

SIGNAL_FOCUS_STATUS = "samsung_frame_art_director_focus_status"
REQUEST_INTERVAL = 2.0
BACKOFF_START = 30.0
BACKOFF_MAX = 3600.0
IDLE_SECONDS = 3600.0


@dataclass(frozen=True)
class FocusStatus:
    """Progress for the diagnostic sensor."""

    state: str = "idle"  # idle | running | done | backoff | disabled
    pending: int = 0
    done: int = 0
    last_error: str | None = None


def needs_focus(width: Any, height: Any) -> bool:
    """True for a known size that is not 16:9 (within 1%)."""
    if not isinstance(width, int) or not isinstance(height, int) or width <= 0 or height <= 0:
        return False
    return abs((width / height) / TARGET_RATIO - 1) > RATIO_TOLERANCE


def _scan(db_path: str, skip: set[str]) -> tuple[tuple[str, str] | None, int, int]:
    """Blocking: (next (name, file_path) or None, pending, done)."""
    with closing(sqlite3.connect(db_path)) as conn:
        rows = conn.execute(
            "SELECT name, file_path, width, height, focus FROM local_art "
            "WHERE name IS NOT NULL ORDER BY processed_at, rowid"
        ).fetchall()
    pending = done = 0
    first: tuple[str, str] | None = None
    for name, file_path, width, height, focus in rows:
        if not needs_focus(width, height):
            continue
        if focus:
            done += 1
            continue
        pending += 1
        if first is None and name not in skip:
            first = (name, file_path)
    return first, pending, done


def _store(db_path: str, name: str, focus: dict) -> bool:
    with closing(sqlite3.connect(db_path)) as conn, conn:
        return library_db.set_ai_focus(conn, name, focus)


class FocusBackfill:
    """The background job; ``run`` until cancelled (unload cancels it)."""

    idle_seconds = IDLE_SECONDS

    def __init__(
        self,
        hass: HomeAssistant,
        db_path: str,
        analyzer_factory: Callable[[], tuple[Any, str, str | None]],
        *,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        on_status: Callable[[FocusStatus], None] | None = None,
    ) -> None:
        self.hass = hass
        self.db_path = db_path
        self._analyzer_factory = analyzer_factory
        self._sleep = sleep
        self._on_status = on_status
        self.status = FocusStatus()

    def _publish(self, **changes: Any) -> None:
        self.status = replace(self.status, **changes)
        if self._on_status is not None:
            self._on_status(self.status)

    async def _read(self, file_path: str, analyzer) -> bytes:
        from .curator import _analyzer_limits, _read_and_validate_ai_image

        image = await self.hass.async_add_executor_job(
            _read_and_validate_ai_image, self.hass, Path(file_path), *_analyzer_limits(analyzer)
        )
        return image.data

    async def run(self) -> None:
        skip: set[str] = set()
        backoff = 0.0
        while True:
            row, pending, done = await self.hass.async_add_executor_job(
                _scan, self.db_path, skip
            )
            analyzer, api_key, error = self._analyzer_factory()
            if analyzer is None or not getattr(analyzer, "supports_focus", False):
                self._publish(state="disabled", pending=pending, done=done, last_error=error)
                return
            if row is None:
                self._publish(state="done", pending=pending, done=done)
                await self._sleep(self.idle_seconds)
                skip.clear()
                continue
            self._publish(state="running", pending=pending, done=done)
            name, file_path = row
            try:
                data = await self._read(file_path, analyzer)
            except Exception as err:  # noqa: BLE001 - an unreadable file is skipped
                _LOGGER.debug("Smart crop: cannot read %s: %s", name, err)
                skip.add(name)
                continue
            result = await analyzer.analyze_focus(data, api_key=api_key)
            focus = result.get("focus") if isinstance(result, dict) else None
            if focus is None:
                message = str(result.get("error", "no focus")) if isinstance(result, dict) else "no focus"
                if isinstance(result, dict) and result.get("category"):
                    # The provider failed (rate limit, outage, key): back off.
                    backoff = min(backoff * 2 if backoff else BACKOFF_START, BACKOFF_MAX)
                    _LOGGER.info("Smart crop: %s; retrying in %.0f s", message, backoff)
                    self._publish(state="backoff", last_error=message)
                    await self._sleep(backoff)
                    continue
                # No usable box for this image: skip it until the next start.
                skip.add(name)
                await self._sleep(REQUEST_INTERVAL)
                continue
            backoff = 0.0
            if await self.hass.async_add_executor_job(_store, self.db_path, name, focus):
                done += 1
                pending = max(0, pending - 1)
            self._publish(state="running", pending=pending, done=done, last_error=None)
            await self._sleep(REQUEST_INTERVAL)
