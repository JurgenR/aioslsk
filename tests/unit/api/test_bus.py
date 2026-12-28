"""The event bus: callbacks, streams and waiting for one event"""

import asyncio
from dataclasses import dataclass
import logging

import pytest

from aioslsk._api.bus import EventBus, Events
from aioslsk._model.enums import OverflowPolicy
from aioslsk._model.errors import ClientStoppedError, SubscriptionOverflowError
from aioslsk._model.events import ClientEvent, ClientStateChanged, Event
from aioslsk._util.clock import ManualClock
from tests.waiting import eventually, let_the_loop_run


@dataclass(frozen=True, slots=True)
class Animal(Event):
    pass


@dataclass(frozen=True, slots=True)
class Mammal(Animal):
    name: str = ''


@dataclass(frozen=True, slots=True)
class Fish(Animal):
    name: str = ''


@dataclass(frozen=True, slots=True)
class Plant(Event):
    pass


@dataclass(frozen=True, slots=True)
class Progress(Event):
    key: int
    value: int


@dataclass(frozen=True, slots=True)
class Changed(Event):
    key: int


@dataclass(frozen=True, slots=True)
class Batch(Event):
    keys: tuple[int, ...]


@pytest.fixture
def bus(clock: ManualClock) -> EventBus:
    bus = EventBus(clock, strict=True)
    bus.set_subject(Progress, lambda event: event.key)  # type: ignore[attr-defined]
    bus.set_subject(Changed, lambda event: event.key)  # type: ignore[attr-defined]
    bus.set_coalescing(Progress)
    return bus


@pytest.fixture
def events(bus: EventBus) -> Events:
    return Events(bus)


@pytest.fixture(autouse=True)
async def closed_bus(bus: EventBus):
    yield
    await bus.close(1)


class TestCallbacks:
    async def test_a_callback_receives_the_events_of_its_class(self, bus: EventBus, events: Events):
        received: list[Event] = []
        events.on(Mammal, received.append)

        bus.publish(Mammal('cat'))
        bus.publish(Fish('cod'))
        bus.publish(Plant())
        await eventually(lambda: received)

        assert received == [Mammal('cat')]

    async def test_a_subscription_to_a_category_receives_what_is_in_it(self, bus: EventBus, events: Events):
        received: list[Event] = []
        events.on(Animal, received.append)

        bus.publish(Mammal('cat'))
        bus.publish(Fish('cod'))
        bus.publish(Plant())
        await eventually(lambda: len(received) == 2)

        assert received == [Mammal('cat'), Fish('cod')]

    async def test_an_async_callback_is_awaited(self, bus: EventBus, events: Events):
        received: list[Event] = []

        async def callback(event: Animal) -> None:
            await let_the_loop_run()
            received.append(event)

        events.on(Animal, callback)
        bus.publish(Mammal('a'))
        bus.publish(Mammal('b'))
        await eventually(lambda: len(received) == 2)

        assert received == [Mammal('a'), Mammal('b')]

    async def test_events_arrive_in_the_order_they_were_published(self, bus: EventBus, events: Events):
        received: list[int] = []

        async def callback(event: Progress) -> None:
            await let_the_loop_run()
            received.append(event.value)

        events.on(Progress, callback)
        for n in range(20):
            bus.publish(Progress(n, n))
        await eventually(lambda: len(received) == 20)

        assert received == list(range(20))

    async def test_publishing_neither_waits_nor_calls_the_callback(self, bus: EventBus, events: Events):
        received: list[Event] = []
        events.on(Animal, received.append)

        bus.publish(Mammal('cat'))

        assert received == []

    async def test_the_filter_decides_what_is_delivered(self, bus: EventBus, events: Events):
        received: list[Event] = []
        events.on(Mammal, received.append, where=lambda event: event.name.startswith('c'))

        bus.publish(Mammal('cat'))
        bus.publish(Mammal('dog'))
        bus.publish(Mammal('cow'))
        await eventually(lambda: len(received) == 2)

        assert [event.name for event in received] == ['cat', 'cow']  # type: ignore[attr-defined]

    async def test_a_filter_that_raises_skips_the_event(self, bus: EventBus, events: Events, caplog):
        received: list[Event] = []

        def broken(event: Mammal) -> bool:
            if event.name == 'dog':
                raise RuntimeError("filter")
            return True

        events.on(Mammal, received.append, where=broken)
        with caplog.at_level(logging.ERROR):
            bus.publish(Mammal('dog'))
            bus.publish(Mammal('cat'))
            await eventually(lambda: received)

        assert received == [Mammal('cat')]
        assert 'filter' in caplog.text

    async def test_a_callback_that_raises_is_logged_and_the_next_event_is_still_delivered(
        self, bus: EventBus, events: Events, caplog
    ):
        received: list[Event] = []

        def callback(event: Mammal) -> None:
            if event.name == 'dog':
                raise RuntimeError("callback failed")
            received.append(event)

        events.on(Mammal, callback)
        with caplog.at_level(logging.ERROR):
            bus.publish(Mammal('dog'))
            bus.publish(Mammal('cat'))
            await eventually(lambda: received)

        assert received == [Mammal('cat')]
        assert 'callback failed' in caplog.text
        assert 'dog' in caplog.text

    async def test_a_slow_callback_only_delays_itself(self, bus: EventBus, events: Events):
        release = asyncio.Event()
        fast: list[Event] = []

        async def slow(event: Animal) -> None:
            await release.wait()

        events.on(Animal, slow)
        events.on(Animal, fast.append)

        bus.publish(Mammal('cat'))
        await eventually(lambda: fast)

        assert fast == [Mammal('cat')]
        release.set()

    async def test_a_callback_receives_each_event_once_whatever_the_hierarchy(self, bus: EventBus, events: Events):
        received: list[Event] = []
        events.on(Event, received.append)

        bus.publish(Mammal('cat'))
        await eventually(lambda: received)
        await let_the_loop_run()

        assert received == [Mammal('cat')]

    async def test_cancelling_stops_the_delivery(self, bus: EventBus, events: Events):
        received: list[Event] = []
        subscription = events.on(Animal, received.append)
        subscription.cancel()

        bus.publish(Mammal('cat'))
        await let_the_loop_run()

        assert received == []
        assert not subscription.active
        assert len(bus) == 0

    async def test_a_context_manager_cancels_on_exit(self, bus: EventBus, events: Events):
        received: list[Event] = []
        with events.on(Animal, received.append):
            bus.publish(Mammal('cat'))
            await eventually(lambda: received)
        bus.publish(Mammal('dog'))
        await let_the_loop_run()

        assert received == [Mammal('cat')]
        assert len(bus) == 0

    async def test_a_callback_can_cancel_itself(self, bus: EventBus, events: Events):
        received: list[Event] = []

        def once(event: Animal) -> None:
            received.append(event)
            subscription.cancel()

        subscription = events.on(Animal, once)
        bus.publish(Mammal('a'))
        bus.publish(Mammal('b'))
        await let_the_loop_run()

        assert received == [Mammal('a')]

    async def test_a_callback_can_publish(self, bus: EventBus, events: Events):
        received: list[Event] = []
        events.on(Plant, lambda event: bus.publish(Mammal('from the callback')))
        events.on(Mammal, received.append)

        bus.publish(Plant())
        await eventually(lambda: received)

        assert received == [Mammal('from the callback')]

    async def test_there_is_no_task_when_nothing_is_queued(self, bus: EventBus, events: Events):
        events.on(Animal, lambda event: None)
        bus.publish(Mammal('cat'))
        await eventually(lambda: bus._scope is not None and len(bus._scope) == 0)

    async def test_only_event_classes_can_be_subscribed_to(self, events: Events):
        with pytest.raises(TypeError, match='event class'):
            events.on(int, print)  # type: ignore[type-var]
        with pytest.raises(TypeError, match='event class'):
            events.stream(int)  # type: ignore[type-var]
        with pytest.raises(TypeError, match='at least one'):
            events.stream()

    async def test_a_callback_cannot_raise_an_overflow(self, events: Events):
        with pytest.raises(ValueError, match='reader'):
            events.on(Animal, print, overflow=OverflowPolicy.RAISE)

    async def test_the_client_event_hierarchy(
        self,
        bus: EventBus,
        events: Events,
    ):
        received: list[Event] = []
        events.on(ClientEvent, received.append)

        from aioslsk._model.enums import ClientState

        bus.publish(ClientStateChanged(ClientState.STOPPED, ClientState.CONNECTING))
        await eventually(lambda: received)

        assert isinstance(received[0], ClientStateChanged)


class TestDroppingOldest:
    async def test_the_oldest_are_dropped_and_counted(self, bus: EventBus, events: Events, caplog):
        release = asyncio.Event()
        received: list[int] = []

        async def callback(event: Progress) -> None:
            await release.wait()
            received.append(event.value)

        subscription = events.on(Progress, callback, maxsize=3, overflow=OverflowPolicy.DROP_OLDEST)
        with caplog.at_level(logging.WARNING):
            # The first one is being handled, the next three queue, the rest overflows
            for n in range(10):
                bus.publish(Progress(n, n))
                if n == 0:
                    await let_the_loop_run()
        release.set()
        await eventually(lambda: len(received) == 4)

        assert received == [0, 7, 8, 9]
        assert subscription.dropped == 6
        assert 'is falling behind' in caplog.text


class TestStreams:
    async def test_a_stream_yields_several_types_in_order(self, bus: EventBus, events: Events):
        async with events.stream(Mammal, Plant) as stream:
            bus.publish(Mammal('a'))
            bus.publish(Plant())
            bus.publish(Fish('x'))
            bus.publish(Mammal('b'))

            received = [await anext(stream) for _ in range(3)]

        assert received == [Mammal('a'), Plant(), Mammal('b')]

    async def test_a_stream_waits_for_the_next_event(self, bus: EventBus, events: Events):
        async with events.stream(Animal) as stream:
            task = asyncio.ensure_future(anext(stream))
            await let_the_loop_run()
            assert not task.done()

            bus.publish(Fish('cod'))

            assert await task == Fish('cod')

    async def test_a_stream_must_be_entered_first(self, events: Events):
        stream = events.stream(Animal)

        with pytest.raises(RuntimeError, match='async with'):
            await anext(stream)

    async def test_a_stream_is_used_once(self, events: Events):
        stream = events.stream(Animal)
        async with stream:
            pass

        with pytest.raises(RuntimeError, match='used already'):
            async with stream:
                pass

    async def test_leaving_the_block_ends_the_subscription(self, bus: EventBus, events: Events):
        async with events.stream(Animal) as stream:
            assert len(bus) == 1
        bus.publish(Fish('cod'))

        assert len(bus) == 0
        with pytest.raises(StopAsyncIteration):
            await anext(stream)

    async def test_an_overflowing_stream_raises_on_the_next_read(self, bus: EventBus, events: Events):
        async with events.stream(Progress, maxsize=3) as stream:
            for n in range(4):
                bus.publish(Progress(n, n))

            with pytest.raises(SubscriptionOverflowError) as raised:
                await anext(stream)
            assert raised.value.maxsize == 3
            assert 'fell behind' in str(raised.value)
            assert not stream.active
            assert len(bus) == 0  # it does not keep collecting
            with pytest.raises(StopAsyncIteration):
                await anext(stream)

    async def test_an_overflow_reaches_the_reader_that_is_waiting(self, bus: EventBus, events: Events):
        async with events.stream(Progress, maxsize=1) as stream:
            reader = asyncio.ensure_future(anext(stream))
            await let_the_loop_run()
            bus.publish(Progress(1, 1))
            bus.publish(Progress(2, 2))  # the reader has not run yet

            with pytest.raises(SubscriptionOverflowError):
                await reader

    async def test_the_overflow_is_reported_before_what_was_queued(self, bus: EventBus, events: Events):
        async with events.stream(Plant, maxsize=2) as stream:
            for _ in range(3):
                bus.publish(Plant())

            with pytest.raises(SubscriptionOverflowError):
                await anext(stream)

    async def test_nothing_is_published_between_subscribing_and_reading_the_state(self, bus: EventBus, events: Events):
        """Resynchronising after an overflow: subscribe, read the state, no
        waiting in between. The stream then holds exactly what came after
        """
        counter = 0

        async def publisher() -> None:
            nonlocal counter
            for _ in range(100):
                counter += 1
                bus.publish(Progress(0, counter))
                await asyncio.sleep(0)

        task = asyncio.ensure_future(publisher())
        await let_the_loop_run()

        async with events.stream(Progress) as stream:
            snapshot = counter
            await task
            first = await anext(stream)

        assert first.value == snapshot + 1  # type: ignore[attr-defined]

    async def test_a_stream_can_drop_instead_of_raising(self, bus: EventBus, events: Events):
        async with events.stream(Plant, maxsize=2, overflow=OverflowPolicy.DROP_OLDEST) as stream:
            for _ in range(5):
                bus.publish(Plant())

            assert stream.dropped == 3
            assert await anext(stream) == Plant()
            assert await anext(stream) == Plant()

    async def test_a_stream_with_a_filter(self, bus: EventBus, events: Events):
        async with events.stream(Mammal, where=lambda event: event.name == 'cow') as stream:
            bus.publish(Mammal('cat'))
            bus.publish(Mammal('cow'))

            assert await anext(stream) == Mammal('cow')

    async def test_a_stream_ends_when_the_bus_closes_after_what_was_queued(self, bus: EventBus, events: Events):
        async with events.stream(Animal) as stream:
            bus.publish(Fish('cod'))
            await bus.close(1)

            assert await anext(stream) == Fish('cod')
            with pytest.raises(StopAsyncIteration):
                await anext(stream)

    async def test_a_stream_that_waits_is_ended_when_the_bus_closes(self, bus: EventBus, events: Events):
        async with events.stream(Animal) as stream:
            reader = asyncio.ensure_future(anext(stream))
            await let_the_loop_run()

            await bus.close(1)

            with pytest.raises(StopAsyncIteration):
                await reader

    async def test_async_for_reads_until_the_end(self, bus: EventBus, events: Events):
        received: list[Event] = []

        async def read() -> None:
            async with events.stream(Animal) as stream:
                async for event in stream:
                    received.append(event)

        task = asyncio.ensure_future(read())
        await let_the_loop_run()
        bus.publish(Mammal('a'))
        bus.publish(Fish('b'))
        await let_the_loop_run()
        await bus.close(1)
        await task

        assert received == [Mammal('a'), Fish('b')]


class TestCoalescing:
    async def test_a_newer_progress_replaces_a_queued_one(self, bus: EventBus, events: Events):
        async with events.stream(Progress, overflow=OverflowPolicy.COALESCE) as stream:
            for value in range(5):
                bus.publish(Progress(1, value))
            bus.publish(Progress(2, 100))

            assert [await anext(stream) for _ in range(2)] == [Progress(1, 4), Progress(2, 100)]

    async def test_progress_never_overtakes_a_change_of_its_subject(self, bus: EventBus, events: Events):
        async with events.stream(Progress, Changed, overflow=OverflowPolicy.COALESCE) as stream:
            bus.publish(Progress(1, 1))
            bus.publish(Changed(1))
            bus.publish(Progress(1, 2))
            bus.publish(Progress(1, 3))

            received = [await anext(stream) for _ in range(3)]

        assert received == [Progress(1, 1), Changed(1), Progress(1, 3)]

    async def test_a_change_of_another_subject_does_not_stop_the_replacement(self, bus: EventBus, events: Events):
        async with events.stream(Progress, Changed, overflow=OverflowPolicy.COALESCE) as stream:
            bus.publish(Progress(1, 1))
            bus.publish(Changed(2))
            bus.publish(Progress(1, 2))

            received = [await anext(stream) for _ in range(2)]

        assert received == [Progress(1, 2), Changed(2)]

    async def test_a_merge_keeps_what_the_replaced_event_held(self, bus: EventBus, events: Events):
        bus.set_subject(Batch, lambda event: 'batch')
        bus.set_coalescing(Batch, lambda old, new: Batch(tuple(sorted({*old.keys, *new.keys}))))  # type: ignore[attr-defined]
        async with events.stream(Batch, overflow=OverflowPolicy.COALESCE) as stream:
            bus.publish(Batch((1, 2)))
            bus.publish(Batch((2, 3)))

            assert await anext(stream) == Batch((1, 2, 3))

    async def test_a_merge_does_not_cross_a_change_of_the_subject(self, bus: EventBus, events: Events):
        bus.set_subject(Batch, lambda event: 'batch')
        bus.set_subject(Changed, lambda event: 'batch')
        bus.set_coalescing(Batch, lambda old, new: Batch(tuple(sorted({*old.keys, *new.keys}))))  # type: ignore[attr-defined]
        async with events.stream(Batch, Changed, overflow=OverflowPolicy.COALESCE) as stream:
            bus.publish(Batch((1,)))
            bus.publish(Changed(1))
            bus.publish(Batch((2,)))

            received = [await anext(stream) for _ in range(3)]

        assert received == [Batch((1,)), Changed(1), Batch((2,))]

    async def test_a_taken_event_is_not_replaced(self, bus: EventBus, events: Events):
        async with events.stream(Progress, overflow=OverflowPolicy.COALESCE) as stream:
            bus.publish(Progress(1, 1))
            assert await anext(stream) == Progress(1, 1)
            bus.publish(Progress(1, 2))

            assert await anext(stream) == Progress(1, 2)

    async def test_without_the_policy_nothing_is_merged(self, bus: EventBus, events: Events):
        async with events.stream(Progress) as stream:
            bus.publish(Progress(1, 1))
            bus.publish(Progress(1, 2))

            assert [await anext(stream) for _ in range(2)] == [Progress(1, 1), Progress(1, 2)]

    async def test_events_that_cannot_be_merged_still_overflow_a_stream(self, bus: EventBus, events: Events):
        async with events.stream(Changed, maxsize=2, overflow=OverflowPolicy.COALESCE) as stream:
            for key in range(3):
                bus.publish(Changed(key))

            with pytest.raises(SubscriptionOverflowError):
                await anext(stream)

    async def test_a_callback_that_coalesces_drops_the_oldest_when_full(self, bus: EventBus, events: Events):
        release = asyncio.Event()
        received: list[Event] = []

        async def callback(event: Changed) -> None:
            await release.wait()
            received.append(event)

        subscription = events.on(Changed, callback, maxsize=1, overflow=OverflowPolicy.COALESCE)
        bus.publish(Changed(0))
        await let_the_loop_run()
        for key in (1, 2, 3):
            bus.publish(Changed(key))
        release.set()
        await eventually(lambda: len(received) == 2)

        assert received == [Changed(0), Changed(3)]
        assert subscription.dropped == 2

    async def test_a_queue_of_one_subject_stays_small(self, bus: EventBus, events: Events):
        async with events.stream(Progress, maxsize=2, overflow=OverflowPolicy.COALESCE) as stream:
            for value in range(1000):
                bus.publish(Progress(1, value))

            assert stream.active
            assert await anext(stream) == Progress(1, 999)


class TestWaitFor:
    async def test_the_next_matching_event(self, bus: EventBus, events: Events):
        waiting = asyncio.ensure_future(events.wait_for(Mammal, where=lambda event: event.name == 'cow'))
        await let_the_loop_run()

        bus.publish(Mammal('cat'))
        bus.publish(Mammal('cow'))

        assert await waiting == Mammal('cow')
        assert len(bus) == 0

    @pytest.mark.parametrize('error', [ValueError, StopIteration, asyncio.CancelledError])
    async def test_a_filter_that_raises_is_for_the_one_who_waits(
        self, bus: EventBus, events: Events, error: type[BaseException]
    ):
        def broken(event: Mammal) -> bool:
            raise error

        async with events.stream(Mammal, where=broken) as skipping, events.stream(Mammal) as other:
            waiting = asyncio.ensure_future(events.wait_for(Mammal, where=broken))
            await let_the_loop_run()

            bus.publish(Mammal('cat'))

            with pytest.raises(RuntimeError if error is StopIteration else error):
                await waiting
            assert await anext(other) == Mammal('cat')
            assert not skipping._entries

        assert len(bus) == 0

    async def test_an_event_from_before_the_call_is_not_seen(self, bus: EventBus, events: Events, clock: ManualClock):
        bus.publish(Mammal('cat'))

        waiting = asyncio.ensure_future(events.wait_for(Mammal, timeout=5))
        await let_the_loop_run()
        await clock.advance(5)

        with pytest.raises(TimeoutError):
            await waiting
        assert len(bus) == 0

    async def test_the_timeout_runs_on_the_clock(self, bus: EventBus, events: Events, clock: ManualClock):
        waiting = asyncio.ensure_future(events.wait_for(Mammal, timeout=10))
        await let_the_loop_run()

        await clock.advance(9)
        assert not waiting.done()
        await clock.advance(1)

        with pytest.raises(TimeoutError):
            await waiting

    async def test_without_a_timeout_it_waits(self, bus: EventBus, events: Events):
        waiting = asyncio.ensure_future(events.wait_for(Plant))
        await let_the_loop_run()
        assert not waiting.done()

        bus.publish(Plant())

        assert await waiting == Plant()

    async def test_cancelling_the_wait_unsubscribes(self, bus: EventBus, events: Events):
        waiting = asyncio.ensure_future(events.wait_for(Plant))
        await let_the_loop_run()
        assert len(bus) == 1

        waiting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiting

        assert len(bus) == 0

    async def test_a_filter_that_raises_is_raised_to_the_waiter(self, bus: EventBus, events: Events):
        def broken(event: Plant) -> bool:
            raise KeyError("where")

        waiting = asyncio.ensure_future(events.wait_for(Plant, where=broken))
        await let_the_loop_run()
        bus.publish(Plant())

        with pytest.raises(KeyError):
            await waiting
        assert len(bus) == 0

    async def test_closing_the_bus_ends_the_wait(self, bus: EventBus, events: Events):
        waiting = asyncio.ensure_future(events.wait_for(Plant))
        await let_the_loop_run()

        await bus.close(1)

        with pytest.raises(ClientStoppedError):
            await waiting

    async def test_the_event_that_ends_the_client_is_seen_by_a_waiter(self, bus: EventBus, events: Events):
        from aioslsk._model.enums import ClientState

        waiting = asyncio.ensure_future(
            events.wait_for(ClientStateChanged, where=lambda e: e.current is ClientState.STOPPED)
        )
        await let_the_loop_run()

        bus.publish(ClientStateChanged(ClientState.STOPPING, ClientState.STOPPED))
        await bus.close(1)

        assert (await waiting).current is ClientState.STOPPED


class TestClosing:
    async def test_what_is_queued_is_delivered_before_the_bus_closes(self, bus: EventBus, events: Events):
        received: list[int] = []

        async def callback(event: Progress) -> None:
            await let_the_loop_run()
            received.append(event.value)

        events.on(Progress, callback)
        for n in range(5):
            bus.publish(Progress(n, n))

        await bus.close(1)

        assert received == [0, 1, 2, 3, 4]

    async def test_a_callback_that_is_stuck_is_cancelled_at_the_deadline(
        self, bus: EventBus, events: Events, clock: ManualClock
    ):
        started = asyncio.Event()

        async def stuck(event: Plant) -> None:
            started.set()
            await asyncio.Event().wait()

        events.on(Plant, stuck)
        bus.publish(Plant())
        await started.wait()

        closing = asyncio.ensure_future(bus.close(5))
        await let_the_loop_run()
        assert not closing.done()
        await clock.advance(5)
        await closing

    async def test_callbacks_stay_registered_and_receive_what_comes_after(self, bus: EventBus, events: Events):
        received: list[Event] = []
        events.on(Plant, received.append)

        bus.publish(Plant())
        await bus.close(1)
        assert len(received) == 1

        bus.publish(Plant())
        await eventually(lambda: len(received) == 2)
        await bus.close(1)

        assert len(bus) == 1

    async def test_closing_twice_is_fine(self, bus: EventBus):
        await bus.close(1)
        await bus.close(1)
