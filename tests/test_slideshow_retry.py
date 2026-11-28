"""Regression tests for retrying a slideshow tick when the TV does not answer."""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

import custom_components.samsung_frame_art_director as api_init
from custom_components.samsung_frame_art_director.const import DOMAIN
from custom_components.samsung_frame_art_director.runtime import (
    SamsungFrameRuntimeData,
)


@pytest.fixture
def client():
    """A Frame client whose Art Mode status each test overrides."""
    frame_client = MagicMock()
    frame_client.host = "frame.local"
    frame_client.token = "SAVED"
    frame_client.async_disconnect = AsyncMock()
    return frame_client


@pytest.fixture
def entry(hass, client):
    """A loaded config entry whose runtime owns ``client``."""
    config_entry = MockConfigEntry(
        domain=DOMAIN,
        data={"host": "frame.local", "token": "SAVED"},
    )
    config_entry.add_to_hass(hass)
    config_entry.runtime_data = SamsungFrameRuntimeData(client=client)
    return config_entry


def _capture_call_later(monkeypatch, scheduled):
    """Replace ``async_call_later`` with a recorder; return the cancel mocks."""

    def _fake_call_later(hass, delay, callback):
        cancel = MagicMock()
        scheduled.append({"delay": delay, "callback": callback, "cancel": cancel})
        return cancel

    monkeypatch.setattr(api_init, "async_call_later", _fake_call_later)


async def test_unknown_status_schedules_one_retry(hass, entry, client, monkeypatch):
    """An unknown Art Mode read defers the tick instead of dropping the interval."""
    scheduled = []
    _capture_call_later(monkeypatch, scheduled)
    client.async_get_artmode_status = AsyncMock(return_value=None)

    await api_init._do_slideshow_rotation(hass, entry, client)

    assert scheduled == [{"delay": 300, "callback": scheduled[0]["callback"], "cancel": scheduled[0]["cancel"]}]
    assert entry.runtime_data.slideshow_retries == 1


async def test_known_off_does_not_retry(hass, entry, client, monkeypatch):
    """A definite 'off' is a good read: the tick waits for the next interval."""
    scheduled = []
    _capture_call_later(monkeypatch, scheduled)
    client.async_get_artmode_status = AsyncMock(return_value="off")

    await api_init._do_slideshow_rotation(hass, entry, client)

    assert scheduled == []
    assert entry.runtime_data.slideshow_retries == 0


async def test_retry_stops_after_three(hass, entry, client, monkeypatch):
    """Three unanswered retries stop the loop instead of retrying forever."""
    scheduled = []
    _capture_call_later(monkeypatch, scheduled)
    client.async_get_artmode_status = AsyncMock(return_value=None)
    entry.runtime_data.slideshow_retries = 3

    await api_init._do_slideshow_rotation(hass, entry, client)

    assert scheduled == []
    assert entry.runtime_data.slideshow_retries == 3


async def test_retry_after_unload_does_nothing(hass, entry, client, monkeypatch):
    """A retry landing after the entry unloaded must not raise."""
    scheduled = []
    _capture_call_later(monkeypatch, scheduled)
    client.async_get_artmode_status = AsyncMock(return_value=None)
    entry.runtime_data = None

    await api_init._do_slideshow_rotation(hass, entry, client)

    assert scheduled == []


async def test_good_read_resets_retry_counter(hass, entry, client, monkeypatch):
    """A TV that answers again clears the retry budget for the next drop."""
    scheduled = []
    _capture_call_later(monkeypatch, scheduled)
    client.async_get_artmode_status = AsyncMock(return_value="on")
    client.async_rotate_from_folder = AsyncMock(return_value=True)
    client.async_cleanup_storage = AsyncMock()
    entry.runtime_data.slideshow_retries = 2

    await api_init._do_slideshow_rotation(hass, entry, client)

    assert entry.runtime_data.slideshow_retries == 0
    assert scheduled == []


async def test_unload_cancels_a_pending_retry(hass, entry, client, monkeypatch):
    """Unloading the entry cancels a retry that has not fired yet."""
    scheduled = []
    _capture_call_later(monkeypatch, scheduled)
    client.async_get_artmode_status = AsyncMock(return_value=None)

    await api_init._do_slideshow_rotation(hass, entry, client)
    assert len(scheduled) == 1

    with patch.object(hass.config_entries, "async_unload_platforms", AsyncMock(return_value=True)):
        assert await api_init.async_unload_entry(hass, entry)

    scheduled[0]["cancel"].assert_called_once()
    assert entry.runtime_data is None


async def test_retry_firing_after_unload_does_nothing(hass, entry, client, monkeypatch):
    """A retry callback that fires after unload neither raises nor schedules work."""
    scheduled = []
    _capture_call_later(monkeypatch, scheduled)
    client.async_get_artmode_status = AsyncMock(return_value=None)

    await api_init._do_slideshow_rotation(hass, entry, client)
    callback = scheduled[0]["callback"]

    entry.runtime_data = None
    callback(None)  # must not raise

    assert scheduled == [scheduled[0]]
