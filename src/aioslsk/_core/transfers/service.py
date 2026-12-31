"""The transfers: what exists, what state each is in, and what is stored

:class:`TransferService` owns the records. It applies what each workflow
decides and keeps what must always be true: a change of state goes through
:meth:`TransferService.move`, which changes the record with ``transition()``,
stores it and publishes one snapshot, and an unfinished transfer holds exactly
one reason to follow its user. The service decides nothing about what a
transfer does next
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterator
import copy
from dataclasses import replace
import enum
import logging
from pathlib import Path
from typing import Protocol

from ..._model.enums import AttemptStep, TransferDirection, TransferFailure, TransferState
from ..._model.events import Event, TransferAdded, TransferRemoved, TransferStateChanged
from ..._model.transfers import FailureInfo, QueueInfo, RetryInfo, TransferSnapshot
from ..._model.types import TransferId
from ..._store.transfer_store import MAX_INTEGER, StoredTransfer, TransferStore
from ..._util.clock import Clock
from ..._util.clock import epoch_to_datetime
from ..._util.log import FieldLogger
from ..._util.tasks import ScopeClosedError, TaskScope
from ..._util.text import on_one_line
from ..users.follow import FollowReason
from .record import (
    ACTIVE,
    FINISHED,
    Attempt,
    Connecting,
    InvalidTransition,
    Requested,
    TransferActivity,
    TransferRecord,
    TransferData,
    Transferring,
    Waiting,
    phase_for,
    snapshot_of,
    transition,
)

__all__ = ['KEEP', 'Follower', 'Keep', 'StaleTransferError', 'TransferService', 'from_stored', 'to_stored']

logger = FieldLogger(__name__)

LOCAL_FAILURES: frozenset[TransferFailure] = frozenset(
    {TransferFailure.LOCAL_IO_ERROR, TransferFailure.INSUFFICIENT_SPACE}
)
"""What only the user of this computer can do something about"""

TransferKey = tuple[str, str, TransferDirection]


class StaleTransferError(Exception):
    """A record was used after its transfer was removed

    What holds a record across a wait has to look at ``record.removed`` when
    it comes back, or end when it is told of the removal
    """


def _path(value: str | None) -> Path | None:
    return None if value is None else Path(value)


def _text(value: Path | None) -> str | None:
    return None if value is None else str(value)


class Keep(enum.Enum):
    KEEP = 'keep'


KEEP = Keep.KEEP
"""Leave as it is, as opposed to ``None``"""


class Follower(Protocol):
    """Who is asked to follow the users of the transfers that are not over"""

    def follow(self, username: str, reason: FollowReason) -> None: ...

    def unfollow(self, username: str, reason: FollowReason) -> None: ...


def to_stored(data: TransferData, bytes_transferred: int) -> StoredTransfer:
    """The row that is kept of a transfer

    :param bytes_transferred: as it is now. It is stored with every change of
        the state, and not while bytes move
    """
    retry = data.retry
    failure = data.failure
    return StoredTransfer(
        id=data.id,
        direction=data.direction,
        username=data.username,
        remote_path=data.remote_path,
        created_at=data.created_at,
        state=data.state,
        size=data.size,
        failure=None if failure is None else failure.reason,
        failure_remote_reason=None if failure is None else failure.remote_reason,
        failure_message=None if failure is None else failure.message,
        retry_attempts=retry.attempts,
        retry_next_at=None if retry.next_attempt_at is None else retry.next_attempt_at.timestamp(),
        retry_last_failure=retry.last_failure,
        started_at=data.started_at,
        finished_at=data.finished_at,
        directory_override=data.directory_override,
        filename_override=data.filename_override,
        layout_dir=data.layout_dir,
        incomplete_path=_text(data.incomplete_path),
        partial_size=data.partial_size,
        finalisation=data.finalisation,
        local_path=_text(data.local_path),
        bytes_transferred=bytes_transferred,
    )


def from_stored(row: StoredTransfer) -> TransferRecord:
    """The record of a row, a try that was in progress is not any more

    How much was received is what was stored last: the storage tells what there
    really is once the data is used
    """
    failure = None
    if row.failure is not None:
        failure = FailureInfo(row.failure, row.failure_remote_reason, row.failure_message or '')

    next_attempt_at = None
    if row.retry_next_at is not None:
        next_attempt_at = epoch_to_datetime(row.retry_next_at)

    data = TransferData(
        id=TransferId(row.id),
        direction=row.direction,
        username=row.username,
        remote_path=row.remote_path,
        created_at=row.created_at,
        phase=phase_for(row.state),
        size=row.size,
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
    return TransferRecord(data, TransferActivity(bytes_transferred=row.bytes_transferred))


def _ended(task: asyncio.Task[None]) -> BaseException | None:
    """Why a task ended without settling what it was for"""
    if task.cancelled():
        return asyncio.CancelledError()

    return task.exception() or RuntimeError("the creation ended without an outcome")


def _retrieved(future: asyncio.Future[TransferRecord]) -> None:
    """Whoever waited gets the failure, when nobody waits any more it is not
    one to report as well
    """
    if not future.cancelled():
        future.exception()


class TransferService:
    """The records of all transfers

    :param publish: gives an event to the public bus, it never blocks
    :param scope: where the work that outlives a call runs
    :param users: follows the user of every transfer that is not over
    :param destination: works out the planned final path of a download from
        the settings of the moment, ``None`` leaves it out of the snapshots
    """

    def __init__(
        self,
        store: TransferStore,
        publish: Callable[[Event], None],
        clock: Clock,
        scope: TaskScope,
        users: Follower,
        *,
        destination: Callable[[TransferRecord], Path | None] | None = None,
    ) -> None:
        self._store: TransferStore = store
        self._publish: Callable[[Event], None] = publish
        self._clock: Clock = clock
        self._scope: TaskScope = scope
        self._users: Follower = users
        self._destination: Callable[[TransferRecord], Path | None] | None = destination

        self._entries: dict[TransferId, TransferRecord] = {}
        self._by_key: dict[TransferKey, list[TransferRecord]] = {}
        """The records of a file, in the order loaded: the first is the one
        that is found, a second one is a duplicate of a damaged store
        """
        self._by_user: dict[str, set[TransferId]] = {}
        """The transfers that are not over, by user. Those are the ones that
        hold a reason to follow the user, and the ones that a change of the
        status of the user is about
        """
        self._finalising: set[TransferId] = set()
        """The transfers that had something stored to finish them, not all of
        them have it still
        """
        self._creating: dict[TransferKey, asyncio.Future[TransferRecord]] = {}
        self._on_changed: Callable[[TransferRecord, bool], None] = lambda record, only_progress: None

    def __len__(self) -> int:
        return len(self._entries)

    def __iter__(self) -> Iterator[TransferRecord]:
        return iter(tuple(self._entries.values()))

    def find(self, username: str, remote_path: str, direction: TransferDirection) -> TransferRecord | None:
        return self._primary((username, remote_path, direction))

    def _primary(self, key: TransferKey) -> TransferRecord | None:
        records = self._by_key.get(key)
        return records[0] if records is not None else None

    def get(self, transfer_id: int) -> TransferRecord | None:
        return self._entries.get(TransferId(transfer_id))

    def unfinished(self, username: str) -> list[TransferRecord]:
        """The transfers with a user that are not over"""
        records = (self._entries.get(transfer_id) for transfer_id in tuple(self._by_user.get(username, ())))
        return [record for record in records if record is not None]

    def unsettled(self) -> list[tuple[TransferId, str]]:
        """What a storage keeps of the finalisations that are not settled"""
        found: list[tuple[TransferId, str]] = []
        for transfer_id in sorted(self._finalising):
            record = self._entries.get(transfer_id)
            if record is None or record.data.finalisation is None:
                self._finalising.discard(transfer_id)

            else:
                found.append((transfer_id, record.data.finalisation))

        return found

    def planned_directories(self, username: str) -> list[tuple[str, str | None, str | None]]:
        """Where the downloads of a user go: the remote path, the directory
        that was chosen for it and the one of the layout
        """
        return [
            (data.remote_path, data.directory_override, data.layout_dir)
            for data in (record.data for record in self._entries.values())
            if data.username == username and data.direction is TransferDirection.DOWNLOAD
        ]

    def lock(self, record: TransferRecord) -> asyncio.Lock:
        """The lock of a transfer: whoever changes its file, or the state that
        decides what happens to its file, holds it. The first to take it wins
        """
        return record.lock

    def owns(self, record: TransferRecord) -> bool:
        """The record is a transfer of the service, which is not removed"""
        return not record.removed and self._entries.get(record.id) is record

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
            logger.debug("failed to determine destination for %s", record, exc_info=True)
            return None

    # Loading and creating

    async def load(self, *, keeps_partial: bool = True) -> None:
        """Read the stored transfers and put them in order

        A try that was in progress when the client stopped is over, so such a
        transfer waits in the queue again. A transfer that is not over is
        followed again

        :param keeps_partial: whether the partial data of downloads is still
            there after a start
        """
        rows = await self._store.load()
        for row in rows:
            record = from_stored(row)
            if (
                not keeps_partial
                and record.direction is TransferDirection.DOWNLOAD
                and row.state is not TransferState.COMPLETE
            ):
                record.activity.bytes_transferred = 0

            self._register(record)
            if row.finalisation is not None:
                self._finalising.add(record.id)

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
        created: Callable[[TransferRecord], None] | None = None,
    ) -> TransferRecord:
        """Create a download, or return the one that exists for this file of
        this user without changing it

        :param paused: the download starts ``PAUSED`` and waits for a resume
        :param created: told once when the download was created, and not when
            it exists already or another caller created it first
        """
        result = self._begin_add(
            TransferData(
                id=TransferId(0),
                direction=TransferDirection.DOWNLOAD,
                username=username,
                remote_path=remote_path,
                created_at=self._clock.time(),
                phase=phase_for(TransferState.PAUSED if paused else TransferState.QUEUED),
                directory_override=directory_override,
                filename_override=filename_override,
                layout_dir=layout_dir,
            ),
            created,
        )

        return await asyncio.shield(result)

    def begin_upload(
        self,
        username: str,
        remote_path: str,
        local_path: Path,
        size: int,
        *,
        created: Callable[[TransferRecord], None] | None = None,
    ) -> asyncio.Future[TransferRecord]:
        """Create an upload, or find the one that exists for this file and this
        user without changing it. Cancelling the result does not stop it: more
        than one caller can wait for the same upload

        :param created: see :meth:`add_download`
        """
        result = self._begin_add(
            TransferData(
                id=TransferId(0),
                direction=TransferDirection.UPLOAD,
                username=username,
                remote_path=remote_path,
                created_at=self._clock.time(),
                size=size,
                local_path=local_path,
            ),
            created,
        )

        return asyncio.shield(result)

    def _begin_add(
        self, data: TransferData, created: Callable[[TransferRecord], None] | None
    ) -> asyncio.Future[TransferRecord]:
        key: TransferKey = (data.username, data.remote_path, data.direction)
        existing = self._primary(key)
        if existing is not None:
            ready = asyncio.Future[TransferRecord]()
            ready.set_result(existing)
            return ready

        creating = self._creating.get(key)
        if creating is None:
            record = TransferRecord(data)
            creating = asyncio.Future[TransferRecord]()
            creating.add_done_callback(_retrieved)
            self._creating[key] = creating
            # The task is not the caller's: more than one caller can wait for
            # it, and a caller that goes away does not stop it
            try:
                task = self._scope.spawn(
                    self._create(key, record, creating, created), name=f'transfers/create/{data.username}', owning=True
                )

            except BaseException as exc:
                self._settle(key, creating, error=exc)
                raise

            # The task can end without running, when it is cancelled before
            # its first step, and nothing of its body is run then
            task.add_done_callback(lambda task: self._settle(key, creating, error=_ended(task)))

        return creating

    async def _create(
        self,
        key: TransferKey,
        record: TransferRecord,
        result: asyncio.Future[TransferRecord],
        created: Callable[[TransferRecord], None] | None,
    ) -> None:
        """Store the new transfer and give it to everyone who asked for it"""
        try:
            stored = await self._store.insert(to_stored(record.data, record.activity.bytes_transferred))
            record.data.id = TransferId(stored.id)
            self._register(record)
            logger.debug("%s : added", record)
            self._publish(TransferAdded(self.snapshot(record)))
            if created is not None:
                created(record)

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
        self._entries[record.id] = record
        records = self._by_key.setdefault(record.key, [])
        if records:
            # The index of the store does not forbid it, so a damaged store can
            # hold two. Both stay, as each can have progress and files that
            # nobody may discard for the user
            logger.warning("duplicate transfer %d for %s", record.id, records[0], extra={'transfer_id': record.id})

        records.append(record)
        self._sync_following(record)

    def _unindex(self, record: TransferRecord) -> None:
        """Take a record out of the index by file. A duplicate that is left
        takes its place, so the file does not become a new transfer
        """
        records = self._by_key.get(record.key)
        if records is None or record not in records:
            return

        records.remove(record)
        if not records:
            del self._by_key[record.key]

    def _sync_following(self, record: TransferRecord) -> None:
        """Hold a reason to follow the user for as long as the transfer is
        not over, and not more than one
        """
        wanted = not record.removed and record.state not in FINISHED
        if wanted and not record.followed:
            record.followed = True
            self._by_user.setdefault(record.username, set()).add(record.id)
            self._users.follow(record.username, FollowReason.TRANSFER)

        elif record.followed and not wanted:
            record.followed = False
            ids = self._by_user[record.username]
            ids.discard(record.id)
            if not ids:
                del self._by_user[record.username]

            self._users.unfollow(record.username, FollowReason.TRANSFER)

    def _require_owned(self, record: TransferRecord) -> None:
        """A record that was removed is not changed or stored again: it would
        bring back a transfer that nobody has any more
        """
        if not self.owns(record):
            raise StaleTransferError(f"transfer {record.id} is not there any more")

    # Changing

    def set_change_listener(self, listener: Callable[[TransferRecord, bool], None]) -> None:
        """Set what is told that a transfer changed, and whether that is only
        that more bytes moved. It must not change a transfer
        """
        self._on_changed = listener

    def move(
        self,
        record: TransferRecord,
        to: TransferState,
        failure: FailureInfo | None = None,
        *,
        step: AttemptStep | Keep | None = KEEP,
        attempt: Attempt | None = None,
        retry: RetryInfo | Keep = KEEP,
        start_over: bool = False,
        publish: bool = True,
    ) -> TransferState:
        """Change the state of ``record``

        The record is changed, stored and published in this order, with the
        step and the retry accounting that go with the new state in the same
        snapshot

        :param step: the step of the try that the new state is for
        :param retry: the retry accounting that goes with the new state
        :param start_over: nothing of the previous run counts any more
        :return: the state it came from
        :raise InvalidTransition: the state table does not allow it
        :raise StaleTransferError: the transfer was removed
        :raise ValueError: the store cannot hold the data
        """
        self._require_owned(record)
        now = self._clock.time()
        # The change is made to a copy, which the record takes over once the
        # store has it: whatever refuses it, the table, the store or its queue,
        # leaves the record, the store and the events as they were
        changed = TransferRecord(copy.copy(record.data), copy.copy(record.activity), record.lock)
        previous = transition(changed, to, now, failure, start_over=start_over)
        if retry is not KEEP:
            changed.data.retry = retry

        phase = changed.phase
        if isinstance(phase, Connecting | Transferring):
            if step is not KEEP:
                phase.step = step

            if attempt is not None:
                phase.attempt = attempt

        self._store.put(to_stored(changed.data, changed.activity.bytes_transferred))
        record.data = changed.data
        record.activity = changed.activity

        _log_change(record, previous)
        self._sync_following(record)
        self._on_changed(record, False)
        if publish:
            self.announce(record, previous)

        return previous

    def announce(self, record: TransferRecord, previous: TransferState) -> None:
        """Publish the state of a record that was moved with ``publish=False``
        as it is now
        """
        self._publish(TransferStateChanged(self.snapshot(record), previous))

    def set_size(self, record: TransferRecord, size: int) -> None:
        """Set the size that the peer announced, or the one of our file

        :raise ValueError: the size is not one that can be stored. The record
            is left as it was
        :raise StaleTransferError: the transfer was removed
        """
        self._require_owned(record)
        if not 0 <= size <= MAX_INTEGER:
            raise ValueError(f"size {size} cannot be stored")

        if record.data.size not in (None, size):
            # What there is of the file is of another one
            record.activity.generation += 1

        record.data.size = size
        self._on_changed(record, False)

    def set_step(self, record: TransferRecord, step: AttemptStep | None) -> None:
        """Set the step of the try that is in progress, shown in the snapshot"""
        self._require_owned(record)
        phase = record.phase
        if isinstance(phase, Connecting | Transferring):
            phase.step = step

    def set_partial(self, record: TransferRecord, incomplete_path: Path | None, size: int, received: int) -> None:
        """Set the identity of the partial data: where it is, the size of the
        file it belongs to and how much of it there is. Store it with
        :meth:`save_durable` before the first byte is written to it
        """
        self._require_owned(record)
        if received < record.available:
            record.activity.generation += 1

        record.data.incomplete_path = incomplete_path
        record.data.partial_size = size
        record.activity.bytes_transferred = received
        record.activity.counted = True
        self._on_changed(record, False)

    async def distrust_partial(self, record: TransferRecord) -> None:
        """Nobody knows what is in the partial data: it is not continued, also
        not after a restart. Where it is stays known, for it to be replaced

        :raise StoreError: that could not be stored
        """
        self._require_owned(record)
        if record.available > 0:
            record.activity.generation += 1

        record.data.partial_size = None
        record.activity.bytes_transferred = 0
        self._on_changed(record, False)
        await self.save_durable(record)

    def data_replaced(self, record: TransferRecord) -> None:
        """The file is not the one that was being received, or was finished"""
        self._require_owned(record)
        record.activity.generation += 1
        self._on_changed(record, False)

    def see_version(self, record: TransferRecord, version: object) -> bool:
        """Compare the finished file that was read with the one that was put
        there, or that was read before

        :return: ``False`` when it is another one, which is the one of the
            transfer from here on
        """
        if version is None:
            return True

        known, record.activity.version = record.activity.version, version
        if known is None or known == version:
            return True

        self.data_replaced(record)
        return False

    def set_upload(self, record: TransferRecord, local_path: Path, size: int) -> None:
        """Set the shared file that an upload is of, as it is now. Stored with
        the next change of the state
        """
        self._require_owned(record)
        record.data.local_path = local_path
        self.set_size(record, size)

    def set_transferred(self, record: TransferRecord, count: int) -> None:
        """Set how much of the file the peer has. Not stored"""
        self._require_owned(record)
        record.activity.bytes_transferred = count

    def add_progress(self, record: TransferRecord, count: int) -> None:
        """Count bytes that were received and written, or sent. Not stored"""
        self._require_owned(record)
        record.activity.bytes_transferred += count
        self._on_changed(record, True)

    def set_speed(self, record: TransferRecord, speed: float) -> None:
        """Set the smoothed speed, in bytes per second. Not stored"""
        self._require_owned(record)
        record.activity.speed = speed

    def accept_positions(self, record: TransferRecord, *, accept: bool) -> None:
        """Set whether a place that the peer tells still says something. The reply
        does not tell which request it is for
        """
        self._require_owned(record)
        record.activity.ignore_positions = not accept

    def set_requested(self, record: TransferRecord) -> Requested:
        """A waiting download is asked for. Where it waits stays as it was

        :return: the request, the phase of the transfer from now on
        :raise InvalidTransition: the transfer does not wait
        """
        self._require_owned(record)
        phase = record.phase
        if not isinstance(phase, Waiting):
            raise InvalidTransition(record, TransferState.QUEUED, "only a transfer that waits is asked for")

        request = record.data.phase = Requested(record, queue=phase.queue)
        return request

    def set_waiting(self, record: TransferRecord) -> None:
        """The request of a download does not count any more: it waits again.
        A transfer without a request is left as it is
        """
        self._require_owned(record)
        phase = record.phase
        if isinstance(phase, Requested):
            record.data.phase = Waiting(queue=phase.queue)

    def set_queue(self, record: TransferRecord, queue: QueueInfo) -> None:
        """Set where the transfer waits and for what, not stored"""
        self._require_owned(record)
        phase = record.phase
        if isinstance(phase, Waiting | Requested):
            phase.queue = queue

    def set_retry(self, record: TransferRecord, retry: RetryInfo) -> None:
        """Set the retry accounting of a transfer whose state stays, and
        store it. A state that changes takes the accounting with
        :meth:`move`
        """
        self._require_owned(record)
        stored = to_stored(replace(record.data, retry=retry), record.activity.bytes_transferred)
        # The record is changed once the store has the row
        self._store.put(stored)
        record.data.retry = retry

    def set_destination(self, record: TransferRecord, directory: str | None, filename: str | None) -> None:
        """Set where the file of a download goes and store it, ``None`` leaves
        that part as it is
        """
        self._require_owned(record)
        data = record.data
        changed = replace(
            data,
            directory_override=data.directory_override if directory is None else directory,
            filename_override=data.filename_override if filename is None else filename,
        )
        stored = to_stored(changed, record.activity.bytes_transferred)
        # The record is changed once the store has the row
        self._store.put(stored)
        data.directory_override = changed.directory_override
        data.filename_override = changed.filename_override

    async def store_finalisation(self, record: TransferRecord, data: str | None) -> None:
        """Store what a storage keeps to finish a download after a crash,
        durably
        """
        self._require_owned(record)
        record.data.finalisation = data
        if data is not None:
            self._finalising.add(record.id)

        await self._store.write_through(to_stored(record.data, record.activity.bytes_transferred))

    async def complete_download(
        self, record: TransferRecord, local_path: Path | None, version: object = None, *, recovering: bool = False
    ) -> TransferState:
        """The file of a download is in its place: the transfer is complete

        The completed row is committed first. Only when that is on disk is
        the record changed and the change published, so nobody is told of a
        completion that a crash could take back. When the commit fails the
        record and the published state are as they were, and the file stays
        where it is: a retry finds it and adopts it

        :param version: of the file, as the storage tells it when it is read
        :param recovering: a recovery found the file of a paused or failed
            transfer in its place
        :raise InvalidTransition: the transfer is not in a state to complete
        :raise StaleTransferError: the transfer was removed
        :return: the state it came from
        :raise StoreError: the row could not be committed
        """
        self._require_owned(record)
        now = self._clock.time()
        trial = TransferRecord(copy.copy(record.data), copy.copy(record.activity), record.lock)
        _finished(trial, local_path)
        transition(trial, TransferState.COMPLETE, now, recovering=recovering)
        stored = to_stored(trial.data, trial.activity.bytes_transferred)

        await self._store.write_through(stored)

        self._require_owned(record)
        _finished(record, local_path)
        record.activity.version = version
        previous = transition(record, TransferState.COMPLETE, now, recovering=recovering)
        _log_change(record, previous)
        self._sync_following(record)
        self._on_changed(record, False)
        self._publish(TransferStateChanged(self.snapshot(record), previous))
        return previous

    def forget_partial(self, record: TransferRecord) -> None:
        """The partial data is gone: nothing is known of it any more"""
        self._require_owned(record)
        data = record.data
        data.incomplete_path = None
        data.partial_size = None
        data.finalisation = None
        record.activity.bytes_transferred = 0
        self._store.put(to_stored(data, record.activity.bytes_transferred))
        self._on_changed(record, False)

    def save(self, record: TransferRecord) -> None:
        """Store what changed of a record that is not its state

        :raise StaleTransferError: the transfer was removed
        """
        self._require_owned(record)
        self._store.put(to_stored(record.data, record.activity.bytes_transferred))

    async def save_durable(self, record: TransferRecord) -> None:
        """Store a record and return when it is committed, for the data that
        a crash must not lose

        :raise StaleTransferError: the transfer was removed
        """
        self._require_owned(record)
        await self._store.write_through(to_stored(record.data, record.activity.bytes_transferred))

    def remove(self, record: TransferRecord) -> None:
        """Forget a transfer, whatever its state

        Whoever holds something for it ends that. A file that is complete
        stays where it is
        """
        if record.removed:
            return

        record.removed = True
        del self._entries[record.id]
        self._unindex(record)
        self._sync_following(record)
        self._on_changed(record, False)

        logger.debug("%s : removed", record)
        self._store.delete(record.id)
        self._publish(TransferRemoved(record.id, self.snapshot(record)))


def _log_change(record: TransferRecord, previous: TransferState) -> None:
    """What became of a transfer is for everybody, how it got there is not"""
    data = record.data
    if data.state is TransferState.TRANSFERRING:
        logger.info("%s : started (offset %d of %d bytes)", record, record.activity.bytes_transferred, data.size or 0)

    elif data.state is TransferState.COMPLETE:
        logger.info("%s : completed (%d bytes)", record, data.size or 0)

    elif data.failure is not None and data.state is TransferState.FAILED:
        failure = data.failure
        why = failure.message or failure.reason.value
        if failure.remote_reason is not None and failure.remote_reason not in why:
            why = f"{why} : {failure.remote_reason}"

        # The disk is ours to look at, what others refuse is not
        level = logging.WARNING if failure.reason in LOCAL_FAILURES else logging.INFO
        logger.log(level, "%s : failed : %s", record, on_one_line(why), extra={'reason': failure.reason.value})

    elif data.state is TransferState.QUEUED and previous in ACTIVE:
        last = data.retry.last_failure
        why = "no failure" if last is None else last.value
        fields = {} if last is None else {'reason': last.value}
        logger.debug("%s : requeued after %d attempts : %s", record, data.retry.attempts, why, extra=fields)

    else:
        logger.debug("%s : state changed to %s (was %s)", record, data.state.value, previous.value)


def _finished(record: TransferRecord, local_path: Path | None) -> None:
    """What a completed download keeps: where it is and its size, and nothing
    of how it got there
    """
    data = record.data
    data.local_path = local_path
    data.finalisation = None
    data.retry = RetryInfo(attempts=0)
    data.incomplete_path = data.partial_size = None
    if data.size is not None:
        record.activity.bytes_transferred = data.size
