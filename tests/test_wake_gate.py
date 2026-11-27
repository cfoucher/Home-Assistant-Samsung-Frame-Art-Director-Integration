"""Tests for the REST wake gate that precedes the first websocket.

A Frame that is still booting accepts TCP but stalls the authenticated
handshake and then asks for approval. The client must wait until the TV's
REST endpoint reports PowerState "on" twice before opening any websocket.
"""

from unittest.mock import AsyncMock

import pytest

from custom_components.samsung_frame_art_director.api import (
    DeviceUnavailableError,
    SamsungFrameClient,
)


@pytest.fixture
def client(hass):
    """conftest.py has no client fixture; build it like test_connection_lifecycle.py."""
    return SamsungFrameClient(hass, "frame.local", token="SAVED", port=8002)


async def test_wait_requires_two_ready_probes(client, monkeypatch):
    monkeypatch.setattr(
        "custom_components.samsung_frame_art_director.api.WAKE_SETTLE_SECONDS", 0
    )
    monkeypatch.setattr(
        "custom_components.samsung_frame_art_director.api.WAKE_POLL_SECONDS", 0
    )
    sequence = [True, False, True, True]

    async def fake_ready(port):
        return sequence.pop(0)

    monkeypatch.setattr(client, "_async_rest_ready", fake_ready)
    await client._async_wait_for_awake_tv(8002)
    assert sequence == []


async def test_wait_raises_after_deadline(client, monkeypatch):
    monkeypatch.setattr(client, "_async_rest_ready", AsyncMock(return_value=False))
    monkeypatch.setattr("custom_components.samsung_frame_art_director.api.WAKE_WAIT_SECONDS", 0)
    with pytest.raises(DeviceUnavailableError):
        await client._async_wait_for_awake_tv(8002)
