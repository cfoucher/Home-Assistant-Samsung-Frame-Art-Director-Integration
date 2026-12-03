"""2.0.4: the smart-crop back-fill finds a subject box for existing images."""

from __future__ import annotations

import io
import sqlite3
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from PIL import Image

from custom_components.samsung_frame_art_director import library_db
from custom_components.samsung_frame_art_director.focus_backfill import (
    FocusBackfill,
    FocusStatus,
    needs_focus,
)

FOCUS = {"box": [0.3, 0.0, 0.7, 0.7], "source": "ai", "subject": "s", "model": "g", "at": "t"}


def _jpeg(width, height) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (width, height), (90, 90, 90)).save(buffer, "JPEG")
    return buffer.getvalue()


@pytest.fixture
def library(hass, tmp_path):
    """A primary DB under /config (an allowed root) with images of several shapes."""
    folder = tmp_path / "lib"
    folder.mkdir()
    db = tmp_path / "art_library.db"
    rows = [
        ("wide16x9.jpg", 1920, 1080, "2026-01-01"),
        ("old-narrow.jpg", 300, 216, "2026-01-02"),
        ("manual.jpg", 300, 216, "2026-01-03"),
        ("new-narrow.jpg", 350, 216, "2026-01-04"),
        ("unknown-size.jpg", None, None, "2026-01-05"),
    ]
    with closing(sqlite3.connect(db)) as conn, conn:
        library_db.ensure_library_schema(conn)
        for name, width, height, processed in rows:
            path = folder / name
            path.write_bytes(_jpeg(width or 40, height or 30))
            conn.execute(
                "INSERT INTO local_art (file_path, width, height, processed_at) VALUES (?, ?, ?, ?)",
                (str(path), width, height, processed),
            )
        library_db.set_focus(conn, "manual.jpg", {"crop": [0, 0.1, 1, 0.9], "source": "manual"})
    with patch.object(hass.config, "path", side_effect=lambda *parts: str(tmp_path.joinpath(*parts))):
        yield str(db)


def _focus(db, name):
    with closing(sqlite3.connect(db)) as conn:
        return library_db.get_focus(conn, name)


class _Analyzer:
    supports_focus = True
    max_image_bytes = 20 * 1024 * 1024
    max_image_pixels = 40_000_000
    max_image_dimension = 16_384

    def __init__(self, answers=None):
        self.answers = list(answers or [])
        self.calls = 0

    async def analyze_focus(self, data, *, api_key):
        self.calls += 1
        if self.answers:
            answer = self.answers.pop(0)
            if answer is not None:
                return answer
        return {"focus": FOCUS}


class _Sleeps:
    """Records each requested delay; stops the job after ``limit`` sleeps."""

    def __init__(self, limit):
        self.delays = []
        self.limit = limit

    async def __call__(self, seconds):
        self.delays.append(seconds)
        if len(self.delays) >= self.limit:
            raise _Stop


class _Stop(Exception):
    pass


async def _run(hass, db, analyzer, limit, statuses=None):
    sleeps = _Sleeps(limit)
    job = FocusBackfill(
        hass,
        db,
        lambda: (analyzer, "key", None),
        sleep=sleeps,
        on_status=(statuses.append if statuses is not None else None),
    )
    with pytest.raises(_Stop):
        await job.run()
    return job, sleeps


def test_needs_focus_skips_16_9_and_unknown_sizes():
    assert needs_focus(3000, 2160) is True
    assert needs_focus(3840, 2160) is False
    assert needs_focus(3820, 2160) is False  # within 1%
    assert needs_focus(None, 2160) is False
    assert needs_focus(0, 0) is False


async def test_backfill_fills_non_16_9_rows_oldest_first_and_skips_the_rest(hass, library):
    analyzer = _Analyzer()
    statuses: list[FocusStatus] = []
    job, sleeps = await _run(hass, library, analyzer, limit=3, statuses=statuses)
    assert _focus(library, "old-narrow.jpg") == FOCUS
    assert _focus(library, "new-narrow.jpg") == FOCUS
    assert _focus(library, "wide16x9.jpg") is None
    assert _focus(library, "unknown-size.jpg") is None
    assert _focus(library, "manual.jpg")["source"] == "manual"
    assert analyzer.calls == 2
    # Gentle: 2 s between requests, then idle once nothing is left.
    assert sleeps.delays[:2] == [2.0, 2.0]
    assert sleeps.delays[2] == job.idle_seconds
    assert statuses[-1].pending == 0 and statuses[-1].done == 3  # 2 AI + 1 manual
    assert statuses[-1].state == "done"


async def test_backfill_backs_off_on_provider_errors_and_resumes(hass, library):
    error = {"error": "AI provider request failed (HTTP 429)", "category": "rate_limited", "batch_fatal": True}
    analyzer = _Analyzer([error, error, None])
    statuses: list[FocusStatus] = []
    _job, sleeps = await _run(hass, library, analyzer, limit=3, statuses=statuses)
    assert sleeps.delays[:2] == [30.0, 60.0]
    assert any(status.last_error and "429" in status.last_error for status in statuses)
    assert _focus(library, "old-narrow.jpg") == FOCUS
    assert statuses[-1].last_error is None


async def test_backfill_skips_a_row_without_a_usable_box(hass, library):
    analyzer = _Analyzer([{"error": "AI provider returned no usable focus box"}])
    _job, sleeps = await _run(hass, library, analyzer, limit=2)
    # The oldest row is skipped for this run; the next one is filled.
    assert _focus(library, "old-narrow.jpg") is None
    assert _focus(library, "new-narrow.jpg") == FOCUS
    assert sleeps.delays[0] == 2.0


async def test_restart_resumes_from_rows_without_focus(hass, library):
    analyzer = _Analyzer()
    await _run(hass, library, analyzer, limit=1)  # one row, then stopped
    assert _focus(library, "old-narrow.jpg") == FOCUS
    assert _focus(library, "new-narrow.jpg") is None
    second = _Analyzer()
    await _run(hass, library, second, limit=1)
    assert second.calls == 1
    assert _focus(library, "new-narrow.jpg") == FOCUS


async def test_no_focus_capable_provider_does_not_run(hass, library):
    for factory in (
        lambda: (None, "", None),  # AI provider: none
        lambda: (None, "", "No Google Gemini API key configured."),
        lambda: (SimpleNamespace(supports_focus=False), "k", None),
    ):
        statuses: list[FocusStatus] = []
        job = FocusBackfill(hass, library, factory, sleep=MagicMock(), on_status=statuses.append)
        await job.run()  # returns at once
        assert statuses[-1].state == "disabled"
    assert _focus(library, "old-narrow.jpg") is None


async def test_status_counts_on_start(hass, library):
    statuses: list[FocusStatus] = []
    job = FocusBackfill(hass, library, lambda: (None, "", None), sleep=MagicMock(), on_status=statuses.append)
    await job.run()
    assert (statuses[-1].pending, statuses[-1].done) == (2, 1)
