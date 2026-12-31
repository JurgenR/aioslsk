"""The router: one owner handler per message type

Handlers are registered explicitly, one call per message type. There are no
decorators, so the type checker sees that a handler accepts what it is
registered for
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping
import inspect
from typing import Any, TypeVar

from .._util.log import FieldLogger
from .._util.tasks import dispatch_active
from ..protocol.primitives import MessageDataclass
from .connection import MessageConnection
from .errors import DuplicateOwnerError
from .requests import RequestRegistry

__all__ = ['Handler', 'Router']

logger = FieldLogger(__name__)

M = TypeVar('M', bound=MessageDataclass)

Handler = Callable[[M, MessageConnection], Awaitable[None] | None]


class Router:
    """Gives each message to its owner and then to whoever waits for it

    :param strict: raise the exception of a handler from :meth:`dispatch` and
        make a wait from a handler an error. All tests run strict. Otherwise a
        handler that raises is logged and the reader goes on
    """

    def __init__(self, requests: RequestRegistry, *, strict: bool = False) -> None:
        self.strict: bool = strict
        self._requests: RequestRegistry = requests
        self._handlers: dict[type[MessageDataclass], tuple[Handler[Any], str]] = {}
        self._observer: Callable[[MessageDataclass, MessageConnection], None] | None = None

    def set_observer(self, observer: Callable[[MessageDataclass, MessageConnection], None]) -> None:
        """Call ``observer(message, connection)`` for every message, after its
        owner and whoever waits for it. The observer does not wait or raise
        """
        self._observer = observer

    def register(self, msg_type: type[M], handler: Handler[M], *, owner: str) -> None:
        """Make ``handler`` the owner of ``msg_type``

        :raise DuplicateOwnerError: the type already has an owner
        """
        if msg_type in self._handlers:
            raise DuplicateOwnerError(
                f"{msg_type.__qualname__} is owned by {self._handlers[msg_type][1]!r}, cannot give it to {owner!r}"
            )

        self._handlers[msg_type] = (handler, owner)

    def owners(self) -> Mapping[type[MessageDataclass], str]:
        """Who owns what, to compare with the table of owners"""
        return {msg_type: owner for msg_type, (_, owner) in self._handlers.items()}

    async def dispatch(self, message: MessageDataclass, connection: MessageConnection) -> None:
        """Run the owner of ``message`` and then wake the waiters

        The owner goes first: someone who is woken by a reply sees the state
        that the owner derived from it. A message without an owner is still
        offered to the waiters, and logged when there are none
        """
        entry = self._handlers.get(type(message))
        if entry is not None:
            await self._run(entry, message, connection)

        woken = self._requests.resolve(message, connection)
        if entry is None and not woken:
            logger.debug("%s unhandled message : %s", connection, type(message).__qualname__)

        if self._observer is not None:
            self._observer(message, connection)

    async def _run(
        self,
        entry: tuple[Handler[Any], str],
        message: MessageDataclass,
        connection: MessageConnection,
    ) -> None:
        handler, owner = entry
        token = dispatch_active.set(True)
        try:
            result = handler(message, connection)
            # A task or future that a handler returns is already running, for
            # instance the one it spawned. Waiting for it is what a handler may not do
            if inspect.isawaitable(result) and not isinstance(result, asyncio.Future):
                await result
        except Exception:
            if self.strict:
                raise
            logger.exception("%s handler of %s (%s) failed", connection, type(message).__qualname__, owner)
        finally:
            dispatch_active.reset(token)
