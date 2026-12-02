"""Abort a worker thread's TV I/O from the event loop.

A thread blocked in a socket call cannot be cancelled, and a socket timeout
bounds silence, not total time: websocket-client's ``recv`` keeps looping
over ping and continuation frames, so a TV that keeps a connection alive can
hold a worker (and the Art lock its caller holds) indefinitely.

``IoAbort`` collects the TV clients and raw sockets one operation opens.
``abort()`` shuts them down, which makes a blocked ``recv``/``send`` in the
worker return or raise at once. Anything tracked after the abort is shut down
immediately, and ``check()`` stops a late worker from opening new connections.
"""

from __future__ import annotations

import contextvars
import logging
import socket
import threading
from typing import Any

_LOGGER = logging.getLogger(__name__)

# The abort handle of the operation whose worker thread is running. Set by
# the caller before the thread starts; ``asyncio.to_thread`` copies it in.
CURRENT: contextvars.ContextVar[IoAbort | None] = contextvars.ContextVar(
    "samsung_frame_io_abort", default=None
)


class IoAborted(ConnectionError):
    """Raised in a worker whose operation was aborted."""


def _shutdown_socket(sock: Any) -> None:
    if sock is None:
        return
    shutdown = getattr(sock, "shutdown", None)
    if callable(shutdown):
        try:
            shutdown(socket.SHUT_RDWR)
        except (OSError, ValueError):
            pass
    close = getattr(sock, "close", None)
    if callable(close):
        try:
            close()
        except (OSError, ValueError):
            pass


def _shutdown_client(client: Any) -> None:
    """Shut the websocket of a samsungtvws client (or a raw socket)."""
    if isinstance(client, socket.socket):
        _shutdown_socket(client)
        return
    connection = getattr(client, "connection", None)
    if connection is None:
        return
    # websocket-client: abort() shuts the socket down and wakes blocked readers.
    abort = getattr(connection, "abort", None)
    if callable(abort):
        try:
            abort()
        except Exception:  # noqa: BLE001
            pass
    _shutdown_socket(getattr(connection, "sock", None))


class IoAbort:
    """The connections of one TV operation, shut down together on abort."""

    def __init__(self, name: str = "") -> None:
        self.name = name
        self._lock = threading.Lock()
        self._tracked: list[Any] = []
        self.aborted = False

    def track(self, obj: Any) -> Any:
        """Remember a client or socket; shut it at once when already aborted."""
        with self._lock:
            if not self.aborted:
                self._tracked.append(obj)
                return obj
        _shutdown_client(obj)
        return obj

    def check(self) -> None:
        """Raise ``IoAborted`` when this operation was aborted."""
        if self.aborted:
            raise IoAborted(f"{self.name or 'TV operation'} was aborted")

    def abort(self) -> None:
        """Shut down every tracked connection; later ones are shut on sight."""
        with self._lock:
            self.aborted = True
            tracked, self._tracked = self._tracked, []
        for obj in tracked:
            _shutdown_client(obj)
        if tracked:
            _LOGGER.debug("Aborted %d connection(s) of %s", len(tracked), self.name)


def current() -> IoAbort | None:
    return CURRENT.get()


class RecoverableLock:
    """An ``asyncio.Lock`` that recovery can release from outside its holder.

    Used as ``async with lock:`` like ``asyncio.Lock``. ``force_release()``
    starts a new epoch and frees the lock; the holder that entered in the old
    epoch then skips its own release, so it cannot free a later holder's lock.
    """

    def __init__(self) -> None:
        import asyncio

        self._asyncio = asyncio
        self._lock = asyncio.Lock()
        self._epoch = 0
        self._entered: dict[Any, int] = {}
        self.held_since: float | None = None

    def locked(self) -> bool:
        return self._lock.locked()

    async def acquire(self) -> bool:
        from time import monotonic

        await self._lock.acquire()
        self._entered[self._asyncio.current_task()] = self._epoch
        self.held_since = monotonic()
        return True

    def release(self) -> None:
        epoch = self._entered.pop(self._asyncio.current_task(), None)
        if epoch is not None and epoch != self._epoch:
            # Recovery already freed this hold; the lock now belongs to others.
            return
        self.held_since = None
        self._lock.release()

    async def __aenter__(self) -> None:
        await self.acquire()

    async def __aexit__(self, *_exc: object) -> None:
        self.release()

    def force_release(self) -> bool:
        """Free the lock now (recovery only); True when it was held."""
        if not self._lock.locked():
            return False
        self._epoch += 1
        self.held_since = None
        self._lock.release()
        return True
