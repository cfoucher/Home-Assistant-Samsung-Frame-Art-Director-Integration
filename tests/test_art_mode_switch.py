"""2.0.5: the Art Mode switch follows the media player's poll."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.exceptions import HomeAssistantError
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.samsung_frame_art_director import switch
from custom_components.samsung_frame_art_director.api import (
    TV_ASLEEP_MESSAGE,
    DeviceUnavailableError,
    TvAsleepError,
)
from custom_components.samsung_frame_art_director.const import DOMAIN
from custom_components.samsung_frame_art_director.media_player import ensure_art_coordinator
from custom_components.samsung_frame_art_director.runtime import SamsungFrameRuntimeData


@pytest.fixture
async def art(hass):
    client = MagicMock(name="tv")
    client.host = "frame.local"
    client.tv_ready = True
    client.add_connection_listener = MagicMock(return_value=lambda: None)
    client.async_set_artmode = AsyncMock()
    client.async_get_state = AsyncMock(return_value={"status": "off", "content_id": None})
    entry = MockConfigEntry(domain=DOMAIN, data={"host": "frame.local"}, options={}, title="Living")
    entry.add_to_hass(hass)
    entry.runtime_data = SamsungFrameRuntimeData(client=client, frame=None)
    add = MagicMock()
    await switch.async_setup_entry(hass, entry, add)
    entities = [e for call in add.call_args_list for e in call.args[0]]
    found = [e for e in entities if e.unique_id == f"{entry.entry_id}_art_mode"]
    assert len(found) == 1, [e.unique_id for e in entities]
    entity = found[0]
    entity.hass = hass
    entity.entity_id = "switch.living_art_mode"
    coordinator = entry.runtime_data.coordinator
    assert coordinator is ensure_art_coordinator(hass, entry), "one shared coordinator"
    await entity.async_added_to_hass()
    yield entity, client, coordinator
    await coordinator.async_shutdown()


async def test_identity(art):
    entity, _client, _coordinator = art
    assert entity.name == "Art Mode"
    assert entity.icon == "mdi:image-frame"


async def test_state_follows_the_coordinator(art):
    entity, _client, coordinator = art
    assert entity.is_on is None, "nothing polled yet"
    coordinator.async_set_updated_data({"status": "on", "content_id": "MY_A"})
    assert entity.is_on is True
    coordinator.async_set_updated_data({"status": "off", "content_id": None})
    assert entity.is_on is False
    coordinator.async_set_updated_data({"status": None, "content_id": None})
    assert entity.is_on is None


async def test_turn_on_and_off_call_set_artmode_optimistically_then_refresh(art):
    entity, client, coordinator = art
    coordinator.async_set_updated_data({"status": "off", "content_id": None})
    with patch.object(coordinator, "async_request_refresh", AsyncMock()) as refresh:
        await entity.async_turn_on()
        client.async_set_artmode.assert_awaited_once_with(True)
        assert entity.is_on is True, "optimistic"
        refresh.assert_awaited_once()
        await entity.async_turn_off()
        client.async_set_artmode.assert_awaited_with(False)
        assert entity.is_on is False
    # The next poll wins over the optimistic value.
    coordinator.async_set_updated_data({"status": "on", "content_id": None})
    assert entity.is_on is True


async def test_unavailable_while_the_tv_is_unreachable(art):
    entity, client, coordinator = art
    coordinator.async_set_updated_data({"status": "on", "content_id": None})
    assert entity.available is True
    client.tv_ready = False
    assert entity.available is False
    with pytest.raises(TvAsleepError, match=TV_ASLEEP_MESSAGE):
        await entity.async_turn_on()
    client.async_set_artmode.assert_not_awaited()


@pytest.mark.parametrize(
    ("error", "message"),
    [
        (DeviceUnavailableError("no answer"), TV_ASLEEP_MESSAGE),
        (TimeoutError(), TV_ASLEEP_MESSAGE),
        (RuntimeError("boom"), "Could not turn Art Mode on: boom"),
    ],
)
async def test_errors_raise_a_clear_message(art, error, message):
    entity, client, coordinator = art
    coordinator.async_set_updated_data({"status": "off", "content_id": None})
    client.async_set_artmode.side_effect = error
    with pytest.raises(HomeAssistantError, match=message):
        await entity.async_turn_on()
    assert entity.is_on is False, "no optimistic state after a failure"
