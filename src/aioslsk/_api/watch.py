"""The handle of a watch on a user"""

from __future__ import annotations

from collections.abc import Callable
from types import TracebackType
from typing import Self
import weakref

from .._model.users import UserSnapshot
from .._util.log import FieldLogger

__all__ = ['Watch']

logger = FieldLogger(__name__)


class _State:
    """What the handle and its finalizer share, the finalizer cannot hold the
    handle
    """

    __slots__ = ('closed',)

    def __init__(self) -> None:
        self.closed: bool = False


def _warn_unclosed(username: str, state: _State) -> None:
    if not state.closed:
        logger.warning(
            "watch on %r was discarded without cancel(), the user remains tracked",
            username,
            extra={'username': username},
        )


class Watch:
    """A wish to follow a user, held until it is cancelled

    The server tells about the status and the stats of a followed user, so
    ``snapshot()`` has them. Several watches on the same user are counted: the
    user is followed until the last one is cancelled. A watch stays valid when
    the connection to the server is lost, it follows the user again after the
    reconnect

    The watch is not released when the handle is dropped, cancel it or use it
    as a context manager
    """

    __slots__ = ('__weakref__', '_finalizer', '_release', '_snapshot', '_state', '_username')

    def __init__(
        self,
        username: str,
        snapshot: Callable[[str], UserSnapshot | None],
        release: Callable[[str], None],
    ) -> None:
        self._username: str = username
        self._snapshot: Callable[[str], UserSnapshot | None] = snapshot
        self._release: Callable[[str], None] = release
        self._state: _State = _State()
        self._finalizer: weakref.finalize[..., object] = weakref.finalize(self, _warn_unclosed, username, self._state)

    def __repr__(self) -> str:
        return f"<Watch {self._username!r}{' cancelled' if self._state.closed else ''}>"

    @property
    def username(self) -> str:
        return self._username

    @property
    def active(self) -> bool:
        """The watch was not cancelled"""
        return not self._state.closed

    def snapshot(self) -> UserSnapshot | None:
        """What is known about the user, the same as ``Users.get()``. ``None``
        while there is no connection to the server
        """
        return self._snapshot(self._username)

    async def cancel(self) -> None:
        """Stop watching, the user is followed on for other reasons. Cancelling
        again does nothing
        """
        if self._state.closed:
            return

        self._state.closed = True
        self._finalizer.detach()
        self._release(self._username)

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.cancel()
