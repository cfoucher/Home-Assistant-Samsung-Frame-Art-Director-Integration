"""Button platform: Next, Previous, Shuffle and Trim TV now."""

from __future__ import annotations

from collections.abc import Awaitable, Callable

from homeassistant.components.button import ButtonEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .frame_runtime import FrameRuntime
from .runtime import SamsungFrameConfigEntry, frame_device_info

# (unique ID suffix, name, icon, FrameRuntime method)
_BUTTONS = (
    ("next", "Next", "mdi:skip-next", "next"),
    ("previous", "Previous", "mdi:skip-previous", "previous"),
    ("shuffle", "Shuffle", "mdi:shuffle-variant", "shuffle"),
    ("trim_tv", "Trim TV Now", "mdi:content-cut", "trim_tv"),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: SamsungFrameConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the playlist buttons."""
    frame = entry.runtime_data.frame
    if frame is None:
        return
    async_add_entities(
        FramePlaylistButton(entry, frame, suffix, name, icon, method)
        for suffix, name, icon, method in _BUTTONS
    )


class FramePlaylistButton(ButtonEntity):
    """One playlist action on the frame runtime."""

    _attr_has_entity_name = True

    def __init__(
        self,
        entry: SamsungFrameConfigEntry,
        frame: FrameRuntime,
        suffix: str,
        name: str,
        icon: str,
        method: str,
    ) -> None:
        self._frame = frame
        self._method = method
        self._attr_unique_id = f"{entry.entry_id}_{suffix}"
        self._attr_name = name
        self._attr_icon = icon
        self._attr_device_info = frame_device_info(entry)

    async def async_press(self) -> None:
        action: Callable[[], Awaitable[None]] = getattr(self._frame, self._method)
        await action()
