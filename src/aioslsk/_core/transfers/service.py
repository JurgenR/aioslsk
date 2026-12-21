"""The transfers: what exists, what state each is in, and what is stored

:class:`TransferService` owns the records. A change of state goes through
:meth:`TransferService.move`, which changes the record with ``transition()``,
stores it, publishes the change and only then tells the others
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterator
import copy
from datetime import datetime, timezone
import logging
from pathlib import Path

from ..._model.enums import AttemptStep, TransferDirection, TransferState
from ..._model.events import Event, TransferAdded, TransferRemoved, TransferStateChanged
from ..._model.transfers import FailureInfo, QueueInfo, RetryInfo, TransferSnapshot
from ..._model.types import TransferId
from ..._store.transfer_store import MAX_INTEGER, StoredTransfer, TransferStore
from ..._util.clock import Clock
from ..._util.signal import Signal
from ..._util.tasks import ScopeClosedError, TaskScope
from .record import ACTIVE, TransferRecord, snapshot_of, transition

__all__ = ['StaleTransferError', 'TransferService']

logger = logging.getLogger(__name__)

TransferKey = tuple[str, str, TransferDirection]


class StaleTransferError(Exception):
    """A record was used after its transfer was removed

    What holds a record across a wait has to look at ``record.removed`` when it
    comes back, or end when it is told of the removal
    """


def _path(value: str | None) -> Path | None:
    return None if value is None else Path(value)


def _text(value: Path | None) -> str | None:
    return None if value is None else str(value)


def to_stored(record: TransferRecord) -> StoredTransfer:
    """The row that is kept of a record, without what only the run knows"""
    retry = record.retry
    failure = record.failure
    return StoredTransfer(
        id=record.id,
        direction=record.direction,
        username=record.username,
        remote_path=record.remote_path,
        created_at=record.created_at,
        state=record.state,
        size=record.size,
        failure=None if failure is None else failure.reason,
        failure_remote_reason=None if failure is None else failure.remote_reason,
        failure_message=None if failure is None else failure.message,
        retry_attempts=retry.attempts,
        retry_next_at=None if retry.next_attempt_at is None else retry.next_attempt_at.timestamp(),
        retry_last_failure=retry.last_failure,
        started_at=record.started_at,
        finished_at=record.finished_at,
        directory_override=record.directory_override,
        filename_override=record.filename_override,
        layout_dir=record.layout_dir,
        incomplete_path=_text(record.incomplete_path),
        partial_size=record.partial_size,
        finalisation=record.finalisation,
        local_path=_text(record.local_path),
    )


def from_stored(row: StoredTransfer) -> TransferRecord:
    """The record of a row, a try that was in progress is not any more"""
    failure = None
    if row.failure is not None:
        failure = FailureInfo(row.failure, row.failure_remote_reason, row.failure_message or '')

    next_attempt_at = None
    if row.retry_next_at is not None:
        next_attempt_at = datetime.fromtimestamp(row.retry_next_at, tz=timezone.utc)

    return TransferRecord(
        id=TransferId(row.id),
        direction=row.direction,
        username=row.username,
        remote_path=row.remote_path,
        created_at=row.created_at,
        state=row.state,
        size=row.size,
        # The row keeps no counter. What a complete transfer received is its
        # size, for what is not over nothing is known until the data is opened
        bytes_transferred=row.size if row.state is TransferState.COMPLETE and row.size is not None else 0,
        failure=failure,
        retry=RetryInfo(row.retry_attempts, next_attempt_at, row.retry_last_failure),
        started_at=row.started_at,
        finished_at=row.finished_at,
        directory_override=row.directory_override,
        filename_override=row.filename_override,
        layout_dir=row.layout_dir,
        incomplete_path=_path(row.incomplete_path),
        partial_size=row.partial_size,
        finalisation=row.finalisation,
        local_path=_path(row.local_path),
    )


def _ended(task: asyncio.Task[None]) -> BaseException | None:
    """Why a task ended without settling what it was for"""
    if task.cancelled():
        return asyncio.CancelledError()

    return task.exception() or RuntimeError("the creation ended without an outcome")


def _retrieved(future: asyncio.Future[object]) -> None:
    """Whoever waited gets the failure, when nobody waits any more it is not
    one to report as well
    """
    if not future.cancelled():
        future.exception()


class TransferService:
    """The records of all transfers

    :param publish: gives an event to the public bus, it never blocks
    :param scope: where the work that outlives a call runs
    :param destination: works out the planned final path of a download from
        the settings of the moment, ``None`` leaves it out of the snapshots
    """

    def __init__(
        self,
        store: TransferStore,
        publish: Callable[[Event], None],
        clock: Clock,
        scope: TaskScope,
        *,
        destination: Callable[[TransferRecord], Path | None] | None = None,
        strict: bool = False,
    ) -> None:
        self._store: TransferStore = store
        self._publish: Callable[[Event], None] = publish
        self._clock: Clock = clock
        self._scope: TaskScope = scope
        self._destination: Callable[[TransferRecord], Path | None] | None = destination

        self.records: dict[TransferId, TransferRecord] = {}
        self._by_key: dict[TransferKey, TransferRecord] = {}
        self._duplicates: dict[TransferKey, list[TransferRecord]] = {}
        """Records for a file that another record has, in the order loaded"""
        self._creating: dict[TransferKey, asyncio.Future[TransferRecord]] = {}
        self._locks: dict[TransferId, asyncio.Lock] = {}

        self.changed: Signal[[TransferRecord, TransferState]] = Signal('transfers.changed', strict=strict)
        """A transfer went from a state to another, after the event is
        published. For the parts that react: requester, attempts, storage
        """
        self.added: Signal[[TransferRecord]] = Signal('transfers.added', strict=strict)
        """A transfer was created, after the event is published"""
        self.removed: Signal[[TransferRecord]] = Signal('transfers.removed', strict=strict)
        """A transfer was forgotten, the record is marked as removed"""

    def __len__(self) -> int:
        return len(self.records)

    def __iter__(self) -> Iterator[TransferRecord]:
        return iter(tuple(self.records.values()))

    def find(self, username: str, remote_path: str, direction: TransferDirection) -> TransferRecord | None:
        return self._by_key.get((username, remote_path, direction))

    def get(self, transfer_id: int) -> TransferRecord | None:
        return self.records.get(TransferId(transfer_id))

    def lock(self, record: TransferRecord) -> asyncio.Lock:
        """The lock of a transfer: whoever changes its file, or the state that
        decides what happens to its file, holds it. The first to take it wins
        """
        lock = self._locks.get(record.id)
        if lock is None:
            lock = self._locks[record.id] = asyncio.Lock()

        return lock

    def snapshot(self, record: TransferRecord) -> TransferSnapshot:
        return snapshot_of(record, self._planned(record))

    def _planned(self, record: TransferRecord) -> Path | None:
        if self._destination is None or record.direction is not TransferDirection.DOWNLOAD:
            return None

        try:
            return self._destination(record)

        except Exception:
            # What a policy or the settings make of it is not worth a failed
            # snapshot: the transfer itself tells it when it is used
            logger.debug("no destination for transfer %d", record.id, exc_info=True)
            return None

    async def load(self) -> None:
        """Read the stored transfers

        A try that was in progress when the client stopped is over, so such a
        transfer waits in the queue again
        """
        rows = await self._store.load()
        for row in rows:
            record = from_stored(row)
            self._register(record)

            if record.state in ACTIVE:
                self.move(record, TransferState.QUEUED, publish=False)

        logger.debug("loaded %d transfers", len(rows))

    async def add_download(
        self,
        username: str,
        remote_path: str,
        *,
        directory_override: str | None = None,
        filename_override: str | None = None,
        layout_dir: str | None = None,
        paused: bool = False,
    ) -> TransferRecord:
        """Create a download, or return the one that exists for this file of
        this user without changing it

        :param paused: the download starts ``PAUSED`` and waits for a resume
        """
        key: TransferKey = (username, remote_path, TransferDirection.DOWNLOAD)
        existing = self._by_key.get(key)
        if existing is not None:
            return existing

        creating = self._creating.get(key)
        if creating is None:
            record = TransferRecord(
                id=TransferId(0),
                direction=TransferDirection.DOWNLOAD,
                username=username,
                remote_path=remote_path,
                created_at=self._clock.time(),
                state=TransferState.PAUSED if paused else TransferState.QUEUED,
                directory_override=directory_override,
                filename_override=filename_override,
                layout_dir=layout_dir,
            )
            creating = asyncio.get_running_loop().create_future()
            creating.add_done_callback(_retrieved)
            self._creating[key] = creating
            # The task is not the caller's: more than one caller can wait for
            # it, and a caller that goes away does not stop it
            try:
                task = self._scope.spawn(
                    self._create(key, record, creating), name=f'transfers/create/{username}', owning=True
                )
            except BaseException as exc:
                self._settle(key, creating, error=exc)
                raise

            # The task can end without running, when it is cancelled before
            # its first step, and nothing of its body is run then
            task.add_done_callback(lambda task: self._settle(key, creating, error=_ended(task)))

        return await asyncio.shield(creating)

    async def _create(self, key: TransferKey, record: TransferRecord, result: asyncio.Future[TransferRecord]) -> None:
        """Store the new transfer and give it to everyone who asked for it"""
        try:
            stored = await self._store.insert(to_stored(record))
            record.id = TransferId(stored.id)
            self._register(record)
            self._publish(TransferAdded(self.snapshot(record)))
            self.added.emit(record)

        except BaseException as exc:
            self._settle(key, result, error=exc)
            if not isinstance(exc, Exception):
                raise

        else:
            self._settle(key, result, record=record)

    def _settle(
        self,
        key: TransferKey,
        result: asyncio.Future[TransferRecord],
        *,
        record: TransferRecord | None = None,
        error: BaseException | None = None,
    ) -> None:
        """Give everyone who waits for a creation its outcome, once, and
        forget the creation: whichever way it ended
        """
        if self._creating.get(key) is result:
            del self._creating[key]

        if result.done():
            return

        if record is not None:
            result.set_result(record)

        elif isinstance(error, Exception):
            result.set_exception(error)

        else:
            # Cancelled: the others did not ask for that, and a cancellation
            # that they did not ask for must not reach them as their own
            result.set_exception(ScopeClosedError("the transfer was not created : the task was cancelled"))

    def _register(self, record: TransferRecord) -> None:
        self.records[record.id] = record
        if record.key in self._by_key:
            # The index of the store does not forbid it, so a damaged store can
            # hold two. Both stay, as each can have progress and files that
            # nobody may discard for the user
            logger.warning("transfers %d and %d are for the same file", self._by_key[record.key].id, record.id)
            self._duplicates.setdefault(record.key, []).append(record)
        else:
            self._by_key[record.key] = record

    def _unindex(self, record: TransferRecord) -> None:
        """Take a record out of the index by file. A duplicate that is left
        takes its place, so the file does not become a new transfer
        """
        key = record.key
        others = self._duplicates.get(key, [])
        if self._by_key.get(key) is record:
            del self._by_key[key]
            if others:
                self._by_key[key] = others.pop(0)

        elif record in others:
            others.remove(record)

        if not others:
            self._duplicates.pop(key, None)

    def _require_owned(self, record: TransferRecord) -> None:
        """A record that was removed is not changed or stored again: it would
        bring back a transfer that nobody has any more
        """
        if record.removed or self.records.get(record.id) is not record:
            raise StaleTransferError(f"transfer {record.id} is not there any more")

    def move(
        self,
        record: TransferRecord,
        to: TransferState,
        failure: FailureInfo | None = None,
        *,
        publish: bool = True,
    ) -> TransferState:
        """Change the state of ``record``

        The record is changed, stored and published in this order, and then
        the others are told with :attr:`changed`

        :return: the state it came from
        :raise InvalidTransition: the state table does not allow it
        :raise StaleTransferError: the transfer was removed
        :raise ValueError: the store cannot hold the record
        """
        self._require_owned(record)
        # What the store refuses is found before anything is changed, so a
        # refusal leaves the record as it was
        self._store.check(to_stored(record))
        previous = transition(record, to, self._clock.time(), failure)
        self._store.put(to_stored(record))
        if publish:
            self._publish(TransferStateChanged(self.snapshot(record), previous))

        self.changed.emit(record, previous)
        return previous

    def set_size(self, record: TransferRecord, size: int) -> None:
        """Set the size that the peer announced

        :raise ValueError: the size is not one that can be stored. The record
            is left as it was
        :raise StaleTransferError: the transfer was removed
        """
        self._require_owned(record)
        if not 0 <= size <= MAX_INTEGER:
            raise ValueError(f"size {size} cannot be stored")

        record.size = size

    def set_step(self, record: TransferRecord, step: AttemptStep | None) -> None:
        """Set the step of the try that is in progress, shown in the snapshot"""
        self._require_owned(record)
        record.step = step

    def set_partial(self, record: TransferRecord, incomplete_path: Path | None, size: int, received: int) -> None:
        """Set the identity of the partial data: where it is, the size of the
        file it belongs to and how much of it there is. Store it with
        :meth:`save_durable` before the first byte is written to it
        """
        self._require_owned(record)
        record.incomplete_path = incomplete_path
        record.partial_size = size
        record.bytes_transferred = received

    def add_progress(self, record: TransferRecord, count: int) -> None:
        """Count bytes that were received and written. Not stored"""
        self._require_owned(record)
        record.bytes_transferred += count

    def set_speed(self, record: TransferRecord, speed: float) -> None:
        """Set the smoothed speed, in bytes per second. Not stored"""
        self._require_owned(record)
        record.speed = speed

    def set_queue(self, record: TransferRecord, queue: QueueInfo | None) -> None:
        """Set where the transfer waits and for what, not stored"""
        self._require_owned(record)
        record.queue = queue

    def set_retry(self, record: TransferRecord, retry: RetryInfo) -> None:
        """Set the retry accounting, it is stored with the next change"""
        self._require_owned(record)
        record.retry = retry

    async def store_finalisation(self, record: TransferRecord, data: str | None) -> None:
        """Store what a storage keeps to finish a download after a crash,
        durably
        """
        self._require_owned(record)
        record.finalisation = data
        await self._store.write_through(to_stored(record))

    async def complete_download(
        self, record: TransferRecord, local_path: Path | None, *, recovering: bool = False
    ) -> None:
        """The file of a download is in its place: the transfer is complete

        The completed row is committed first. Only when that is on disk is
        the record changed and the change published, so nobody is told of a
        completion that a crash could take back. When the commit fails the
        record and the published state are as they were, and the file stays
        where it is: a retry finds it and adopts it

        :param recovering: a recovery found the file of a paused or failed
            transfer in its place
        :raise InvalidTransition: the transfer is not in a state to complete
        :raise StaleTransferError: the transfer was removed
        :raise StoreError: the row could not be committed
        """
        self._require_owned(record)
        now = self._clock.time()
        trial = copy.copy(record)
        _finished(trial, local_path)
        transition(trial, TransferState.COMPLETE, now, recovering=recovering)
        stored = to_stored(trial)
        self._store.check(stored)

        await self._store.write_through(stored)

        self._require_owned(record)
        _finished(record, local_path)
        previous = transition(record, TransferState.COMPLETE, now, recovering=recovering)
        self._publish(TransferStateChanged(self.snapshot(record), previous))
        self.changed.emit(record, previous)

    def forget_partial(self, record: TransferRecord) -> None:
        """The partial data is gone: nothing is known of it any more"""
        self._require_owned(record)
        record.incomplete_path = None
        record.partial_size = None
        record.finalisation = None
        record.bytes_transferred = 0
        self._store.put(to_stored(record))

    def save(self, record: TransferRecord) -> None:
        """Store what changed of a record that is not its state

        :raise StaleTransferError: the transfer was removed
        """
        self._require_owned(record)
        self._store.put(to_stored(record))

    async def save_durable(self, record: TransferRecord) -> None:
        """Store a record and return when it is committed, for the data that
        a crash must not lose

        :raise StaleTransferError: the transfer was removed
        """
        self._require_owned(record)
        await self._store.write_through(to_stored(record))

    def remove(self, record: TransferRecord) -> None:
        """Forget a transfer, whatever its state

        The parts that hold something for it end that when they are told with
        :attr:`removed`. A file that is complete stays where it is
        """
        if record.removed:
            return

        record.removed = True
        del self.records[record.id]
        self._locks.pop(record.id, None)
        self._unindex(record)

        self._store.delete(record.id)
        self._publish(TransferRemoved(record.id, self.snapshot(record)))
        self.removed.emit(record)


def _finished(record: TransferRecord, local_path: Path | None) -> None:
    """What a completed download keeps: where it is and its size, and nothing
    of how it got there
    """
    record.local_path = local_path
    record.finalisation = None
    record.incomplete_path = record.partial_size = None
    if record.size is not None:
        record.bytes_transferred = record.size
