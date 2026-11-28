"""Cached and resized art preview (frameart-preview-patch).

The dashboard asks Home Assistant for the current art image. These tests pin
the three guarantees of the preview patch:

* a page load opens no TV socket while the media player still reports the
  same content id;
* a preview request answers instead of hanging when the TV is unavailable;
* the browser receives a small JPEG, not the full-size artwork.
"""

import asyncio
import io

import pytest
from PIL import Image
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.samsung_frame_art_director.api import (
    ART_OPERATION_TIMEOUT_SECONDS,
    DeviceUnavailableError,
    SamsungFrameClient,
)
from custom_components.samsung_frame_art_director.const import DOMAIN
from custom_components.samsung_frame_art_director.image import _shrink_jpeg


@pytest.fixture
def client(hass):
    return SamsungFrameClient(hass, "1.2.3.4")


async def test_cached_preview_skips_the_tv(client, monkeypatch):
    client._art_preview_cache = {"content_id": "MY_F0012", "image": b"x"}
    client._art_preview_cache_time = 0.0
    monkeypatch.setattr(client, "_known_art_content_id", lambda: "MY_F0012")
    called = False

    def fail(*args, **kwargs):
        nonlocal called
        called = True
        raise AssertionError("TV must not be touched")

    monkeypatch.setattr(client, "_make_tv", fail)
    assert await client.async_get_current_art() == {
        "content_id": "MY_F0012",
        "image": b"x",
    }
    assert called is False


async def test_known_content_id_ignores_other_frames(hass, tmp_path):
    """The lookup reads only this entry's media player, never another Frame's."""
    from homeassistant.helpers import entity_registry as er

    entity_registry = er.async_get(hass)

    def _client_for(content_id):
        entry = MockConfigEntry(domain=DOMAIN)
        entry.add_to_hass(hass)
        registry_entry = entity_registry.async_get_or_create(
            "media_player",
            DOMAIN,
            f"frame-{entry.entry_id}",
            config_entry=entry,
        )
        hass.states.async_set(
            registry_entry.entity_id, "idle", {"content_id": content_id}
        )
        client = SamsungFrameClient(hass, "1.2.3.4")
        client.set_db_path(
            str(tmp_path / f"art_library_{entry.entry_id}.db")
        )
        return client

    first = _client_for("MY_F0012")
    second = _client_for("MY_F0013")

    assert first._known_art_content_id() == "MY_F0012"
    assert second._known_art_content_id() == "MY_F0013"


def test_shrink_jpeg_makes_a_smaller_jpeg():
    """A full-size image becomes a 900 px wide JPEG the browser can render."""
    buf = io.BytesIO()
    Image.new("RGB", (2000, 1200), (120, 90, 60)).save(buf, "PNG")
    source = buf.getvalue()

    shrunk = _shrink_jpeg(source)

    assert len(shrunk) < 300_000
    with Image.open(io.BytesIO(shrunk)) as image:
        assert image.format == "JPEG"
        assert image.width == 900


async def test_preview_without_cache_returns_instead_of_hanging(
    client, monkeypatch
):
    """An unavailable TV cannot hang a dashboard request on the timeout."""

    def unavailable(*args, **kwargs):
        raise DeviceUnavailableError("TV offline")

    monkeypatch.setattr(client, "_make_tv", unavailable)
    result = await asyncio.wait_for(
        client.async_get_current_art(), timeout=ART_OPERATION_TIMEOUT_SECONDS
    )
    assert result == {"content_id": None, "image": None}


def test_art_changed_drops_the_preview_cache():
    """A new artwork invalidates the cached preview so the next fetch is fresh."""
    from custom_components.samsung_frame_art_director import api as api_module

    class RecordingBus:
        def __init__(self):
            self.events = []

        def async_fire(self, event_type, data=None):
            self.events.append((event_type, data))

    class FakeHass:
        def __init__(self):
            self.bus = RecordingBus()

    fake_hass = FakeHass()
    client = SamsungFrameClient(fake_hass, "1.2.3.4")
    client._art_preview_cache = {"content_id": "MY_F0012", "image": b"x"}

    client._fire_art_changed("MY_F0013")

    assert not hasattr(client, "_art_preview_cache")
    assert fake_hass.bus.events == [
        (
            f"{api_module.DOMAIN}_art_changed",
            {"host": "1.2.3.4", "content_id": "MY_F0013"},
        )
    ]


async def test_newer_fetch_replaces_the_cache(client, monkeypatch):
    """A second fetch that saw a new artwork must replace the cached preview."""
    from custom_components.samsung_frame_art_director import api as api_module

    monkeypatch.setattr(api_module, "ART_PREVIEW_CACHE_SECONDS", 0)
    content_ids = ["MY_F0012", "MY_F0013"]
    fetches = []

    class FakeArt:
        def get_current(self):
            fetches.append(True)
            index = min(len(fetches) - 1, len(content_ids) - 1)
            return {"content_id": content_ids[index]}

        def get_thumbnail(self, content_id):
            return b"preview-" + content_id.encode()

        def close(self):
            return None

    class FakeTV:
        def __init__(self, *_args, **_kwargs):
            self._art = FakeArt()

        def art(self):
            return self._art

        def close(self):
            return None

    monkeypatch.setattr(client, "_make_tv", lambda *_args, **_kwargs: FakeTV())

    first = await client.async_get_current_art()
    second = await client.async_get_current_art()

    assert first == {"content_id": "MY_F0012", "image": b"preview-MY_F0012"}
    assert second == {"content_id": "MY_F0013", "image": b"preview-MY_F0013"}
    assert client._art_preview_cache["content_id"] == "MY_F0013"
    assert client._art_preview_cache["image"] == b"preview-MY_F0013"
