"""Tests for the slideshow interval preset select."""

from types import SimpleNamespace
from unittest.mock import patch

import pytest

from custom_components.samsung_frame_art_director.const import (
    CONF_SLIDESHOW_INTERVAL,
    SLIDESHOW_INTERVAL_PRESETS,
)
from custom_components.samsung_frame_art_director.select import (
    SamsungFrameSlideshowIntervalSelect,
)


@pytest.fixture
def entry():
    """A stand-in entry whose options are a plain mutable dict."""
    return SimpleNamespace(
        entry_id="frame123",
        title="The Frame",
        data={},
        options={},
    )


def test_current_option_maps_minutes(entry):
    """A saved preset value maps back to its label."""
    entry.options[CONF_SLIDESHOW_INTERVAL] = 120
    assert SamsungFrameSlideshowIntervalSelect(entry).current_option == "2 h"


def test_unknown_minutes_fall_back_to_default(entry):
    """A saved value that is not a preset still yields a valid preset label."""
    entry.options[CONF_SLIDESHOW_INTERVAL] = 30  # not a preset
    assert (
        SamsungFrameSlideshowIntervalSelect(entry).current_option
        in SLIDESHOW_INTERVAL_PRESETS
    )


async def test_select_option_writes_minutes(entry, hass):
    """Selecting a label writes the mapped minutes into the merged options."""
    entity = SamsungFrameSlideshowIntervalSelect(entry)
    entity.hass = hass
    entry.options["existing"] = "keep"
    with (
        patch.object(hass.config_entries, "async_update_entry") as spy,
        patch.object(entity, "async_write_ha_state"),
    ):
        await entity.async_select_option("4 h")

    spy.assert_called_once()
    _, kwargs = spy.call_args
    assert kwargs["options"][CONF_SLIDESHOW_INTERVAL] == 240
    # The write merges existing options rather than replacing them.
    assert kwargs["options"]["existing"] == "keep"
