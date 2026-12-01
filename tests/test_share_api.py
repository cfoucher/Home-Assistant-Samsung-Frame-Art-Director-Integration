"""Behaviour tests for the share API served by the library primary."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from dataclasses import replace

import pytest
from aiohttp.test_utils import make_mocked_request
from homeassistant.setup import async_setup_component

from custom_components.samsung_frame_art_director.const import DOMAIN
from custom_components.samsung_frame_art_director.library_db import (
    ensure_revision_schema,
)
from custom_components.samsung_frame_art_director.share_api import (
    SHARE_CONTEXT_KEY,
    ShareContext,
    ShareImageView,
    ShareThumbView,
    get_share_context,
    register_share_views,
)
from custom_components.samsung_frame_art_director.share_auth import new_key

PREFIX = "/api/samsung_frame_art_director/share/"
KEY, CLIENT_KEY = new_key("household")
OTHER_KEY, OTHER_CLIENT_KEY = new_key("other")

_LOCAL_ART_DDL = """
    CREATE TABLE IF NOT EXISTS local_art (
        file_path TEXT PRIMARY KEY,
        tags TEXT,
        description TEXT,
        processed_at TIMESTAMP,
        width INTEGER,
        height INTEGER,
        file_size INTEGER,
        is_favorite INTEGER DEFAULT 0
    )
"""

A_SHA = "a" * 64
A_BYTES = b"\xff\xd8\xff\xe0 image a"
B_BYTES = b"\xff\xd8\xff\xe0 image b"
THUMB_BYTES = b"\xff\xd8\xff\xe0 thumb a"


def _build_library(tmp_path):
    library_dir = tmp_path / "library"
    thumbs_dir = tmp_path / "thumbs"
    library_dir.mkdir()
    thumbs_dir.mkdir()
    (library_dir / "a.jpg").write_bytes(A_BYTES)
    (library_dir / "b.JPEG").write_bytes(B_BYTES)
    (library_dir / "a.png").write_bytes(b"png")
    (library_dir / "gone.jpg").write_bytes(b"not in db")
    (thumbs_dir / "a.jpg").write_bytes(THUMB_BYTES)
    (tmp_path / "secrets.yaml").write_text("secret: 1")
    db_path = tmp_path / "art_library.db"
    with closing(sqlite3.connect(db_path)) as conn:
        conn.execute(_LOCAL_ART_DDL)
        ensure_revision_schema(conn)
        for name, sha in (("a.jpg", A_SHA), ("b.JPEG", None), ("a.png", None)):
            conn.execute(
                "INSERT INTO local_art (file_path, tags, width, height) "
                "VALUES (?, 'tag', 10, 20)",
                (f"{library_dir}/{name}",),
            )
            if sha:
                conn.execute(
                    "UPDATE local_art SET sha256 = ? WHERE name = ?", (sha, name)
                )
        # A row whose file is missing from disk.
        conn.execute(
            "INSERT INTO local_art (file_path, tags) VALUES (?, 'tag')",
            (f"{library_dir}/missing.jpg",),
        )
        conn.commit()
    return ShareContext(
        db_path=str(db_path),
        library_dir=str(library_dir),
        thumbs_dir=str(thumbs_dir),
        keys=[CLIENT_KEY],
    )


@pytest.fixture
async def http_ready(hass):
    assert await async_setup_component(hass, "http", {})
    register_share_views(hass)
    return hass


@pytest.fixture
async def primary_setup(http_ready, tmp_path):
    """A loaded primary: the share context is present."""
    hass = http_ready
    context = _build_library(tmp_path)
    hass.data.setdefault(DOMAIN, {})[SHARE_CONTEXT_KEY] = context
    return context


@pytest.fixture
async def client_setup(http_ready, tmp_path):
    """A client-role box: library files may exist but no share context."""
    _build_library(tmp_path)
    return None


async def get(client, path, key=None, headers=None):
    all_headers = dict(headers or {})
    if key is not None:
        all_headers["Authorization"] = f"Bearer {key}"
    return await client.get(PREFIX + path, headers=all_headers)


async def test_library_requires_key(primary_setup, hass_client_no_auth):
    client = await hass_client_no_auth()
    assert (await client.get(PREFIX + "library")).status == 401
    assert (await get(client, "library", OTHER_KEY)).status == 401
    assert (await get(client, "image/a.jpg")).status == 401
    assert (await get(client, "thumb/a.jpg")).status == 401


async def test_library_full_then_304(primary_setup, hass_client_no_auth):
    client = await hass_client_no_auth()
    first = await get(client, "library", KEY)
    assert first.status == 200
    body = await first.json()
    assert body["full"] is True
    assert body["deleted"] == []
    names = {row["name"] for row in body["rows"]}
    assert names == {"a.jpg", "b.JPEG", "a.png", "missing.jpg"}
    row_a = next(row for row in body["rows"] if row["name"] == "a.jpg")
    assert row_a["sha256"] == A_SHA
    etag = first.headers["ETag"]
    assert etag == f'"{body["epoch"]}-{body["revision"]}"'

    second = await get(client, "library", KEY, {"If-None-Match": etag})
    assert second.status == 304
    assert await second.read() == b""


async def test_library_since_returns_only_changes(
    primary_setup, hass_client_no_auth
):
    client = await hass_client_no_auth()
    body = await (await get(client, "library", KEY)).json()
    with closing(sqlite3.connect(primary_setup.db_path)) as conn:
        conn.execute("DELETE FROM local_art WHERE name = 'a.png'")
        conn.execute("UPDATE local_art SET tags = 'new' WHERE name = 'b.JPEG'")
        conn.commit()

    resp = await get(
        client,
        f"library?since={body['revision']}&epoch={body['epoch']}",
        KEY,
        {"If-None-Match": f'"{body["epoch"]}-{body["revision"]}"'},
    )
    assert resp.status == 200
    delta = await resp.json()
    assert delta["full"] is False
    assert [row["name"] for row in delta["rows"]] == ["b.JPEG"]
    assert delta["deleted"] == ["a.png"]
    assert resp.headers["ETag"] == f'"{delta["epoch"]}-{delta["revision"]}"'


async def test_library_bad_since_is_400(primary_setup, hass_client_no_auth):
    client = await hass_client_no_auth()
    assert (await get(client, "library?since=abc", KEY)).status == 400


async def test_revoked_key_rejected_immediately(primary_setup, hass, hass_client_no_auth):
    client = await hass_client_no_auth()
    assert (await get(client, "library", KEY)).status == 200
    hass.data[DOMAIN][SHARE_CONTEXT_KEY] = replace(primary_setup, keys=[])
    assert (await get(client, "library", KEY)).status == 401


async def test_image_served_with_sha_etag(primary_setup, hass_client_no_auth):
    client = await hass_client_no_auth()
    resp = await get(client, "image/a.jpg", KEY)
    assert resp.status == 200
    assert await resp.read() == A_BYTES
    assert resp.headers["ETag"] == f'"{A_SHA}"'
    assert resp.content_type == "image/jpeg"

    again = await get(client, "image/a.jpg", KEY, {"If-None-Match": f'"{A_SHA}"'})
    assert again.status == 304


async def test_image_uppercase_jpeg_without_sha(primary_setup, hass_client_no_auth):
    client = await hass_client_no_auth()
    resp = await get(client, "image/b.JPEG", KEY)
    assert resp.status == 200
    assert await resp.read() == B_BYTES
    assert resp.headers.get("ETag") != f'"{A_SHA}"'


async def test_thumb_served_and_missing_thumb_404(primary_setup, hass_client_no_auth):
    client = await hass_client_no_auth()
    resp = await get(client, "thumb/a.jpg", KEY)
    assert resp.status == 200
    assert await resp.read() == THUMB_BYTES
    assert (await get(client, "thumb/b.JPEG", KEY)).status == 404


def _real_jpeg(path, size=(900, 600)):
    from PIL import Image

    Image.new("RGB", size, (10, 120, 200)).save(path, "JPEG")
    return path.read_bytes()


def _sha_of(context, name):
    with closing(sqlite3.connect(context.db_path)) as conn:
        return conn.execute(
            "SELECT sha256 FROM local_art WHERE name = ?", (name,)
        ).fetchone()[0]


async def test_thumb_etag_is_versioned_not_image_etag(
    primary_setup, hass_client_no_auth
):
    client = await hass_client_no_auth()
    resp = await get(client, "thumb/a.jpg", KEY)
    assert resp.status == 200
    etag = f'"{A_SHA}-t1"'
    assert resp.headers["ETag"] == etag
    assert resp.headers["ETag"] != f'"{A_SHA}"'
    again = await get(client, "thumb/a.jpg", KEY, {"If-None-Match": etag})
    assert again.status == 304
    stale = await get(client, "thumb/a.jpg", KEY, {"If-None-Match": f'"{A_SHA}"'})
    assert stale.status == 200


async def test_missing_thumb_rendered_on_request(
    primary_setup, hass_client_no_auth, tmp_path
):
    import io

    from PIL import Image

    image_bytes = _real_jpeg(tmp_path / "library" / "b.JPEG")
    client = await hass_client_no_auth()
    resp = await get(client, "thumb/b.JPEG", KEY)
    assert resp.status == 200
    body = await resp.read()
    with Image.open(io.BytesIO(body)) as thumb:
        assert thumb.size == (420, 280)
    assert (tmp_path / "thumbs" / "b.JPEG").read_bytes() == body
    # sha256 is still unknown for b.JPEG: no ETag rather than a guessed one.
    assert "ETag" not in resp.headers
    assert image_bytes


async def test_image_without_sha_computes_and_stores_it(
    primary_setup, hass_client_no_auth
):
    import hashlib

    assert _sha_of(primary_setup, "b.JPEG") is None
    client = await hass_client_no_auth()
    resp = await get(client, "image/b.JPEG", KEY)
    assert resp.status == 200
    digest = hashlib.sha256(B_BYTES).hexdigest()
    assert resp.headers["ETag"] == f'"{digest}"'
    assert await resp.read() == B_BYTES
    assert _sha_of(primary_setup, "b.JPEG") == digest


async def test_traversal_and_unknown_names_404(primary_setup, hass_client_no_auth):
    client = await hass_client_no_auth()
    # Home Assistant's security filter answers encoded traversal with 400
    # before the view runs; either way nothing is served.
    for name in ["..%2Fsecrets.yaml", "%2E%2E/secrets.yaml", "..%2F..%2Fsecrets.yaml"]:
        for kind in ("image", "thumb"):
            status = (await get(client, f"{kind}/{name}", KEY)).status
            assert status in (400, 404), (kind, name, status)
    for name in ["nope.jpg", "a.png", "gone.jpg", "missing.jpg"]:
        assert (await get(client, f"image/{name}", KEY)).status == 404, name
        assert (await get(client, f"thumb/{name}", KEY)).status == 404, name


async def test_symlink_out_of_library_is_404(
    primary_setup, hass_client_no_auth, tmp_path
):
    """A listed name whose file resolves outside library_dir is not served."""
    link = tmp_path / "library" / "link.jpg"
    try:
        link.symlink_to(tmp_path / "secrets.yaml")
    except OSError:
        pytest.skip("symlinks unsupported here")
    with closing(sqlite3.connect(primary_setup.db_path)) as conn:
        conn.execute(
            "INSERT INTO local_art (file_path, tags) VALUES (?, 't')", (str(link),)
        )
        conn.commit()
    client = await hass_client_no_auth()
    assert (await get(client, "image/link.jpg", KEY)).status == 404


@pytest.mark.parametrize("view_cls", [ShareImageView, ShareThumbView])
async def test_view_rejects_path_names_directly(
    primary_setup, hass, tmp_path, view_cls
):
    """The view's own name check, without HA's security filter in front.

    A DB row named like a path still cannot leave the base directory.
    """
    with closing(sqlite3.connect(primary_setup.db_path)) as conn:
        conn.execute(
            "INSERT INTO local_art (file_path, name, tags) VALUES (?, ?, 't')",
            ("/elsewhere/x.jpg", "../x.jpg"),
        )
        conn.commit()
    (tmp_path / "x.jpg").write_bytes(b"outside")
    view = view_cls(hass)
    for name in ["../x.jpg", "..", "../secrets.yaml", "library/a.jpg", ""]:
        request = make_mocked_request(
            "GET", "/", headers={"Authorization": f"Bearer {KEY}"}
        )
        resp = await view.get(request, name)
        assert resp.status == 404, name


async def test_ha_token_is_not_accepted(
    primary_setup, hass_client_no_auth, hass_access_token
):
    client = await hass_client_no_auth()
    assert (await get(client, "library", hass_access_token)).status == 401
    assert (await get(client, "image/a.jpg", hass_access_token)).status == 401


async def test_client_role_serves_nothing(client_setup, hass, hass_client_no_auth):
    assert get_share_context(hass) is None
    client = await hass_client_no_auth()
    assert (await get(client, "library", KEY)).status == 404
    assert (await get(client, "image/a.jpg", KEY)).status == 404
    assert (await get(client, "thumb/a.jpg", KEY)).status == 404


async def test_register_share_views_is_idempotent(http_ready):
    register_share_views(http_ready)
    register_share_views(http_ready)
