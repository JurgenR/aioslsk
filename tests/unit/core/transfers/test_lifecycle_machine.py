"""Downloads over a random series of what users, peers and the disk do

The controller, the attempts and the storage are the real ones, on a real
folder, and a peer sends the bytes over a socket. Hypothesis picks what
happens: ask for a file, offer it and send all of it or a part, pause, resume,
restart, abort, remove, choose another place, a peer that goes away, a disk that
fails, and a client that stops and starts again. After each of them the files
on the disk have to be the ones that the transfers say
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import replace
import errno
from pathlib import Path
import shutil
import struct
import tempfile

from hypothesis import settings
from hypothesis import strategies as st
from hypothesis.stateful import RuleBasedStateMachine, initialize, invariant, precondition, rule

from aioslsk._core.session import SessionInfo
from aioslsk._core.storage.filesystem import FileSystemDownloadStorage
from aioslsk._core.transfers.downloads.destination import DestinationPlanner
from aioslsk._core.transfers.downloads.readers import DownloadData, Readers
from aioslsk._core.transfers.record import InvalidTransition, TransferRecord
from aioslsk._core.transfers.service import TransferService
from aioslsk._model.config import DownloadConfig, LimitsConfig, TransferConfig
from aioslsk._model.enums import AttemptStep, TransferState, UserStatus
from aioslsk._model.errors import DownloadRestartedError, StoreError
from aioslsk._model.events import Event, TransferAdded, TransferStateChanged
from aioslsk._store.transfer_store import StoredTransfer
from aioslsk._transport.connection import FileConnection
from aioslsk._transport.connector import IncomingPeer
from aioslsk._transport.limits import RateLimits
from aioslsk._transport.types import PeerKind
from aioslsk._util.clock import ManualClock
from aioslsk._util.config_view import ConfigView
from aioslsk._util.tasks import TaskScope
from tests.unit.core.transfers.helpers import (
    FakePeerConnection,
    FakeUsers,
    FaultyOps,
    MemoryStore,
    RecordingController,
    make_controller,
)
from tests.unit.core.transfers.test_record import ALLOWED
from tests.unit.transport.helpers import socket_pair
from tests.waiting import eventually, let_the_loop_run

S = TransferState
INSTALL = 'abc123'
INFO = SessionInfo('me', 'hello', '127.0.0.1')

# The same name three times, two of them with the same size
CONTENT: dict[str, bytes] = {
    '@@a\\one\\track.flac': b'one' * 100,
    '@@a\\two\\track.flac': b'two' * 100,
    '@@a\\three\\track.flac': b'three' * 100,
}
CATCHING_UP = {(S.PAUSED, S.COMPLETE), (S.FAILED, S.COMPLETE)}
"""What a finalisation that got further than it told leads to"""

index = st.integers(min_value=0, max_value=5)


class DownloadMachine(RuleBasedStateMachine):
    def command(self, name: str) -> Callable[..., Awaitable[None]]:
        commands: dict[str, Callable[..., Awaitable[None]]] = {
            'abort': self.controller.abort,
            'pause': self.controller.pause,
            'remove': self.controller.remove,
            'restart': self.controller.downloads.restart,
            'resume': self.controller.downloads.resume,
            'set_destination': self.controller.downloads.set_destination,
        }
        return commands[name]

    def __init__(self) -> None:
        super().__init__()
        self.loop = asyncio.new_event_loop()
        self.loop.set_debug(True)
        self.root = Path(tempfile.mkdtemp(prefix='aioslsk-machine-'))
        self.downloads = self.root / 'downloads'
        self.clock = ManualClock()
        self.scope = TaskScope('machine', strict=True, clock=self.clock)
        self.limits = RateLimits(ConfigView.fixed(LimitsConfig()), self.clock)
        self.store = MemoryStore()
        self.users = FakeUsers()
        self.users.statuses['alice'] = UserStatus.ONLINE
        self.config = DownloadConfig(directory=self.downloads, min_free_space=0)
        self.ops = FaultyOps()
        self.use_links = True
        self.events: list[Event] = []
        self.finished: dict[Path, bytes] = {}
        """The files of the downloads that completed, as they were then"""
        self.wrong: list[str] = []
        self.over: set[int] = set()
        """The ids of the transfers that were removed"""
        self.tickets = 0

    def run(self, coro):  # type: ignore[no-untyped-def]
        return self.loop.run_until_complete(coro)

    @initialize(use_links=st.booleans(), skip=st.booleans(), across=st.booleans())
    def begin(self, use_links: bool, skip: bool, across: bool) -> None:
        self.use_links = use_links
        if across:
            self.ops.device = lambda path: 1 if '.incomplete' in str(path) else 2  # type: ignore[method-assign]

        self.config = replace(self.config, skip_existing=skip)
        self.run(self._start())

    async def _start(self) -> None:
        view = ConfigView(lambda: self.config)
        self.storage = FileSystemDownloadStorage(
            view, INSTALL, ops=self.ops, platform='linux', use_links=self.use_links
        )
        self.service = TransferService(self.store, self._publish, self.clock, self.scope, self.users)  # type: ignore[arg-type]
        self.controller: RecordingController = make_controller(
            self.service,
            self.storage,
            DestinationPlanner(view),
            ConfigView(lambda: TransferConfig(download=self.config)),
            self.scope,
            self.clock,
            users=self.users,
        )
        self.readers = Readers(
            self.service, self.storage, self.controller, self.clock, self.controller.is_removing
        )
        self.reading: dict[int, tuple[DownloadData, bytearray]] = {}
        """What one reader of each download was given so far"""
        await self.service.load()
        await self.controller.start()
        self.controller.session_started(INFO)
        await self._settle()

    async def _stop(self) -> None:
        self.readers.stop()
        await self.controller.stop()
        await self.storage.close()

    async def _settle(self) -> None:
        await self.controller._quiesce()
        await let_the_loop_run()

    def _publish(self, event: Event) -> None:
        self.events.append(event)
        if not isinstance(event, TransferStateChanged):
            return

        change = (event.previous, event.snapshot.state)
        if change not in ALLOWED | CATCHING_UP:
            self.wrong.append(f"{change} is not in the table")

        if event.snapshot.state is S.COMPLETE:
            path = event.snapshot.local_path
            if path is None or not path.is_file() or path.stat().st_size != event.snapshot.size:
                self.wrong.append(f"{path} is not there when its transfer is complete")
            else:
                self.finished.setdefault(path, path.read_bytes())
                if not self.config.skip_existing and path.read_bytes() != CONTENT[event.snapshot.remote_path]:
                    self.wrong.append(f"{path} has the content of something else")

    def teardown(self) -> None:
        if hasattr(self, 'controller'):
            self.run(self._stop())

        self.run(self.scope.close(timeout=1))
        self.loop.close()
        shutil.rmtree(self.root)

    def _pick(self, number: int) -> TransferRecord:
        records = list(self.service)
        return records[number % len(records)]

    # What the user does

    @rule(path=st.sampled_from(sorted(CONTENT)))
    def download(self, path: str) -> None:
        known = {record.id for record in self.service} | self.over
        self.events.clear()
        record = self.run(self.controller.downloads.download('alice', path))
        self.run(self._settle())
        if any(isinstance(event, TransferAdded) for event in self.events):
            assert record.id not in known, "an id was given out again"

    @precondition(lambda self: len(self.service) > 0)
    @rule(
        number=index,
        operation=st.sampled_from(['pause', 'resume', 'restart', 'abort', 'remove']),
    )
    def operate(self, number: int, operation: str) -> None:
        record = self._pick(number)
        before = record.state
        try:
            self.run(self.command(operation)(record))

        except InvalidTransition:
            assert operation != 'remove'
            assert record.state in (before, S.COMPLETE, S.FAILED)

        else:
            if operation == 'remove':
                self.over.add(record.id)

        self.run(self._settle())

    @precondition(lambda self: len(self.service) > 0)
    @rule(
        number=index,
        directory=st.sampled_from([None, '', 'albums', 'albums/new']),
        filename=st.sampled_from([None, 'track.flac', 'other.flac']),
    )
    def choose_a_place(self, number: int, directory: str | None, filename: str | None) -> None:
        record = self._pick(number)
        try:
            self.run(self.controller.downloads.set_destination(record, directory, filename))

        except InvalidTransition:
            assert record.state is S.COMPLETE

        self.run(self._settle())

    @rule(skip=st.booleans())
    def change_a_setting(self, skip: bool) -> None:
        self.config = replace(self.config, skip_existing=skip)

    # What the peer does

    @precondition(lambda self: len(self.service) > 0)
    @rule(
        number=index,
        part=st.sampled_from([0, 100, None, None]),
        fault=st.sampled_from(
            [None, None, None, None, 'write', 'link', 'replace', 'open_new', 'copy', 'fsync_dir', 'commit']
        ),
    )
    def offer(self, number: int, part: int | None, fault: str | None) -> None:
        """The peer offers a file and sends it, or a part of it"""
        record = self._pick(number)
        if fault == 'commit':
            self.store.write_through_hook = self._refuse_the_commit

        elif fault is not None:
            self.ops.fail(fault, OSError(errno.EIO, 'the disk'))

        try:
            self.run(self._offer(record, part))
        finally:
            self.ops.faults.clear()
            self.store.write_through_hook = None

    def _refuse_the_commit(self, row: StoredTransfer) -> None:
        """The file has its name, and the row does not say so"""
        if row.state is S.COMPLETE:
            self.store.rows[row.id] = replace(row, state=S.QUEUED, finished_at=None, local_path=None)
            raise StoreError('the database')

    async def _offer(self, record: TransferRecord, part: int | None) -> None:
        self.tickets += 1
        content = CONTENT[record.remote_path]
        self.controller.ended.clear()
        self.controller.downloads.peer_offered(record, self.tickets, len(content), FakePeerConnection())  # type: ignore[arg-type]
        if record.state is not S.CONNECTING:
            return

        ended = self.controller.ended
        async with socket_pair() as (ours, theirs):
            await eventually(lambda: ended or record.step is AttemptStep.AWAITING_CONNECTION)
            if not ended:
                connection = FileConnection(
                    ours.reader, ours.writer, username='alice', limits=self.limits, clock=self.clock
                )
                self.controller.attempts.accept_file_connection(
                    IncomingPeer('alice', PeerKind.FILE, connection, 0, indirect=False)
                )
                theirs.writer.write(struct.pack('<I', self.tickets))
                try:
                    [offset] = struct.unpack('<Q', await theirs.reader.readexactly(8))
                    theirs.writer.write(content[offset:] if part is None else content[offset : offset + part])
                    await theirs.writer.drain()

                except (asyncio.IncompleteReadError, ConnectionError):
                    pass  # it could not be written on our side

                theirs.writer.close()

            await eventually(lambda: ended)

        await self._settle()

    @rule(status=st.sampled_from([UserStatus.OFFLINE, UserStatus.ONLINE]))
    def change_the_status(self, status: UserStatus) -> None:
        async def change() -> None:
            previous = self.users.statuses['alice']
            self.users.statuses['alice'] = status
            self.controller.user_status_changed('alice', status, previous)
            await self._settle()

        self.run(change())

    # What the client does

    @rule()
    def start_again(self) -> None:
        async def again() -> None:
            await self._stop()
            await self._start()

        before = {record.id for record in self.service}
        self.run(again())
        assert {record.id for record in self.service} == before

    # What holds after every operation

    @invariant()
    def nothing_went_wrong_on_the_way(self) -> None:
        assert self.wrong == []

    @invariant()
    def a_reader_is_given_one_file(self) -> None:
        """Never the start of one and the end of another"""
        if hasattr(self, 'readers'):
            self.run(self._read_on())

    async def _read_on(self) -> None:
        for record in list(self.service):
            if record.state is S.ABORTED:
                self.reading.pop(record.id, None)
                continue

            if record.state is not S.COMPLETE and record.data.finalisation is not None:
                continue  # the file can have its name already, what is left to read comes with the next try

            try:
                await self._read_all(record)
            except DownloadRestartedError:
                del self.reading[record.id]
                await self._read_all(record)

            _, given = self.reading[record.id]
            path = record.data.local_path
            if record.state is S.COMPLETE:
                assert path is not None and given == path.read_bytes()
            else:
                assert CONTENT[record.remote_path].startswith(given)

    async def _read_all(self, record: TransferRecord) -> None:
        data, given = self.reading.setdefault(record.id, (DownloadData(self.readers, record), bytearray()))
        await data.look()
        async with asyncio.timeout(2):
            if given and not data.available and record.state is not S.COMPLETE:
                return  # whether that is still true is known when it goes on

            while len(given) < data.available or (given and record.state is S.COMPLETE):
                chunk = await data.read(len(given), 64)
                if not chunk:
                    break

                given += chunk

    @invariant()
    def a_completed_file_stays_as_it_was(self) -> None:
        for path, content in self.finished.items():
            assert path.read_bytes() == content

    @invariant()
    def there_is_no_file_that_nobody_knows(self) -> None:
        if not hasattr(self, 'service') or any(record.data.finalisation is not None for record in self.service):
            return  # a finalisation that is to be continued can have taken a name

        found = {path for path in self.downloads.rglob('*') if path.is_file() and '.incomplete' not in path.parts}
        assert found == set(self.finished)

    @invariant()
    def partial_data_belongs_to_a_download_that_can_continue(self) -> None:
        if not hasattr(self, 'service'):
            return

        known = {
            record.data.incomplete_path
            for record in self.service
            if record.state not in (S.COMPLETE, S.ABORTED) and record.data.incomplete_path is not None
        }
        assert set((self.downloads / '.incomplete').glob('*')) <= known


TestDownloads = DownloadMachine.TestCase
TestDownloads.settings = settings(max_examples=60, stateful_step_count=30, deadline=None)
