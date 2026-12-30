"""Sending the requests to queue a file, within a limit"""

import asyncio

import pytest
import pytest_asyncio

from aioslsk._core.transfers.record import TransferRecord
from aioslsk._core.transfers.record import Requested
from aioslsk._core.transfers.downloads.requester import QueueRequester
from aioslsk._core.transfers.service import TransferService
from aioslsk._model.errors import PeerError
from aioslsk._transport.requests import RequestRegistry
from aioslsk._util.clock import ManualClock
from aioslsk._util.tasks import TaskScope
from tests.unit.core.transfers.helpers import FakePeers, FakeUsers, MemoryStore, lost
from tests.waiting import let_the_loop_run

Done = list[tuple[int, int, Exception | None]]


class Rig:
    def __init__(self, clock: ManualClock, scope: TaskScope, **limits: int) -> None:
        self.peers = FakePeers()
        self.service = TransferService(MemoryStore(), lambda event: None, clock, scope, FakeUsers())  # type: ignore[arg-type]
        self.requester = QueueRequester(self.peers, RequestRegistry(clock, strict=True), scope, **limits)
        self.done: Done = []
        self.requests: dict[int, Requested] = {}

    async def record(self, filename: str) -> TransferRecord:
        return await self.service.add_download('alice', filename)

    def submit(self, record: TransferRecord, token: int) -> None:
        request = self.requests[token] = Requested(record)

        def told(actual: Requested, error: Exception | None) -> None:
            assert actual is request
            self.done.append((actual.record.id, token, error))

        self.requester.submit(request, told)

    def cancel(self, token: int) -> None:
        self.requester.cancel(self.requests[token])


@pytest_asyncio.fixture
async def rig(clock: ManualClock, scope: TaskScope) -> Rig:
    return Rig(clock, scope)


class TestSending:
    async def test_the_request_is_sent_and_told(self, rig: Rig):
        record = await rig.record('a')

        rig.submit(record, 1)
        await let_the_loop_run()

        assert rig.peers.asked() == 1
        assert rig.done == [(record.id, 1, None)]
        assert len(rig.requester) == 0

    async def test_the_error_is_told(self, rig: Rig):
        record = await rig.record('a')
        rig.peers.error = lost()

        rig.submit(record, 1)
        await let_the_loop_run()

        assert rig.done[0][:2] == (record.id, 1)
        assert rig.done[0][2] is rig.peers.error

    async def test_a_cancelled_request_is_not_told(self, rig: Rig):
        record = await rig.record('a')
        rig.peers.hold = asyncio.Event()
        rig.submit(record, 1)
        await let_the_loop_run()

        rig.cancel(1)
        rig.peers.hold.set()
        await let_the_loop_run()

        assert rig.done == []
        assert len(rig.requester) == 0

    async def test_cancelling_what_is_not_there_is_nothing(self, rig: Rig):
        rig.requester.cancel(Requested(await rig.record('never-sent')))

        assert len(rig.requester) == 0


class TestTheLimit:
    @pytest.fixture
    def limited(self, clock: ManualClock, scope: TaskScope) -> Rig:
        return Rig(clock, scope, max_requests=1)

    async def test_the_others_wait_in_the_order_they_came(self, limited: Rig):
        first, second, third = [await limited.record(name) for name in 'abc']
        limited.peers.hold = asyncio.Event()

        for token, record in enumerate((first, second, third), 1):
            limited.submit(record, token)

        await let_the_loop_run()
        assert limited.peers.sent == [] and len(limited.requester) == 3

        limited.peers.hold.set()
        await let_the_loop_run()

        assert [token for _, token, _ in limited.done] == [1, 2, 3]
        assert len(limited.requester) == 0

    async def test_a_request_that_waits_is_dropped_without_being_sent(self, limited: Rig):
        first, second = await limited.record('a'), await limited.record('b')
        limited.peers.hold = asyncio.Event()
        limited.submit(first, 1)
        limited.submit(second, 2)
        await let_the_loop_run()

        limited.cancel(2)
        limited.peers.hold.set()
        await let_the_loop_run()

        assert limited.peers.asked() == 1
        assert [token for _, token, _ in limited.done] == [1]

    async def test_a_cancelled_one_in_flight_gives_its_place_to_the_next(self, limited: Rig):
        first, second = await limited.record('a'), await limited.record('b')
        limited.peers.hold = asyncio.Event()
        limited.submit(first, 1)
        limited.submit(second, 2)
        await let_the_loop_run()

        limited.cancel(1)
        limited.peers.hold.set()
        await let_the_loop_run()

        assert [token for _, token, _ in limited.done] == [2]

    async def test_cancel_all_drops_everything(self, limited: Rig):
        first, second = await limited.record('a'), await limited.record('b')
        limited.peers.hold = asyncio.Event()
        limited.submit(first, 1)
        limited.submit(second, 2)
        await let_the_loop_run()

        limited.requester.cancel_all()
        limited.peers.hold.set()
        await let_the_loop_run()

        assert limited.done == [] and len(limited.requester) == 0


class TestCancellationThatTakesTime:
    async def test_a_request_that_is_still_stopping_holds_its_place(self, clock: ManualClock, scope: TaskScope):
        rig = Rig(clock, scope, max_requests=1)
        first, second = await rig.record('a'), await rig.record('b')
        stopping, finish = asyncio.Event(), asyncio.Event()
        running = 0
        most = 0

        async def send(username: str, *messages: object) -> None:
            nonlocal running, most
            running += 1
            most = max(most, running)
            try:
                await asyncio.sleep(3600)

            except asyncio.CancelledError:
                stopping.set()
                await finish.wait()  # the clean-up of the send takes its time
                raise

            finally:
                running -= 1

        rig.peers.send = send  # type: ignore[method-assign]
        rig.submit(first, 1)
        rig.submit(second, 2)
        await let_the_loop_run()

        rig.cancel(1)
        await stopping.wait()
        await let_the_loop_run()
        assert most == 1
        assert len(rig.requester) == 2  # the one that stops, the one that waits for it

        finish.set()
        await let_the_loop_run()

        assert most == 1  # never two at once
        assert rig.done == []  # the first is dropped, the second is still out
        rig.requester.cancel_all()
        await let_the_loop_run()
        assert len(rig.requester) == 0

    async def test_the_result_of_a_dropped_request_is_not_told(self, rig: Rig):
        record = await rig.record('a')
        rig.peers.hold = asyncio.Event()
        rig.peers.error = lost()
        rig.submit(record, 1)
        await let_the_loop_run()

        rig.cancel(1)
        rig.peers.hold.set()
        await let_the_loop_run()

        assert rig.done == []


class TestThePlaceInTheQueue:
    async def test_a_connection_that_is_lost_is_a_peer_error(self, rig: Rig):
        record = await rig.record('a')
        rig.peers.error = lost()

        with pytest.raises(PeerError) as raised:
            await rig.requester.request_place_in_queue(record)

        assert raised.value.__cause__ is rig.peers.error
