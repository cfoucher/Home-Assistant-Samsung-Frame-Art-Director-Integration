"""Client keys for the share API.

The library primary issues one bearer key per household. Only the SHA-256
digest of each key is stored, in the library entry's options under
``client_keys``. The secret is shown once, at creation.
"""
from __future__ import annotations

import hashlib
import hmac
import secrets
from dataclasses import asdict, dataclass
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import DOMAIN

OPTION_CLIENT_KEYS = "client_keys"
LAST_SEEN_STORAGE_KEY = f"{DOMAIN}.client_last_seen"
LAST_SEEN_STORAGE_VERSION = 1
LAST_SEEN_SAVE_DELAY = 60


@dataclass
class ClientKey:
    """A stored client key. ``digest`` is the hex SHA-256 of the secret."""

    key_id: str
    name: str
    digest: str
    created: str
    internal: bool = False


def _digest(secret: str) -> str:
    return hashlib.sha256(secret.encode("utf-8")).hexdigest()


def new_key(name: str, internal: bool = False) -> tuple[str, ClientKey]:
    """Create a key. Return the secret (show once) and the storable record."""
    secret = secrets.token_urlsafe(32)
    key = ClientKey(
        key_id=secrets.token_hex(8),
        name=name,
        digest=_digest(secret),
        created=dt_util.utcnow().isoformat(),
        internal=internal,
    )
    return secret, key


def _parse_bearer(header: str | None) -> str | None:
    if not header:
        return None
    scheme, sep, secret = header.partition(" ")
    if not sep or scheme.lower() != "bearer":
        return None
    if not secret or any(ch.isspace() for ch in secret):
        return None
    return secret


def verify(header: str | None, keys: list[ClientKey]) -> ClientKey | None:
    """Return the key matching an ``Authorization`` header, or None.

    Every key is compared in constant time, with no early exit.
    """
    secret = _parse_bearer(header)
    if secret is None:
        return None
    candidate = _digest(secret).encode("ascii")
    match: ClientKey | None = None
    for key in keys:
        if hmac.compare_digest(candidate, key.digest.encode("ascii")) and match is None:
            match = key
    return match


def keys_from_options(options: dict) -> list[ClientKey]:
    """Read stored keys from config entry options."""
    raw = options.get(OPTION_CLIENT_KEYS) or []
    return [
        ClientKey(
            key_id=str(item["key_id"]),
            name=str(item["name"]),
            digest=str(item["digest"]),
            created=str(item["created"]),
            internal=bool(item.get("internal", False)),
        )
        for item in raw
    ]


def keys_to_options(keys: list[ClientKey]) -> list[dict[str, Any]]:
    """Serialise keys for the ``client_keys`` option. Holds no secret."""
    return [asdict(key) for key in keys]


class LastSeen:
    """Last time each client key was used, persisted with a delayed save."""

    def __init__(self, hass: HomeAssistant) -> None:
        self._store: Store[dict[str, str]] = Store(
            hass, LAST_SEEN_STORAGE_VERSION, LAST_SEEN_STORAGE_KEY
        )
        self._data: dict[str, str] = {}

    async def async_load(self) -> None:
        data = await self._store.async_load()
        self._data = dict(data) if isinstance(data, dict) else {}

    def touch(self, key_id: str) -> None:
        self._data[key_id] = dt_util.utcnow().isoformat()
        self._store.async_delay_save(lambda: dict(self._data), LAST_SEEN_SAVE_DELAY)

    def get(self, key_id: str) -> str | None:
        return self._data.get(key_id)

    def remove(self, key_id: str) -> None:
        """Forget a revoked key."""
        if self._data.pop(key_id, None) is not None:
            self._store.async_delay_save(lambda: dict(self._data), LAST_SEEN_SAVE_DELAY)
