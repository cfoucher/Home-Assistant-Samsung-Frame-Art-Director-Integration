"""2.1.0: the Art Mode switch follows the media player's poll."""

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
def options():
    return {}


@pytest.fixture
async def art(hass, options):
    client = MagicMock(name="tv")
    client.host = "frame.local"
    client.tv_ready = True
    client.add_connection_listener = MagicMock(return_value=lambda: None)
    client.async_set_artmode = AsyncMock()
    client.async_get_state = AsyncMock(return_value={"status": "off", "content_id": None})
    entry = MockConfigEntry(domain=DOMAIN, data={"host": "frame.local"}, options=options, title="Living")
    entry.add_to_hass(hass)
    entry.runtime_data = SamsungFrameRuntimeData(client=client, frame=None)
    entry.runtime_data.kick_tv_connect = MagicMock(name="kick")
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


async def test_the_optimistic_state_holds_until_the_poll_agrees_or_10_s(art):
    entity, _client, coordinator = art
    coordinator.async_set_updated_data({"status": "off", "content_id": None})
    clock = [1000.0]
    with (
        patch.object(switch, "monotonic", lambda: clock[0]),
        patch.object(coordinator, "async_request_refresh", AsyncMock()),
    ):
        await entity.async_turn_on()
        # A poll that still says off (the TV is slow) does not flip it back.
        clock[0] += 3
        coordinator.async_set_updated_data({"status": "off", "content_id": None})
        assert entity.is_on is True
        # The poll agrees: the poll owns the state again.
        coordinator.async_set_updated_data({"status": "on", "content_id": None})
        coordinator.async_set_updated_data({"status": "off", "content_id": None})
        assert entity.is_on is False
        # Never agreeing: after 10 s the poll wins.
        await entity.async_turn_on()
        clock[0] += 11
        coordinator.async_set_updated_data({"status": "off", "content_id": None})
        assert entity.is_on is False


async def test_unavailable_while_the_tv_is_unreachable(art):
    entity, client, coordinator = art
    coordinator.async_set_updated_data({"status": "on", "content_id": None})
    assert entity.available is True
    client.tv_ready = False
    assert entity.available is False
    with pytest.raises(TvAsleepError, match=TV_ASLEEP_MESSAGE):
        await entity.async_turn_on()
    client.async_set_artmode.assert_not_awaited()


WOL = {"use_wol_before_on": True, "mac_address": "aa:bb:cc:dd:ee:ff"}


@pytest.mark.parametrize("options", [WOL, {"use_power_key_on_off": True}])
async def test_a_wake_path_keeps_the_switch_available_while_asleep(art, options):
    entity, client, _coordinator = art
    client.tv_ready = False
    assert entity.available is True


@pytest.mark.parametrize("options", [WOL])
async def test_turn_on_while_asleep_runs_the_wake_path_and_kicks(hass, art, options):
    entity, client, _coordinator = art
    client.tv_ready = False
    apply = AsyncMock(side_effect=DeviceUnavailableError("still waking"))
    with patch("custom_components.samsung_frame_art_director.async_apply_artmode", apply):
        await entity.async_turn_on()  # Wake-on-LAN sent: no error for a TV still waking
    apply.assert_awaited_once()
    assert apply.await_args.args[1:] == (WOL, client, True)
    entity._entry.runtime_data.kick_tv_connect.assert_called_once()
    assert entity.is_on is not True, "not on until the TV says so"


@pytest.mark.parametrize("options", [{"use_power_key_on_off": True}])
async def test_power_key_only_reports_a_tv_that_did_not_answer(art, options):
    entity, client, _coordinator = art
    client.tv_ready = False
    apply = AsyncMock(side_effect=DeviceUnavailableError("no socket"))
    with (
        patch("custom_components.samsung_frame_art_director.async_apply_artmode", apply),
        pytest.raises(TvAsleepError),
    ):
        await entity.async_turn_on()
    apply.assert_awaited_once()
    entity._entry.runtime_data.kick_tv_connect.assert_called_once()


@pytest.mark.parametrize("options", [WOL])
async def test_turn_off_while_asleep_is_still_the_asleep_error(art, options):
    entity, client, _coordinator = art
    client.tv_ready = False
    with pytest.raises(TvAsleepError):
        await entity.async_turn_off()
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
