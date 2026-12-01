"""The card index and the local thumbnail and image views.

The card reads one index per frame over the websocket command
``samsung_frame_art_director/index``. It is built from the replica (the
library part, the same on every frame) and the frame's runtime and DB (the
frame part), with signed URLs to this box's own views:

* ``LocalThumbView`` serves the frame cache's thumbnail, fetching it from the
  library source on a miss (``FrameCache.thumb``).
* ``LocalImageView`` serves the full image from the frame cache, or streams it
  from the library source without writing it to the cache.

Built indexes are cached per frame and dropped on every frame listener call
(playlist, rule, favourite and upload changes) and every sync result.
"""

from __future__ import annotations

import asyncio
import logging
import mimetypes
import os
import sqlite3
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import timedelta
from http import HTTPStatus
from pathlib import Path
from typing import TYPE_CHECKING, Any, BinaryIO
from urllib.parse import quote

import aiohttp
import voluptuous as vol
from aiohttp import hdrs, web
from homeassistant.components import websocket_api
from homeassistant.components.http import HomeAssistantView
from homeassistant.components.http.auth import async_sign_path
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.util import dt as dt_util

from . import frame_store, replica, roles
from .cache import check_name
from .const import CONF_DUID, DOMAIN
from .database import sqlite_connection
from .rules import normalize_tag
from .share_client import CHUNK_SIZE, SourceError
from .sync import SIGNAL_SYNC_STATUS
from .targets import loaded_frame_target, loaded_frame_targets

if TYPE_CHECKING:
    from .frame_runtime import FrameRuntime

_LOGGER = logging.getLogger(__name__)

LOCAL_PATH = "/api/samsung_frame_art_director/local"
SIGN_EXPIRY = timedelta(hours=12)
# A signed copy of an index is handed out for at most half the URL lifetime,
# so every URL a card receives stays valid for at least six hours.
_SIGNED_REUSE_SECONDS = SIGN_EXPIRY.total_seconds() / 2
# Signed copies kept per frame (one per refresh token that asked).
_SIGNED_PER_FRAME = 8
INDEX_KEY = "card_index"
_THUMB_CONTENT_TYPE = "image/jpeg"
_FALLBACK_MIME = "application/octet-stream"
_CACHE_CONTROL = "private, max-age=3600"

# Thumbnail requests that may fetch or read at once. Taken on the event loop
# before any executor or network work, so waiters hold no worker thread.
_THUMB_SEMAPHORE = asyncio.Semaphore(4)


# -- signed URLs --------------------------------------------------------------


def local_path(kind: str, name: str) -> str:
    """The unsigned path of a local view for ``name`` (``thumb`` or ``image``)."""
    return f"{LOCAL_PATH}/{kind}/{quote(name, safe='')}"


@callback
def signed_local_url(
    hass: HomeAssistant,
    kind: str,
    name: str,
    expiration: timedelta = SIGN_EXPIRY,
    *,
    refresh_token_id: str | None = None,
    use_content_user: bool = False,
) -> str:
    """A signed URL of a local view; signed paths pass ``requires_auth``.

    ``async_sign_path`` returns the decoded path, so a name with a space,
    ``#`` or ``?`` would break the URL; the quoted path is put back. The
    signature covers the decoded path, which is what the request presents.
    """
    path = local_path(kind, name)
    signed = async_sign_path(
        hass,
        path,
        expiration,
        refresh_token_id=refresh_token_id,
        use_content_user=use_content_user,
    )
    # The decoded path may itself hold "?"; the query (authSig only) is last.
    return f"{path}?{signed.rpartition('?')[2]}"


def content_type_for(name: str) -> str:
    """The MIME type a library file name implies."""
    return mimetypes.guess_type(name)[0] or _FALLBACK_MIME


# -- the index ----------------------------------------------------------------


def split_tags(raw: str | None) -> list[str]:
    """Normalised tags of a comma string, in order, without duplicates."""
    tags: list[str] = []
    for part in (raw or "").split(","):
        tag = normalize_tag(part)
        if tag and tag not in tags:
            tags.append(tag)
    return tags


def _title(name: str) -> str:
    return os.path.splitext(name)[0] or name


@dataclass
class _Built:
    """One frame's index without URLs, plus signed copies of it."""

    frame: FrameRuntime
    generated: str
    frame_part: dict[str, Any]
    items: list[dict[str, Any]]
    tags: list[dict[str, Any]]
    # refresh token id -> (monotonic signing time, signed index)
    signed: dict[str | None, tuple[float, dict[str, Any]]] = field(default_factory=dict)


def _frame_rows(db_path: str) -> tuple[set[str], dict[str, str]]:
    """Blocking: the frame's favourites and its uploads still on the TV."""
    with sqlite_connection(db_path) as conn:
        try:
            favourites = frame_store.favorites(conn)
        except sqlite3.OperationalError:
            favourites = set()
        try:
            uploaded = frame_store.uploaded_by_name(conn)
        except sqlite3.OperationalError:
            uploaded = {}
    return favourites, uploaded


def build_index_data(
    replica_path: str, frame_db_path: str, cache_names: Callable[[], set[str]]
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[str], list[str]]:
    """Blocking: (items, tag summary, favourites, on-TV names).

    Items carry no URLs; they are signed per caller. ``cached`` comes from
    one listing of the cache directory.
    """
    with sqlite_connection(replica_path) as conn:
        replica.ensure_replica_schema(conn)
        rows = replica.all_rows(conn)
    favourites, uploaded = _frame_rows(frame_db_path)
    try:
        cached = cache_names()
    except OSError as err:
        _LOGGER.warning("Card index: cannot list the frame cache: %s", err)
        cached = set()

    counts: dict[str, int] = {}
    items: list[dict[str, Any]] = []
    for row in rows:
        name = row["name"]
        tags = split_tags(row["tags"])
        for tag in tags:
            counts[tag] = counts.get(tag, 0) + 1
        items.append(
            {
                "id": name,
                "title": _title(name),
                "tags": tags,
                "processed_at": row["processed_at"],
                "cached": name in cached,
                "description": row["description"] or "",
                "width": row["width"],
                "height": row["height"],
            }
        )
    summary = [
        {"tag": tag, "count": count}
        for tag, count in sorted(counts.items(), key=lambda item: (-item[1], item[0]))
    ]
    on_tv = sorted(name for name in uploaded if not name.startswith(frame_store.ONEOFF_PREFIX))
    return items, summary, sorted(favourites), on_tv


class CardIndex:
    """Per-frame index cache with invalidation."""

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self._built: dict[str, _Built] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        # Bumped by every invalidation; a build started before one is not kept.
        self._generation = 0
        # Frame entry id -> (runtime it listens to, unsubscribe).
        self._listening: dict[str, tuple[FrameRuntime, Callable[[], None]]] = {}

    @callback
    def invalidate(self, entry_id: str | None = None) -> None:
        """Drop one frame's index, or every index when ``entry_id`` is None."""
        self._generation += 1
        if entry_id is None:
            self._built.clear()
        else:
            self._built.pop(entry_id, None)

    @callback
    def async_shutdown(self) -> None:
        for _frame, unsub in self._listening.values():
            unsub()
        self._listening.clear()
        self._built.clear()

    @callback
    def _listen(self, entry_id: str, frame: FrameRuntime) -> None:
        current = self._listening.get(entry_id)
        if current is not None and current[0] is frame:
            return
        if current is not None:
            current[1]()
        unsub = frame.async_add_listener(lambda: self.invalidate(entry_id))
        self._listening[entry_id] = (frame, unsub)

    async def _base(self, entry_id: str, frame: FrameRuntime) -> _Built:
        self._listen(entry_id, frame)
        lock = self._locks.setdefault(entry_id, asyncio.Lock())
        async with lock:
            built = self._built.get(entry_id)
            if built is not None and built.frame is frame:
                return built
            generation = self._generation
            playlist = frame.playlist()
            rule = frame.rule()
            library = frame.library
            items, tags, favourites, on_tv = await self.hass.async_add_executor_job(
                build_index_data,
                library.replica_path,
                frame.db_path,
                library.cache.names,
            )
            built = _Built(
                frame=frame,
                generated=dt_util.utcnow().isoformat(),
                frame_part={
                    "entry_id": entry_id,
                    "rule": rule,
                    "cursor": playlist.cursor,
                    "playlist": list(playlist.names),
                    "favorites": favourites,
                    "on_tv": on_tv,
                },
                items=items,
                tags=tags,
            )
            if generation == self._generation:
                self._built[entry_id] = built
            return built

    async def async_get(
        self, entry_id: str, frame: FrameRuntime, refresh_token_id: str | None
    ) -> dict[str, Any]:
        """The signed index for one frame, for the caller's refresh token."""
        built = await self._base(entry_id, frame)
        now = time.monotonic()
        cached = built.signed.get(refresh_token_id)
        if cached is not None and now - cached[0] < _SIGNED_REUSE_SECONDS:
            return cached[1]
        hass = self.hass
        result = {
            "generated": built.generated,
            "frame": built.frame_part,
            "items": [
                {
                    **item,
                    "thumb": signed_local_url(
                        hass, "thumb", item["id"], refresh_token_id=refresh_token_id
                    ),
                    "full": signed_local_url(
                        hass, "image", item["id"], refresh_token_id=refresh_token_id
                    ),
                }
                for item in built.items
            ],
            "tags": built.tags,
        }
        if len(built.signed) >= _SIGNED_PER_FRAME:
            oldest = min(built.signed, key=lambda key: built.signed[key][0])
            built.signed.pop(oldest)
        built.signed[refresh_token_id] = (now, result)
        return result


def card_index(hass: HomeAssistant) -> CardIndex:
    """The domain's card index cache (created by ``async_setup_index``)."""
    data = hass.data.setdefault(DOMAIN, {})
    index = data.get(INDEX_KEY)
    if index is None:
        index = data[INDEX_KEY] = CardIndex(hass)
    return index


def _frame(hass: HomeAssistant, entry_id: str) -> FrameRuntime | None:
    target = loaded_frame_target(hass, entry_id)
    if target is None:
        return None
    return target.runtime.frame


def _media_player_entity(hass: HomeAssistant, entry) -> str | None:
    unique_id = entry.data.get(CONF_DUID) or entry.entry_id
    return er.async_get(hass).async_get_entity_id("media_player", DOMAIN, unique_id)


@websocket_api.websocket_command(
    {vol.Required("type"): f"{DOMAIN}/index", vol.Required("entry_id"): str}
)
@websocket_api.async_response
async def websocket_index(
    hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict
) -> None:
    """Return one frame's card index."""
    entry_id = msg["entry_id"]
    frame = _frame(hass, entry_id)
    if frame is None:
        connection.send_error(msg["id"], "not_found", "No loaded frame with that entry_id")
        return
    result = await card_index(hass).async_get(
        entry_id, frame, connection.refresh_token_id
    )
    connection.send_result(msg["id"], result)


@websocket_api.websocket_command({vol.Required("type"): f"{DOMAIN}/frames"})
@callback
def websocket_frames(
    hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict
) -> None:
    """List the loaded frames, so the card can resolve ``frame:`` to an entry."""
    connection.send_result(
        msg["id"],
        [
            {
                "entry_id": target.entry.entry_id,
                "title": target.entry.title,
                "media_player": _media_player_entity(hass, target.entry),
            }
            for target in loaded_frame_targets(hass)
            if target.runtime.frame is not None
        ],
    )


@callback
def async_setup_index(hass: HomeAssistant) -> None:
    """Register the index commands and the local views once per domain."""
    index = card_index(hass)
    websocket_api.async_register_command(hass, websocket_index)
    websocket_api.async_register_command(hass, websocket_frames)
    hass.http.register_view(LocalThumbView(hass))
    hass.http.register_view(LocalImageView(hass))

    @callback
    def _on_sync(_status) -> None:
        index.invalidate()

    async_dispatcher_connect(hass, SIGNAL_SYNC_STATUS, _on_sync)


# -- local views --------------------------------------------------------------


def _source_failure(err: SourceError) -> web.Response:
    if err.status == HTTPStatus.NOT_FOUND:
        return web.Response(status=HTTPStatus.NOT_FOUND)
    return web.Response(status=HTTPStatus.BAD_GATEWAY)


def _valid(name: str) -> bool:
    try:
        check_name(name)
    except ValueError:
        return False
    return True


class LocalThumbView(HomeAssistantView):
    """A library thumbnail from the frame cache, fetched on a miss."""

    url = LOCAL_PATH + "/thumb/{name}"
    name = "api:samsung_frame_art_director:local_thumb"
    requires_auth = True

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass

    async def get(self, request: web.Request, name: str) -> web.StreamResponse:
        if not _valid(name):
            return web.Response(status=HTTPStatus.NOT_FOUND)
        library = roles.library_runtime(self.hass)
        if library is None or library.client is None:
            return web.Response(status=HTTPStatus.SERVICE_UNAVAILABLE)
        async with _THUMB_SEMAPHORE:
            for _attempt in range(2):
                try:
                    path = await library.cache.thumb(library.client, name)
                except SourceError as err:
                    return _source_failure(err)
                try:
                    body = await self.hass.async_add_executor_job(path.read_bytes)
                except FileNotFoundError:
                    # Evicted between the lookup and the read: fetch again.
                    continue
                return web.Response(
                    body=body,
                    content_type=_THUMB_CONTENT_TYPE,
                    headers={hdrs.CACHE_CONTROL: _CACHE_CONTROL},
                )
        return web.Response(status=HTTPStatus.SERVICE_UNAVAILABLE)


def _open_cached(path: Path) -> tuple[BinaryIO, int] | None:
    """Blocking: open a cached file and return it with its size, or None."""
    try:
        handle = open(path, "rb")  # noqa: SIM115 - closed by the caller
    except FileNotFoundError:
        return None
    try:
        size = os.fstat(handle.fileno()).st_size
    except OSError:
        handle.close()
        raise
    return handle, size


class LocalImageView(HomeAssistantView):
    """A full library image: from the frame cache, else streamed from the source."""

    url = LOCAL_PATH + "/image/{name}"
    name = "api:samsung_frame_art_director:local_image"
    requires_auth = True

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass

    async def get(self, request: web.Request, name: str) -> web.StreamResponse:
        if not _valid(name):
            return web.Response(status=HTTPStatus.NOT_FOUND)
        library = roles.library_runtime(self.hass)
        if library is None:
            return web.Response(status=HTTPStatus.SERVICE_UNAVAILABLE)
        # Opened once: an eviction after this point cannot cut the response.
        opened = await self.hass.async_add_executor_job(_open_cached, library.cache.path(name))
        if opened is not None:
            return await self._from_file(request, name, *opened)
        if library.client is None:
            return web.Response(status=HTTPStatus.SERVICE_UNAVAILABLE)
        return await self._from_source(request, name, library.client)

    async def _from_file(
        self, request: web.Request, name: str, handle: BinaryIO, size: int
    ) -> web.StreamResponse:
        try:
            response = web.StreamResponse(headers={hdrs.CACHE_CONTROL: _CACHE_CONTROL})
            response.content_type = content_type_for(name)
            response.content_length = size
            await response.prepare(request)
            while chunk := await self.hass.async_add_executor_job(handle.read, CHUNK_SIZE):
                await response.write(chunk)
            await response.write_eof()
            return response
        finally:
            await self.hass.async_add_executor_job(handle.close)

    async def _from_source(self, request: web.Request, name: str, client) -> web.StreamResponse:
        response: web.StreamResponse | None = None
        try:
            async with client.stream("image", name) as source:
                response = web.StreamResponse(headers={hdrs.CACHE_CONTROL: _CACHE_CONTROL})
                content_type = source.headers.get(hdrs.CONTENT_TYPE, "").split(";")[0].strip()
                response.content_type = content_type or content_type_for(name)
                length = source.headers.get(hdrs.CONTENT_LENGTH)
                if length is not None and length.isdigit():
                    response.content_length = int(length)
                await response.prepare(request)
                async for chunk in source.content.iter_chunked(CHUNK_SIZE):
                    await response.write(chunk)
            await response.write_eof()
            return response
        except SourceError as err:
            # Only opening raises it, before any header was sent.
            _LOGGER.debug("Local image %s: library source failed: %s", name, err)
            return _source_failure(err)
        except (aiohttp.ClientError, TimeoutError) as err:
            if response is None or not response.prepared:
                return web.Response(status=HTTPStatus.BAD_GATEWAY)
            # Headers are sent: the only signal left is a broken connection.
            _LOGGER.debug("Local image %s: stream ended early: %r", name, err)
            raise
