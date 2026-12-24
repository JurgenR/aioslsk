"""One try of a download, against a peer that is a socket"""

import asyncio
import errno
from pathlib import Path
import struct

import pytest

from aioslsk._core.transfers.attempts import (
    FILE_CONNECTION_TIMEOUT,
    TICKET_TIMEOUT,
    AttemptOutcome,
    AttemptRunner,
    OutcomeKind,
)
from aioslsk._core.transfers.record import TransferRecord
from aioslsk._core.transfers.record import InvalidTransition
from aioslsk._core.transfers.service import StaleTransferError, TransferService
from aioslsk._model.config import LimitsConfig
from aioslsk._model.events import TransferStateChanged
from aioslsk._model.enums import AttemptStep, TransferFailure, TransferState
from aioslsk._model.transfers import FailureInfo, RetryInfo
from aioslsk._transport.connection import FileConnection
from aioslsk._transport.connector import IncomingPeer
from aioslsk._transport.constants import TRANSFER_TIMEOUT
from aioslsk._transport.limits import RateLimits
from aioslsk._transport.types import PeerKind
from aioslsk._util.clock import ManualClock
from aioslsk._util.config_view import ConfigView
from aioslsk._util.tasks import TaskScope
from tests.unit.core.transfers.helpers import (
    FakeUsers,
    FakePeerConnection,
    Finisher,
    Hooks,
    MemoryStorage,
    MemoryStore,
    lost,
    start_download,
)
from tests.unit.transport.helpers import Streams, socket_pair
from tests.waiting import eventually, let_the_loop_run, until_reached

S = TransferState
FAILURE = FailureInfo(TransferFailure.REMOTE_REJECTED, None, 'x')
FILE = '@@a\\x.flac'
TICKET = 77
DATA = bytes(range(256)) * 4  # 1024 bytes


class Uploader:
    """The peer's end of the connection that carries the file"""

    def __init__(self, streams: Streams) -> None:
        self.streams = streams

    async def send_ticket(self, ticket: int = TICKET) -> None:
        self.streams.writer.write(struct.pack('<I', ticket))
        await self.streams.writer.drain()

    async def read_offset(self) -> int:
        return int(struct.unpack('<Q', await self.streams.reader.readexactly(8))[0])

    async def send(self, data: bytes) -> None:
        self.streams.writer.write(data)
        await self.streams.writer.drain()

    def drop(self) -> None:
        self.streams.writer.close()

    async def is_closed_by_us(self) -> bool:
        return await self.streams.reader.read(1) == b''


class World:
    def __init__(self, clock: ManualClock, scope: TaskScope) -> None:
        self.clock = clock
        self.scope = scope
        self.store = MemoryStore()
        self.published: list[object] = []
        self.service = TransferService(self.store, self.published.append, clock, scope, FakeUsers())  # type: ignore[arg-type]
        self.storage = MemoryStorage()
        self.finisher = Finisher(self.service)
        self.hooks = Hooks(self.service, self.finisher)
        self.ended: list[tuple[TransferRecord, AttemptOutcome]] = self.hooks.ended
        self.registry = AttemptRunner(self.service, self.storage, self.hooks, scope, clock)
        self.peer = FakePeerConnection()
        self.limits = RateLimits(ConfigView.fixed(LimitsConfig()), clock)

    async def download(self, username: str = 'alice') -> TransferRecord:
        return await self.service.add_download(username, FILE)

    def start(self, record: TransferRecord, *, ticket: int = TICKET, size: int = len(DATA)):
        return start_download(self.registry, self.service, record, ticket, size, self.peer)

    def offer(self, streams: Streams, username: str = 'alice') -> FileConnection:
        """Hand a connection of the peer to the acceptor"""
        connection = FileConnection(
            streams.reader, streams.writer, username=username, limits=self.limits, clock=self.clock
        )
        self.registry.accept_file_connection(IncomingPeer(username, PeerKind.FILE, connection, 0, indirect=False))
        return connection

    @property
    def outcome(self) -> AttemptOutcome:
        assert len(self.ended) == 1, self.ended
        return self.ended[0][1]


@pytest.fixture
def world(clock: ManualClock, scope: TaskScope) -> World:
    return World(clock, scope)


class TestDownload:
    async def test_the_file_comes_in_and_the_transfer_is_complete(self, world: World):
        record = await world.download()

        async with socket_pair() as (ours, theirs):
            attempt = world.start(record)
            assert attempt is not None

            # The peer has been asked to send, and the attempt waits for it
            assert record.state is S.CONNECTING
            await eventually(lambda: record.activity.step is AttemptStep.AWAITING_CONNECTION)
            assert [(r.ticket, r.allowed) for r in world.peer.sent] == [(TICKET, True)]  # type: ignore[attr-defined]

            world.offer(ours)
            uploader = Uploader(theirs)
            await uploader.send_ticket()
            assert await uploader.read_offset() == 0
            await eventually(lambda: record.state is S.TRANSFERRING)
            await uploader.send(DATA)
            await eventually(lambda: world.ended)

        assert world.outcome.kind is OutcomeKind.COMPLETED
        assert record.state is S.COMPLETE
        assert bytes(world.storage.data[record.id]) == DATA
        assert record.activity.bytes_transferred == len(DATA)
        assert world.finisher.states_seen == [S.TRANSFERRING]
        assert len(world.registry) == 0
        assert world.storage.writers[0].closed

    async def test_the_steps_are_shown_while_it_goes(self, world: World):
        record = await world.download()

        async with socket_pair() as (ours, theirs):
            world.start(record)
            await eventually(lambda: record.activity.step is AttemptStep.AWAITING_CONNECTION)
            world.offer(ours)
            uploader = Uploader(theirs)
            await uploader.send_ticket()
            await uploader.read_offset()
            await eventually(lambda: record.state is S.TRANSFERRING)
            await uploader.send(DATA)
            await eventually(lambda: world.ended)

        steps = [e.snapshot.connecting_step for e in world.published if isinstance(e, TransferStateChanged)]
        assert steps == [AttemptStep.NEGOTIATING, AttemptStep.TRANSFERRING, None]

    async def test_partial_data_of_this_size_is_continued(self, world: World):
        record = await world.download()
        world.service.set_partial(record, Path('/incomplete/1'), len(DATA), 100)
        world.storage.data[record.id] = bytearray(DATA[:100])

        async with socket_pair() as (ours, theirs):
            world.start(record)
            await eventually(lambda: record.activity.step is AttemptStep.AWAITING_CONNECTION)
            world.offer(ours)
            uploader = Uploader(theirs)
            await uploader.send_ticket()
            assert await uploader.read_offset() == 100
            await uploader.send(DATA[100:])
            await eventually(lambda: world.ended)

        assert world.storage.opened == [(record.id, len(DATA), True)]
        assert bytes(world.storage.data[record.id]) == DATA
        assert world.outcome.kind is OutcomeKind.COMPLETED

    async def test_partial_data_of_another_size_is_not(self, world: World):
        record = await world.download()
        world.service.set_partial(record, Path('/incomplete/1'), len(DATA) + 1, 100)
        world.storage.data[record.id] = bytearray(b'x' * 100)

        async with socket_pair() as (ours, theirs):
            world.start(record)
            await eventually(lambda: record.activity.step is AttemptStep.AWAITING_CONNECTION)
            world.offer(ours)
            uploader = Uploader(theirs)
            await uploader.send_ticket()
            assert await uploader.read_offset() == 0
            await uploader.send(DATA)
            await eventually(lambda: world.ended)

        assert world.storage.opened == [(record.id, len(DATA), False)]
        assert bytes(world.storage.data[record.id]) == DATA

    async def test_the_identity_is_durable_before_the_first_byte(self, world: World):
        record = await world.download()
        seen: list[tuple[str | None, int | None]] = []

        def first_write(writer) -> None:
            row = world.store.durable[-1]
            seen.append((row.incomplete_path, row.partial_size))

        world.storage.on_write = first_write

        async with socket_pair() as (ours, theirs):
            world.start(record)
            await eventually(lambda: record.activity.step is AttemptStep.AWAITING_CONNECTION)
            world.offer(ours)
            uploader = Uploader(theirs)
            await uploader.send_ticket()
            await uploader.read_offset()
            await uploader.send(DATA)
            await eventually(lambda: world.ended)

        assert seen[0] == (str(world.storage.writers[0].incomplete_path), len(DATA))

    async def test_a_partial_file_that_is_longer_than_the_file_is_not_continued(self, world: World):
        record = await world.download()
        world.service.set_partial(record, Path('/incomplete/1'), len(DATA), 5000)
        world.storage.data[record.id] = bytearray(b'x' * 5000)

        async with socket_pair() as (ours, theirs):
            world.start(record)
            await eventually(lambda: record.activity.step is AttemptStep.AWAITING_CONNECTION)
            world.offer(ours)
            uploader = Uploader(theirs)
            await uploader.send_ticket()
            assert await uploader.read_offset() == 0
            await uploader.send(DATA)
            await eventually(lambda: world.ended)

        assert [resume for _, _, resume in world.storage.opened] == [True, False]
        assert all(writer.closed for writer in world.storage.writers)

    async def test_a_file_connection_that_comes_before_the_reply_is_through_is_used(self, world: World):
        record = await world.download()
        world.peer.hold = asyncio.Event()

        async with socket_pair() as (ours, theirs):
            world.start(record)
            await let_the_loop_run()
            assert record.activity.step is AttemptStep.NEGOTIATING

            world.offer(ours)
            uploader = Uploader(theirs)
            await uploader.send_ticket()
            await let_the_loop_run()
            world.peer.hold.set()
            assert await uploader.read_offset() == 0
            await uploader.send(DATA)
            await eventually(lambda: world.ended)

        assert world.outcome.kind is OutcomeKind.COMPLETED


class TestFailures:
    async def test_a_reply_that_cannot_be_sent(self, world: World):
        record = await world.download()
        world.peer.fail_with = lost()

        world.start(record)
        await eventually(lambda: world.ended)

        assert world.outcome.failure is TransferFailure.CONNECTION_FAILED
        assert len(world.registry) == 0
        assert record.state is S.CONNECTING  # the one who counts the failure moves it

    async def test_no_file_connection_in_time(self, world: World):
        record = await world.download()

        world.start(record)
        await eventually(lambda: record.activity.step is AttemptStep.AWAITING_CONNECTION)
        await world.clock.advance(FILE_CONNECTION_TIMEOUT - 1)
        assert not world.ended
        await world.clock.advance(1)
        await eventually(lambda: world.ended)

        assert world.outcome.failure is TransferFailure.CONNECTION_FAILED
        assert not world.outcome.progressed
        assert len(world.registry) == 0

    async def test_the_peer_stops_sending(self, world: World):
        record = await world.download()
        world.start(record)
        async with socket_pair() as (ours, theirs):
            world.offer(ours)
            uploader = Uploader(theirs)
            await uploader.send_ticket()
            await uploader.read_offset()
            await uploader.send(DATA[:100])
            await eventually(lambda: record.activity.bytes_transferred == 100)
            await let_the_loop_run()
            await world.clock.advance(TRANSFER_TIMEOUT - 1)
            assert not world.ended

            await world.clock.advance(1)
            await eventually(lambda: world.ended)
            assert await uploader.is_closed_by_us()

        assert world.outcome.failure is TransferFailure.INTERRUPTED
        assert world.outcome.progressed
        assert len(world.registry) == 0

    async def test_the_peer_drops_the_connection_in_the_file(self, world: World):
        record = await world.download()

        async with socket_pair() as (ours, theirs):
            world.start(record)
            await eventually(lambda: record.activity.step is AttemptStep.AWAITING_CONNECTION)
            world.offer(ours)
            uploader = Uploader(theirs)
            await uploader.send_ticket()
            await uploader.read_offset()
            await uploader.send(DATA[:300])
            uploader.drop()
            await eventually(lambda: world.ended)

        assert world.outcome.failure is TransferFailure.INTERRUPTED
        assert world.outcome.progressed
        # What came in is kept for the next try
        assert bytes(world.storage.data[record.id]) == DATA[:300]
        assert world.storage.writers[0].closed
        assert record.activity.bytes_transferred == 300

    async def test_the_peer_drops_the_connection_without_a_byte(self, world: World):
        record = await world.download()

        async with socket_pair() as (ours, theirs):
            world.start(record)
            await eventually(lambda: record.activity.step is AttemptStep.AWAITING_CONNECTION)
            world.offer(ours)
            uploader = Uploader(theirs)
            await uploader.send_ticket()
            await uploader.read_offset()
            uploader.drop()
            await eventually(lambda: world.ended)

        assert world.outcome.failure is TransferFailure.INTERRUPTED
        assert not world.outcome.progressed

    @pytest.mark.parametrize(
        ('error', 'failure'),
        [
            (OSError(errno.ENOSPC, 'no space left'), TransferFailure.INSUFFICIENT_SPACE),
            (PermissionError(errno.EACCES, 'denied'), TransferFailure.LOCAL_IO_ERROR),
        ],
    )
    async def test_the_data_cannot_be_written(self, world: World, error: OSError, failure: TransferFailure):
        record = await world.download()
        world.storage.write_error = error

        async with socket_pair() as (ours, theirs):
            world.start(record)
            await eventually(lambda: record.activity.step is AttemptStep.AWAITING_CONNECTION)
            world.offer(ours)
            uploader = Uploader(theirs)
            await uploader.send_ticket()
            await uploader.read_offset()
            await uploader.send(DATA)
            await eventually(lambda: world.ended)

        assert world.outcome.failure is failure
        assert world.storage.writers[0].closed

    async def test_the_data_cannot_be_opened(self, world: World):
        record = await world.download()
        world.storage.open_error = PermissionError(errno.EACCES, 'denied')

        async with socket_pair() as (ours, theirs):
            world.start(record)
            await eventually(lambda: record.activity.step is AttemptStep.AWAITING_CONNECTION)
            world.offer(ours)
            uploader = Uploader(theirs)
            await uploader.send_ticket()
            await eventually(lambda: world.ended)
            assert await uploader.is_closed_by_us()

        assert world.outcome.failure is TransferFailure.LOCAL_IO_ERROR

    async def test_the_file_cannot_be_put_in_its_place(self, world: World):
        record = await world.download()
        world.finisher.error = OSError(errno.EROFS, 'read-only file system')

        async with socket_pair() as (ours, theirs):
            world.start(record)
            await eventually(lambda: record.activity.step is AttemptStep.AWAITING_CONNECTION)
            world.offer(ours)
            uploader = Uploader(theirs)
            await uploader.send_ticket()
            await uploader.read_offset()
            await uploader.send(DATA)
            await eventually(lambda: world.ended)

        assert world.outcome.failure is TransferFailure.LOCAL_IO_ERROR
        assert world.outcome.progressed

    async def test_a_size_that_cannot_be_stored_is_refused(self, world: World):
        record = await world.download()

        world.start(record, size=2**64 - 1)
        await eventually(lambda: world.ended)

        assert world.outcome.failure is TransferFailure.REMOTE_REJECTED
        assert [(r.allowed, r.reason) for r in world.peer.sent] == [(False, 'Cancelled')]  # type: ignore[attr-defined]
        assert record.data.size is None


class TestStopping:
    async def test_an_abort_ends_the_attempt_and_closes_what_it_holds(self, world: World):
        record = await world.download()

        async with socket_pair() as (ours, theirs):
            world.start(record)
            await eventually(lambda: record.activity.step is AttemptStep.AWAITING_CONNECTION)
            world.offer(ours)
            uploader = Uploader(theirs)
            await uploader.send_ticket()
            await uploader.read_offset()
            await uploader.send(DATA[:100])
            await eventually(lambda: record.activity.bytes_transferred == 100)

            world.service.move(record, S.ABORTED)
            world.registry.cancel(record)
            await eventually(lambda: world.ended)

            assert await uploader.is_closed_by_us()

        assert world.outcome.kind is OutcomeKind.CANCELLED
        assert record.state is S.ABORTED  # the attempt did not move it
        assert world.storage.writers[0].closed
        assert len(world.registry) == 0

    @pytest.mark.parametrize('to', [S.PAUSED, S.ABORTED, S.FAILED])
    async def test_cancelling_it_after_the_transfer_left_its_try_ends_it(self, world: World, to: TransferState):
        record = await world.download()
        world.start(record)
        await eventually(lambda: record.activity.step is AttemptStep.AWAITING_CONNECTION)

        world.service.move(record, to, FAILURE if to is S.FAILED else None)
        world.registry.cancel(record)
        await eventually(lambda: world.ended)

        assert world.outcome.kind is OutcomeKind.CANCELLED
        assert record.state is to

    async def test_cancelling_it_after_the_transfer_is_removed_ends_it(self, world: World):
        record = await world.download()
        world.start(record)
        await eventually(lambda: record.activity.step is AttemptStep.AWAITING_CONNECTION)

        world.service.remove(record)
        world.registry.cancel(record)
        await eventually(lambda: world.ended)

        assert world.outcome.kind is OutcomeKind.CANCELLED
        assert len(world.registry) == 0

    async def test_the_scope_closing_ends_it(self, world: World, scope: TaskScope):
        record = await world.download()
        world.start(record)
        await eventually(lambda: record.activity.step is AttemptStep.AWAITING_CONNECTION)

        await scope.close(timeout=1)

        assert world.outcome.kind is OutcomeKind.CANCELLED
        assert len(world.registry) == 0

    async def test_completing_does_not_stop_itself(self, world: World):
        # The finisher moves the transfer out of CONNECTING/TRANSFERRING while
        # the attempt is still running
        record = await world.download()

        async with socket_pair() as (ours, theirs):
            world.start(record)
            await eventually(lambda: record.activity.step is AttemptStep.AWAITING_CONNECTION)
            world.offer(ours)
            uploader = Uploader(theirs)
            await uploader.send_ticket()
            await uploader.read_offset()
            await uploader.send(DATA)
            await eventually(lambda: world.ended)

        assert world.finisher.completed == [record.id]
        assert world.outcome.kind is OutcomeKind.COMPLETED


class TestRegistry:
    async def test_a_ticket_of_the_user_that_is_in_use_does_not_start(self, world: World):
        first = await world.download()
        second = await world.service.add_download('alice', FILE + '2')
        assert world.start(first) is not None

        assert world.start(second) is None
        assert second.state is S.QUEUED
        world.registry.cancel(first)
        await eventually(lambda: world.ended)

    async def test_the_same_ticket_of_another_user_is_another_attempt(self, world: World):
        alice = await world.download('alice')
        bob = await world.download('bob')

        assert world.start(alice) is not None
        assert world.start(bob) is not None
        assert len(world.registry) == 2
        for record in (alice, bob):
            world.registry.cancel(record)
        await eventually(lambda: len(world.ended) == 2)

    async def test_a_transfer_has_one_attempt(self, world: World):
        record = await world.download()
        assert world.start(record) is not None

        assert world.start(record, ticket=TICKET + 1) is None
        world.registry.cancel(record)
        await eventually(lambda: world.ended)

    async def test_the_attempt_is_found_by_user_and_ticket(self, world: World):
        record = await world.download()
        attempt = world.start(record)

        assert world.registry.find('alice', TICKET) is attempt
        assert world.registry.find('bob', TICKET) is None
        assert world.registry.get(record) is attempt
        world.registry.cancel(record)
        await eventually(lambda: world.ended)


class TestFileConnections:
    """The connection that carries a file is for an attempt that waits for it"""

    async def test_without_an_attempt_it_is_closed(self, world: World):
        async with socket_pair() as (ours, theirs):
            world.offer(ours)
            uploader = Uploader(theirs)
            await uploader.send_ticket(5)

            assert await uploader.is_closed_by_us()

    async def test_of_another_user_it_is_closed(self, world: World):
        record = await world.download()
        world.start(record)
        await eventually(lambda: record.activity.step is AttemptStep.AWAITING_CONNECTION)

        async with socket_pair() as (ours, theirs):
            world.offer(ours, username='mallory')
            uploader = Uploader(theirs)
            await uploader.send_ticket()

            assert await uploader.is_closed_by_us()

        assert not world.ended
        world.registry.cancel(record)
        await eventually(lambda: world.ended)

    async def test_with_another_ticket_it_is_closed(self, world: World):
        record = await world.download()
        world.start(record)
        await eventually(lambda: record.activity.step is AttemptStep.AWAITING_CONNECTION)

        async with socket_pair() as (ours, theirs):
            world.offer(ours)
            uploader = Uploader(theirs)
            await uploader.send_ticket(TICKET + 1)

            assert await uploader.is_closed_by_us()

        world.registry.cancel(record)
        await eventually(lambda: world.ended)

    async def test_that_sends_no_ticket_is_closed(self, world: World):
        async with socket_pair() as (ours, theirs):
            world.offer(ours)
            uploader = Uploader(theirs)

            await world.clock.advance(TICKET_TIMEOUT)

            assert await uploader.is_closed_by_us()

    async def test_after_the_attempt_ended_it_is_closed(self, world: World):
        # v1 kept the future of a timed out attempt, and a connection that
        # came late was held open by nobody
        record = await world.download()
        world.start(record)
        await eventually(lambda: record.activity.step is AttemptStep.AWAITING_CONNECTION)
        await world.clock.advance(FILE_CONNECTION_TIMEOUT)
        await eventually(lambda: world.ended)

        async with socket_pair() as (ours, theirs):
            world.offer(ours)
            uploader = Uploader(theirs)
            await uploader.send_ticket()

            assert await uploader.is_closed_by_us()

    async def test_one_of_an_earlier_try_is_not_used_by_the_next(self, world: World):
        """The peer offers the file again when it did not get through, and its
        first connection comes after all
        """
        record = await world.download()
        world.start(record)
        await eventually(lambda: record.activity.step is AttemptStep.AWAITING_CONNECTION)
        await world.clock.advance(FILE_CONNECTION_TIMEOUT)
        await eventually(lambda: world.ended)
        world.ended.clear()
        world.service.move(record, S.QUEUED)
        world.start(record, ticket=TICKET + 1)
        await eventually(lambda: record.activity.step is AttemptStep.AWAITING_CONNECTION)

        async with socket_pair() as (a_ours, a_theirs), socket_pair() as (b_ours, b_theirs):
            world.offer(a_ours)
            late = Uploader(a_theirs)
            await late.send_ticket()
            assert await late.is_closed_by_us()

            world.offer(b_ours)
            uploader = Uploader(b_theirs)
            await uploader.send_ticket(TICKET + 1)
            await uploader.read_offset()
            await uploader.send(DATA)
            await eventually(lambda: world.ended)

        assert world.outcome.kind is OutcomeKind.COMPLETED

    async def test_a_second_one_for_the_same_ticket_is_closed(self, world: World):
        record = await world.download()
        world.start(record)
        await eventually(lambda: record.activity.step is AttemptStep.AWAITING_CONNECTION)

        async with socket_pair() as (a_ours, a_theirs), socket_pair() as (b_ours, b_theirs):
            world.offer(a_ours)
            first = Uploader(a_theirs)
            await first.send_ticket()
            await first.read_offset()

            world.offer(b_ours)
            second = Uploader(b_theirs)
            await second.send_ticket()

            assert await second.is_closed_by_us()
            await first.send(DATA)
            await eventually(lambda: world.ended)

        assert world.outcome.kind is OutcomeKind.COMPLETED

    async def test_one_that_arrived_when_the_attempt_was_cancelled_is_closed(self, world: World):
        record = await world.download()
        world.peer.hold = asyncio.Event()
        world.start(record)
        await let_the_loop_run()

        async with socket_pair() as (ours, theirs):
            world.offer(ours)
            uploader = Uploader(theirs)
            await uploader.send_ticket()
            await let_the_loop_run()

            world.service.move(record, S.PAUSED)
            world.registry.cancel(record)
            await eventually(lambda: world.ended)

            assert await uploader.is_closed_by_us()


class TestPathlessStorage:
    async def test_partial_data_without_a_path_is_continued_too(self, world: World):
        record = await world.download()
        world.storage.pathless = True
        world.service.set_partial(record, None, len(DATA), 100)
        world.storage.data[record.id] = bytearray(DATA[:100])

        async with socket_pair() as (ours, theirs):
            world.start(record)
            await eventually(lambda: record.activity.step is AttemptStep.AWAITING_CONNECTION)
            world.offer(ours)
            uploader = Uploader(theirs)
            await uploader.send_ticket()
            assert await uploader.read_offset() == 100
            await uploader.send(DATA[100:])
            await eventually(lambda: world.ended)

        assert world.storage.opened == [(record.id, len(DATA), True)]
        assert bytes(world.storage.data[record.id]) == DATA

    async def test_what_the_storage_has_decides_the_offset(self, world: World):
        # The identity says "this size", the storage has lost the data
        record = await world.download()
        world.storage.pathless = True
        world.service.set_partial(record, None, len(DATA), 100)

        async with socket_pair() as (ours, theirs):
            world.start(record)
            await eventually(lambda: record.activity.step is AttemptStep.AWAITING_CONNECTION)
            world.offer(ours)
            uploader = Uploader(theirs)
            await uploader.send_ticket()
            assert await uploader.read_offset() == 0
            await uploader.send(DATA)
            await eventually(lambda: world.ended)

        assert world.outcome.kind is OutcomeKind.COMPLETED


class TestEndsOnce:
    """However an attempt ends it ends once, and its slot is free only when
    what it held is closed
    """

    async def test_an_attempt_that_is_cancelled_before_its_first_step_ends_once(self, world: World):
        record = await world.download()
        attempt = world.start(record)
        assert attempt is not None

        world.registry.cancel(record)  # the task has not taken a step
        await eventually(lambda: world.ended)
        await let_the_loop_run()

        assert len(world.ended) == 1
        assert world.outcome.kind is OutcomeKind.CANCELLED
        assert len(world.registry) == 0
        assert world.registry.has_room('alice')
        assert world.peer.sent == []  # the task never ran

    async def test_the_slot_is_free_only_after_the_connection_is_closed(self, world: World):
        record = await world.download()
        world.peer.hold = asyncio.Event()
        world.start(record)
        await let_the_loop_run()
        seen: list[tuple[int, bool]] = []

        async with socket_pair() as (ours, theirs):
            connection = world.offer(ours)
            uploader = Uploader(theirs)
            await uploader.send_ticket()
            await let_the_loop_run()
            original = world.hooks.attempt_finished

            def finished(attempt, outcome) -> None:  # type: ignore[no-untyped-def]
                seen.append((len(world.registry), connection.is_closing))
                original(attempt, outcome)

            world.hooks.attempt_finished = finished  # type: ignore[method-assign]
            world.registry.cancel(record)
            await eventually(lambda: world.ended)

        assert seen == [(0, True)]
        assert len(world.ended) == 1

    async def test_a_second_cancellation_during_the_clean_up_ends_it_once(self, world: World):
        record = await world.download()
        world.peer.hold = asyncio.Event()
        attempt = world.start(record)
        assert attempt is not None
        await let_the_loop_run()

        async with socket_pair() as (ours, theirs):
            world.offer(ours)
            uploader = Uploader(theirs)
            await uploader.send_ticket()
            await let_the_loop_run()

            world.registry.cancel(record)
            assert attempt.task is not None
            attempt.task.cancel()
            await eventually(lambda: world.ended)
            await let_the_loop_run()

        assert len(world.ended) == 1
        assert len(world.registry) == 0

    async def _blocked_close(self, world: World, record: TransferRecord):
        """An attempt whose leftover connection is being closed, the close
        waits for ``release``
        """
        world.peer.hold = asyncio.Event()
        attempt = world.start(record)
        assert attempt is not None
        await let_the_loop_run()
        reached, release = asyncio.Event(), asyncio.Event()
        return attempt, reached, release

    async def test_a_cancellation_during_the_final_close_still_releases_the_attempt(self, world: World):
        record = await world.download()
        attempt, reached, release = await self._blocked_close(world, record)

        async with socket_pair() as (ours, theirs):
            connection = world.offer(ours)
            real = connection.close

            async def close() -> None:
                reached.set()
                await release.wait()
                await real()

            connection.close = close  # type: ignore[method-assign]
            uploader = Uploader(theirs)
            await uploader.send_ticket()
            await let_the_loop_run()

            world.registry.cancel(record)
            await until_reached(reached, attempt.task)  # type: ignore[arg-type]
            assert len(world.registry) == 1  # held until what it holds is closed
            assert world.ended == []

            assert attempt.task is not None
            attempt.task.cancel()  # and once more, during the clean-up
            await let_the_loop_run()
            release.set()
            await eventually(lambda: world.ended)
            assert await uploader.is_closed_by_us()

        assert len(world.ended) == 1
        assert world.outcome.kind is OutcomeKind.CANCELLED
        assert len(world.registry) == 0
        assert world.registry.has_room('alice')
        assert world.registry.get(record) is None

    async def test_a_new_attempt_can_start_after_a_cancelled_clean_up(self, world: World):
        record = await world.download()
        attempt, reached, release = await self._blocked_close(world, record)

        async with socket_pair() as (ours, theirs):
            connection = world.offer(ours)
            real = connection.close

            async def close() -> None:
                reached.set()
                await release.wait()
                await real()

            connection.close = close  # type: ignore[method-assign]
            await Uploader(theirs).send_ticket()
            await let_the_loop_run()
            world.registry.cancel(record)
            await until_reached(reached, attempt.task)  # type: ignore[arg-type]
            release.set()
            await eventually(lambda: world.ended)

        world.peer.hold = None
        world.service.move(record, S.QUEUED)  # what the controller does with the outcome
        assert world.start(record, ticket=TICKET + 1) is not None

    async def test_a_close_that_fails_aborts_the_connection_and_releases(self, world: World):
        record = await world.download()
        attempt, _, _ = await self._blocked_close(world, record)

        async with socket_pair() as (ours, theirs):
            connection = world.offer(ours)

            async def close() -> None:
                raise OSError("cannot close")

            connection.close = close  # type: ignore[method-assign]
            uploader = Uploader(theirs)
            await uploader.send_ticket()
            await let_the_loop_run()
            world.registry.cancel(record)
            await eventually(lambda: world.ended)

            assert await uploader.is_closed_by_us()

        assert len(world.ended) == 1
        assert len(world.registry) == 0

    async def test_what_an_attempt_writes_is_its_own_only_while_it_is_the_attempt_of_the_transfer(self, world: World):
        record = await world.download()
        attempt = world.start(record)
        assert attempt is not None
        world.registry.cancel(record)
        await eventually(lambda: world.ended)

        with pytest.raises(StaleTransferError):
            world.registry.own(attempt)


class TestAcceptorCancelled:
    async def test_a_connection_whose_task_never_ran_is_closed(self, world: World):
        async with socket_pair() as (ours, theirs):
            world.offer(ours)
            # Cancelled before the task took its first step: its body, and
            # the close in it, never run
            tasks = [task for task in asyncio.all_tasks() if 'file-connection' in task.get_name()]
            assert len(tasks) == 1
            tasks[0].cancel()

            assert await asyncio.wait_for(Uploader(theirs).is_closed_by_us(), 5)

    async def test_a_connection_that_comes_while_the_scope_is_closing_is_closed(self, world: World, scope: TaskScope):
        await scope.close(timeout=1)

        async with socket_pair() as (ours, theirs):
            world.offer(ours)

            assert await Uploader(theirs).is_closed_by_us()

    async def test_a_connection_that_was_given_to_an_attempt_is_not_closed_by_the_callback(self, world: World):
        record = await world.download()

        async with socket_pair() as (ours, theirs):
            world.start(record)
            await eventually(lambda: record.activity.step is AttemptStep.AWAITING_CONNECTION)
            world.offer(ours)
            uploader = Uploader(theirs)
            await uploader.send_ticket()
            assert await uploader.read_offset() == 0
            await uploader.send(DATA)
            await eventually(lambda: world.ended)

        assert world.outcome.kind is OutcomeKind.COMPLETED


class TestAdmission:
    def make(self, world: World, **limits: int) -> AttemptRunner:
        return AttemptRunner(world.service, world.storage, world.hooks, world.scope, world.clock, **limits)

    async def test_there_is_room_without_limits(self, world: World):
        assert world.registry.has_room('alice')

    async def test_the_active_limit_counts_every_user(self, world: World):
        registry = self.make(world, max_active=1)
        alice = await world.download('alice')
        assert start_download(registry, world.service, alice, 1, 10, world.peer) is not None  # type: ignore[arg-type]

        assert not registry.has_room('bob')
        registry.cancel(alice)
        await eventually(lambda: len(registry) == 0)
        assert registry.has_room('bob')

    async def test_the_per_user_limit_counts_one_user(self, world: World):
        registry = self.make(world, max_per_user=1)
        first = await world.service.add_download('alice', 'a')
        assert start_download(registry, world.service, first, 1, 10, world.peer) is not None  # type: ignore[arg-type]

        assert not registry.has_room('alice')
        assert registry.has_room('bob')
        registry.cancel(first)
        await eventually(lambda: len(registry) == 0)
        assert registry.has_room('alice')
