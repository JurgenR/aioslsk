"""``client.raw``: messages of the protocol as they are

This is provisional: the message classes in ``aioslsk.protocol`` can change in
a minor version
"""

from __future__ import annotations

from collections import Counter
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from types import TracebackType
from typing import Generic, Protocol, Self, TypeVar, cast

from .._model.enums import OverflowPolicy
from .._model.events import Event
from ..protocol import messages as m
from ..protocol.codec import Channel, message_classes
from ..protocol.primitives import MessageDataclass
from .bus import DEFAULT_MAXSIZE, EventBus, EventStream
from .run import RunAccess

__all__ = ['Raw', 'RawMessage', 'RawObservers', 'RawStream']

M = TypeVar('M', bound=MessageDataclass)
R = TypeVar('R', bound=MessageDataclass)

SERVER_TIMEOUT: float = 10
"""Seconds to wait for an answer of the server by default"""
PEER_TIMEOUT: float = 30
"""Seconds to wait for an answer of a user by default"""
NOT_SEEN: frozenset[type[MessageDataclass]] = frozenset({m.Login.Response})
"""Messages that are read before anybody can ask for them"""
TOO_LARGE: frozenset[type[MessageDataclass]] = frozenset({m.PeerSharesReply.Request})
"""Messages that are only read as a whole for who asked for them"""


@dataclass(frozen=True, slots=True)
class _Observed(Event):
    """What the queue of a :class:`RawStream` holds"""

    message: MessageDataclass
    channel: Channel
    username: str | None


class RawComponent(Protocol):
    async def send_server(self, *messages: MessageDataclass) -> None: ...
    async def send_peer(self, username: str, *messages: MessageDataclass) -> None: ...
    async def request_server(
        self, message: MessageDataclass, expect: type[R], match: Callable[[R], bool] | None, timeout: float
    ) -> R: ...
    async def request_peer(
        self,
        username: str,
        message: MessageDataclass,
        expect: type[R],
        match: Callable[[R], bool] | None,
        timeout: float,
    ) -> R: ...


class RawRun(Protocol):
    """What the facade needs of a run"""

    @property
    def raw(self) -> RawComponent: ...


@dataclass(frozen=True, slots=True)
class RawMessage(Generic[M]):
    """A message that came in

    :param message: the library uses the same object, do not change it
    :param channel: the kind of connection that it came over
    :param username: the user that sent it, ``None`` for the server
    """

    message: M
    channel: Channel
    username: str | None


class RawObservers:
    """The streams that are open, and what they want to see"""

    def __init__(self) -> None:
        self.bus: EventBus = EventBus()
        self.wanted: Counter[type[MessageDataclass]] = Counter()

    def seen(self, message: MessageDataclass, channel: Channel, username: str | None) -> None:
        """A message came in and its owner handled it"""
        if type(message) in self.wanted:
            self.bus.publish(_Observed(message, channel, username))

    async def close(self) -> None:
        """End the streams, what is queued can still be read"""
        await self.bus.close(0)


class RawStream(Generic[M]):
    """Messages as they come in, see :meth:`Raw.observe`

    Use it with ``async with``: it starts when the block is entered. It ends
    when the block is left, when the client stops, or when it fell behind with
    :attr:`OverflowPolicy.RAISE`, in which case the next read raises
    :class:`SubscriptionOverflowError`
    """

    def __init__(
        self, observers: RawObservers, types: tuple[type[M], ...], maxsize: int, overflow: OverflowPolicy
    ) -> None:
        self._observers: RawObservers = observers
        self._types: frozenset[type[M]] = frozenset(types)
        self._entered: bool = False
        self._stream: EventStream[Event] = observers.bus.stream((_Observed,), self._is_wanted, maxsize, overflow)

    def __repr__(self) -> str:
        return f"<RawStream {', '.join(sorted(t.__qualname__ for t in self._types))}>"

    @property
    def dropped(self) -> int:
        """Messages that were discarded because the queue was full"""
        return self._stream.dropped

    async def __aenter__(self) -> Self:
        await self._stream.__aenter__()
        self._entered = True
        self._observers.wanted.update(self._types)
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self._stream.cancel()
        if self._entered:
            self._entered = False
            self._observers.wanted -= Counter(self._types)

    def __aiter__(self) -> AsyncIterator[RawMessage[M]]:
        return self

    async def __anext__(self) -> RawMessage[M]:
        observed = cast(_Observed, await self._stream.__anext__())
        return RawMessage(cast(M, observed.message), observed.channel, observed.username)

    def _is_wanted(self, event: Event) -> bool:
        return type(cast(_Observed, event).message) in self._types


class Raw:
    """Send, ask and see messages that the rest of the client does not cover

    Provisional: the message classes can change in a minor version. Nothing
    here updates what the client knows, use the other parts of the client for
    what they can do::

        from aioslsk.protocol import messages as m

        await client.raw.send_server(m.SetStatus.Request(status=2))

    :param access: gives the run that is current
    """

    def __init__(self, access: RunAccess[RawRun], observers: RawObservers) -> None:
        self._access: RunAccess[RawRun] = access
        self._observers: RawObservers = observers

    # Sending

    async def send_server(self, *messages: MessageDataclass) -> None:
        """Send messages to the server, in order

        :raise NotConnectedError: there is no connection to the server
        :raise ClientStoppedError: the client is stopped or stopping
        """
        await self._access.current().raw.send_server(*messages)

    async def send_peer(self, username: str, *messages: MessageDataclass) -> None:
        """Send messages to a user, over a connection that is there or one that
        is made for it

        :raise PeerError: the user could not be reached, also because there is
            no connection to the server, or the connection was lost
        :raise ClientStoppedError: the client is stopped or stopping
        """
        await self._access.current().raw.send_peer(username, *messages)

    # Asking

    async def request_server(
        self,
        message: MessageDataclass,
        *,
        expect: type[R],
        match: Callable[[R], bool] | None = None,
        timeout: float = SERVER_TIMEOUT,
    ) -> R:
        """Send a message to the server and return the answer::

            reply = await client.raw.request_server(
                m.GetUserStats.Request('alice'),
                expect=m.GetUserStats.Response,
                match=lambda r: r.username == 'alice',
            )

        The first message that matches is the answer, also one that the server
        sends for another reason or as the late answer to an earlier request

        :param expect: the class of the answer
        :param match: tells whether a message of that class is the answer, by
            default every one is. What it raises ends the request
        :param timeout: seconds to wait for the answer
        :raise ValueError: ``expect`` is not something that the server sends
        :raise RequestTimeoutError: no answer came in time
        :raise NotConnectedError: there is no connection to the server, or it
            was lost while the request waited. The server may have received it
        :raise ClientStoppedError: the client is stopped or stopping
        """
        _check_incoming(expect, (Channel.SERVER,))
        return await self._access.current().raw.request_server(message, expect, match, timeout)

    async def request_peer(
        self,
        username: str,
        message: MessageDataclass,
        *,
        expect: type[R],
        match: Callable[[R], bool] | None = None,
        timeout: float = PEER_TIMEOUT,
    ) -> R:
        """Send a message to a user and return the answer, which may come over
        another connection than the one that the question went over

        The first message of this user that matches is the answer, see
        :meth:`request_server`

        :param expect: the class of the answer. What peers send each other is
            always a ``Request``, also when it is an answer
        :param match: tells whether a message of that class is the answer, by
            default every one is. What it raises ends the request
        :param timeout: seconds to wait for the answer, once the message is sent
        :raise ValueError: ``expect`` is not something that a user sends
        :raise RequestTimeoutError: no answer came in time
        :raise PeerError: the user could not be reached, also because there is
            no connection to the server, or the connection was lost while
            sending
        :raise ClientStoppedError: the client is stopped or stopping
        """
        _check_incoming(expect, (Channel.PEER,))
        return await self._access.current().raw.request_peer(username, message, expect, match, timeout)

    # Seeing what comes in

    def observe(
        self,
        *message_types: type[M],
        maxsize: int = DEFAULT_MAXSIZE,
        overflow: OverflowPolicy = OverflowPolicy.RAISE,
    ) -> RawStream[M]:
        """Every message of these types that comes in, from the server and from
        other users, also the ones that the library does nothing with::

            async with client.raw.observe(m.AdminMessage.Response) as messages:
                async for raw in messages:
                    print(raw.message)

        A message is seen after the library handled it. The stream goes on when
        the client connects again, and ends when it stops, after what is queued
        has been read. A stream that is read too slowly does not hold up the
        client, see ``overflow``

        :param maxsize: how many messages wait to be read
        :param overflow: what happens when there are more: the next read raises
            :class:`SubscriptionOverflowError` by default
        :raise TypeError: no type was given
        :raise ValueError: one of them never comes in, or cannot be observed: the
            answer to the login, and the list of shares, which can be too large
            to keep
        """
        if not message_types:
            raise TypeError("give at least one message class")

        for message_type in message_types:
            _check_incoming(message_type, (Channel.SERVER, Channel.PEER, Channel.DISTRIBUTED))
            if message_type in TOO_LARGE:
                raise ValueError(f"{message_type.__qualname__} can be too large to observe, use client.users.browse()")

        return RawStream(self._observers, message_types, maxsize, overflow)


def _check_incoming(message_type: type[MessageDataclass], channels: tuple[Channel, ...]) -> None:
    """A class that never comes in would only be waited for in vain"""
    if message_type in NOT_SEEN or not any(message_type in message_classes(c).values() for c in channels):
        name = getattr(message_type, '__qualname__', repr(message_type))
        raise ValueError(f"{name} is not a message that is received here")
