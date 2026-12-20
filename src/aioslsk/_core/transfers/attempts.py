"""One try of a transfer: the steps from the request until the file is in

An attempt owns everything of one try: its ticket, the connection that carries
the file, and the open partial data. It ends exactly once, in a ``finally``,
and then it is gone from the registry, its connections are closed and its
outcome tells the transfer what comes next. It is never stored: after a
restart a transfer that was in progress is queued again

The registry keeps the attempts by the user and the ticket that the peer chose
for them. A connection that carries a file is given to the attempt that waits
for it, and closed when there is none
"""

from __future__ import annotations

import asyncio
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
import enum
import errno
import logging
from typing import Protocol

from ..._model.enums import AttemptStep, TransferDirection, TransferFailure, TransferState
from ..._model.errors import PeerError
from ..._model.storage import DownloadStorage, PartialWriter
from ..._transport.connection import FileConnection, MessageConnection
from ..._transport.connector import IncomingPeer
from ..._transport.errors import ConnectionLost
from ..._util.clock import Clock
from ..._util.tasks import ScopeClosedError, TaskScope, run_to_completion
from ...protocol import messages as m
from .record import ACTIVE, TransferRecord
from .service import StaleTransferError, TransferService

__all__ = [
    'AttemptOutcome',
    'AttemptRegistry',
    'DownloadFinisher',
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

AttemptKey = tuple[str, int]


@dataclass(slots=True)
class _Handover:
    """Whether the task that reads the ticket of a file connection took its
    responsibility for it
    """

    settled: bool = False


class OutcomeKind(enum.Enum):
    COMPLETED = 'completed'
    """The file is in and the transfer is ``COMPLETE``"""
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

    @classmethod
    def completed(cls) -> AttemptOutcome:
        return cls(OutcomeKind.COMPLETED, progressed=True)

    @classmethod
    def cancelled(cls, *, progressed: bool = False) -> AttemptOutcome:
        return cls(OutcomeKind.CANCELLED, progressed=progressed)

    @classmethod
    def failed(
        cls, failure: TransferFailure, message: str = '', *, remote_reason: str | None = None, progressed: bool = False
    ) -> AttemptOutcome:
        return cls(OutcomeKind.FAILED, failure, remote_reason, message, progressed)


@dataclass(slots=True, eq=False)
class TransferAttempt:
    """The state of one try, see the module docstring"""

    transfer: TransferRecord
    number: int
    """1-based, the count of failures without progress plus this try"""
    direction: TransferDirection
    ticket: int
    peer_connection: MessageConnection
    file_connection: asyncio.Future[FileConnection]
    size: int
    offset: int | None = None
    deadline: float | None = None
    """Clock time at which the step in progress times out"""
    step: AttemptStep = AttemptStep.NEGOTIATING
    task: asyncio.Task[None] | None = None
    outcome: AttemptOutcome | None = None
    received: int = 0
    """Bytes that arrived during this try"""
    finishing: bool = False
    """All bytes are in and the transfer is being completed, which changes
    its state: that is not a reason to stop
    """
    stop_reason: str | None = field(default=None, repr=False)

    @property
    def key(self) -> AttemptKey:
        return self.transfer.username, self.ticket


class DownloadFinisher(Protocol):
    """Puts a file that is in its final place, and completes the transfer"""

    async def complete(self, record: TransferRecord) -> None:
        """Move the partial data to its name and move the transfer to
        ``COMPLETE``, or leave both alone when the transfer was aborted first

        :raise OSError: the file cannot be put in its place
        """


class AttemptRegistry:
    """The attempts that are running, and who they wait for

    :param on_ended: told, on the loop, how every attempt ended. It decides
        the next state of the transfer
    :param max_active: the attempts that run at the same time, ``None`` for
        no limit. File connections and writers are what it limits
    :param max_per_user: the same, for the attempts with one peer
    """

    def __init__(
        self,
        service: TransferService,
        storage: DownloadStorage,
        finisher: DownloadFinisher,
        on_ended: Callable[[TransferRecord, AttemptOutcome], None],
        scope: TaskScope,
        clock: Clock,
        *,
        max_active: int | None = None,
        max_per_user: int | None = None,
    ) -> None:
        self._service: TransferService = service
        self._storage: DownloadStorage = storage
        self._finisher: DownloadFinisher = finisher
        self._on_ended: Callable[[TransferRecord, AttemptOutcome], None] = on_ended
        self._scope: TaskScope = scope
        self._clock: Clock = clock
        self._attempts: dict[AttemptKey, TransferAttempt] = {}
        self._by_transfer: dict[int, TransferAttempt] = {}
        self._per_user: Counter[str] = Counter()
        self._max_active: int | None = max_active
        self._max_per_user: int | None = max_per_user
        self._closed: bool = False

    def __len__(self) -> int:
        return len(self._attempts)

    def get(self, record: TransferRecord) -> TransferAttempt | None:
        """The attempt of a transfer, if one is running"""
        return self._by_transfer.get(record.id)

    def find(self, username: str, ticket: int) -> TransferAttempt | None:
        return self._attempts.get((username, ticket))

    def close(self) -> None:
        """No attempt starts any more, the ones that run are not touched"""
        self._closed = True

    def has_room(self, username: str) -> bool:
        """Whether an attempt with ``username`` may start now"""
        if self._closed:
            return False

        if self._max_active is not None and len(self._attempts) >= self._max_active:
            return False

        return self._max_per_user is None or self._per_user[username] < self._max_per_user

    # Starting and stopping

    def start_download(
        self, record: TransferRecord, ticket: int, size: int, connection: MessageConnection
    ) -> TransferAttempt | None:
        """Start the attempt for the request of a peer that is ready to send

        The transfer goes to ``CONNECTING``. Nothing starts when the peer
        already has an attempt with this ticket

        :return: the attempt, ``None`` if it did not start
        """
        key = (record.username, ticket)
        if self._closed or key in self._attempts or record.id in self._by_transfer:
            return None

        attempt = TransferAttempt(
            transfer=record,
            number=record.retry.attempts + 1,
            direction=TransferDirection.DOWNLOAD,
            ticket=ticket,
            peer_connection=connection,
            file_connection=asyncio.get_running_loop().create_future(),
            size=size,
        )
        # Before anything is sent: the peer opens the connection as soon as it
        # has the reply
        self._register(attempt)

        # The task first: a scope that is closing refuses it before anything
        # of the transfer changed, and the task does not run before this
        # method is over
        try:
            attempt.task = self._scope.spawn(self._run(attempt), name=f'transfers/download/{record.id}', owning=True)
        except ScopeClosedError:
            self._unregister(attempt)
            logger.debug("download of %s from %s not started : closing", record.remote_path, record.username)
            return None

        attempt.task.add_done_callback(lambda task: self._on_task_done(attempt, task))
        step = record.step
        try:
            self._service.set_step(record, AttemptStep.NEGOTIATING)
            self._service.move(record, TransferState.CONNECTING)
        except BaseException:
            if not record.removed:
                self._service.set_step(record, step)

            # The task ends through its own callback and tells nobody: the
            # transfer is not what it was started for
            attempt.stop_reason = 'not started'
            attempt.task.cancel()
            raise

        return attempt

    def _register(self, attempt: TransferAttempt) -> None:
        self._attempts[attempt.key] = attempt
        self._by_transfer[attempt.transfer.id] = attempt
        self._per_user[attempt.transfer.username] += 1

    def _unregister(self, attempt: TransferAttempt) -> None:
        if self._attempts.get(attempt.key) is attempt:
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
            attempt.stop_reason = 'cancelled'
            attempt.task.cancel()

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

    def on_changed(self, record: TransferRecord, previous: TransferState) -> None:
        """The state of a transfer changed: an attempt of a transfer that is
        no longer active has nothing to do
        """
        attempt = self._by_transfer.get(record.id)
        if attempt is not None and not attempt.finishing and record.state not in ACTIVE:
            self.cancel(record)

    def on_removed(self, record: TransferRecord) -> None:
        self.cancel(record)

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
                logger.debug("no ticket from %s : %s", connection.username, exc)
                return

            attempt = self._attempts.get((connection.username, ticket))
            if attempt is None or attempt.file_connection.done():
                logger.info(
                    "file connection from %s for ticket %d is not wanted, closing it", connection.username, ticket
                )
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
        leftover: FileConnection | None = None
        try:
            outcome = await self._download(attempt)

        except asyncio.CancelledError:
            outcome = AttemptOutcome.cancelled(progressed=attempt.received > 0)
            raise

        except StaleTransferError:
            outcome = AttemptOutcome.cancelled(progressed=attempt.received > 0)

        except Exception as exc:
            logger.exception("download of %s from %s failed", record.remote_path, record.username)
            outcome = AttemptOutcome.failed(TransferFailure.INTERRUPTED, repr(exc), progressed=attempt.received > 0)
            if self._scope.strict:
                raise

        finally:
            leftover = self._finish(attempt, outcome)
            if leftover is not None:
                await run_to_completion(leftover.close())

    def _on_task_done(self, attempt: TransferAttempt, task: asyncio.Task[None]) -> None:
        """A task that was cancelled before its first step never runs its
        ``finally``, and the attempt still has to end
        """
        leftover = self._finish(attempt, AttemptOutcome.cancelled())
        if leftover is not None:
            leftover.abort()

    def _finish(self, attempt: TransferAttempt, outcome: AttemptOutcome) -> FileConnection | None:
        """End the attempt, once: it is gone from the registry, nothing waits
        for its connection and the transfer is told how it went

        :return: a connection that arrived and that nobody used, to close
        """
        if attempt.outcome is not None:
            return None

        attempt.outcome = outcome
        self._unregister(attempt)

        future = attempt.file_connection
        leftover: FileConnection | None = None
        if not future.done():
            future.cancel()
        elif not future.cancelled():
            leftover = future.result()

        try:
            self._on_ended(attempt.transfer, outcome)
        except Exception:
            logger.exception("the outcome of transfer %d could not be handled", attempt.transfer.id)
            if self._scope.strict:
                raise

        return leftover

    async def _download(self, attempt: TransferAttempt) -> AttemptOutcome:
        record = attempt.transfer
        size = attempt.size

        try:
            self._service.set_size(record, size)
        except ValueError as exc:
            await self._refuse(attempt, REASON_CANCELLED)
            return AttemptOutcome.failed(TransferFailure.REMOTE_REJECTED, str(exc))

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

    def _step(self, attempt: TransferAttempt, step: AttemptStep) -> None:
        attempt.step = step
        self._service.set_step(attempt.transfer, step)

    async def _refuse(self, attempt: TransferAttempt, reason: str) -> None:
        try:
            await attempt.peer_connection.send(
                m.PeerTransferReply.Request(ticket=attempt.ticket, allowed=False, reason=reason)
            )
        except (ConnectionLost, PeerError):
            logger.debug("could not refuse ticket %d of %s", attempt.ticket, attempt.transfer.username)

    async def _await_connection(self, attempt: TransferAttempt) -> FileConnection | None:
        if not attempt.file_connection.done():
            self._step(attempt, AttemptStep.AWAITING_CONNECTION)
            attempt.deadline = self._clock.monotonic() + FILE_CONNECTION_TIMEOUT

        try:
            async with self._clock.timeout(FILE_CONNECTION_TIMEOUT):
                return await attempt.file_connection
        except TimeoutError:
            return None

    async def _receive(self, attempt: TransferAttempt, file: FileConnection) -> AttemptOutcome:
        record = attempt.transfer
        size = attempt.size
        self._step(attempt, AttemptStep.EXCHANGING_OFFSET)

        try:
            writer = await self._open(record, size)
        except OSError as exc:
            return _local_failure(exc, progressed=False)

        try:
            attempt.offset = writer.offset

            # The identity of the partial data is on disk before a byte is
            # written to it
            self._service.set_partial(record, writer.incomplete_path, size, writer.offset)
            await self._service.save_durable(record)

            try:
                await file.send_offset(writer.offset)
            except ConnectionLost as exc:
                return AttemptOutcome.failed(TransferFailure.CONNECTION_FAILED, f"the offset was not sent : {exc}")

            self._step(attempt, AttemptStep.TRANSFERRING)
            self._service.move(record, TransferState.TRANSFERRING)

            def progressed(count: int) -> None:
                attempt.received += count
                self._service.add_progress(record, count)

            try:
                await file.receive_into(writer, size - writer.offset, progressed)
                await writer.flush()
            except ConnectionLost as exc:
                return AttemptOutcome.failed(TransferFailure.INTERRUPTED, str(exc), progressed=attempt.received > 0)

        except OSError as exc:
            return _local_failure(exc, progressed=attempt.received > 0)

        finally:
            await run_to_completion(_close(writer))

        attempt.finishing = True
        try:
            await self._finisher.complete(record)
        except OSError as exc:
            return _local_failure(exc, progressed=attempt.received > 0)
        finally:
            attempt.finishing = False

        return AttemptOutcome.completed()

    async def _open(self, record: TransferRecord, size: int) -> PartialWriter:
        """Open the partial data, allowing it to continue only when the stored
        identity says that it is the data of this transfer, of this size. What
        the storage really holds decides the offset
        """
        resume = record.partial_size == size
        writer = await self._storage.open_partial(self._service.snapshot(record), size, resume=resume)
        if writer.offset > size:
            # Longer than the file: whatever it is, it is not the start of it
            await _close(writer)
            writer = await self._storage.open_partial(self._service.snapshot(record), size, resume=False)

        return writer


async def _close(writer: PartialWriter) -> None:
    try:
        await writer.close()
    except OSError:
        logger.exception("the partial data could not be closed")


def _local_failure(exc: OSError, *, progressed: bool) -> AttemptOutcome:
    failure = TransferFailure.INSUFFICIENT_SPACE if exc.errno == errno.ENOSPC else TransferFailure.LOCAL_IO_ERROR
    return AttemptOutcome.failed(failure, str(exc), progressed=progressed)
