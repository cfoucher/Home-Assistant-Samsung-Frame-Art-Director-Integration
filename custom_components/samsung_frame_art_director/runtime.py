"""Per-config-entry runtime state for Samsung Frame Art Director."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from homeassistant.config_entries import ConfigEntry

if TYPE_CHECKING:
    from homeassistant.helpers.update_coordinator import DataUpdateCoordinator

    from .api import SamsungFrameClient
    from .frame_runtime import FrameRuntime


@dataclass(slots=True)
class SamsungFrameRuntimeData:
    """Resources owned by one loaded Samsung Frame config entry."""

    client: SamsungFrameClient
    frame: FrameRuntime | None = None
    coordinator: DataUpdateCoordinator[dict[str, Any]] | None = None
    timer_unsub: Callable[[], None] | None = None
    slideshow_running: bool = False
    slideshow_retries: int = 0
    retry_unsub: Callable[[], None] | None = None


type SamsungFrameConfigEntry = ConfigEntry[SamsungFrameRuntimeData]
