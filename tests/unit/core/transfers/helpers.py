"""Fakes for the tests of the transfers"""

from __future__ import annotations

import asyncio
import inspect
import random
from dataclasses import replace
from pathlib import Path
from collections.abc import Awaitable, Callable
from typing import Any, BinaryIO

from aioslsk._util.fileops import FileOps
from aioslsk._core.shares.service import LocatedFile
from aioslsk._core.transfers.runtime import TransferRuntime
from aioslsk._core.transfers.uploads.uploads import UploadPorts
from aioslsk._core.transfers.progress import ProgressReporter
from aioslsk._core.transfers.record import TransferData, TransferRecord
from aioslsk._core.transfers.service import TransferService
from aioslsk._core.transfers.uploads.upload_rules import DefaultUploadPolicy
from aioslsk._model.enums import AttemptStep, BlockFlag, TransferDirection, TransferState, UserStatus
from aioslsk._model.storage import PartialWriter
from aioslsk._model.transfers import TransferSnapshot
from aioslsk._model.types import TransferId
from aioslsk._model.users import UserSnapshot
from aioslsk._store.shares_index import StoredFile
from aioslsk._store.transfer_store import StoredTransfer, _check
from aioslsk._transport.errors import ConnectionLost
from aioslsk._transport.requests import RequestRegistry
from aioslsk._util.config_view import ConfigView
from aioslsk._util.tickets import TicketGenerator
from aioslsk._transport.types import CloseReason
from aioslsk.protocol import messages as m


class MemoryStore:
    """The part of the transfer store that the service uses, kept in a dict

    Ids go up and are not given out again, as with ``AUTOINCREMENT``
    """

    def __init__(self) -> None:
        self.rows: dict[int, StoredTransfer] = {}
        self.durable: list[StoredTransfer] = []
        """What was written through, in order"""
        self.last_id: int = 0
        self.write_through_hook: Callable[[StoredTransfer], Awaitable[None] | None] | None = None
        """Runs after a row is queued and before the write returns: it can
        wait, or raise to make the write fail, as the real store's waiter does
        """

    async def insert(self, transfer: StoredTransfer) -> StoredTransfer:
        self.last_id += 1
        row = replace(transfer, id=self.last_id)
        self.rows[row.id] = row
        return row

    async def load(self) -> list[StoredTransfer]:
        return sorted(self.rows.values(), key=lambda row: row.id)

    def put(self, transfer: StoredTransfer) -> None:
        _check(transfer)
        assert transfer.id in self.rows, "a transfer that is not stored was written"
        self.rows[transfer.id] = transfer

    def delete(self, transfer_id: int) -> None:
        del self.rows[transfer_id]

    async def write_through(self, transfer: StoredTransfer) -> None:
        self.put(transfer)
        if self.write_through_hook is not None:
            result = self.write_through_hook(transfer)
            if inspect.isawaitable(result):
                await result

        self.durable.append(transfer)


class FakePeerConnection:
    """The connection that the messages of a peer come in on"""

    def __init__(self, username: str | None = 'alice') -> None:
        self.username = username
        self.sent: list[object] = []
        self.fail_with: Exception | None = None
        self.hold: asyncio.Event | None = None
        """A send waits for this to be set"""

    async def send(self, *messages: object) -> None:
        if self.hold is not None:
            await self.hold.wait()
        if self.fail_with is not None:
            raise self.fail_with
        self.sent.extend(messages)

    def send_nowait(self, *messages: object) -> None:
        if self.fail_with is not None:
            raise self.fail_with
        self.sent.extend(messages)


def lost() -> ConnectionLost:
    return ConnectionLost(CloseReason.EOF, 'the peer went')


class MemoryWriter:
    """Partial data kept in memory"""

    def __init__(self, storage: MemoryStorage, transfer_id: int, offset: int, path: Path | None) -> None:
        self._storage = storage
        self._id = transfer_id
        self.offset: int = offset
        self.incomplete_path: Path | None = path
        self.closed: bool = False
        self.flushed: int = 0
        self.writes: int = 0

    async def write(self, data: bytes) -> None:
        if self._storage.write_error is not None:
            raise self._storage.write_error
        if self._storage.on_write is not None:
            self._storage.on_write(self)
        self.writes += 1
        self._storage.data[self._id] += data

    async def flush(self) -> None:
        self.flushed += 1

    async def close(self) -> None:
        self.closed = True


class MemoryStorage:
    """The storage of the library as far as the attempts use it, in memory"""

    def __init__(self) -> None:
        self.data: dict[int, bytearray] = {}
        self.opened: list[tuple[int, int, bool]] = []
        """``(id, size, resume)`` of every open"""
        self.writers: list[MemoryWriter] = []
        self.pathless: bool = False
        self.open_error: OSError | None = None
        self.write_error: OSError | None = None
        self.on_write = None
        self.discarded: list[int] = []

    async def open_partial(self, transfer: TransferSnapshot, size: int, *, resume: bool) -> PartialWriter:
        if self.open_error is not None:
            raise self.open_error

        self.opened.append((transfer.id, size, resume))
        existing = self.data.get(transfer.id, bytearray())
        if not resume:
            existing = bytearray()
        self.data[transfer.id] = existing
        path = None if self.pathless else Path(f'/incomplete/{transfer.id}')
        writer = MemoryWriter(self, transfer.id, len(existing), path)
        self.writers.append(writer)
        return writer

    async def discard(self, transfer_id: TransferId) -> None:
        self.discarded.append(transfer_id)
        self.data.pop(transfer_id, None)


class Finisher:
    """Completes a transfer as the real finisher does: the transfer is
    ``COMPLETE`` when this returns
    """

    def __init__(self, service: TransferService) -> None:
        self._service = service
        self.completed: list[int] = []
        self.error: OSError | None = None
        self.states_seen: list[TransferState] = []

    async def complete(self, record: TransferRecord) -> None:
        if self.error is not None:
            raise self.error
        self.states_seen.append(record.state)
        record.data.local_path = Path(f'/downloads/{record.id}')
        self._service.move(record, TransferState.COMPLETE)
        self.completed.append(record.id)


class Crash(BaseException):
    """The process is gone at this point, as far as the code can tell"""


class FaultyOps(FileOps):
    """Real file operations that can be told to fail, or to stop at a
    named point of the finalisation
    """

    def __init__(self) -> None:
        self.faults: dict[str, list[list[Any]]] = {}
        """``[calls to let through, error]`` for the next calls of an operation"""
        self.calls: list[str] = []
        self.crash_at: str | None = None
        self.points: list[str] = []

    def fail(self, operation: str, error: BaseException, times: int = 1, after: int = 0) -> None:
        """Make ``times`` calls of ``operation`` raise ``error``, once ``after``
        calls went through
        """
        self.faults.setdefault(operation, []).extend([[after, error] for _ in range(times)])

    def __getattribute__(self, name: str) -> Any:
        attribute = super().__getattribute__(name)
        if name.startswith('_') or not callable(attribute) or name in ('fail',):
            return attribute

        def call(*args: Any, **kwargs: Any) -> Any:
            self.calls.append(name)
            if name == 'checkpoint':
                self.points.append(args[0])
                if args[0] == self.crash_at:
                    raise Crash(args[0])
            elif self.faults.get(name):
                entry = self.faults[name][0]
                if entry[0] > 0:
                    entry[0] -= 1
                else:
                    raise self.faults[name].pop(0)[1]

            return attribute(*args, **kwargs)

        return call


class FakeLog:
    """The finalisation log, with what is stored kept in memory"""

    def __init__(self, data: str | None = None) -> None:
        self.data: str | None = data
        self.stored: list[str | None] = []
        self.committed: list[Path | None] = []
        self.before_commit: Callable[[], Awaitable[None] | None] | None = None
        """Runs when the storage asks to commit, before it is done"""

    async def store(self, data: str | None) -> None:
        self.data = data
        self.stored.append(data)

    async def commit(self, local_path: Path | None, version: object = None) -> None:
        if self.before_commit is not None:
            result = self.before_commit()
            if inspect.isawaitable(result):
                await result

        self.data = None
        self.committed.append(local_path)


def make_record(
    transfer_id: int = 1,
    remote_path: str = '@@m\\Artist\\Album\\track.flac',
    incomplete_path: Path | None = None,
    username: str = 'alice',
) -> TransferRecord:
    data = TransferData(
        id=TransferId(transfer_id),
        direction=TransferDirection.DOWNLOAD,
        username=username,
        remote_path=remote_path,
        created_at=0.0,
    )
    data.incomplete_path = incomplete_path
    return TransferRecord(data)


class FakeUsers:
    """The users as the transfers see them: a status each, and who follows"""

    def __init__(self) -> None:
        self.statuses: dict[str, UserStatus | None] = {}
        self.followed: dict[str, int] = {}
        self.privileged: set[str] = set()
        self.friends: set[str] = set()
        self.blocked: dict[str, BlockFlag] = {}
        self.username: str | None = 'me'

    def describe(self, username: str) -> UserSnapshot:
        return UserSnapshot(
            username,
            self.status(username),
            None,
            username in self.privileged,
            None,
            username in self.friends,
            self.blocked.get(username, BlockFlag.NONE),
            False,
        )

    def status(self, username: str) -> UserStatus | None:
        return self.statuses.get(username)

    def follow(self, username: str, reason: object) -> None:
        self.followed[username] = self.followed.get(username, 0) + 1

    def unfollow(self, username: str, reason: object) -> None:
        self.followed[username] -= 1
        if self.followed[username] == 0:
            del self.followed[username]


class FakePeers:
    """Where the messages to peers go"""

    def __init__(self) -> None:
        self.sent: list[tuple[str, object]] = []
        self.error: Exception | None = None
        self.hold: asyncio.Event | None = None

    async def send(self, username: str, *messages: object) -> None:
        if self.hold is not None:
            await self.hold.wait()

        if self.error is not None:
            raise self.error

        self.sent.extend((username, message) for message in messages)

    def asked(self, username: str = 'alice') -> int:
        return sum(
            1 for user, message in self.sent if user == username and isinstance(message, m.PeerTransferQueue.Request)
        )


class FakeShares:
    """The files that are shared, with everybody or with some users"""

    def __init__(self) -> None:
        self.files: dict[str, tuple[Path, int]] = {}
        self.only_for: dict[str, set[str]] = {}

    def add(self, remote_path: str, local_path: Path, size: int, only_for: set[str] | None = None) -> None:
        self.files[remote_path] = (local_path, size)
        if only_for is not None:
            self.only_for[remote_path] = only_for

    def resolve(self, remote_path: str, username: str) -> LocatedFile | None:
        found = self.files.get(remote_path)
        if found is None or username not in self.only_for.get(remote_path, {username}):
            return None

        path, size = found
        return LocatedFile(StoredFile(1, 1, '', None, path.name, None, size, 0, None), remote_path, path)

    async def open_file(self, located: LocatedFile) -> BinaryIO:
        return open(located.local_path, 'rb')


class NoConnector:
    async def connect(self, username: str, kind: object) -> Any:
        raise AssertionError("nothing is sent in this test")


def make_ports(**ports: Any) -> UploadPorts:
    """What the uploads need, for tests that do not look at them"""
    defaults: dict[str, Any] = {
        'shares': FakeShares(),
        'policy': DefaultUploadPolicy(),
        'connector': NoConnector(),
        'server': FakePeerConnection(),
        'tickets': TicketGenerator(),
    }
    return UploadPorts(**{**defaults, **ports})


class NoJitter(random.Random):
    """A delay is the one that the policy says"""

    def uniform(self, a: float, b: float) -> float:
        return 0.0


class Hooks:
    """What an attempt needs of the controller, without any decision"""

    def __init__(self, service: TransferService, finisher: Finisher) -> None:
        self.service = service
        self.finisher = finisher
        self.ended: list[tuple[TransferRecord, Any]] = []

    def attempt_transferring(self, attempt: Any) -> None:
        self.service.move(attempt.transfer, TransferState.TRANSFERRING, step=AttemptStep.TRANSFERRING)

    async def complete_existing(self, attempt: Any) -> bool:
        return False

    async def finalise(self, record: TransferRecord) -> None:
        await self.finisher.complete(record)

    def attempt_finished(self, attempt: Any, outcome: Any) -> None:
        self.ended.append((attempt.transfer, outcome))


def start_download(registry: Any, service: Any, record: TransferRecord, ticket: int, size: int, connection: Any) -> Any:
    """What the controller does with an offer that it accepts"""
    attempt = registry.reserve(record, ticket, size, connection)
    if attempt is None:
        return None

    registry.launch(attempt)
    service.move(record, TransferState.CONNECTING, step=AttemptStep.NEGOTIATING, attempt=attempt)
    return attempt


class RecordingController(TransferRuntime):
    """A controller that keeps how the attempts ended"""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.ended: list[tuple[TransferRecord, Any]] = []

    def attempt_finished(self, attempt: Any, outcome: Any) -> None:
        self.ended.append((attempt.transfer, outcome))
        super().attempt_finished(attempt, outcome)


def make_controller(
    service: TransferService,
    storage: Any,
    planner: Any,
    config: Any,
    scope: Any,
    clock: Any,
    *,
    users: Any = None,
    peers: Any = None,
    requests: Any = None,
    uploads: UploadPorts | None = None,
    **limits: Any,
) -> RecordingController:
    """A controller around parts that a test brings, with the rest at hand"""
    progress = ProgressReporter(service, lambda event: None, ConfigView.fixed(1.0), scope, clock)
    return RecordingController(
        service,
        storage,
        planner,
        config,
        FakeUsers() if users is None else users,
        FakePeers() if peers is None else peers,
        RequestRegistry(clock, strict=True) if requests is None else requests,
        make_ports() if uploads is None else uploads,
        progress,
        scope,
        clock,
        rng=NoJitter(),
        **limits,
    )
