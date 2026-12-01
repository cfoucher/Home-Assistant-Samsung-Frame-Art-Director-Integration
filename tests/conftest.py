"""Shared pytest fixtures."""
from unittest.mock import MagicMock

import pytest

from custom_components.samsung_frame_art_director.const import DOMAIN, ROLE_PRIMARY
from custom_components.samsung_frame_art_director.roles import LIBRARY_RUNTIME_KEY


def pytest_configure(config):
    config.addinivalue_line(
        "markers",
        "no_library: do not pre-load a stand-in library runtime for frame setup",
    )


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations):
    """Enable loading of custom integrations in every test."""
    yield


@pytest.fixture(autouse=True)
def library_loaded(request):
    """Frames require a loaded library entry; give hass tests a stand-in.

    Frame tests that predate the library entry set frames up directly. A
    stand-in runtime in ``hass.data`` lets them keep doing that. Tests about
    the library itself opt out with ``@pytest.mark.no_library``.
    """
    if "hass" not in request.fixturenames or request.node.get_closest_marker("no_library"):
        yield None
        return
    hass = request.getfixturevalue("hass")
    runtime = MagicMock(name="library_runtime")
    runtime.role = ROLE_PRIMARY
    hass.data.setdefault(DOMAIN, {})[LIBRARY_RUNTIME_KEY] = runtime
    yield runtime
