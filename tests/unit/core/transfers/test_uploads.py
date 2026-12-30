"""Uploads: who gets a slot, and what becomes of an offer. The file goes over a
real socket, everything else is at hand
"""

import asyncio
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack
from dataclasses import replace
import os
from pathlib import Path
import socket
import struct
import sys
from typing import Any

import pytest
import pytest_asyncio

from aioslsk._core.session import SessionInfo
from aioslsk._core.shares.source import NotSharedError
from aioslsk._core.transfers.uploads import uploads as upload_module
from aioslsk._core.transfers.uploads import sender as sender_module
from aioslsk._core.transfers.runtime import SWEEP_INTERVAL
from aioslsk._core.transfers.uploads.uploads import UploadAnswer
from aioslsk._core.transfers.downloads.destination import DestinationPlanner
from aioslsk._core.transfers.record import TransferRecord
from aioslsk._core.transfers.service import TransferService
from aioslsk._core.transfers.uploads.upload_rules import DefaultUploadPolicy
from aioslsk._core.transfers.uploads.sender import CLOSE_TIMEOUT, REPLY_TIMEOUT
from aioslsk._model.config import Config, Credentials, DownloadConfig, SharesConfig, TransferConfig, UsersConfig
from aioslsk._model.enums import (
    AttemptStep,
    BlockFlag,
    QueueWait,
    RejectReason,
    TransferDirection,
    TransferFailure,
    TransferState,
    UserStatus,
)
from aioslsk._model.errors import PeerError, StoreError
from aioslsk._model.events import Event
from aioslsk._model.hooks import Allow, Reject, UploadRequest
from aioslsk._model.users import UserSnapshot
from aioslsk._store.transfer_store import StoredTransfer
from aioslsk._transport.connection import FileConnection
from aioslsk._transport.connector import IncomingPeer
from aioslsk._transport.constants import DISCONNECT_TIMEOUT, TRANSFER_TIMEOUT
from aioslsk._transport.requests import RequestRegistry
from aioslsk._transport.types import PeerKind
from aioslsk._util.clock import ManualClock
from aioslsk._util.config_view import ConfigView
from aioslsk._util.tasks import TaskScope, run_to_completion
from aioslsk.protocol import messages as m
from aioslsk.protocol.codec import Channel
from tests.unit.core.transfers.helpers import (
    FakePeerConnection,
    FakePeers,
    FakeShares,
    FakeUsers,
    MemoryStorage,
    MemoryStore,
    make_controller,
    make_ports,
)
from tests.unit.transport.helpers import FakeConnection, Streams, socket_pair
from tests.unit.transport.test_connection import file_connection
from tests.waiting import eventually, let_the_loop_run, until_reached

S = TransferState
F = TransferFailure
UP = TransferDirection.UPLOAD
SONG = 'Music\\song.flac'
DATA = bytes(range(256)) * 40
OK = (True, None)


class Peers(FakePeers):
    """The users: they answer every offer in the way that a test sets"""

    def __init__(self, requests: RequestRegistry) -> None:
        super().__init__()
        self.requests = requests
        self.answer: tuple[bool, str | None] | None = OK

    async def send(self, username: str, *messages: object) -> None:
        await super().send(username, *messages)
        for message in messages:
            if isinstance(message, m.PeerTransferRequest.Request) and self.answer is not None:
                allowed, reason = self.answer
                reply = m.PeerTransferReply.Request(message.ticket, allowed, reason=reason)
                self.requests.resolve(reply, FakeConnection(Channel.PEER, username))  # type: ignore[arg-type]

    def of(self, kind: type) -> list:
        return [(username, message) for username, message in self.sent if isinstance(message, kind)]


class Policy(DefaultUploadPolicy):
    """The default one, until a test sets the answer"""

    answer: object = Allow()

    def allow(self, request: UploadRequest, user: UserSnapshot) -> Allow | Reject:
        return super().allow(request, user) if self.answer == Allow() else self.answer  # type: ignore[return-value]


class Connector:
    """Makes the file connections, the other ends are for the test"""

    def __init__(self, clock: ManualClock) -> None:
        self.clock = clock
        self.stack = AsyncExitStack()
        self.ends: list[Streams] = []
        self.made: list[FileConnection] = []
        self.error: Exception | None = None

    async def connect(self, username: str, kind: PeerKind):
        assert kind is PeerKind.FILE
        if self.error is not None:
            raise self.error

        # A test can end while this runs, the sockets are closed in any case
        ours, theirs = await run_to_completion(self.stack.enter_async_context(socket_pair()))
        for streams in (ours, theirs):
            # Small, so a test does not depend on how much the system holds
            for option in (socket.SO_SNDBUF, socket.SO_RCVBUF):
                streams.writer.get_extra_info('socket').setsockopt(socket.SOL_SOCKET, option, 32_768)

        self.ends.append(theirs)
        self.made.append(file_connection(ours, self.clock))
        return self.made[-1]


async def is_stalled(connection: FileConnection) -> None:
    """Wait until the system takes nothing more of us"""
    transport = connection._writer.transport
    sizes: list[int] = []

    def stands_still() -> bool:
        size = transport.get_write_buffer_size() if connection._writer._protocol._paused else 0  # type: ignore[attr-defined]
        if not size or sizes[-1:] != [size]:
            sizes.clear()

        sizes.append(size)
        return len(sizes) > 500

    await eventually(stands_still)


class Setup:
    def __init__(self, root: Path, clock: ManualClock, scope: TaskScope) -> None:
        self.root = root
        self.clock = clock
        self.config = TransferConfig(upload_slots=2)
        self.users = FakeUsers()
        self.store = MemoryStore()
        self.events: list[Event] = []
        self.service = TransferService(self.store, self.events.append, clock, scope, self.users)  # type: ignore[arg-type]
        self.requests = RequestRegistry(clock, strict=True)
        self.peers = Peers(self.requests)
        self.connector = Connector(clock)
        self.shares = FakeShares()
        self.server = FakePeerConnection()
        self.policy = Policy()
        self.controller = make_controller(
            self.service,
            MemoryStorage(),
            DestinationPlanner(ConfigView.fixed(DownloadConfig())),
            ConfigView(lambda: self.config),
            scope,
            clock,
            users=self.users,
            peers=self.peers,
            requests=self.requests,
            uploads=make_ports(shares=self.shares, connector=self.connector, server=self.server, policy=self.policy),
        )

    def share(self, name: str = 'song.flac', data: bytes = DATA, only_for: set[str] | None = None) -> Path:
        path = self.root / name
        path.write_bytes(data)
        self.shares.add(f'Music\\{name}', path, len(data), only_for)
        return path

    def ask(self, username: str = 'alice', path: str = SONG) -> UploadAnswer | RejectReason:
        return self.controller.uploads.upload_requested(username, path)

    def find(self, username: str = 'alice', path: str = SONG) -> TransferRecord | None:
        return self.service.find(username, path, UP)

    async def upload(self, username: str = 'alice', path: str = SONG) -> TransferRecord:
        assert self.ask(username, path) is UploadAnswer.QUEUED
        await eventually(lambda: self.find(username, path))
        record = self.find(username, path)
        assert record is not None
        return record

    async def waits(self, record: TransferRecord) -> None:
        """Until a try failed and the upload waits to be tried again"""
        await eventually(lambda: record.state is S.QUEUED and record.data.retry.next_attempt_at is not None)

    async def connected(self, count: int = 1) -> Streams:
        await eventually(lambda: len(self.connector.ends) >= count)
        return self.connector.ends[count - 1]

    async def take(self, count: int = 1, offset: int = 0) -> bytes:
        """What a user does who gets a file: all of it that was sent"""
        end = await self.connected(count)
        await end.reader.readexactly(4)
        end.writer.write(struct.pack('<Q', offset))
        data = await end.reader.readexactly(len(DATA) - offset)
        end.writer.close()
        return data

    def refusals(self) -> list[tuple[str, str]]:
        return [(user, message.reason) for user, message in self.peers.of(m.PeerTransferQueueFailed.Request)]

    def offers(self) -> int:
        return len(self.peers.of(m.PeerTransferRequest.Request))

    def set(self, **changes: object) -> None:
        old, self.config = self.config, replace(self.config, **changes)  # type: ignore[arg-type]
        base = Config(Credentials('me', 'x'), data_dir=self.root)
        self.controller.uploads.config_changed(replace(base, transfers=old), replace(base, transfers=self.config))


@pytest_asyncio.fixture
async def s(tmp_path: Path, clock: ManualClock, scope: TaskScope) -> AsyncIterator[Setup]:
    setup = Setup(tmp_path, clock, scope)
    setup.controller.session_started(SessionInfo('me', 'hello', '127.0.0.1'))
    async with setup.connector.stack:
        yield setup
        await setup.controller.stop()


class TestSending:
    async def test_the_whole_file_is_sent(self, s: Setup):
        s.share()
        record = await s.upload()

        assert await s.take() == DATA
        await eventually(lambda: record.state is S.COMPLETE)

        assert record.activity.bytes_transferred == len(DATA)
        [(_, offer)] = s.peers.of(m.PeerTransferRequest.Request)
        assert (offer.direction, offer.filename, offer.filesize) == (1, SONG, len(DATA))
        assert s.peers.of(m.PeerTransferQueue.Request) == []

    async def test_the_user_gets_what_is_missing(self, s: Setup):
        s.share()
        record = await s.upload()

        assert await s.take(offset=1000) == DATA[1000:]
        await eventually(lambda: record.state is S.COMPLETE)

        assert record.activity.bytes_transferred == len(DATA)

    async def test_a_user_who_does_not_close_the_connection(self, s: Setup, clock: ManualClock):
        s.share()
        record = await s.upload()
        end = await s.connected()
        end.writer.write(struct.pack('<Q', 0))
        await end.reader.readexactly(4 + len(DATA))
        await let_the_loop_run()
        assert record.state is S.TRANSFERRING

        await clock.advance(CLOSE_TIMEOUT)
        await eventually(lambda: record.state is S.COMPLETE)

    async def test_a_user_who_has_more_than_there_is(self, s: Setup):
        s.share()
        record = await s.upload()
        end = await s.connected()
        end.writer.write(struct.pack('<Q', len(DATA) + 1))

        await eventually(lambda: record.state is S.FAILED)

        assert record.data.failure is not None and record.data.failure.reason is F.REMOTE_REJECTED

    @pytest.mark.parametrize('where', ['ticket', 'data'])
    async def test_a_user_who_goes_is_tried_again(self, s: Setup, where: str):
        s.share(data=DATA * 2000)
        record = await s.upload()
        end = await s.connected()
        await end.reader.readexactly(4)
        if where == 'data':
            end.writer.write(struct.pack('<Q', 0))
            await end.reader.readexactly(100)

        end.writer.transport.abort()

        await s.waits(record)
        assert s.controller.attempts.uploads == 0
        assert s.refusals() == []

    async def test_a_user_who_does_not_say_where_to_start(self, s: Setup, clock: ManualClock):
        s.share()
        record = await s.upload()
        end = await s.connected()
        await end.reader.readexactly(4)
        await eventually(lambda: record.step is AttemptStep.EXCHANGING_OFFSET)
        await let_the_loop_run()

        await clock.advance(TRANSFER_TIMEOUT)

        await s.waits(record)
        assert await end.reader.read() == b''
        assert s.controller.attempts.uploads == 0

    async def test_a_user_who_stops_reading(self, s: Setup, clock: ManualClock):
        s.share(data=DATA * 2000)
        record = await s.upload()
        end = await s.connected()
        end.writer.write(struct.pack('<Q', 0))
        await end.reader.readexactly(100)
        [connection] = s.connector.made
        await is_stalled(connection)
        await clock.advance(TRANSFER_TIMEOUT / 2)
        assert record.state is S.TRANSFERRING

        # In steps: the system can still take a little, and then the wait
        # begins again
        started = clock.monotonic()
        while record.state is S.TRANSFERRING:
            assert clock.monotonic() - started < 3 * TRANSFER_TIMEOUT
            await clock.advance(DISCONNECT_TIMEOUT / 2)
            await let_the_loop_run()

        await s.waits(record)
        assert s.controller.attempts.uploads == 0

    async def test_a_download_from_the_user_with_the_same_ticket(self, s: Setup):
        """The ticket of an upload is ours and that of a download is theirs"""
        s.share()
        record = await s.upload()
        end = await s.connected()
        [ticket] = struct.unpack('<I', await end.reader.readexactly(4))
        download = await s.service.add_download('alice', SONG)

        s.controller.downloads.peer_offered(download, ticket, 3, FakePeerConnection())  # type: ignore[arg-type]
        await eventually(lambda: download.step is AttemptStep.AWAITING_CONNECTION)
        async with socket_pair() as (ours, theirs):
            connection = file_connection(ours, s.clock)
            s.controller.attempts.accept_file_connection(
                IncomingPeer('alice', PeerKind.FILE, connection, 0, indirect=False)
            )
            theirs.writer.write(struct.pack('<I', ticket))
            assert await theirs.reader.readexactly(8) == bytes(8)
            assert download.state is S.TRANSFERRING
            theirs.writer.close()
            await eventually(lambda: download.state is S.QUEUED)

        assert record.step is AttemptStep.EXCHANGING_OFFSET
        end.writer.write(struct.pack('<Q', 0))
        assert await end.reader.readexactly(len(DATA)) == DATA
        end.writer.close()
        await eventually(lambda: record.state is S.COMPLETE)

    @pytest.mark.parametrize('size', [len(DATA) - 1, len(DATA) + 1])
    async def test_a_file_that_changes_after_the_offer_is_not_sent(self, s: Setup, size: int):
        path = s.share()
        record = await s.upload()
        end = await s.connected()
        await end.reader.readexactly(4)
        path.write_bytes(bytes(size))
        end.writer.write(struct.pack('<Q', 0))

        await s.waits(record)

        assert await end.reader.read() == b''

    async def test_a_file_that_is_written_again_with_the_same_size(self, s: Setup):
        path = s.share()
        record = await s.upload()
        end = await s.connected()
        await end.reader.readexactly(4)
        path.write_bytes(bytes(len(DATA)))
        os.utime(path, ns=(1, 1))
        end.writer.write(struct.pack('<Q', 0))

        await s.waits(record)

        assert await end.reader.read() == b''

    @pytest.mark.skipif(sys.platform == 'win32', reason="an open file cannot be replaced there")
    async def test_what_is_put_in_the_place_of_the_file_is_not_sent(self, s: Setup):
        path = s.share()
        record = await s.upload()
        end = await s.connected()
        (s.root / 'secret').write_bytes(bytes(len(DATA)))
        path.unlink()
        path.symlink_to(s.root / 'secret')
        await end.reader.readexactly(4)
        end.writer.write(struct.pack('<Q', 0))

        # Also not the one from before: nothing tells whether it is shared
        await s.waits(record)
        assert await end.reader.read() == b''

    async def test_a_file_that_changes_while_it_is_sent(self, s: Setup):
        path = s.share(data=DATA * 2000)
        record = await s.upload()
        end = await s.connected()
        end.writer.write(struct.pack('<Q', 0))
        await end.reader.readexactly(100)

        os.utime(path, ns=(1, 1))

        assert len(await end.reader.read()) < len(DATA) * 2000
        await s.waits(record)

    async def test_a_file_that_was_being_opened_is_closed(self, s: Setup, monkeypatch: pytest.MonkeyPatch):
        s.share()
        opening, go_on, opened = asyncio.Event(), asyncio.Event(), []
        open_file = s.shares.open_file

        async def slow(located: object) -> object:
            opening.set()
            await go_on.wait()
            opened.append(await open_file(located))  # type: ignore[arg-type]
            return opened[0]

        monkeypatch.setattr(s.shares, 'open_file', slow)
        record = await s.upload()
        await eventually(opening.is_set)
        aborting = asyncio.ensure_future(s.controller.abort(record))
        await let_the_loop_run()
        go_on.set()
        await aborting

        assert opened[0].closed

    async def test_the_size_is_the_one_of_the_file_now(self, s: Setup):
        path = s.share()
        s.shares.add(SONG, path, 5)

        record = await s.upload()

        assert await s.take() == DATA
        await eventually(lambda: record.state is S.COMPLETE)
        assert record.data.size == len(DATA)

    async def test_a_file_that_is_gone(self, s: Setup):
        s.share().unlink()

        record = await s.upload()
        await eventually(lambda: record.state is S.FAILED and s.refusals())

        assert record.data.failure is not None and record.data.failure.reason is F.FILE_NOT_SHARED
        assert s.refusals() == [('alice', 'File not shared.')]
        assert s.offers() == 0

    @pytest.mark.parametrize('reachable', [True, False])
    async def test_a_file_that_cannot_be_read(self, s: Setup, monkeypatch: pytest.MonkeyPatch, reachable: bool):
        """The user is told once, and before the connection is closed"""
        s.share()
        record = await s.upload()
        end = await s.connected()
        await end.reader.readexactly(4)
        connection = s.connector.made[0]
        closed_when_told: list[bool] = []
        send = s.peers.send

        async def told(username: str, *messages: object) -> None:
            closed_when_told.append(connection._writer.is_closing())
            if not reachable and len(closed_when_told) == 1:
                raise PeerError("not this time")

            await send(username, *messages)

        def broken(self: object, offset: int | None, size: int) -> bytes:
            if offset is None:
                raise OSError("the disk is gone")

            return b''

        monkeypatch.setattr(s.peers, 'send', told)
        monkeypatch.setattr(sender_module._Source, '_read', broken)
        end.writer.write(struct.pack('<Q', 0))
        await eventually(lambda: record.state is S.FAILED)
        await eventually(lambda: s.refusals())
        await let_the_loop_run()

        assert s.refusals() == [('alice', 'File read error.')]
        assert closed_when_told == ([False] if reachable else [False, True])
        assert record.data.failure is not None
        assert record.data.failure.reason is TransferFailure.LOCAL_IO_ERROR

    async def test_no_connection_can_be_made(self, s: Setup):
        s.share()
        s.connector.error = PeerError('alice', 'cannot connect')

        await s.waits(await s.upload())


class TestPermission:
    """Being allowed when asking is not enough, waiting can take hours"""

    async def test_a_user_who_is_blocked_when_a_slot_comes_free(self, s: Setup):
        s.set(upload_slots=0)
        s.share()
        record = await s.upload()
        s.users.blocked['alice'] = BlockFlag.UPLOADS

        s.set(upload_slots=1)
        await eventually(lambda: record.state is S.FAILED and s.refusals())
        await let_the_loop_run()

        assert record.data.failure is not None and record.data.failure.reason is F.BLOCKED
        assert s.refusals() == [('alice', 'File not shared.')]
        assert (s.offers(), s.connector.ends, s.controller.attempts.uploads) == (0, [], 0)

    @pytest.mark.parametrize('answer', [Reject(RejectReason.BANNED), None, True])
    async def test_a_policy_that_changes_its_mind_before_the_contents(self, s: Setup, answer: object):
        s.share()
        record = await s.upload()
        end = await s.connected()
        await end.reader.readexactly(4)
        s.policy.answer = answer

        end.writer.write(struct.pack('<Q', 0))
        await eventually(lambda: record.state is S.FAILED and s.refusals())

        assert await end.reader.read() == b''
        assert s.refusals() == [('alice', 'Banned' if isinstance(answer, Reject) else 'File not shared.')]

    async def test_a_file_that_is_not_shared_any_more_before_the_contents(self, s: Setup):
        s.share()
        record = await s.upload()
        end = await s.connected()
        del s.shares.files[SONG]
        end.writer.write(struct.pack('<Q', 0))

        await eventually(lambda: record.state is S.FAILED)

        assert await end.reader.read() == struct.pack('<I', s.peers.of(m.PeerTransferRequest.Request)[0][1].ticket)

    async def test_a_user_who_is_blocked_while_the_file_is_sent(self, s: Setup):
        s.share(data=DATA * 2000)
        record = await s.upload()
        end = await s.connected()
        end.writer.write(struct.pack('<Q', 0))
        await end.reader.readexactly(100)
        assert record.state is S.TRANSFERRING
        # They stop reading, until the system takes nothing more of us
        [connection] = s.connector.made
        transport = connection._writer.transport
        await is_stalled(connection)
        s.users.blocked['alice'] = BlockFlag.UPLOADS

        base = Config(Credentials('me', 'x'), data_dir=s.root)
        s.controller.uploads.config_changed(base, replace(base, users=UsersConfig(friends=frozenset({'x'}))))
        await eventually(lambda: record.state is S.FAILED and s.refusals())
        await eventually(lambda: s.controller.attempts.uploads == 0)

        assert record.data.failure is not None and record.data.failure.reason is F.BLOCKED
        assert transport.get_write_buffer_size() == 0


class TestTheAnswerToAnOffer:
    @pytest.mark.parametrize(
        ('reason', 'failure'),
        [('Cancelled', F.REMOTE_REJECTED), ('File not shared.', F.FILE_NOT_SHARED), (None, F.REMOTE_REJECTED)],
    )
    async def test_a_refusal_is_the_end(self, s: Setup, reason: str | None, failure: TransferFailure):
        s.share()
        s.peers.answer = (False, reason)

        record = await s.upload()
        await eventually(lambda: record.state is S.FAILED)
        await let_the_loop_run()

        assert record.data.failure is not None and record.data.failure.reason is failure
        assert s.refusals() == []

    async def test_a_user_who_is_not_ready_is_asked_later(self, s: Setup):
        s.share()
        s.peers.answer = (False, 'Queued')
        record = await s.upload()
        await s.waits(record)

        s.peers.answer = OK
        assert record.data.retry.next_attempt_at is not None
        await s.clock.advance(record.data.retry.next_attempt_at.timestamp() - s.clock.time())

        assert await s.take() == DATA
        await eventually(lambda: record.state is S.COMPLETE)

    async def test_no_answer(self, s: Setup):
        s.share()
        s.peers.answer = None
        record = await s.upload()
        await eventually(lambda: s.offers() == 1)
        await let_the_loop_run()

        await s.clock.advance(REPLY_TIMEOUT)

        await s.waits(record)
        assert len(s.requests) == 0

    async def test_an_answer_that_comes_late(self, s: Setup):
        """It is not taken for the answer to the next offer"""
        s.share()
        s.peers.answer = None
        record = await s.upload()
        await eventually(lambda: s.offers() == 1)
        await let_the_loop_run()
        await s.clock.advance(REPLY_TIMEOUT)
        await s.waits(record)
        assert record.data.retry.next_attempt_at is not None
        await s.clock.advance(record.data.retry.next_attempt_at.timestamp() - s.clock.time())
        await eventually(lambda: s.offers() == 2)
        await let_the_loop_run()
        first, second = [message.ticket for _, message in s.peers.of(m.PeerTransferRequest.Request)]
        assert first != second

        alice = FakeConnection(Channel.PEER, 'alice')
        s.requests.resolve(m.PeerTransferReply.Request(first, True), alice)  # type: ignore[arg-type]
        await let_the_loop_run()
        assert s.connector.ends == []

        s.requests.resolve(m.PeerTransferReply.Request(second, True), alice)  # type: ignore[arg-type]
        assert await s.take() == DATA
        await eventually(lambda: record.state is S.COMPLETE)


class TestAsking:
    async def test_what_is_not_shared_with_the_user_is_refused(self, s: Setup):
        s.share(only_for={'bob'})

        assert s.ask('alice') is RejectReason.FILE_NOT_SHARED
        assert s.ask('bob') is UploadAnswer.QUEUED
        await eventually(lambda: s.find('bob'))
        assert s.find('alice') is None

    async def test_a_user_who_is_blocked_is_refused(self, s: Setup):
        s.share()
        s.users.blocked['alice'] = BlockFlag.UPLOADS

        assert s.ask() is RejectReason.FILE_NOT_SHARED

    async def test_asking_twice_makes_one_upload(self, s: Setup):
        s.share()
        s.set(upload_slots=0)

        assert (s.ask(), s.ask()) == (UploadAnswer.QUEUED, UploadAnswer.QUEUED)
        await eventually(lambda: s.find())
        await let_the_loop_run()

        assert len(list(s.service)) == 1

    async def test_asking_while_it_is_sent_changes_nothing(self, s: Setup):
        s.share()
        record = await s.upload()
        await s.connected()

        assert s.ask() is UploadAnswer.BUSY
        assert record.state is S.CONNECTING

    @pytest.mark.parametrize('operation', ['pause', 'abort'])
    async def test_what_we_stopped_stays_stopped(self, s: Setup, operation: str):
        path = s.share()
        s.set(upload_slots=0)
        record = await s.upload()

        await getattr(s.controller, operation)(record)
        await eventually(lambda: s.refusals())

        assert s.refusals() == [('alice', 'Cancelled')]
        assert s.ask() is RejectReason.CANCELLED
        assert path.read_bytes() == DATA

    async def test_removing_an_upload_that_is_sent(self, s: Setup):
        path = s.share()
        record = await s.upload()
        await s.connected()

        await s.controller.remove(record)
        await eventually(lambda: s.refusals())

        assert s.refusals() == [('alice', 'Cancelled')]
        assert (path.read_bytes(), s.find(), s.controller.attempts.uploads) == (DATA, None, 0)
        assert s.ask() is UploadAnswer.QUEUED
        await eventually(lambda: s.find())

    async def test_a_complete_upload_starts_over(self, s: Setup):
        s.share()
        record = await s.upload()
        await s.take()
        await eventually(lambda: record.state is S.COMPLETE)

        assert s.ask() is UploadAnswer.QUEUED

        assert await s.take(2) == DATA
        await eventually(lambda: record.state is S.COMPLETE)
        assert s.find() is record

    async def test_asking_again_ends_the_delay_after_a_failure(self, s: Setup):
        s.share()
        s.connector.error = PeerError('alice', 'cannot connect')
        record = await s.upload()
        await s.waits(record)
        s.connector.error = None

        s.ask()

        assert await s.take() == DATA

    async def test_asking_before_we_know_that_the_connection_is_gone(self, s: Setup):
        s.share()
        record = await s.upload()
        end = await s.connected()

        # The user closed it and asks again, and the question comes first
        assert s.ask() is UploadAnswer.BUSY
        end.writer.close()

        assert await s.take(2) == DATA
        await eventually(lambda: record.state is S.COMPLETE)

    async def test_an_older_question_does_not_end_the_delay_of_a_later_failure(self, s: Setup):
        s.share()
        record = await s.upload()
        end = await s.connected()
        s.ask()
        end.writer.close()
        end = await s.connected(2)

        end.writer.close()

        await s.waits(record)


class TestLimits:
    async def test_files(self, s: Setup):
        s.set(upload_slots=0, max_queued_files_per_user=2)
        for name in 'abc':
            s.share(name)

        # At once: the first two are not stored yet
        answers = [s.ask('alice', f'Music\\{name}') for name in 'abc']

        assert answers == [UploadAnswer.QUEUED, UploadAnswer.QUEUED, RejectReason.TOO_MANY_FILES]
        assert s.ask('bob', 'Music\\c') is UploadAnswer.QUEUED
        await eventually(lambda: len(s.controller.uploads.queue) == 3)
        assert s.ask('alice', 'Music\\c') is RejectReason.TOO_MANY_FILES
        assert s.ask('alice', 'Music\\a') is UploadAnswer.QUEUED

    async def test_bytes(self, s: Setup):
        s.set(upload_slots=0, max_queued_bytes_per_user=25)
        for name in 'abc':
            s.share(name, bytes(10))

        answers = [s.ask('alice', f'Music\\{name}') for name in 'abc']

        assert answers == [UploadAnswer.QUEUED, UploadAnswer.QUEUED, RejectReason.TOO_MANY_MEGABYTES]
        await eventually(lambda: len(s.controller.uploads.queue) == 2)

    async def test_asking_twice_at_once_is_one_file(self, s: Setup):
        s.set(upload_slots=0, max_queued_files_per_user=1, max_queued_bytes_per_user=len(DATA))
        s.share()

        assert (s.ask(), s.ask()) == (UploadAnswer.QUEUED, UploadAnswer.QUEUED)
        await eventually(lambda: len(s.controller.uploads.queue) == 1)
        await let_the_loop_run()
        assert s.controller.uploads.queue.occupied == len(s.controller.uploads.queue) == 1

    async def test_there_is_a_maximum_for_all_users(self, s: Setup, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setattr(upload_module, 'MAX_ALL_QUEUED_UPLOADS', 2)
        s.set(upload_slots=0)
        s.share()

        assert [s.ask(user) for user in ('a', 'b', 'c')][1:] == [UploadAnswer.QUEUED, RejectReason.TOO_MANY_FILES]
        await eventually(lambda: len(s.controller.uploads.queue) == 2)
        assert s.ask('c') is RejectReason.TOO_MANY_FILES
        assert s.ask('a') is UploadAnswer.QUEUED

    async def test_there_is_a_maximum_without_a_limit(self, s: Setup, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setattr(upload_module, 'MAX_QUEUED_UPLOADS', 1)
        s.set(upload_slots=0)
        s.share('a')
        s.share('b')

        assert s.ask('alice', 'Music\\a') is UploadAnswer.QUEUED
        assert s.ask('alice', 'Music\\b') is RejectReason.TOO_MANY_FILES
        await eventually(lambda: s.find('alice', 'Music\\a'))

    @pytest.mark.parametrize(
        ('limits', 'most', 'reason'),
        [
            ({'max_queued_files_per_user': 2}, None, RejectReason.TOO_MANY_FILES),
            ({'max_queued_bytes_per_user': 20}, None, RejectReason.TOO_MANY_MEGABYTES),
            ({}, 2, RejectReason.TOO_MANY_FILES),
        ],
        ids=['files', 'bytes', 'all users'],
    )
    async def test_an_upload_that_was_just_stored_counts_once(
        self, s: Setup, monkeypatch: pytest.MonkeyPatch, limits: dict[str, int], most: int | None, reason: RejectReason
    ):
        if most is not None:
            monkeypatch.setattr(upload_module, 'MAX_ALL_QUEUED_UPLOADS', most)

        s.set(upload_slots=0, **limits)
        for name in 'abc':
            s.share(name, bytes(10))

        assert s.ask('alice', 'Music\\a') is UploadAnswer.QUEUED
        # Before the callbacks of the insert get their turn
        await eventually(lambda: len(s.controller.uploads.queue) == 1)

        assert s.ask('alice', 'Music\\b') is UploadAnswer.QUEUED
        assert s.ask('alice', 'Music\\c') is reason
        await let_the_loop_run()
        assert s.controller.uploads.queue.of('alice') == (2, 20)
        assert s.controller.uploads.queue.occupied == len(s.controller.uploads.queue) == 2

    async def test_an_upload_that_cannot_be_stored_does_not_count(self, s: Setup, monkeypatch: pytest.MonkeyPatch):
        s.set(upload_slots=0, max_queued_files_per_user=1)
        s.share('a')
        s.share('b')

        async def refuse(transfer: StoredTransfer) -> StoredTransfer:
            raise StoreError("the disk is full")

        with monkeypatch.context() as patched:
            patched.setattr(s.store, 'insert', refuse)
            assert s.ask('alice', 'Music\\a') is UploadAnswer.QUEUED
            await eventually(lambda: s.controller.uploads.queue.occupied == 0)

        assert s.ask('alice', 'Music\\b') is UploadAnswer.QUEUED
        await eventually(lambda: s.find('alice', 'Music\\b'))

    async def test_a_request_that_is_over_does_not_end_a_newer_one(self, s: Setup):
        s.set(upload_slots=0)
        s.share()
        assert s.ask() is UploadAnswer.QUEUED
        older = s.controller.uploads.queue.pending('alice', SONG)
        assert older is not None
        await eventually(lambda: s.controller.uploads.queue.pending('alice', SONG) is None)
        record = s.find()
        assert record is not None
        await s.controller.remove(record)

        assert s.ask() is UploadAnswer.QUEUED
        s.controller.uploads.queue.release(older)

        assert s.controller.uploads.queue.occupied == 1
        await eventually(lambda: s.find())
        await let_the_loop_run()
        assert s.controller.uploads.queue.pending('alice', SONG) is None


class TestSlots:
    async def fill(self, s: Setup, *users: str) -> list[TransferRecord]:
        s.share()
        return [await s.upload(user) for user in users]

    async def test_no_more_uploads_than_slots(self, s: Setup):
        records = await self.fill(s, 'alice', 'bob', 'carol')
        await s.connected(2)

        assert [record.state for record in records] == [S.CONNECTING, S.CONNECTING, S.QUEUED]
        assert (s.controller.stats().free_upload_slots, s.controller.stats().queued_uploads) == (0, 1)
        assert records[2].queue is not None
        assert records[2].queue.waiting_for is QueueWait.SLOT
        assert s.controller.uploads.place_of_upload('carol', SONG) == 1

        await s.take(1)
        await s.connected(3)
        assert records[2].state is S.CONNECTING

    async def test_a_user_gets_one_file_at_a_time(self, s: Setup):
        s.share('a')
        s.share('b')
        first, second = await s.upload(path='Music\\a'), await s.upload(path='Music\\b')
        await s.connected()
        await let_the_loop_run()
        assert (first.state, second.state) == (S.CONNECTING, S.QUEUED)

        await s.take(1)
        await s.take(2)

        await eventually(lambda: second.state is S.COMPLETE)

    async def test_a_released_slot_can_serve_another_peer_while_the_retry_is_unsettled(self, s: Setup):
        s.set(upload_slots=1)
        s.share('a')
        s.share('b')
        first = await s.upload(path='Music\\a')
        end = await s.connected()
        second = await s.upload(path='Music\\b')
        other = await s.upload('bob', path='Music\\a')

        async with s.service.lock(first):
            end.writer.close()
            await s.connected(2)
            assert s.controller.attempts.get(first) is None
            assert first.attempt is not None
            assert second.state is S.QUEUED
            assert other.state is S.CONNECTING
            assert s.ask(path='Music\\a') is UploadAnswer.BUSY

        assert await s.take(2) == DATA
        await s.connected(3)
        assert first.state is S.CONNECTING
        assert second.state is S.QUEUED
        assert await s.take(3) == DATA
        assert await s.take(4) == DATA
        await eventually(lambda: second.state is S.COMPLETE)
        assert first.state is other.state is S.COMPLETE
        assert not s.controller.uploads._serving

    async def test_more_slots_start_what_waits(self, s: Setup):
        s.set(upload_slots=0)
        [record] = await self.fill(s, 'alice')
        await let_the_loop_run()
        assert record.state is S.QUEUED

        s.set(upload_slots=1)

        assert record.state is S.CONNECTING

    async def test_who_goes_first(self, s: Setup):
        s.set(upload_slots=0)
        s.users.friends.add('bob')
        s.users.privileged.add('carol')
        records = await self.fill(s, 'alice', 'bob', 'carol')
        assert [s.controller.uploads.place_of_upload(user, SONG) for user in ('alice', 'bob', 'carol')] == [3, 2, 1]

        s.set(upload_slots=1)

        assert [record.state for record in records] == [S.QUEUED, S.QUEUED, S.CONNECTING]

    async def test_a_user_who_is_offline_is_passed_over(self, s: Setup):
        s.set(upload_slots=0)
        alice, bob = await self.fill(s, 'alice', 'bob')
        s.users.statuses['alice'] = UserStatus.OFFLINE
        s.controller.user_status_changed('alice', UserStatus.OFFLINE, None)
        await let_the_loop_run()

        s.set(upload_slots=2)
        assert (alice.state, bob.state) == (S.QUEUED, S.CONNECTING)

        s.users.statuses['alice'] = UserStatus.ONLINE
        s.controller.user_status_changed('alice', UserStatus.ONLINE, UserStatus.OFFLINE)
        await eventually(lambda: alice.state is S.CONNECTING)
        assert s.peers.of(m.PeerTransferQueue.Request) == []

    async def test_nothing_starts_without_a_session(self, s: Setup):
        s.set(upload_slots=0)
        [record] = await self.fill(s, 'alice')
        s.controller.session_ended()
        s.set(upload_slots=2)
        await let_the_loop_run()
        assert record.state is S.QUEUED

        # Who asked was there in the session before, now the server has to tell
        s.controller.session_started(SessionInfo('me', 'hello', '127.0.0.1'))
        await let_the_loop_run()
        assert record.state is S.QUEUED

        s.users.statuses['alice'] = UserStatus.ONLINE
        s.controller.user_status_changed('alice', UserStatus.ONLINE, None)
        await eventually(lambda: record.state is S.CONNECTING)

    async def test_an_upload_that_cannot_start_is_not_tried_over_and_over(
        self, s: Setup, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ):
        s.set(upload_slots=0)
        [record] = await self.fill(s, 'alice')
        launch, tries = s.controller.attempts.launch, []

        def broken(attempt: object) -> None:
            tries.append(attempt)
            raise ValueError("broken")

        monkeypatch.setattr(s.controller.attempts, 'launch', broken)
        s.set(upload_slots=1)
        await let_the_loop_run()
        s.ask()
        assert (len(tries), s.controller.attempts.uploads) == (1, 0)
        assert "failed to start" in caplog.text

        monkeypatch.setattr(s.controller.attempts, 'launch', launch)
        await s.clock.advance(SWEEP_INTERVAL)

        assert await s.take() == DATA


class TestChecking:
    """What was allowed when an upload started can be refused later"""

    async def test_a_file_that_the_disk_refuses_before_it_is_sent(self, s: Setup, monkeypatch: pytest.MonkeyPatch):
        s.share()
        record = await s.upload()
        end = await s.connected()
        await end.reader.readexactly(4)

        monkeypatch.setattr(s.shares, 'open_file', self.refuse)
        end.writer.write(struct.pack('<Q', 0))
        await eventually(lambda: record.state is S.FAILED)

        assert await end.reader.read() == b''
        assert record.data.failure is not None and record.data.failure.reason is F.FILE_NOT_SHARED
        await eventually(lambda: s.refusals() == [('alice', 'File not shared.')])

    @pytest.mark.parametrize('sending', [False, True])
    async def test_a_file_that_the_disk_refuses_after_a_change(
        self, s: Setup, monkeypatch: pytest.MonkeyPatch, sending: bool
    ):
        s.share(data=DATA * 2000)
        record = await s.upload()
        end = await s.connected()
        await end.reader.readexactly(4)
        if sending:
            end.writer.write(struct.pack('<Q', 0))
            await end.reader.readexactly(100)

        monkeypatch.setattr(s.shares, 'open_file', self.refuse)
        base = Config(Credentials('me', 'x'), data_dir=s.root)
        s.controller.uploads.config_changed(base, replace(base, shares=SharesConfig(follow_symlinks=False)))
        await eventually(lambda: record.state is S.FAILED)

        assert record.data.failure is not None and record.data.failure.reason is F.FILE_NOT_SHARED
        await eventually(lambda: s.refusals() == [('alice', 'File not shared.')])
        await eventually(lambda: s.controller.attempts.uploads == 0)

    async def test_a_disk_that_fails_ends_nothing(self, s: Setup, monkeypatch: pytest.MonkeyPatch):
        s.share()
        record = await s.upload()
        await s.connected()
        open_file = s.shares.open_file
        monkeypatch.setattr(s.shares, 'open_file', self.fail)

        s.controller.uploads.shares_changed()
        base = Config(Credentials('me', 'x'), data_dir=s.root)
        s.controller.uploads.config_changed(base, replace(base, shares=SharesConfig(follow_symlinks=False)))
        await let_the_loop_run()
        assert record.state is S.CONNECTING

        monkeypatch.setattr(s.shares, 'open_file', open_file)
        assert await s.take() == DATA

    def replace_file(self, s: Setup) -> None:
        """As when a link leads to another file. A file that is open cannot be
        moved on Windows
        """
        other = s.root / 'other'
        other.write_bytes(DATA)
        s.shares.add(SONG, other, len(DATA))

    def change_rules(self, s: Setup) -> None:
        base = Config(Credentials('me', 'x'), data_dir=s.root)
        s.controller.uploads.config_changed(base, replace(base, shares=SharesConfig(follow_symlinks=False)))

    @pytest.mark.parametrize('sending', [False, True])
    async def test_a_file_that_was_replaced(self, s: Setup, sending: bool):
        """What is checked is another file than the one that is being sent"""
        old = DATA * 2000
        s.share(data=old)
        record = await s.upload()
        end = await s.connected()
        await end.reader.readexactly(4)
        if sending:
            end.writer.write(struct.pack('<Q', 0))
            await end.reader.readexactly(100)

        self.replace_file(s)
        self.change_rules(s)
        await s.waits(record)

        assert len(await self.rest(end)) < len(old) - 100
        assert s.refusals() == []
        # The next try sends what is there now
        s.ask()
        assert await s.take(2) == DATA

    async def test_a_file_that_was_replaced_before_it_is_sent(self, s: Setup):
        s.share()
        record = await s.upload()
        end = await s.connected()
        await end.reader.readexactly(4)
        self.replace_file(s)

        end.writer.write(struct.pack('<Q', 0))
        await s.waits(record)

        assert await self.rest(end) == b''

    async def test_a_check_that_is_late_does_not_end_the_next_try(self, s: Setup, monkeypatch: pytest.MonkeyPatch):
        s.share()
        record = await s.upload()
        await s.connected()
        first = s.controller.attempts.get(record)
        assert first is not None
        open_file, asked, answer = s.shares.open_file, asyncio.Event(), asyncio.Event()

        async def late(located: object) -> None:
            asked.set()
            await answer.wait()
            raise NotSharedError("it was excluded")

        monkeypatch.setattr(s.shares, 'open_file', late)
        self.change_rules(s)
        await until_reached(asked, first.task)
        monkeypatch.setattr(s.shares, 'open_file', open_file)

        s.connector.ends[0].writer.close()
        await s.waits(record)
        s.ask()
        await s.connected(2)
        second = s.controller.attempts.get(record)
        assert second is not None and second is not first

        answer.set()
        await eventually(lambda: not first.checking)
        await let_the_loop_run()

        assert s.controller.attempts.get(record) is second
        assert await s.take(2) == DATA

    async def test_a_check_by_the_rules_of_before_ends_nothing(self, s: Setup, monkeypatch: pytest.MonkeyPatch):
        """The answer is there before the sweep for the new rules gets to it"""
        s.share()
        record = await s.upload()
        await s.connected()
        attempt = s.controller.attempts.get(record)
        assert attempt is not None
        rules, asked, answer = s.controller.uploads._rules, asyncio.Event(), asyncio.Event()

        check = rules.check

        async def late(*args: object) -> bool:
            asked.set()
            await answer.wait()
            raise NotSharedError("it was excluded")

        monkeypatch.setattr(rules, 'check', late)
        self.change_rules(s)
        await until_reached(asked, attempt.task)
        monkeypatch.setattr(rules, 'check', check)

        answer.set()
        self.change_rules(s)
        await eventually(lambda: not attempt.checking)

        assert record.state is S.CONNECTING
        assert await s.take() == DATA

    async def test_there_is_one_check_at_a_time(self, s: Setup, monkeypatch: pytest.MonkeyPatch):
        s.share()
        record = await s.upload()
        await s.connected()
        attempt = s.controller.attempts.get(record)
        assert attempt is not None
        open_file, asked, answer = s.shares.open_file, [], asyncio.Event()

        async def slow(located: Any) -> Any:
            asked.append(len(asked))
            await answer.wait()
            if len(asked) == 1:
                # By rules that are not the ones any more
                raise NotSharedError("it was excluded")

            return await open_file(located)

        monkeypatch.setattr(s.shares, 'open_file', slow)
        for _ in range(5):
            self.change_rules(s)
            await let_the_loop_run()

        assert len(asked) == 1
        answer.set()
        await eventually(lambda: not attempt.checking)

        # Once more for all the changes since, and that one counts
        assert len(asked) == 2
        monkeypatch.setattr(s.shares, 'open_file', open_file)
        assert await s.take() == DATA

    @staticmethod
    async def rest(end: Any) -> bytes:
        """What still comes until the connection is closed or dropped"""
        data = b''
        try:
            while part := await end.reader.read(100_000):
                data += part

        except ConnectionError:
            pass

        return data

    @staticmethod
    async def refuse(located: object) -> None:
        raise NotSharedError("it is excluded")

    @staticmethod
    async def fail(located: object) -> None:
        raise OSError("the disk is gone")

    async def test_shares_that_change(self, s: Setup):
        s.set(upload_slots=0)
        s.share()
        s.share('other')
        gone, stays = await s.upload(), await s.upload(path='Music\\other')
        del s.shares.files[SONG]

        s.controller.uploads.shares_changed()
        await s.clock.advance(SWEEP_INTERVAL)
        await eventually(lambda: s.refusals())

        assert (gone.state, stays.state) == (S.FAILED, S.QUEUED)
        assert s.refusals() == [('alice', 'File not shared.')]

    async def test_a_user_who_gets_blocked(self, s: Setup):
        s.set(upload_slots=0)
        s.share()
        record = await s.upload()
        s.users.blocked['alice'] = BlockFlag.UPLOADS

        base = Config(Credentials('me', 'x'), data_dir=s.root)
        s.controller.uploads.config_changed(base, replace(base, users=UsersConfig(friends=frozenset({'x'}))))
        await eventually(lambda: record.state is S.FAILED)

        assert record.data.failure is not None and record.data.failure.reason is F.BLOCKED


async def test_the_speed_is_told_to_the_server(s: Setup, monkeypatch: pytest.MonkeyPatch):
    s.controller.uploads._report_speed(0)
    assert s.server.sent == [] and s.controller.stats().average_upload_speed == 0

    s.controller.uploads._report_speed(1000.7)
    s.controller.uploads._report_speed(2**40)

    assert s.server.sent == [m.SendUploadSpeed.Request(1000), m.SendUploadSpeed.Request(2**32 - 1)]
    assert s.controller.stats().average_upload_speed == (1000.7 + 2**40) / 2


@pytest.mark.parametrize('seconds', [0, 2])
async def test_the_speed_of_an_upload(s: Setup, monkeypatch: pytest.MonkeyPatch, seconds: int):
    """What the user already had does not count. On Windows the clock can stand
    still while a small file is sent, and then there is no speed to tell
    """
    send_from = FileConnection.send_from

    async def slow(*args) -> None:
        await send_from(*args)
        await s.clock.advance(seconds)

    monkeypatch.setattr(FileConnection, 'send_from', slow)
    s.share()
    record = await s.upload()
    await s.take(offset=1000)
    await eventually(lambda: record.state is S.COMPLETE)

    speed = (len(DATA) - 1000) / 2 if seconds else 0
    assert s.controller.stats().average_upload_speed == speed
    assert s.server.sent == ([m.SendUploadSpeed.Request(int(speed))] if seconds else [])


async def test_many_refusals_to_a_user_are_sent_together(s: Setup):
    s.peers.hold = asyncio.Event()
    for number in range(50):
        s.controller.uploads._refusals.tell('alice', str(number), RejectReason.CANCELLED)

    await let_the_loop_run()
    s.peers.hold.set()
    await eventually(lambda: len(s.refusals()) == 50)

    await eventually(lambda: s.controller.uploads._refusals._waiting == {})
