"""A timed-out TV worker cannot hold the Art lock forever (2.0.2).

Live: a preview ``get_thumbnail`` blocked inside the SDK past every per-read
deadline, and ``_async_run_blocking_contained`` waited for it while holding
``_art_lock``, so every later TV call (status poll, brightness, tick) hung.
"""

from __future__ import annotations

import asyncio
import socket
import sys
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.samsung_frame_art_director import api as api_module
from custom_components.samsung_frame_art_director import async_unload_entry, button
from custom_components.samsung_frame_art_director.api import SamsungFrameClient
from custom_components.samsung_frame_art_director.const import DOMAIN
from custom_components.samsung_frame_art_director.runtime import SamsungFrameRuntimeData


class _BlockingConnection:
    """A websocket stand-in whose ``sock`` is a real, silent socket."""

    def __init__(self, sock):
        self.sock = sock

    def close(self):
        try:
            self.sock.close()
        except OSError:
            pass


def _fake_sdk(state):
    """samsungtvws stand-in: get_thumbnail blocks in recv until the socket is shut."""

    class FakeArt:
        def __init__(self):
            self.ours, self.theirs = socket.socketpair()
            state["pairs"].append((self.ours, self.theirs))
            self.connection = _BlockingConnection(self.ours)

        def get_current(self):
            return {"content_id": "MY_F0049"}

        def get_thumbnail(self, content_id):
            state["thumbnail_started"].set()
            # No timeout and no SDK hook: only closing the socket ends this.
            data = self.connection.sock.recv(1)
            state["thumbnail_ended"] = data
            return data or None

        def set_brightness(self, value):
            state["brightness"].append(value)
            return True

        def close(self):
            self.connection.close()

    class FakeTV:
        token = None

        def __init__(self, *_args, **_kwargs):
            self._art = FakeArt()

        def art(self):
            return self._art

        def close(self):
            return None

    return SimpleNamespace(SamsungTVWS=FakeTV)


async def _art_call(client, fn, timeout=None, name="art stuck"):
    """Like ``_async_art``: one contained TV call under the Art lock; None on failure."""
    async with client._art_lock:
        try:
            return await client._async_run_blocking_contained(
                fn, timeout or api_module.ART_OPERATION_TIMEOUT_SECONDS, name=name
            )
        except Exception:  # noqa: BLE001
            return None


def _cleanup(state):
    for ours, theirs in state["pairs"]:
        for sock in (ours, theirs):
            try:
                sock.close()
            except OSError:
                pass


async def test_hung_thumbnail_is_aborted_and_releases_the_art_lock(hass):
    state = {"pairs": [], "thumbnail_started": threading.Event(), "brightness": []}
    client = SamsungFrameClient(hass, "frame.local")
    try:
        with (
            patch.dict(sys.modules, {"samsungtvws": _fake_sdk(state)}),
            patch.object(api_module, "ART_OPERATION_TIMEOUT_SECONDS", 0.3),
        ):
            preview = await asyncio.wait_for(client.async_get_current_art(), timeout=5)
            assert preview["content_id"] == "MY_F0049"
            assert preview["image"] is None
            assert state["thumbnail_started"].is_set()
            # The abort shut the socket, so the blocked recv returned.
            assert state["thumbnail_ended"] == b""
            assert not client._art_lock.locked()

            await asyncio.wait_for(client.async_set_brightness(4), timeout=5)
            assert state["brightness"] == ["4"]
    finally:
        _cleanup(state)


async def test_unabortable_worker_releases_the_lock_after_a_bounded_drain(hass, caplog):
    """A worker that ignores the abort still cannot hold the lock forever."""
    release = threading.Event()
    client = SamsungFrameClient(hass, "frame.local")

    def stuck():
        release.wait(timeout=10)
        return "late"

    try:
        with patch.object(api_module, "ABORT_DRAIN_SECONDS", 0.2):
            async with client._art_lock:
                try:
                    await asyncio.wait_for(
                        client._async_run_blocking_contained(stuck, 0.1), timeout=5
                    )
                except TimeoutError:
                    pass
                else:
                    raise AssertionError("the operation must time out")
        assert not client._art_lock.locked()
        assert "did not stop" in caplog.text
    finally:
        release.set()


async def test_finished_worker_is_still_drained_before_the_lock_is_released(hass):
    """A slow worker that ends after the abort keeps the no-overlap guarantee."""
    events = []
    client = SamsungFrameClient(hass, "frame.local")

    def slow():
        events.append("start")
        threading.Event().wait(0.3)
        events.append("end")

    async with client._art_lock:
        try:
            await client._async_run_blocking_contained(slow, 0.05)
        except TimeoutError:
            events.append("timeout-raised")
    assert events == ["start", "end", "timeout-raised"]


async def test_cap_fires_then_the_next_operation_succeeds(hass, caplog):
    """A worker past timeout + drain is abandoned; the lock is free; its late result is discarded."""
    release = threading.Event()
    client = SamsungFrameClient(hass, "frame.local")
    results = []

    def stuck():
        release.wait(timeout=10)
        results.append("late")
        return "late"

    try:
        with (
            patch.object(api_module, "ABORT_DRAIN_SECONDS", 0.2),
            patch.object(api_module, "ART_OPERATION_TIMEOUT_SECONDS", 0.1),
        ):
            first = await asyncio.wait_for(_art_call(client, stuck), timeout=5)
            assert first is None  # _async_art turns the timeout into None
            assert not client._art_lock.locked()
            assert "art stuck" in caplog.text and "did not stop" in caplog.text
            second = await asyncio.wait_for(_art_call(client, lambda: "fresh"), timeout=5)
            assert second == "fresh"
    finally:
        release.set()


async def test_reset_button_unblocks_a_stuck_operation(hass):
    """Reset TV connection frees a stuck holder at once, without a reload."""

    release = threading.Event()
    client = SamsungFrameClient(hass, "frame.local")
    entry = MockConfigEntry(domain=DOMAIN, data={"host": "frame.local"}, title="Living Room Frame")
    entry.add_to_hass(hass)
    entry.runtime_data = SamsungFrameRuntimeData(client=client, frame=None)
    add = MagicMock()
    await button.async_setup_entry(hass, entry, add)
    entities = [e for call in add.call_args_list for e in call.args[0]]
    reset = next(e for e in entities if e.unique_id == f"{entry.entry_id}_reset_tv_connection")
    assert reset.name == "Reset TV connection"
    assert reset.entity_category == "config"

    def stuck():
        release.wait(timeout=10)

    try:
        # Long timeout and drain: only the reset can end this quickly.
        stuck_op = asyncio.create_task(_art_call(client, stuck, timeout=60))
        await asyncio.sleep(0.1)
        assert client._art_lock.locked()
        waiting = asyncio.create_task(_art_call(client, lambda: "after"))
        await asyncio.sleep(0.05)
        assert not waiting.done()

        await asyncio.wait_for(reset.async_press(), timeout=5)

        assert await asyncio.wait_for(stuck_op, timeout=5) is None
        assert await asyncio.wait_for(waiting, timeout=5) == "after"
        assert not client._art_lock.locked()
    finally:
        release.set()


async def test_force_release_skips_the_old_holders_release(hass):
    """A holder freed by recovery cannot later free the next holder's lock."""
    client = SamsungFrameClient(hass, "frame.local")
    lock = client._art_lock
    entered = asyncio.Event()
    leave = asyncio.Event()

    async def old_holder():
        async with lock:
            entered.set()
            await leave.wait()

    old = asyncio.create_task(old_holder())
    await entered.wait()
    assert lock.force_release() is True
    await lock.acquire()  # the next holder
    leave.set()
    await old  # its release is skipped
    assert lock.locked()
    lock.release()
    assert not lock.locked()


async def test_unload_with_a_stuck_worker_finishes_in_bounded_time(hass):

    release = threading.Event()
    client = SamsungFrameClient(hass, "frame.local")
    entry = MockConfigEntry(domain=DOMAIN, data={"host": "frame.local"})
    entry.add_to_hass(hass)
    entry.runtime_data = SamsungFrameRuntimeData(client=client, frame=None)

    def stuck():
        release.wait(timeout=10)

    try:
        stuck_op = asyncio.create_task(_art_call(client, stuck, timeout=60))
        await asyncio.sleep(0.1)
        with patch.object(
            hass.config_entries, "async_unload_platforms", AsyncMock(return_value=True)
        ):
            started = asyncio.get_running_loop().time()
            assert await asyncio.wait_for(async_unload_entry(hass, entry), timeout=5)
            assert asyncio.get_running_loop().time() - started < 3
        assert await asyncio.wait_for(stuck_op, timeout=5) is None
        # The unloaded client refuses new TV work instead of queueing it.
        assert await _art_call(client, lambda: "x") is None
    finally:
        release.set()
