"""``client.raw``: messages of the protocol as they are

This is provisional: the message classes in ``aioslsk.protocol`` can change in
a minor version
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from types import TracebackType
from typing import Any, Generic, Protocol, Self, TypeVar, cast

from .._model.enums import OverflowPolicy
from .._model.events import Event
from ..protocol import messages as m
from ..protocol.codec import Channel, message_classes
from ..protocol.primitives import MessageDataclass
from .bus import EventBus, EventStream
from .run import RunAccess

__all__ = ['Raw', 'RawMessage', 'RawObservers', 'RawStream']

M = TypeVar('M', bound=MessageDataclass)
R = TypeVar('R', bound=MessageDataclass)

SERVER_TIMEOUT: float = 10
"""Seconds to wait for an answer of the server by default"""
PEER_TIMEOUT: float = 30
"""Seconds to wait for an answer of a user by default"""
OBSERVE_MAXSIZE: int = 256
"""Messages that wait to be read by default. It is less than for events, a
message can hold a picture or the results of a search
"""
NOT_SEEN: frozenset[type[MessageDataclass]] = frozenset({m.Login.Response})
"""Messages that are read before anybody can ask for them"""
TOO_LARGE: frozenset[type[MessageDataclass]] = frozenset({m.PeerSharesReply.Request})
"""Messages that are never read as a whole"""
INSTEAD: str = 'use client.users.browse() or open_shares()'
COORDINATED: frozenset[type[MessageDataclass]] = frozenset({m.PeerSharesRequest.Request})
"""Questions of which the answer does not tell what it is the answer to, so
only one can be asked at a time
"""
TO_SERVER: frozenset[type[MessageDataclass]] = frozenset(message_classes(Channel.SERVER, from_server=False).values())
TO_PEER: frozenset[type[MessageDataclass]] = frozenset(message_classes(Channel.PEER).values())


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
        self.streams: set[RawStream[Any]] = set()

    def is_wanted(self, message_type: type[MessageDataclass]) -> bool:
        return any(stream._wants(message_type) for stream in self.streams)

    def seen(self, message: MessageDataclass, channel: Channel, username: str | None) -> None:
        """A message came in and its owner handled it"""
        if self.streams and self.is_wanted(type(message)):
            self.bus.publish(_Observed(message, channel, username))

    async def close(self) -> None:
        """End the streams, what is queued can still be read"""
        await self.bus.close(0)


class RawStream(Generic[M]):
    """Messages as they come in, see :meth:`Raw.observe`

    Use it with ``async with``: it starts when the block is entered. It ends
    when the block is left, when the client stops, or when it fell behind with
    :attr:`.OverflowPolicy.RAISE`, in which case the next read raises
    :class:`.SubscriptionOverflowError`
    """

    def __init__(
        self, observers: RawObservers, types: tuple[type[M], ...], maxsize: int, overflow: OverflowPolicy
    ) -> None:
        self._observers: RawObservers = observers
        self._types: frozenset[type[M]] = frozenset(types)
        self._stream: EventStream[Event] = observers.bus.stream((_Observed,), self._is_wanted, maxsize, overflow)

    def __repr__(self) -> str:
        return f"<RawStream {', '.join(sorted(t.__qualname__ for t in self._types))}>"

    @property
    def dropped(self) -> int:
        """Messages that were discarded because the queue was full"""
        return self._stream.dropped

    async def __aenter__(self) -> Self:
        await self._stream.__aenter__()
        self._observers.streams.add(self)
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self._stream.cancel()
        self._observers.streams.discard(self)

    def __aiter__(self) -> AsyncIterator[RawMessage[M]]:
        return self

    async def __anext__(self) -> RawMessage[M]:
        observed = cast(_Observed, await self._stream.__anext__())
        return RawMessage(cast(M, observed.message), observed.channel, observed.username)

    def _wants(self, message_type: type[MessageDataclass]) -> bool:
        """Whether it still takes messages of this class"""
        return self._stream.active and message_type in self._types

    def _is_wanted(self, event: Event) -> bool:
        return type(cast(_Observed, event).message) in self._types


class Raw:
    """Send, ask and see messages that the rest of the client does not cover

    Provisional: the message classes can change in a minor version. The client
    does not take notice of what is sent here, use the other parts of it for
    what they can do. What comes in is handled as always, also when it is the
    answer to a question that was asked here::

        from aioslsk.protocol import messages as m

        await client.raw.send_server(m.SetStatus.Request(status=2))

    Only messages of ``aioslsk.protocol`` can be sent, and only to where they
    belong: the same number is another message elsewhere. The library uses the
    messages that come in too, do not change them

    :param access: gives the run that is current
    """

    def __init__(self, access: RunAccess[RawRun], observers: RawObservers) -> None:
        self._access: RunAccess[RawRun] = access
        self._observers: RawObservers = observers

    # Sending

    async def send_server(self, *messages: MessageDataclass) -> None:
        """Send messages to the server, in order

        :raise ValueError: one of them is not for the server, none is sent
        :raise NotConnectedError: there is no connection to the server
        :raise ClientStoppedError: the client is stopped or stopping
        """
        _check_outgoing(messages, TO_SERVER, 'the server')
        await self._access.current().raw.send_server(*messages)

    async def send_peer(self, username: str, *messages: MessageDataclass) -> None:
        """Send messages to a user, over a connection that is there or one that
        is made for it

        :raise ValueError: one of them is not for a user, or it asks for the
            list of shares, see :meth:`request_peer`. None is sent
        :raise PeerError: the user could not be reached, also because there is
            no connection to the server, or the connection was lost
        :raise ClientStoppedError: the client is stopped or stopping
        """
        _check_outgoing(messages, TO_PEER, 'a user')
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
            default every one is. What it raises ends the request. It holds up
            the connection, so it has to be quick
        :param timeout: seconds to wait for the answer
        :raise ValueError: ``message`` is not for the server, or ``expect`` is
            not something that it sends
        :raise RequestTimeoutError: no answer came in time
        :raise NotConnectedError: there is no connection to the server, or it
            was lost while the request waited. The server may have received it
        :raise ClientStoppedError: the client is stopped or stopping
        """
        _check_outgoing((message,), TO_SERVER, 'the server')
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
        :meth:`request_server`. The list of shares cannot be asked for here:
        nothing in it tells which question it answers, so it would get in the
        way of :meth:`.Users.browse` and :meth:`.Users.open_shares`

        :param expect: the class of the answer. What peers send each other is
            always a ``Request``, also when it is an answer
        :param match: tells whether a message of that class is the answer, by
            default every one is. What it raises ends the request. It holds up
            the connection, so it has to be quick
        :param timeout: seconds to wait for the answer, once the message is sent
        :raise ValueError: ``message`` is not for a user, ``expect`` is not
            something that a user sends, or one of them is the list of shares
        :raise RequestTimeoutError: no answer came in time
        :raise PeerError: the user could not be reached, also because there is
            no connection to the server, or the connection was lost while
            sending
        :raise ClientStoppedError: the client is stopped or stopping
        """
        _check_outgoing((message,), TO_PEER, 'a user')
        _check_incoming(expect, (Channel.PEER,))
        return await self._access.current().raw.request_peer(username, message, expect, match, timeout)

    # Seeing what comes in

    def observe(
        self,
        *message_types: type[M],
        maxsize: int = OBSERVE_MAXSIZE,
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

        :param maxsize: how many messages wait to be read. They are counted and
            not measured, and one with a picture or many files can be large
        :param overflow: what happens when there are more: the next read raises
            :class:`.SubscriptionOverflowError` by default. There is nothing to
            coalesce
        :raise TypeError: no type was given
        :raise ValueError: one of them never comes in, or cannot be observed: the
            answer to the login, and the list of shares, which can be too large
            to keep. Or ``overflow`` is ``COALESCE``
        """
        if not message_types:
            raise TypeError("give at least one message class")

        for message_type in message_types:
            _check_incoming(message_type, (Channel.SERVER, Channel.PEER, Channel.DISTRIBUTED))

        if overflow is OverflowPolicy.COALESCE:
            raise ValueError("messages are not merged, use RAISE or DROP_OLDEST instead of COALESCE")

        return RawStream(self._observers, message_types, maxsize, overflow)


def _check_outgoing(
    messages: tuple[MessageDataclass, ...], known: frozenset[type[MessageDataclass]], receiver: str
) -> None:
    """All of them before the first is sent"""
    for message in messages:
        message_type = type(message)
        if message_type not in known:
            raise ValueError(f"{message!r} is not a message that is sent to {receiver}")

        if message_type in COORDINATED:
            raise ValueError(f"{message_type.__qualname__} cannot be sent, {INSTEAD}")


def _check_incoming(message_type: type[MessageDataclass], channels: tuple[Channel, ...]) -> None:
    """A class that never comes in would only be waited for in vain"""
    if message_type in NOT_SEEN or not any(message_type in message_classes(c).values() for c in channels):
        name = getattr(message_type, '__qualname__', repr(message_type))
        raise ValueError(f"{name} is not a message that is received here")

    if message_type in TOO_LARGE:
        raise ValueError(f"{message_type.__qualname__} can be too large to receive as a whole, {INSTEAD}")
