"""The public event bus

:meth:`EventBus.publish` is synchronous and never waits: it puts the event in
the queue of every matching subscription and returns, so the code that
publishes never waits for user code. What a subscription does with its queue
is its own business:

* a callback subscription has a task that calls the callback, one event at a
  time and in order
* a stream is read by the application with ``async for``
* a waiter is a future that ends with the first event that matches

Events are delivered in the order they were published, per subscription. An
event is published after the state change it describes
"""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import AsyncIterator, Awaitable, Callable, Hashable
from dataclasses import dataclass
import inspect
from types import TracebackType
from typing import Generic, Self, TypeVar, cast

from .._model.enums import OverflowPolicy
from .._model.errors import ClientStoppedError, SubscriptionOverflowError
from .._model.events import Event
from .._util.clock import Clock, SystemClock
from .._util.log import FieldLogger
from .._util.tasks import TaskScope

__all__ = [
    'EventBus',
    'EventStream',
    'Events',
    'Subscription',
]

logger = FieldLogger(__name__)

DEFAULT_MAXSIZE: int = 10_000
DROP_WARNING_INTERVAL: int = 10_000
"""Warn about the events a callback loses once in this many"""
CLOSE_GRACE: float = 1
"""Seconds that handlers get to react to being cancelled"""

E = TypeVar('E', bound=Event)
Callback = Callable[[E], Awaitable[None] | None]
Predicate = Callable[[E], bool]
Subject = Callable[[Event], Hashable]
Merge = Callable[[Event, Event], Event]


@dataclass(slots=True)
class _Entry:
    """An event in a queue"""

    event: Event
    subject: Hashable | None
    coalescing: bool


class _Subscription:
    """What every subscription has: the types it listens to and a filter"""

    def __init__(self, bus: EventBus, types: tuple[type[Event], ...], where: Predicate[Event] | None) -> None:
        self._bus: EventBus = bus
        self._types: tuple[type[Event], ...] = types
        self._where: Predicate[Event] | None = where
        self._attached: bool = False
        self._finished: bool = False

    @property
    def active(self) -> bool:
        """Whether events still come in"""
        return self._attached and not self._finished

    def _attach(self) -> None:
        if self._attached:
            raise RuntimeError("the subscription was used already")
        self._attached = True
        self._bus._attach(self)

    def _detach(self) -> None:
        self._bus._detach(self)

    def _accepts(self, event: Event) -> bool:
        if self._where is None:
            return True
        try:
            return bool(self._where(event))
        except (Exception, asyncio.CancelledError):
            logger.exception("filter of %r raised an exception for %r", self, event)
            return False

    def _accept(self, event: Event, subject: Hashable | None, coalescing: bool) -> None:
        raise NotImplementedError

    def _end(self) -> None:
        """No events come in any more, what is queued can still be read"""
        self._finished = True
        self._detach()

    def cancel(self) -> None:
        """Stop receiving events. Events that are queued and not delivered
        yet are dropped
        """
        self._end()


class _QueuedSubscription(_Subscription):
    """A bounded queue with an overflow policy"""

    def __init__(
        self,
        bus: EventBus,
        types: tuple[type[Event], ...],
        where: Predicate[Event] | None,
        maxsize: int,
        overflow: OverflowPolicy,
        *,
        can_raise: bool,
    ) -> None:
        super().__init__(bus, types, where)
        if maxsize < 1:
            raise ValueError(f"maxsize must be at least 1, got {maxsize}")
        self.maxsize: int = maxsize
        self.overflow: OverflowPolicy = overflow
        self._can_raise: bool = can_raise
        self._entries: deque[_Entry] = deque()
        # The last queued entry per subject: what a newer progress event may replace
        self._last: dict[Hashable, _Entry] = {}
        self._dropped: int = 0
        self._overflowed: bool = False

    @property
    def dropped(self) -> int:
        """Number of events that were discarded because the queue was full"""
        return self._dropped

    def _accept(self, event: Event, subject: Hashable | None, coalescing: bool) -> None:
        if self._finished:
            return

        if coalescing and subject is not None and self.overflow is OverflowPolicy.COALESCE:
            previous = self._last.get(subject)
            if previous is not None and previous.coalescing and type(previous.event) is type(event):
                # Nothing about this subject was queued after it, so replacing
                # keeps the order of everything that concerns the subject
                previous.event = self._bus.merged(previous.event, event)
                return

        if len(self._entries) >= self.maxsize and not self._make_room():
            return

        entry = _Entry(event, subject, coalescing)
        self._entries.append(entry)
        if subject is not None:
            self._last[subject] = entry
        self._woken()

    def _make_room(self) -> bool:
        """Deal with a full queue, ``False`` if the new event is not queued"""
        drop = self.overflow is OverflowPolicy.DROP_OLDEST or (
            self.overflow is OverflowPolicy.COALESCE and not self._can_raise
        )
        if drop:
            self._take()
            self._dropped += 1
            if self._dropped % DROP_WARNING_INTERVAL == 1:
                logger.warning("%r is falling behind : %d events dropped so far", self, self._dropped)
            return True

        self._overflowed = True
        self._entries.clear()
        self._last.clear()
        self._end()
        self._woken()
        return False

    def _take(self) -> _Entry:
        entry = self._entries.popleft()
        if entry.subject is not None and self._last.get(entry.subject) is entry:
            del self._last[entry.subject]
        return entry

    def _woken(self) -> None:
        """An event was queued, or the subscription ended"""

    def cancel(self) -> None:
        self._entries.clear()
        self._last.clear()
        super().cancel()
        self._woken()


class Subscription(_QueuedSubscription):
    """A callback that receives events, see :meth:`Events.on`

    Usable as a context manager that cancels it on exit
    """

    def __init__(
        self,
        bus: EventBus,
        event_type: type[Event],
        callback: Callback[Event],
        where: Predicate[Event] | None,
        maxsize: int,
        overflow: OverflowPolicy,
    ) -> None:
        if overflow is OverflowPolicy.RAISE:
            raise ValueError("a callback has no reader to raise in, use DROP_OLDEST or COALESCE")
        super().__init__(bus, (event_type,), where, maxsize, overflow, can_raise=False)
        self._callback: Callback[Event] = callback
        self._runner: asyncio.Task[None] | None = None

    def __repr__(self) -> str:
        name = getattr(self._callback, '__qualname__', repr(self._callback))
        return f"<Subscription {self._types[0].__name__} -> {name}>"

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.cancel()

    def _woken(self) -> None:
        if self._entries:
            self._bus._run(self)

    async def _drain(self) -> None:
        try:
            while self._entries:
                event = self._take().event
                try:
                    result = self._callback(event)
                    if inspect.isawaitable(result):
                        await result
                except Exception:
                    logger.exception("%r raised an exception for %r", self, event)
        finally:
            self._runner = None


class EventStream(_QueuedSubscription, Generic[E]):
    """The events of one or more types as an async iterator, see
    :meth:`Events.stream`

    Use it with ``async with``: the subscription starts when the block is
    entered. It ends when the block is left, when the client stops and
    delivered what was queued, or when it fell behind with
    :attr:`.OverflowPolicy.RAISE`, in which case the next read raises
    :class:`.SubscriptionOverflowError`
    """

    def __init__(
        self,
        bus: EventBus,
        types: tuple[type[Event], ...],
        where: Predicate[Event] | None,
        maxsize: int,
        overflow: OverflowPolicy,
    ) -> None:
        super().__init__(bus, types, where, maxsize, overflow, can_raise=True)
        self._ready: asyncio.Event = asyncio.Event()
        self._reported: bool = False

    def __repr__(self) -> str:
        return f"<EventStream {', '.join(t.__name__ for t in self._types)}>"

    async def __aenter__(self) -> Self:
        # Nothing waits between this and the first line of the block, so no
        # event can be published in between
        self._attach()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.cancel()

    def __aiter__(self) -> AsyncIterator[E]:
        return self

    async def __anext__(self) -> E:
        if not self._attached:
            raise RuntimeError("use the stream in 'async with' before reading it")

        while True:
            if self._overflowed and not self._reported:
                self._reported = True
                raise SubscriptionOverflowError(self.maxsize)
            if self._entries:
                event = self._take().event
                return cast(E, event)
            if self._finished:
                raise StopAsyncIteration

            self._ready.clear()
            await self._ready.wait()

    def _woken(self) -> None:
        self._ready.set()


class _Waiter(_Subscription):
    """Ends with the first event that matches"""

    def __init__(self, bus: EventBus, event_type: type[Event], where: Predicate[Event] | None) -> None:
        super().__init__(bus, (event_type,), where)
        self.future: asyncio.Future[Event] = asyncio.get_running_loop().create_future()

    def _accept(self, event: Event, subject: Hashable | None, coalescing: bool) -> None:
        if not self.future.done():
            self.future.set_result(event)
        self._end()

    def _accepts(self, event: Event) -> bool:
        if self._where is None:
            return True
        try:
            return bool(self._where(event))
        except (Exception, asyncio.CancelledError) as exc:
            # The one who waits is the one who wrote the filter
            if not self.future.done():
                # A future does not take a StopIteration
                self.future.set_exception(RuntimeError(repr(exc)) if isinstance(exc, StopIteration) else exc)
            self._end()
            return False


class EventBus:
    """Delivers events to the subscriptions that listen to their class or to
    a base class of it

    :param clock: the clock of ``wait_for`` timeouts and of the close deadline
    """

    def __init__(self, clock: Clock | None = None, *, strict: bool = False) -> None:
        self.strict: bool = strict
        self._clock: Clock = clock if clock is not None else SystemClock()
        self._subscriptions: dict[type[Event], list[_Subscription]] = {}
        self._scope: TaskScope | None = None
        self._mro: dict[type[Event], tuple[type[Event], ...]] = {}
        self._subjects: dict[type[Event], Subject] = {}
        self._coalescing: dict[type[Event], Merge | None] = {}
        self._runners: set[asyncio.Task[None]] = set()
        """The tasks that are calling callbacks"""

    def __len__(self) -> int:
        """Number of subscriptions"""
        return len({id(sub) for subs in self._subscriptions.values() for sub in subs})

    def set_subject(self, base: type[Event], subject: Subject) -> None:
        """Tell what the events of ``base`` and its subclasses are about, such
        as the id of a transfer

        An event that replaces an older one of its class about the same
        subject needs it, and so does every event that is not allowed to be
        overtaken by such a replacement
        """
        self._subjects[base] = subject
        self._mro.clear()

    def set_coalescing(self, event_type: type[Event], merge: Merge | None = None) -> None:
        """A queued event of this class is replaced by a newer one about the
        same subject, for subscriptions that coalesce

        :param merge: ``merge(queued, new)`` makes what replaces the queued
            event the sum of both, instead of only the new one. For an event
            that carries more than one subject, such as a batch of progress
            updates
        """
        self._coalescing[event_type] = merge

    def merged(self, queued: Event, new: Event) -> Event:
        """What replaces ``queued`` when ``new`` takes its place"""
        merge = self._coalescing.get(type(new))
        return new if merge is None else merge(queued, new)

    def publish(self, event: Event) -> None:
        """Queue ``event`` with every subscription that listens to it

        Never waits and never raises because of a subscription
        """
        classes = self._classes(type(event))
        subject_fn = next((self._subjects[cls] for cls in classes if cls in self._subjects), None)
        subject = subject_fn(event) if subject_fn is not None else None
        coalescing = any(cls in self._coalescing for cls in classes)

        seen: set[int] = set()
        for cls in classes:
            for subscription in tuple(self._subscriptions.get(cls, ())):
                if id(subscription) in seen:
                    continue
                seen.add(id(subscription))
                if subscription._accepts(event):
                    subscription._accept(event, subject, coalescing)

    async def wait_for(self, event_type: type[Event], where: Predicate[Event] | None, timeout: float | None) -> Event:
        """The next event of ``event_type`` that matches ``where``

        :raise TimeoutError: no such event came within ``timeout`` seconds
        :raise ClientStoppedError: the bus was closed while waiting
        """
        self._check_type(event_type)
        waiter = _Waiter(self, event_type, where)
        waiter._attach()
        try:
            return await self._clock.wait_for(waiter.future, timeout)
        finally:
            waiter.cancel()

    def subscribe(
        self,
        event_type: type[Event],
        callback: Callback[Event],
        where: Predicate[Event] | None,
        maxsize: int,
        overflow: OverflowPolicy,
    ) -> Subscription:
        self._check_type(event_type)
        subscription = Subscription(self, event_type, callback, where, maxsize, overflow)
        subscription._attach()
        return subscription

    def stream(
        self,
        event_types: tuple[type[Event], ...],
        where: Predicate[Event] | None,
        maxsize: int,
        overflow: OverflowPolicy,
    ) -> EventStream[Event]:
        if not event_types:
            raise TypeError("give at least one event class")
        for event_type in event_types:
            self._check_type(event_type)
        return EventStream(self, event_types, where, maxsize, overflow)

    def delivering(self) -> bool:
        """Whether the caller is running in a callback of a subscription

        Such a caller must not wait for :meth:`close`, which waits for it
        """
        current = asyncio.current_task()
        return current is not None and current in self._runners

    async def close(self, timeout: float) -> None:
        """Deliver what is queued, for at most ``timeout`` seconds, and end
        the streams

        Callback subscriptions stay registered, they receive what is
        published from now on
        """
        subscriptions = {id(sub): sub for subs in self._subscriptions.values() for sub in subs}.values()
        for subscription in tuple(subscriptions):
            if isinstance(subscription, EventStream):
                subscription._end()
                subscription._woken()
            elif isinstance(subscription, _Waiter):
                if not subscription.future.done():
                    subscription.future.set_exception(ClientStoppedError("the client stopped"))
                subscription._end()

        scope = self._scope
        if scope is None:
            return

        runners = [sub._runner for sub in subscriptions if isinstance(sub, Subscription) and sub._runner is not None]
        if runners:
            try:
                async with self._clock.timeout(timeout):
                    await asyncio.wait(runners)
            except TimeoutError:
                logger.warning("event callbacks still running after %s seconds, cancelling them", timeout)

        self._scope = None
        await scope.close(CLOSE_GRACE)

    def _classes(self, event_type: type[Event]) -> tuple[type[Event], ...]:
        classes = self._mro.get(event_type)
        if classes is None:
            classes = tuple(cls for cls in event_type.__mro__ if issubclass(cls, Event))
            self._mro[event_type] = classes
        return classes

    @staticmethod
    def _check_type(event_type: object) -> None:
        if not (isinstance(event_type, type) and issubclass(event_type, Event)):
            raise TypeError(f"expected an event class, got {event_type!r}")

    def _attach(self, subscription: _Subscription) -> None:
        for event_type in subscription._types:
            self._subscriptions.setdefault(event_type, []).append(subscription)

    def _detach(self, subscription: _Subscription) -> None:
        for event_type in subscription._types:
            subscriptions = self._subscriptions.get(event_type)
            if subscriptions is not None and subscription in subscriptions:
                subscriptions.remove(subscription)
                if not subscriptions:
                    del self._subscriptions[event_type]

    def _run(self, subscription: Subscription) -> None:
        """Make sure the callback of ``subscription`` is being called for what
        is queued
        """
        runner = subscription._runner
        if runner is not None and not runner.done():
            return

        if self._scope is None or self._scope.closing:
            self._scope = TaskScope('events', strict=self.strict, clock=self._clock)
        runner = self._scope.spawn(subscription._drain(), name='callback')
        subscription._runner = runner
        self._runners.add(runner)
        runner.add_done_callback(self._runners.discard)


class Events:
    """Subscriptions to the events of a client, ``client.events``

    Three ways to receive events, all on the same mechanism. An event
    reaches a subscription to its class and to any base class of it, so a
    subscription to a category receives all the events in it. Events are
    delivered in the order they were published. An event is published after
    the state change it describes, so a handler that reads the client sees
    the state at least as new as the event
    """

    def __init__(self, bus: EventBus) -> None:
        self._bus: EventBus = bus

    def on(
        self,
        event_type: type[E],
        callback: Callback[E],
        *,
        where: Predicate[E] | None = None,
        maxsize: int = DEFAULT_MAXSIZE,
        overflow: OverflowPolicy = OverflowPolicy.DROP_OLDEST,
    ) -> Subscription:
        """Call ``callback`` for every event of ``event_type``

        The callback is a function or a coroutine function. A subscription
        has one task, so the callbacks of one subscription run one at a time
        and a slow one only delays itself. A function that is called blocks
        the loop while it runs, so it has to be quick. Events that arrive
        while the callback is busy wait in a queue of ``maxsize`` events and
        the oldest are dropped when it is full. What the callback raises is
        logged

        The subscription stays until it is cancelled with
        :meth:`.Subscription.cancel`, or used as a context manager

        :param where: only events for which this returns true are delivered
        :raise ValueError: ``overflow`` is :attr:`.OverflowPolicy.RAISE`,
            which needs a reader to raise in
        """
        return self._bus.subscribe(
            event_type, cast(Callback[Event], callback), cast(Predicate[Event] | None, where), maxsize, overflow
        )

    def stream(
        self,
        *event_types: type[E],
        where: Predicate[E] | None = None,
        maxsize: int = DEFAULT_MAXSIZE,
        overflow: OverflowPolicy = OverflowPolicy.RAISE,
    ) -> EventStream[E]:
        """One ordered stream of the events of several types::

            async with client.events.stream(TransferEvent, RoomEvent) as stream:
                async for event in stream:
                    ...

        The stream ends when the client stops, after what is queued has been
        read. With the default policy it ends in
        :class:`.SubscriptionOverflowError` when it falls behind. To read the
        state and then follow the changes, subscribe first and read the
        state straight after, without waiting in between: nothing is
        published in between
        """
        stream = self._bus.stream(event_types, cast(Predicate[Event] | None, where), maxsize, overflow)
        return cast(EventStream[E], stream)

    async def wait_for(
        self,
        event_type: type[E],
        *,
        where: Predicate[E] | None = None,
        timeout: float | None = None,
    ) -> E:
        """The next event of ``event_type`` for which ``where`` is true

        An event that was published before the call is not seen

        :raise TimeoutError: none came within ``timeout`` seconds
        :raise ClientStoppedError: the client stopped while waiting
        """
        event = await self._bus.wait_for(event_type, cast(Predicate[Event] | None, where), timeout)
        return cast(E, event)
