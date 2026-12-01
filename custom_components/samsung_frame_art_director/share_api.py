"""Share API served by the library primary.

Clients (and the primary itself over loopback) read the library table, the
full images and the thumbnails through these views. Home Assistant's own
authentication is deliberately not used: every request must carry a client
key (``Authorization: Bearer <key>``) checked against the share context. A
Home Assistant access token is just an unknown key here.

Names from the URL are validated against ``local_art.name`` before any file
access, and the resulting path must stay under its base directory.
"""

from __future__ import annotations

import dataclasses
import logging
import os
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from http import HTTPStatus
from pathlib import Path

from aiohttp import hdrs, web
from homeassistant.components.http import HomeAssistantView
from homeassistant.core import HomeAssistant

from .const import DOMAIN
from .library_db import changes_since, current_epoch, library_schema, max_revision
from .share_auth import ClientKey, LastSeen, verify

_LOGGER = logging.getLogger(__name__)

SHARE_CONTEXT_KEY = "share_context"
_VIEWS_REGISTERED_KEY = "share_views_registered"
URL_PREFIX = "/api/samsung_frame_art_director/share"
_IMAGE_SUFFIXES = (".jpg", ".jpeg")


@dataclass(frozen=True)
class ShareContext:
    """What a loaded library primary exposes through the share API."""

    db_path: str
    library_dir: str
    thumbs_dir: str
    keys: list[ClientKey]
    last_seen: LastSeen | None = None


def get_share_context(hass: HomeAssistant) -> ShareContext | None:
    """Return the share context, or None when this box is not a loaded primary."""
    return hass.data.get(DOMAIN, {}).get(SHARE_CONTEXT_KEY)


def register_share_views(hass: HomeAssistant) -> None:
    """Register the share views once per Home Assistant instance."""
    data = hass.data.setdefault(DOMAIN, {})
    if data.get(_VIEWS_REGISTERED_KEY):
        return
    hass.http.register_view(ShareLibraryView(hass))
    hass.http.register_view(ShareImageView(hass))
    hass.http.register_view(ShareThumbView(hass))
    data[_VIEWS_REGISTERED_KEY] = True


def _connect_ro(db_path: str) -> sqlite3.Connection:
    uri = Path(db_path).resolve().as_uri() + "?mode=ro"
    return sqlite3.connect(uri, uri=True)


def _etag_matches(header: str | None, etag: str) -> bool:
    """True when an ``If-None-Match`` header lists ``etag`` (or ``*``)."""
    if header is None:
        return False
    tags = {tag.strip() for tag in header.split(",")}
    return etag in tags or "*" in tags


def _not_found() -> web.Response:
    return web.Response(status=HTTPStatus.NOT_FOUND)


def _unauthorized() -> web.Response:
    return web.Response(status=HTTPStatus.UNAUTHORIZED)


class _ShareView(HomeAssistantView):
    """Common gate: a loaded primary and a valid client key."""

    requires_auth = False

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass

    def _authorize(
        self, request: web.Request
    ) -> tuple[ShareContext | None, web.Response | None]:
        # Read per request so revocation applies to the very next request.
        context = get_share_context(self.hass)
        if context is None:
            return None, _not_found()
        # The header value is never logged.
        key = verify(request.headers.get(hdrs.AUTHORIZATION), context.keys)
        if key is None:
            return None, _unauthorized()
        if context.last_seen is not None:
            context.last_seen.touch(key.key_id)
        return context, None


class ShareLibraryView(_ShareView):
    """The library table as a change set."""

    url = f"{URL_PREFIX}/library"
    name = "api:samsung_frame_art_director:share:library"

    async def get(self, request: web.Request) -> web.Response:
        context, denied = self._authorize(request)
        if denied is not None:
            return denied

        raw_since = request.query.get("since")
        since: int | None = None
        if raw_since is not None:
            try:
                since = int(raw_since)
            except ValueError:
                return web.Response(status=HTTPStatus.BAD_REQUEST)
        epoch = request.query.get("epoch")
        if_none_match = request.headers.get(hdrs.IF_NONE_MATCH)

        def _read() -> tuple[str, dict | None]:
            with closing(_connect_ro(context.db_path)) as conn:
                etag = f'"{current_epoch(conn)}-{max_revision(conn)}"'
                if _etag_matches(if_none_match, etag):
                    return etag, None
                change_set = changes_since(conn, since, epoch)
            etag = f'"{change_set.epoch}-{change_set.revision}"'
            return etag, dataclasses.asdict(change_set)

        try:
            etag, body = await self.hass.async_add_executor_job(_read)
        except sqlite3.Error as err:
            _LOGGER.warning("Share API: cannot read the library database: %s", err)
            return web.Response(status=HTTPStatus.SERVICE_UNAVAILABLE)

        if body is None:
            return web.Response(
                status=HTTPStatus.NOT_MODIFIED, headers={hdrs.ETAG: etag}
            )
        return self.json(body, headers={hdrs.ETAG: etag})


class _FixedETagFileResponse(web.FileResponse):
    """A FileResponse whose ETag is a known content hash, not mtime-size."""

    def __init__(self, path: Path, etag: str) -> None:
        super().__init__(path)
        self._fixed_etag = etag

    @property
    def etag(self):  # type: ignore[override]
        return web.FileResponse.etag.fget(self)

    @etag.setter
    def etag(self, value) -> None:  # noqa: ARG002 - aiohttp sets mtime-size
        web.FileResponse.etag.fset(self, self._fixed_etag)


class _ShareFileView(_ShareView):
    """Serve a library file by its validated name."""

    def _base_dir(self, context: ShareContext) -> str:
        raise NotImplementedError

    async def get(self, request: web.Request, name: str) -> web.StreamResponse:
        context, denied = self._authorize(request)
        if denied is not None:
            return denied

        if (
            not name
            or name != os.path.basename(name)
            or not name.lower().endswith(_IMAGE_SUFFIXES)
        ):
            return _not_found()

        base_dir = self._base_dir(context)

        def _locate() -> tuple[Path, str | None] | None:
            with closing(_connect_ro(context.db_path)) as conn:
                schema = '"' + library_schema(conn).replace('"', '""') + '"'
                row = conn.execute(
                    f"SELECT sha256 FROM {schema}.local_art WHERE name = ?",
                    (name,),
                ).fetchone()
            if row is None:
                return None
            base = Path(base_dir).resolve()
            try:
                path = (base / name).resolve()
            except (OSError, ValueError):
                return None
            if path.parent != base or not path.is_file():
                return None
            return path, row[0]

        try:
            found = await self.hass.async_add_executor_job(_locate)
        except sqlite3.Error as err:
            _LOGGER.warning("Share API: cannot read the library database: %s", err)
            return web.Response(status=HTTPStatus.SERVICE_UNAVAILABLE)
        if found is None:
            return _not_found()

        path, sha256 = found
        if not sha256:
            return web.FileResponse(path)
        etag = f'"{sha256}"'
        if _etag_matches(request.headers.get(hdrs.IF_NONE_MATCH), etag):
            return web.Response(
                status=HTTPStatus.NOT_MODIFIED, headers={hdrs.ETAG: etag}
            )
        return _FixedETagFileResponse(path, sha256)


class ShareImageView(_ShareFileView):
    """The full JPG."""

    url = f"{URL_PREFIX}/image/{{name}}"
    name = "api:samsung_frame_art_director:share:image"

    def _base_dir(self, context: ShareContext) -> str:
        return context.library_dir


class ShareThumbView(_ShareFileView):
    """The thumbnail. A missing thumbnail is 404 until on-demand rendering."""

    url = f"{URL_PREFIX}/thumb/{{name}}"
    name = "api:samsung_frame_art_director:share:thumb"

    def _base_dir(self, context: ShareContext) -> str:
        return context.thumbs_dir
