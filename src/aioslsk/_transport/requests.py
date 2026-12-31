"""The request registry: waiting for the reply to what was sent

.. code-block:: python

    async with requests.expect(m.GetUserStatus.Response, key='alice') as exp:
        link.send_nowait(m.GetUserStatus.Request('alice'))
        reply = await exp.wait(timeout=10)

The registration is complete before the caller can send, and it is removed
when the block is left whatever happens. A reply wakes everyone who waits for
the same one. Server expectations belong to the connection they were made in
(the generation), so a reply of one session cannot wake a request of the next
and closing a connection fails only its own requests. Peer expectations belong
to the name of the peer: it may answer over another connection
"""

from __future__ import annotations

import asyncio
from collections import defaultdict
from collections.abc import Callable, Hashable
import itertools
from types import TracebackType
from typing import Any, Generic, Self, TypeVar, cast

from .._util.clock import Clock, SystemClock
from .._util.log import FieldLogger
from .._util.waiters import Expectation, KeyedWaiters
from ..protocol import messages as m
from ..protocol.codec import Channel, message_class
from ..protocol.primitives import MessageDataclass
from .bodies import BodyExpectation, BodyReceiver, BodySink, Skip
from .connection import MessageConnection

__all__ = [
    'KEYS',
    'NO_KEY',
    'PredicateError',
    'RequestExpectation',
    'RequestRegistry',
]

logger = FieldLogger(__name__)

R = TypeVar('R', bound=MessageDataclass)

NO_KEY: Hashable = ('no key',)
"""The key of a request that is matched by type alone"""

# How to extract the key from a reply that can be waited for. Fields are
# looked up by name, a tuple of names makes a tuple key. A type that is not
# listed has no key
KEYS: dict[type[MessageDataclass], tuple[str, ...]] = {
    m.AddUser.Response: ('username',),
    m.CannotConnect.Response: ('ticket',),
    m.CannotCreateRoom.Response: ('room',),
    m.GetItemRecommendations.Response: ('item',),
    m.GetItemSimilarUsers.Response: ('item',),
    m.GetPeerAddress.Response: ('username',),
    m.GetUserInterests.Response: ('username',),
    m.GetUserStats.Response: ('username',),
    m.GetUserStatus.Response: ('username',),
    m.JoinRoom.Response: ('room',),
    m.LeaveRoom.Response: ('room',),
    m.NewPassword.Response: ('password',),
    m.PeerDirectoryContentsReply.Request: ('ticket',),
    m.PeerPlaceInQueueReply.Request: ('filename',),
    m.PeerTransferReply.Request: ('ticket',),
    m.PrivateRoomGrantMembership.Response: ('room', 'username'),
    m.PrivateRoomGrantOperator.Response: ('room', 'username'),
    m.PrivateRoomMembershipRevoked.Response: ('room',),
    m.PrivateRoomRevokeMembership.Response: ('room', 'username'),
    m.PrivateRoomRevokeOperator.Response: ('room', 'username'),
    m.RoomChatMessage.Response: ('room', 'username', 'message'),
    m.RoomTickerAdded.Response: ('room', 'username', 'ticker'),
    m.TogglePrivateRoomInvites.Response: ('enabled',),
}

IN_PIECES: frozenset[type[MessageDataclass]] = frozenset({m.PeerSharesReply.Request})
"""Messages that are large and that nobody handles but who asked for them"""

_Scope = tuple[Hashable, ...]
_Key = tuple[_Scope, type, Hashable]


def message_key(message: MessageDataclass) -> Hashable:
    """The key a reply is waited for by, :data:`NO_KEY` if its type has none"""
    fields = KEYS.get(type(message))
    if fields is None:
        return NO_KEY
    values = tuple(getattr(message, name) for name in fields)
    return cast(Hashable, values[0] if len(values) == 1 else values)


class PredicateError(Exception):
    """A predicate raised, which is not something that went wrong with the
    request. Its own error can look like that, so it is kept apart
    """

    def __init__(self, error: BaseException) -> None:
        super().__init__(repr(error))
        self.error: BaseException = error


class RequestExpectation(Generic[R]):
    """A registered wish for a reply, see :meth:`RequestRegistry.expect`"""

    def __init__(
        self,
        registry: RequestRegistry,
        inner: Expectation[_Key, MessageDataclass],
        predicate: tuple[type, Callable[[Any], bool], _Key] | None,
    ) -> None:
        self._registry: RequestRegistry = registry
        self._inner: Expectation[_Key, MessageDataclass] = inner
        self._predicate: tuple[type, Callable[[Any], bool], _Key] | None = predicate

    async def __aenter__(self) -> Self:
        if self._predicate is not None:
            msg_type, where, key = self._predicate
            self._registry._predicates[msg_type].append((where, key))
        await self._inner.__aenter__()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        try:
            await self._inner.__aexit__(exc_type, exc, tb)
        finally:
            if self._predicate is not None:
                msg_type, where, key = self._predicate
                entries = self._registry._predicates[msg_type]
                entries.remove((where, key))
                if not entries:
                    del self._registry._predicates[msg_type]

    @property
    def expectation(self) -> Expectation[Any, Any]:
        """The underlying expectation, for :func:`.wait_first`"""
        return self._inner

    async def wait(self, timeout: float | None = None) -> R:
        """Wait for the reply

        :raise TimeoutError: nothing came within ``timeout`` seconds
        :raise ConnectionLost: the server connection closed first
        :raise PredicateError: the predicate raised
        :raise HandlerAwaitError: called from a message handler, in strict mode
        """
        reply = await self._inner.wait(timeout)
        return cast(R, reply)


class RequestRegistry:
    """Replies that someone is waiting for, by connection, type and key"""

    def __init__(self, clock: Clock | None = None, *, strict: bool = False) -> None:
        self._waiters: KeyedWaiters[_Key, MessageDataclass] = KeyedWaiters(clock, strict=strict)
        self._clock: Clock = clock if clock is not None else SystemClock()
        self._bodies: dict[tuple[str, type], BodyExpectation] = {}
        self._predicates: defaultdict[type, list[tuple[Callable[[Any], bool], _Key]]] = defaultdict(list)
        self._unique: itertools.count[int] = itertools.count()
        self._generation: int = 0

    def __len__(self) -> int:
        """Number of expectations, which is what has to be empty after a test"""
        return len(self._waiters) + len(self._bodies)

    @property
    def generation(self) -> int:
        """The server session that new server expectations belong to"""
        return self._generation

    def begin_session(self) -> int:
        """Start a new server session and return its generation"""
        self._generation += 1
        return self._generation

    def expect(
        self,
        msg_type: type[R],
        *,
        peer: str | None = None,
        key: Hashable = NO_KEY,
        where: Callable[[R], bool] | None = None,
    ) -> RequestExpectation[R]:
        """Register the wish for a reply, to be used as an ``async with`` block

        :param peer: the user that sends the reply, for a message from a peer.
            Without it the reply comes from the server
        :param key: what identifies the reply, see :data:`KEYS`
        :param where: a predicate on the reply, for requests where the key is
            not enough (``client.raw``). Only the replies of the type are
            tested, by the task that reads the connection
        :raise ValueError: the reply is one of :data:`IN_PIECES`
        """
        if msg_type in IN_PIECES:
            raise ValueError(f"{msg_type.__qualname__} is only received in pieces")

        scope: _Scope = ('server', self._generation) if peer is None else ('peer', peer)

        if where is None:
            return RequestExpectation(self, self._waiters.expect((scope, msg_type, key)), None)

        unique: _Key = (scope, msg_type, ('where', next(self._unique)))
        return RequestExpectation(self, self._waiters.expect(unique), (msg_type, where, unique))

    def expect_body(self, msg_type: type[MessageDataclass], *, peer: str, receiver: BodyReceiver) -> BodyExpectation:
        """Register the wish for a large reply that is taken in pieces, to be
        used as an ``async with`` block. There is one at a time for a user: the
        reply does not say what it is the answer to

        :param msg_type: one of :data:`IN_PIECES`
        """
        if msg_type not in IN_PIECES:
            raise ValueError(f"{msg_type.__qualname__} is not received in pieces")

        return BodyExpectation(self, self._clock, msg_type, peer, receiver)

    def body_sink(self, connection: MessageConnection, message_id: int, size: int) -> BodySink | None:
        """Where the body of a message goes that begins to come in

        :param size: bytes of the body
        :return: ``None`` for a message that is read as a whole
        """
        msg_type = message_class(connection.kind, message_id)
        if msg_type is None or msg_type not in IN_PIECES or connection.username is None:
            return None

        if connection.closed.done():
            # What was read before it was closed. Who closed it does not want
            # to hear from it
            return Skip()

        expectation = self._bodies.get((connection.username, msg_type))
        if expectation is not None:
            return expectation.begin(connection, size)

        logger.debug("%s ignored unrequested message : %s", connection, msg_type.__qualname__)
        return Skip()

    def _add_body(self, expectation: BodyExpectation) -> None:
        key = expectation.peer, expectation.msg_type
        if key in self._bodies:
            raise RuntimeError(f"{expectation.peer} was already asked for {expectation.msg_type.__qualname__}")

        self._bodies[key] = expectation

    def _remove_body(self, expectation: BodyExpectation) -> None:
        del self._bodies[expectation.peer, expectation.msg_type]

    def resolve(self, message: MessageDataclass, connection: MessageConnection) -> int:
        """Wake everyone who waits for ``message``

        :return: the number of waiters woken
        """
        if connection.kind is Channel.SERVER:
            scope: _Scope = ('server', connection.generation)
        elif connection.username is not None:
            scope = ('peer', connection.username)
        else:
            return 0

        msg_type = type(message)
        woken = 0
        key = message_key(message)
        if key is not NO_KEY:
            woken += self._waiters.resolve((scope, msg_type, key), message)
        woken += self._waiters.resolve((scope, msg_type, NO_KEY), message)

        for where, unique in list(self._predicates.get(msg_type, ())):
            if unique[0] != scope:
                continue
            try:
                matches = bool(where(message))

            except (Exception, asyncio.CancelledError) as exc:
                # The one who waits is the one who wrote it. It is not this
                # task that was cancelled: that only happens where it waits
                self._waiters.fail(unique, PredicateError(exc))
                continue

            if matches:
                woken += self._waiters.resolve(unique, message)

        return woken

    def pending_for_peer(self, username: str) -> int:
        """Number of requests that wait for a reply from a peer"""
        scope: _Scope = ('peer', username)
        waiting = sum(1 for key in self._waiters.keys() if key[0] == scope)
        return waiting + sum(1 for peer, _ in self._bodies if peer == username)

    def fail_peers(self, exc: BaseException) -> int:
        """Fail every expectation of a reply from a peer

        A peer may answer over another connection, so closing one connection
        does not end a request. This is for when nothing can answer any more

        :return: the number of expectations that were failed
        """
        for expectation in self._bodies.values():
            expectation.fail(exc)

        failed = sum(self._waiters.fail(key, exc) for key in self._waiters.keys() if key[0][0] == 'peer')
        return failed + len(self._bodies)

    def fail_server(self, generation: int, exc: BaseException) -> int:
        """Fail every expectation of a server session, all at once

        :return: the number of expectations that were failed
        """
        scope: _Scope = ('server', generation)
        return sum(self._waiters.fail(key, exc) for key in self._waiters.keys() if key[0] == scope)
