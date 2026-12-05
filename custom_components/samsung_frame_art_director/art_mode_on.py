"""Art Mode on, waking the TV first when needed (2.1.1).

Used by the Art Mode switch and the set_artmode action (enabled: true).

1. **Wake.** One REST wake-gate probe (``client.async_tv_awake``: REST answers
   and reports PowerState on; no websocket, no Art lock). An awake TV skips
   the wake. Otherwise, with Wake-on-LAN configured, the packet goes out, the
   connect loop is kicked, and the TV has ``WAKE_ANSWER_SECONDS`` to report
   itself on through the same gate and then finish the handshake (the
   connect loop's readiness). No answer: :class:`WakeNotAnsweredError`.
2. **Art Mode, verified, with retries.** ``async_apply_artmode(verify=True)``
   reads the status back. A TV that has just woken can answer REST before its
   Art channel takes commands, and a TV in normal TV mode may not switch at
   the first try, so a failed attempt is retried every
   ``ART_ON_RETRY_INTERVAL`` seconds for up to ``ART_ON_RETRY_SECONDS``. Each
   attempt takes the Art lock and releases it; the lock is never held while
   waiting. A reset (Reset TV connection, unload) stops the retries at once.

Both phases also have a hard bound (the phase plus ``HARD_BOUND_GRACE``): a
call that is stuck in flight, or waiting for an Art lock held by a stuck call,
is cancelled, which aborts its TV I/O. The whole call is therefore bounded at
about 60 + 45 s in the worst case. The caller waits for the result, so it can
report a failure; nothing runs in the background afterwards.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from .api import TV_ASLEEP_MESSAGE, TvAsleepError, TvResetError
from .tv_entity import tv_ready

_LOGGER = logging.getLogger(__name__)

WAKE_ANSWER_SECONDS = 60
WAKE_POLL_SECONDS = 2
WAKE_REKICK_SECONDS = 10
ART_ON_RETRY_SECONDS = 45
ART_ON_RETRY_INTERVAL = 4
HARD_BOUND_GRACE = 20

AWAKE = "awake"  # answered the first probe: no wake needed
WOKE = "woke"  # Wake-on-LAN sent and the TV answered
ASLEEP = "asleep"  # not answering, and no Wake-on-LAN to send

# Patched by the tests (virtual time).
_now = time.monotonic
_sleep = asyncio.sleep


class WakeNotAnsweredError(TvAsleepError):
    """Wake-on-LAN went out and the TV did not answer in time."""

    def __init__(self, seconds: float) -> None:
        super().__init__(
            f"Sent Wake-on-LAN; the TV did not answer within {seconds:g} s. {TV_ASLEEP_MESSAGE}"
        )


class ArtModeNotEnteredError(HomeAssistantError):
    """The TV answered, but Art Mode did not stick within the retries."""


async def async_wake_tv(hass: HomeAssistant, opts, client, kick: Callable[[], None]) -> str:
    """Wake the TV when it is not awake; see the module docstring."""
    from . import async_send_wake_on_lan  # the integration's WoL sender

    if await client.async_tv_awake():
        kick()  # a no-op once the handshake is done
        return AWAKE
    sent = await async_send_wake_on_lan(hass, opts, client)
    kick()
    if not sent:
        return ASLEEP
    _LOGGER.debug("Art Mode on: sent Wake-on-LAN to %s; waiting for it", client.host)
    deadline = _now() + WAKE_ANSWER_SECONDS
    kicked = _now()
    awake = False
    try:
        async with asyncio.timeout(WAKE_ANSWER_SECONDS + HARD_BOUND_GRACE):
            while _now() < deadline:
                if not awake and await client.async_tv_awake():
                    awake = True
                    kicked = _now()
                    kick()  # the connect loop runs its handshake now
                if awake and tv_ready(client):
                    _LOGGER.debug("Art Mode on: %s answered after Wake-on-LAN", client.host)
                    return WOKE
                if _now() - kicked >= WAKE_REKICK_SECONDS:
                    # An attempt that gave up before the TV woke backs off.
                    kicked = _now()
                    kick()
                await _sleep(WAKE_POLL_SECONDS)
    except TimeoutError:
        pass
    raise WakeNotAnsweredError(WAKE_ANSWER_SECONDS)


async def async_art_mode_on_with_retries(hass: HomeAssistant, opts, client, *, woke: bool) -> None:
    """Turn Art Mode on, verified, retrying; see the module docstring."""
    from . import art_mode_error, async_apply_artmode

    deadline = _now() + ART_ON_RETRY_SECONDS
    last: BaseException | None = None
    answered = False
    attempt = 0
    try:
        async with asyncio.timeout(ART_ON_RETRY_SECONDS + HARD_BOUND_GRACE):
            while True:
                try:
                    await async_apply_artmode(
                        hass,
                        opts,
                        client,
                        True,
                        verify=True,
                        send_wol=False,
                        # The POWER key toggles: only on the first attempt.
                        power_key=attempt == 0,
                    )
                except TvResetError:
                    raise  # the stuck-call recovery stopped it: no retry
                except TvAsleepError as err:
                    last = err
                except HomeAssistantError as err:  # answered, did not switch
                    last = err
                    answered = True
                except (TimeoutError, ConnectionError, OSError) as err:
                    last = err
                except Exception as err:  # noqa: BLE001 - not a TV state: no retry
                    raise art_mode_error(err, True) from err
                else:
                    if attempt:
                        _LOGGER.debug(
                            "Art Mode on: %s entered Art Mode at attempt %s",
                            client.host,
                            attempt + 1,
                        )
                    return
                attempt += 1
                _LOGGER.debug(
                    "Art Mode on: attempt %s on %s failed: %r", attempt, client.host, last
                )
                if _now() + ART_ON_RETRY_INTERVAL > deadline:
                    break
                await _sleep(ART_ON_RETRY_INTERVAL)
    except TimeoutError:
        _LOGGER.debug("Art Mode on: %s: the retries hit their hard bound", client.host)
    if woke:
        raise ArtModeNotEnteredError(
            f"Woke the TV but it did not enter Art Mode within {ART_ON_RETRY_SECONDS:g} s"
            + (f" ({last})" if last is not None else "")
        ) from last
    if not answered:
        raise TvAsleepError from last
    raise ArtModeNotEnteredError(
        f"The TV did not enter Art Mode within {ART_ON_RETRY_SECONDS:g} s ({last})"
    ) from last


async def async_turn_art_mode_on(
    hass: HomeAssistant, opts, client, kick: Callable[[], None]
) -> None:
    """Wake the TV if needed, then turn Art Mode on with retries.

    A TV that is not awake with no Wake-on-LAN to send gets one attempt (the
    power-key option can still light a TV in standby), not the retries.
    """
    state = await async_wake_tv(hass, opts, client, kick)
    if state == ASLEEP:
        from . import async_apply_artmode

        await async_apply_artmode(hass, opts, client, True, verify=True, send_wol=False)
        return
    await async_art_mode_on_with_retries(hass, opts, client, woke=state == WOKE)
