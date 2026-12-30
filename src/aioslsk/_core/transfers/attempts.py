"""One try of a transfer: the steps from the request until the file is in

An attempt owns everything of one try: its ticket, the connection that carries
the file, and the open partial data. It ends exactly once, and only when
everything it holds is closed is it gone from the runner, with its slot free,
and its outcome reported. The runner reports what happened and decides
nothing: what the transfer does next is up to whoever it reports to. An
attempt is never stored: after a restart a transfer that was in progress is
queued again

The runner keeps the downloads by the user and the ticket that the peer chose
for them. A connection that carries a file is given to the attempt that waits
for it, and closed when there is none. The ticket of an upload is ours, and we
make its connection, so nothing that a peer opens is for an upload
"""

from __future__ import annotations

import asyncio
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass
import enum
import errno
import logging
import os
from typing import Protocol

from ..._model.enums import AttemptStep, RejectReason, TransferDirection, TransferFailure
from ..._model.errors import PeerError, StoreError
from ..._model.storage import DownloadStorage, PartialWriter
from ..._transport.connection import FileConnection, MessageConnection
from ..._transport.connector import IncomingPeer
from ..._transport.errors import ConnectionLost
from ..._util.clock import Clock
from ..._util.tasks import ScopeClosedError, TaskScope, run_to_completion
from ...protocol import messages as m
from .record import TransferRecord
from .service import StaleTransferError, TransferService

__all__ = [
    'AttemptHooks',
    'AttemptOutcome',
    'AttemptRunner',
    'OutcomeKind',
    'TransferAttempt',
]

logger = logging.getLogger(__name__)

FILE_CONNECTION_TIMEOUT: float = 60.0
"""Seconds that the peer has to open the connection that carries the file"""
TICKET_TIMEOUT: float = 5.0
"""Seconds that a peer has to send the ticket on a connection it opened"""
REASON_CANCELLED: str = 'Cancelled'
REASON_COMPLETE: str = 'Complete'
REASON_QUEUED: str = 'Queued'
REASON_READ_ERROR: str = 'File read error.'

AttemptKey = tuple[str, int]


@dataclass(slots=True)
class _Handover:
    """Whether the task that reads the ticket of a file connection took its
    responsibility for it
    """

    settled: bool = False


class OutcomeKind(enum.Enum):
    COMPLETED = 'completed'
    """The file is in and the download is ``COMPLETE``, or the file is sent
    and the upload is still to become it
    """
    CANCELLED = 'cancelled'
    """Somebody else took care of the transfer: it was aborted, paused or
    removed, or the client stopped
    """
    FAILED = 'failed'


@dataclass(frozen=True, slots=True)
class AttemptOutcome:
    """How an attempt ended, which decides what the transfer does next"""

    kind: OutcomeKind
    failure: TransferFailure | None = None
    remote_reason: str | None = None
    message: str = ''
    progressed: bool = False
    """At least one byte moved during the try"""
    refusal: RejectReason | None = None
    """The user may not have the file of an upload, and is to be told why"""
    told: bool = False
    """The user knows already that the upload failed"""

    @classmethod
    def completed(cls) -> AttemptOutcome:
        return cls(OutcomeKind.COMPLETED, progressed=True)

    @classmethod
    def cancelled(cls, *, progressed: bool = False) -> AttemptOutcome:
        return cls(OutcomeKind.CANCELLED, progressed=progressed)

    @classmethod
    def failed(
        cls,
        failure: TransferFailure,
        message: str = '',
        *,
        remote_reason: str | None = None,
        progressed: bool = False,
        told: bool = False,
    ) -> AttemptOutcome:
        return cls(OutcomeKind.FAILED, failure, remote_reason, message, progressed, told=told)

    @classmethod
    def refused(cls, reason: RejectReason) -> AttemptOutcome:
        return cls(OutcomeKind.FAILED, refusal=reason)


@dataclass(slots=True, eq=False)
class TransferAttempt:
    """The state of one try, see the module docstring"""

    transfer: TransferRecord
    ticket: int
    peer_connection: MessageConnection | None
    """Where the offer of a download came in"""
    file_connection: asyncio.Future[FileConnection]
    size: int
    task: asyncio.Task[None] | None = None
    outcome: AttemptOutcome | None = None
    """How the try ended, set once"""
    released: bool = False
    """The slot and the ticket are given back and the outcome is told"""
    moved: int = 0
    """Bytes that were received or sent during this try"""
    speed: float = 0.0
    """Of an upload that was sent, in bytes per second"""
    source: os.stat_result | None = None
    """The file of an upload that is open, whatever is on its place later"""
    unchecked: bool = False
    """Whether the file may still be sent has to be looked at (again)"""
    checking: bool = False
    """A task is looking at it"""

    @property
    def key(self) -> AttemptKey:
        return self.transfer.username, self.ticket

    @property
    def is_upload(self) -> bool:
        return self.transfer.direction is TransferDirection.UPLOAD


class AttemptHooks(Protocol):
    """What an attempt needs of whoever decides about the transfer"""

    def attempt_transferring(self, attempt: TransferAttempt) -> None:
        """The first byte may be received: the transfer is ``TRANSFERRING``

        :raise StaleTransferError: the attempt is not the one of the transfer
            any more or the transfer is not in a state to receive
        """

    async def complete_existing(self, attempt: TransferAttempt) -> bool:
        """The peer announced the size of the file: move the transfer to
        ``COMPLETE`` when that file is there already and is not to be received
        again

        :return: whether it is, nothing is to be received then
        :raise StaleTransferError: see :meth:`attempt_transferring`
        :raise OSError: the completion could not be stored
        """

    async def finalise(self, record: TransferRecord) -> None:
        """Move the partial data to its name and move the transfer to
        ``COMPLETE``, or leave both alone when the transfer was aborted first

        :raise OSError: the file cannot be put in its place
        """

    def attempt_finished(self, attempt: TransferAttempt, outcome: AttemptOutcome) -> None:
        """The attempt is over, nothing of it is open and its slot is free"""


class Sender(Protocol):
    """Sends the file of an upload"""

    async def send(self, attempt: TransferAttempt, runner: AttemptRunner) -> AttemptOutcome: ...


class AttemptRunner:
    """The attempts that are running, and who they wait for

    :param sender: does the uploads
    :param hooks: told when the file is coming in, asked to finalise it and
        told how every attempt ended
    :param max_active: the downloads that run at the same time, ``None`` for
        no limit. File connections and writers are what it limits
    :param max_per_user: the same, for the downloads from one peer
    """

    def __init__(
        self,
        service: TransferService,
        storage: DownloadStorage,
        hooks: AttemptHooks,
        scope: TaskScope,
        clock: Clock,
        *,
        sender: Sender | None = None,
        max_active: int | None = None,
        max_per_user: int | None = None,
    ) -> None:
        self._service: TransferService = service
        self._storage: DownloadStorage = storage
        self._hooks: AttemptHooks = hooks
        self._sender: Sender | None = sender
        self._scope: TaskScope = scope
        self._clock: Clock = clock
        self._attempts: dict[AttemptKey, TransferAttempt] = {}
        self._by_transfer: dict[int, TransferAttempt] = {}
        self._per_user: Counter[str] = Counter()
        self._uploads: Counter[str] = Counter()
        """The uploads that hold a slot, by user"""
        self._max_active: int | None = max_active
        self._max_per_user: int | None = max_per_user
        self._closed: bool = False

    def __len__(self) -> int:
        return len(self._by_transfer)

    @property
    def uploads(self) -> int:
        """The slots that uploads hold"""
        return self._uploads.total()

    def transfers(self) -> Iterator[TransferRecord]:
        """The transfers that have an attempt"""
        return iter([attempt.transfer for attempt in self._by_transfer.values()])

    def is_uploading(self, username: str) -> bool:
        return self._uploads[username] > 0

    def get(self, record: TransferRecord) -> TransferAttempt | None:
        """The attempt of a transfer, if one is running"""
        return self._by_transfer.get(record.id)

    def find(self, username: str, ticket: int) -> TransferAttempt | None:
        return self._attempts.get((username, ticket))

    def close(self) -> None:
        """No attempt starts any more, the ones that run are not touched"""
        self._closed = True

    def has_room(self, username: str) -> bool:
        """Whether a download from ``username`` may start now. Advice only:
        :meth:`reserve` decides
        """
        if self._closed:
            return False

        if self._max_active is not None and len(self._attempts) >= self._max_active:
            return False

        return self._max_per_user is None or self._per_user[username] < self._max_per_user

    # Starting and stopping

    def reserve(
        self, record: TransferRecord, ticket: int, size: int, connection: MessageConnection | None = None
    ) -> TransferAttempt | None:
        """Reserve the room for an attempt: the ticket of the peer, the slots
        and the one attempt a transfer has. Nothing awaits between this and
        the check of the room, so there is no way for two offers to take the
        same slot or ticket. How many uploads run is up to the caller

        :param connection: where the offer of a download came in
        :return: the attempt, ``None`` when the ticket or the transfer is
            taken or there is no room for an attempt. It does not run
            before :meth:`launch`
        """
        key = (record.username, ticket)
        if self._closed or record.id in self._by_transfer:
            return None

        is_upload = record.direction is TransferDirection.UPLOAD
        if not is_upload and (not self.has_room(record.username) or key in self._attempts):
            return None

        attempt = TransferAttempt(
            transfer=record,
            ticket=ticket,
            peer_connection=connection,
            file_connection=asyncio.get_running_loop().create_future(),
            size=size,
        )
        # Before anything is sent: the peer opens the connection as soon as it
        # has the reply
        self._register(attempt)
        return attempt

    def launch(self, attempt: TransferAttempt) -> None:
        """Start the task of a reserved attempt, it does not run before the
        caller yields

        :raise ScopeClosedError: the scope is closing, the reservation stays
            and is given back with :meth:`abandon`
        """
        attempt.task = self._scope.spawn(
            self._run(attempt), name=f'transfers/{attempt.transfer.direction.value}/{attempt.transfer.id}', owning=True
        )
        attempt.task.add_done_callback(lambda task: self._on_task_done(attempt, task))

    def abandon(self, attempt: TransferAttempt) -> None:
        """Give a reservation back: the attempt ends without having begun,
        and nobody is told, the transfer is not what it was started for
        """
        if attempt.task is not None and not attempt.task.done():
            # It ends through its own callback
            attempt.task.cancel()
            return

        first, leftover = self._conclude(attempt, AttemptOutcome.cancelled())
        if leftover is not None:
            leftover.abort()

        if first:
            attempt.released = True
            self._unregister(attempt)

    def _register(self, attempt: TransferAttempt) -> None:
        self._by_transfer[attempt.transfer.id] = attempt
        if attempt.is_upload:
            self._uploads[attempt.transfer.username] += 1
            return

        self._attempts[attempt.key] = attempt
        self._per_user[attempt.transfer.username] += 1

    def _unregister(self, attempt: TransferAttempt) -> None:
        if attempt.is_upload:
            self._uploads[attempt.transfer.username] -= 1
            if self._uploads[attempt.transfer.username] <= 0:
                del self._uploads[attempt.transfer.username]

        elif self._attempts.get(attempt.key) is attempt:
            del self._attempts[attempt.key]
            self._per_user[attempt.transfer.username] -= 1
            if self._per_user[attempt.transfer.username] <= 0:
                del self._per_user[attempt.transfer.username]

        if self._by_transfer.get(attempt.transfer.id) is attempt:
            del self._by_transfer[attempt.transfer.id]

    def cancel(self, record: TransferRecord) -> None:
        """Stop the attempt of a transfer, whose state is not its to change"""
        attempt = self._by_transfer.get(record.id)
        if attempt is not None and attempt.task is not None and not attempt.task.done():
            attempt.task.cancel()

    def drop_connection(self, record: TransferRecord) -> None:
        """Send nothing more of a file, also not what waits to be sent.
        Closing a connection sends that first, which takes long when the peer
        does not read
        """
        attempt = self._by_transfer.get(record.id)
        if attempt is not None and attempt.file_connection.done() and not attempt.file_connection.cancelled():
            attempt.file_connection.result().drop()

    async def stop(self, record: TransferRecord) -> None:
        """Stop the attempt of a transfer and wait until it is over, and what
        it holds is closed
        """
        attempt = self._by_transfer.get(record.id)
        if attempt is None or attempt.task is None:
            return

        task = attempt.task
        self.cancel(record)
        await asyncio.wait([task])

    # The connection that carries the file

    def accept_file_connection(self, incoming: IncomingPeer) -> None:
        """The acceptor of ``F`` connections: find the attempt it is for"""
        assert isinstance(incoming.connection, FileConnection)
        connection = incoming.connection
        handover = _Handover()
        try:
            task = self._scope.spawn(
                self._take(connection, handover), name=f'transfers/file-connection/{incoming.username}', owning=True
            )
        except ScopeClosedError:
            connection.abort()
            return

        # A task that is cancelled before its first step does not run, and the
        # connection that was given to it is nobody's
        task.add_done_callback(lambda done: None if handover.settled else connection.abort())

    async def _take(self, connection: FileConnection, handover: _Handover) -> None:
        given = False
        try:
            try:
                ticket = await connection.read_ticket(TICKET_TIMEOUT)
            except ConnectionLost as exc:
                logger.debug("%s no ticket received : %s", connection, exc)
                return

            attempt = self._attempts.get((connection.username, ticket))
            if attempt is None or attempt.file_connection.done():
                logger.debug("%s unexpected file connection, closing (ticket=%d)", connection, ticket)
                return

            attempt.file_connection.set_result(connection)
            given = True

        finally:
            handover.settled = True
            if not given:
                await run_to_completion(connection.close())

    # The attempt

    async def _run(self, attempt: TransferAttempt) -> None:
        record = attempt.transfer
        outcome = AttemptOutcome.cancelled()
        try:
            outcome = await (self._upload(attempt) if attempt.is_upload else self._download(attempt))

        except asyncio.CancelledError:
            outcome = AttemptOutcome.cancelled(progressed=attempt.moved > 0)
            raise

        except StaleTransferError:
            outcome = AttemptOutcome.cancelled(progressed=attempt.moved > 0)

        except Exception as exc:
            logger.exception("%s : unexpected error during transfer attempt", record)
            outcome = AttemptOutcome.failed(TransferFailure.INTERRUPTED, repr(exc), progressed=attempt.moved > 0)
            if self._scope.strict:
                raise

        finally:
            first, leftover = self._conclude(attempt, outcome)
            try:
                # What is still open is closed before the slot is free:
                # whoever starts the next try does not meet this one
                if leftover is not None:
                    await self._close_leftover(leftover)

            finally:
                # Also when the clean-up is cancelled or fails: the
                # reservation is given back once, whatever happened to what
                # it held
                if first:
                    self._release(attempt)

    @staticmethod
    async def _close_leftover(connection: FileConnection) -> None:
        try:
            await run_to_completion(connection.close())

        except asyncio.CancelledError:
            raise

        except Exception:
            logger.warning("failed to close file connection, aborting it", exc_info=True)
            connection.abort()

    def _on_task_done(self, attempt: TransferAttempt, task: asyncio.Task[None]) -> None:
        """A task that was cancelled before its first step never runs its
        ``finally``, and the attempt still has to end
        """
        _, leftover = self._conclude(attempt, AttemptOutcome.cancelled())
        if leftover is not None:
            leftover.abort()

        # An attempt that settled its outcome and was cut short before it
        # released is released here, once
        if not attempt.released:
            self._release(attempt)

    def _conclude(self, attempt: TransferAttempt, outcome: AttemptOutcome) -> tuple[bool, FileConnection | None]:
        """Settle the outcome of an attempt, once: nothing waits for its
        connection any more

        :return: whether this call settled it and a connection that arrived
            and that nobody used, to close
        """
        if attempt.outcome is not None:
            return False, None

        attempt.outcome = outcome
        future = attempt.file_connection
        leftover: FileConnection | None = None
        if not future.done():
            future.cancel()
        elif not future.cancelled():
            leftover = future.result()

        return True, leftover

    def _release(self, attempt: TransferAttempt) -> None:
        """Free the slot and the ticket, and report how the attempt ended"""
        if attempt.released:
            return

        attempt.released = True
        self._unregister(attempt)
        assert attempt.outcome is not None
        try:
            self._hooks.attempt_finished(attempt, attempt.outcome)

        except Exception:
            logger.exception("%s : failed to process the outcome of the attempt", attempt.transfer)
            if self._scope.strict:
                raise

    async def _upload(self, attempt: TransferAttempt) -> AttemptOutcome:
        if self._sender is None:
            raise RuntimeError("there is nothing that sends files")

        return await self._sender.send(attempt, self)

    async def _download(self, attempt: TransferAttempt) -> AttemptOutcome:
        record = attempt.transfer
        size = attempt.size
        assert attempt.peer_connection is not None

        try:
            self.own(attempt)
            self._service.set_size(record, size)
        except ValueError as exc:
            await self._refuse(attempt, REASON_CANCELLED)
            return AttemptOutcome.failed(TransferFailure.REMOTE_REJECTED, str(exc))

        try:
            if await self._hooks.complete_existing(attempt):
                await self._refuse(attempt, REASON_COMPLETE)
                return AttemptOutcome.completed()

        except OSError as exc:
            await self._refuse(attempt, REASON_CANCELLED)
            return _local_failure(exc, progressed=False)

        # Reply: the peer opens the connection when it has this
        try:
            await attempt.peer_connection.send(m.PeerTransferReply.Request(ticket=attempt.ticket, allowed=True))
        except (ConnectionLost, PeerError) as exc:
            return AttemptOutcome.failed(TransferFailure.CONNECTION_FAILED, f"the reply could not be sent : {exc}")

        file = await self._await_connection(attempt)
        if file is None:
            return AttemptOutcome.failed(
                TransferFailure.CONNECTION_FAILED, f"no file connection within {FILE_CONNECTION_TIMEOUT:g} s"
            )

        return await self._receive(attempt, file)

    def own(self, attempt: TransferAttempt) -> None:
        """What an attempt writes of its transfer is its own only for as long
        as the transfer is the attempt's: after a cancellation the task can
        still run for a while, and must not touch what is not its any more

        :raise StaleTransferError: the attempt is not the one of the transfer
        """
        if self._by_transfer.get(attempt.transfer.id) is not attempt:
            raise StaleTransferError(f"the attempt of transfer {attempt.transfer.id} is over")

    def step(self, attempt: TransferAttempt, step: AttemptStep) -> None:
        self.own(attempt)
        self._service.set_step(attempt.transfer, step)

    def transferring(self, attempt: TransferAttempt) -> None:
        """The first byte can move: the transfer is ``TRANSFERRING``"""
        self.own(attempt)
        self._hooks.attempt_transferring(attempt)

    def moved(self, attempt: TransferAttempt, count: int) -> None:
        """Count bytes that were received or sent"""
        attempt.moved += count
        if self._by_transfer.get(attempt.transfer.id) is attempt:
            self._service.add_progress(attempt.transfer, count)

    async def _refuse(self, attempt: TransferAttempt, reason: str) -> None:
        assert attempt.peer_connection is not None
        try:
            await attempt.peer_connection.send(
                m.PeerTransferReply.Request(ticket=attempt.ticket, allowed=False, reason=reason)
            )
        except (ConnectionLost, PeerError):
            logger.debug("%s : failed to send refusal (ticket=%d)", attempt.transfer, attempt.ticket)

    async def _await_connection(self, attempt: TransferAttempt) -> FileConnection | None:
        if not attempt.file_connection.done():
            self.step(attempt, AttemptStep.AWAITING_CONNECTION)

        try:
            async with self._clock.timeout(FILE_CONNECTION_TIMEOUT):
                return await attempt.file_connection
        except TimeoutError:
            return None

    async def _receive(self, attempt: TransferAttempt, file: FileConnection) -> AttemptOutcome:
        record = attempt.transfer
        size = attempt.size
        self.step(attempt, AttemptStep.EXCHANGING_OFFSET)

        try:
            writer = await self._open(record, size)
        except OSError as exc:
            return _local_failure(exc, progressed=False)

        outcome: AttemptOutcome | None = None
        refused: OSError | None = None
        try:
            outcome = await self._receive_into(attempt, file, writer)

        finally:
            refused = await run_to_completion(self._close_partial(record, writer))

        if refused is not None:
            return _local_failure(refused, progressed=False)

        if outcome is not None:
            return outcome

        try:
            await self._hooks.finalise(record)
        except OSError as exc:
            return _local_failure(exc, progressed=attempt.moved > 0)

        return AttemptOutcome.completed()

    async def _receive_into(
        self, attempt: TransferAttempt, file: FileConnection, writer: PartialWriter
    ) -> AttemptOutcome | None:
        """Receive what is missing

        :return: why it is not all there, ``None`` when it is
        """
        record = attempt.transfer
        try:
            # The identity of the partial data is on disk before a byte is
            # written to it
            self.own(attempt)
            self._service.set_partial(record, writer.incomplete_path, attempt.size, writer.offset)
            await self._service.save_durable(record)

            try:
                await file.send_offset(writer.offset)
            except ConnectionLost as exc:
                return AttemptOutcome.failed(TransferFailure.CONNECTION_FAILED, f"the offset was not sent : {exc}")

            self.transferring(attempt)
            try:
                await file.receive_into(writer, attempt.size - writer.offset, lambda count: self.moved(attempt, count))
                await writer.flush()
            except ConnectionLost as exc:
                return AttemptOutcome.failed(TransferFailure.INTERRUPTED, str(exc), progressed=attempt.moved > 0)

        except OSError as exc:
            return _local_failure(exc, progressed=attempt.moved > 0)

        return None

    async def _close_partial(self, record: TransferRecord, writer: PartialWriter) -> OSError | None:
        """Close the partial data

        :return: why what was written may not be there. The transfer has what
            was there before then, or nothing when the storage could not take
            back what was written
        """
        refused = await _close(record, writer)
        if refused is None:
            return None

        partial_size = record.data.partial_size
        if partial_size is None or record.removed:
            return refused

        try:
            stored: int | None = await self._storage.stored_size(self._service.snapshot(record))

        except OSError:
            stored = None

        if record.removed:
            return refused

        if stored is not None and stored <= writer.offset:
            self._service.set_partial(record, record.data.incomplete_path, partial_size, stored)
            return refused

        logger.warning("%s : partial data is unreliable, restarting from the beginning", record)
        try:
            await self._service.distrust_partial(record)

        except StoreError:
            logger.exception("%s : failed to store that partial data is unreliable", record)

        return refused

    async def _open(self, record: TransferRecord, size: int) -> PartialWriter:
        """Open the partial data, allowing it to continue only when the stored
        identity says that it is the data of this transfer, of this size. What
        the storage really holds decides the offset
        """
        resume = record.data.partial_size == size
        writer = await self._storage.open_partial(self._service.snapshot(record), size, resume=resume)
        if writer.offset > size:
            # Longer than the file: whatever it is, it is not the start of it
            await _close(record, writer)
            writer = await self._storage.open_partial(self._service.snapshot(record), size, resume=False)

        return writer


async def _close(record: TransferRecord, writer: PartialWriter) -> OSError | None:
    try:
        await writer.close()

    except OSError as exc:
        logger.warning("%s : failed to close partial data : %s", record, exc)
        return exc

    return None


def _local_failure(exc: OSError, *, progressed: bool) -> AttemptOutcome:
    failure = TransferFailure.INSUFFICIENT_SPACE if exc.errno == errno.ENOSPC else TransferFailure.LOCAL_IO_ERROR
    return AttemptOutcome.failed(failure, str(exc), progressed=progressed)
