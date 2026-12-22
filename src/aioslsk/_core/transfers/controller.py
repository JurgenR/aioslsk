"""What happens to a transfer: the one place that decides

The controller takes what the application asks for (download, pause, resume,
abort, remove), what a peer offers or says, how the tries and the requests
end, and what the session and the status of a user do to the transfers that
wait. It decides, and the service applies: a state changes only through the
service, and only on the call of the controller. The attempts move the bytes
and report how they ended, the queue requester sends the requests, the
finisher talks to the storage

Whatever touches a file, or the state that decides what happens to a file,
holds the lock of the transfer from its first step to its last. Whatever is
asynchronous and was started for a transfer carries a token, and a result
whose token is not the current one is ignored: a request, a timer or an
attempt that the transfer has left behind cannot change what it does now

An operation that the application asked for is a task of the scope and not of
the caller: a caller that goes away does not leave it half done, and stopping
waits for it
"""

from __future__ import annotations

import asyncio
from collections import Counter
from collections.abc import Callable, Coroutine
from dataclasses import dataclass, replace
import enum
import itertools
import logging
import random
from pathlib import Path
from typing import Any, TypeVar, cast

from ..._model.config import TransferConfig
from ..._model.enums import (
    AttemptStep,
    QueueLocation,
    QueueWait,
    TransferDirection,
    TransferFailure,
    TransferState,
    UserStatus,
)
from ..._model.errors import ClientStoppedError
from ..._model.storage import DownloadStorage, RecoveryKind
from ..._model.transfers import FailureInfo, QueueInfo, RetryInfo, TransferSnapshot
from ..._transport.connection import MessageConnection
from ..._transport.requests import RequestRegistry
from ..._util.clock import Clock
from ..._util.config_view import ConfigView
from ..._util.tasks import ScopeClosedError, TaskScope
from ..._util.timers import BackgroundTask, Timer
from ...protocol import messages as m
from ..session import SessionInfo
from ..ask import send_if_connected
from .attempts import REASON_CANCELLED, REASON_COMPLETE, REASON_QUEUED, AttemptOutcome, AttemptRunner, OutcomeKind
from .attempts import TransferAttempt
from .destination import DestinationPlanner
from .finisher import StorageFinisher
from .progress import ProgressReporter
from .record import ACTIVE, FINISHED, InvalidTransition, TransferRecord
from .requester import PeerSender, QueueRequester, Users
from .retry import GivingUp, decide_failure, failure_for_reason, sample_jitter
from .schedule import Next, SchedulingFacts, decide
from .service import KEEP, Keep, StaleTransferError, TransferService

__all__ = ['TransferController']

logger = logging.getLogger(__name__)

T = TypeVar('T')

SWEEP_INTERVAL: float = 10.0
"""Seconds between the checks for what a trigger missed"""
FANOUT_BATCH: int = 50
"""Transfers that are scheduled before the loop is given back"""
RESUMABLE: frozenset[TransferState] = frozenset({TransferState.PAUSED, TransferState.FAILED})
"""Where a resume continues from, a finished or aborted transfer starts over"""
PAUSABLE: frozenset[TransferState] = frozenset(
    {TransferState.QUEUED, TransferState.CONNECTING, TransferState.TRANSFERRING}
)

# What a peer is told when it is ready to send a file in a state of ours
REFUSALS: dict[TransferState, str] = {
    TransferState.PAUSED: REASON_CANCELLED,
    TransferState.ABORTED: REASON_CANCELLED,
    TransferState.FAILED: REASON_CANCELLED,
    TransferState.COMPLETE: REASON_COMPLETE,
}


class _Phase(enum.Enum):
    NONE = 'none'
    """Nothing is asked for the transfer"""
    SENDING = 'sending'
    """The request is being sent"""
    SENT = 'sent'
    """The request is sent and nothing has invalidated it since. The peer is
    not known to still hold the file, only not known to have dropped it
    """


@dataclass(slots=True, eq=False)
class _Runtime:
    """What is running for a transfer: not data of the transfer"""

    attempt: TransferAttempt | None = None
    """The try that the outcome of is awaited, the token of its outcome"""
    phase: _Phase = _Phase.NONE
    request: int = 0
    """The token of the request in flight or sent, 0 when there is none"""
    timer: Timer | None = None
    timer_token: int = 0
    dropped: bool = False
    """The peer dropped its queue for us: a place that comes is of the past
    until we ask again
    """


class TransferController:
    """Decides what happens to the transfers, see the module docstring

    :param config: the transfer settings, read when they are used
    :param rng: where the jitter of the delays comes from, tests make it a
        constant
    :param max_requests: the requests that are sent at the same time
    :param max_active: the attempts that run at the same time
    :param max_per_user: the same, for the attempts with one peer
    """

    def __init__(
        self,
        service: TransferService,
        storage: DownloadStorage,
        planner: DestinationPlanner,
        config: ConfigView[TransferConfig],
        users: Users,
        peers: PeerSender,
        requests: RequestRegistry,
        progress: ProgressReporter,
        scope: TaskScope,
        clock: Clock,
        *,
        rng: random.Random | None = None,
        max_requests: int | None = None,
        max_active: int | None = None,
        max_per_user: int | None = None,
    ) -> None:
        self._service: TransferService = service
        self._users: Users = users
        self._progress: ProgressReporter = progress
        self._scope: TaskScope = scope
        self._clock: Clock = clock
        self._retry = config.select(lambda c: c.retry)
        self._rng: random.Random = rng if rng is not None else random.Random()
        self.finisher: StorageFinisher = StorageFinisher(
            service, storage, planner, config.select(lambda c: c.download), self
        )
        self.attempts: AttemptRunner = AttemptRunner(
            service, storage, self, scope, clock, max_active=max_active, max_per_user=max_per_user
        )
        self.queue: QueueRequester = QueueRequester(peers, requests, scope, max_requests=max_requests)

        self._runtime: dict[int, _Runtime] = {}
        self._tokens = itertools.count(1)
        self._waiting: dict[int, set[asyncio.Future[Any]]] = {}
        self._removing: Counter[int] = Counter()
        self._operations: set[asyncio.Task[Any]] = set()
        self._on_finished: Callable[[Path], None] = lambda path: None
        self._stopped: bool = False
        self._online: bool = False
        self._generation: int = 0
        """The session that is up, work queued for another is dropped"""
        self._fanout: dict[int, tuple[TransferRecord, int, bool]] = {}
        self._draining: asyncio.Task[None] | None = None
        self._sweep: BackgroundTask = BackgroundTask(
            scope, SWEEP_INTERVAL, self._reconcile, name='transfers/sweep', preempt_wait=True
        )

    def in_flight(self) -> int:
        """The requests and the timers that are out: none when idle"""
        timers = sum(1 for run in self._runtime.values() if run.timer is not None)
        return len(self.queue) + timers

    # Starting and stopping

    async def start(self) -> None:
        """Settle what a crash left half way, before anything is scheduled.
        The stored transfers are loaded
        """
        self._stopped = False
        await self.finisher.recover()
        await self.finisher.cleanup()
        self._progress.start()

    async def stop(self) -> None:
        """Stop the tries that run and queue their transfers again, with what
        was received kept, and tell whoever waits that the client is going

        No new work starts: no offer is taken, no request sent, no delay
        waited for. The operations that were admitted are finished, their
        completions, commits and discards included, before anything that they
        use is closed
        """
        self._stopped = True
        self.attempts.close()
        self.session_ended()
        for run in self._runtime.values():
            self._stop_timer(run)

        self._progress.stop()
        self._wake_all(ClientStoppedError("the client is stopping"))

        # What the application asked for and is not done is finished first:
        # it uses the storage and the database, which are closed after this
        await self._quiesce()

        for record in tuple(self._service):
            if record.state not in ACTIVE:
                continue

            # A finalisation that is under way is waited for, not cut in half
            async with self._service.lock(record):
                if record.removed or record.state not in ACTIVE:
                    continue

                self._move(record, TransferState.QUEUED)
                await self.attempts.stop(record)

        await self._quiesce()

    async def _quiesce(self) -> None:
        while self._operations:
            await asyncio.wait(tuple(self._operations))

    def require_running(self) -> None:
        if self._stopped:
            raise ClientStoppedError("the transfers are stopped")

    async def owned(self, name: str, operation: Coroutine[Any, Any, T]) -> T:
        """Run what the application asked for as a task of the scope

        The operation is the scope's, not the caller's: a caller that is
        cancelled does not leave it half done, and :meth:`stop` and the close
        of the storage and the database wait for it. It is admitted before
        anything is awaited, and not at all once the transfers are stopped

        :raise ClientStoppedError: the transfers are stopped, or stop before
            the operation ends
        """
        if self._stopped:
            operation.close()
            raise ClientStoppedError("the transfers are stopped")

        async def run() -> tuple[T | None, Exception | None]:
            # What the operation raises is for the caller, not a failure of the scope
            try:
                return await operation, None

            except Exception as exc:
                return None, exc

        try:
            task = self._scope.spawn(run(), name=f'transfers/{name}', owning=True)

        except ScopeClosedError as exc:
            operation.close()
            raise ClientStoppedError("the client is stopping") from exc

        self._admit_task(task)
        try:
            result, error = await asyncio.shield(task)

        except asyncio.CancelledError:
            current = asyncio.current_task()
            if task.cancelled() and (current is None or not current.cancelling()):
                # The scope was closed under the operation
                raise ClientStoppedError("the client stopped") from None

            raise

        if error is not None:
            raise error

        return cast(T, result)

    def _admit_task(self, task: asyncio.Task[Any]) -> None:
        self._operations.add(task)
        task.add_done_callback(self._operations.discard)

    # What the application asks for

    async def download(
        self,
        username: str,
        remote_path: str,
        *,
        directory_override: str | None = None,
        filename_override: str | None = None,
        layout_dir: str | None = None,
        paused: bool = False,
    ) -> TransferRecord:
        """Queue a download, or find the one that exists for this file"""
        self.require_running()
        return await self.owned(
            'download',
            self._service.add_download(
                username,
                remote_path,
                directory_override=directory_override,
                filename_override=filename_override,
                layout_dir=layout_dir,
                paused=paused,
                created=self._created,
            ),
        )

    def _created(self, record: TransferRecord) -> None:
        """Told once for every transfer that is created, and not for the ones
        that were there or were created by somebody else first
        """
        self._schedule(record)

    async def pause(self, record: TransferRecord) -> None:
        """Stop a transfer and keep what was received

        :raise InvalidTransition: the transfer is over
        """
        await self.owned('pause', self._pause(record))

    async def _pause(self, record: TransferRecord) -> None:
        async with self._service.lock(record):
            if record.state is TransferState.PAUSED:
                return

            if record.state not in PAUSABLE:
                raise InvalidTransition(record, TransferState.PAUSED)

            self._move(record, TransferState.PAUSED)
            await self.attempts.stop(record)

    async def resume(self, record: TransferRecord) -> None:
        """Continue a paused or failed transfer from what was received

        :raise InvalidTransition: the transfer is complete or aborted, which
            start over
        """
        await self.owned('resume', self._resume(record))

    async def _resume(self, record: TransferRecord) -> None:
        async with self._service.lock(record):
            if record.state in PAUSABLE:
                return

            if record.state not in RESUMABLE:
                raise InvalidTransition(record, TransferState.QUEUED, "only a paused or failed transfer resumes")

            if record.data.finalisation is not None:
                # A finalisation that was cut short may have put the file in
                # its place, which a new download would not know
                kind = await self.finisher.settle_locked(record)
                if kind is RecoveryKind.COMPLETE:
                    return

                if kind is RecoveryKind.FAILED:
                    reason = (
                        record.data.failure.message if record.data.failure is not None else "its file is not settled"
                    )
                    raise InvalidTransition(record, TransferState.QUEUED, reason)

            self._move(record, TransferState.QUEUED)

    async def abort(self, record: TransferRecord) -> None:
        """Stop a transfer for good and delete what was received. Aborting a
        transfer that is aborted does nothing

        :raise InvalidTransition: the transfer is complete, its file is the
            user's
        """
        await self.owned('abort', self._abort(record))

    async def _abort(self, record: TransferRecord) -> None:
        async with self._service.lock(record):
            first = record.state is not TransferState.ABORTED
            if first:
                self._move(record, TransferState.ABORTED)

            await self.attempts.stop(record)
            await self.finisher.discard_aborted(record, force=first)

    async def remove(self, record: TransferRecord) -> None:
        """Forget a transfer. One that is not over is aborted first, a
        finished file is kept
        """
        await self.owned('remove', self._remove(record))

    async def _remove(self, record: TransferRecord) -> None:
        # The abort on the way is not what a waiter is told about, the removal is
        self._removing[record.id] += 1
        try:
            async with self._service.lock(record):
                if record.state is not TransferState.COMPLETE:
                    first = record.state is not TransferState.ABORTED
                    if first:
                        self._move(record, TransferState.ABORTED)

                    await self.attempts.stop(record)
                    # The transfer is not forgotten before its data is gone
                    await self.finisher.discard_aborted(record, force=first)

                self._service.remove(record)
                self._removed(record)

        finally:
            self._removing[record.id] -= 1
            if not self._removing[record.id]:
                del self._removing[record.id]
                # The removal failed: the transfer is what it is now
                if not record.removed and record.state in FINISHED:
                    self._settle(record)

    async def request_place_in_queue(self, record: TransferRecord) -> int:
        """Ask the peer for the place of the download in its queue

        :raise InvalidTransition: the transfer is not waiting in a queue
        :raise PeerError: the peer could not be reached
        :raise TimeoutError: the peer did not answer in time
        """
        self.require_running()
        if record.direction is not TransferDirection.DOWNLOAD or record.state is not TransferState.QUEUED:
            raise InvalidTransition(record, TransferState.QUEUED, "the transfer is not waiting in a queue")

        # The handler of the reply updates the record, a newer position that
        # came in the meantime must not be overwritten by this one
        self._run(record).dropped = False
        place = await self.queue.request_place_in_queue(record)
        self.require_running()
        return place

    async def wait(self, record: TransferRecord) -> TransferSnapshot:
        """Return the transfer as it is when it becomes ``COMPLETE``, ``FAILED``
        or ``ABORTED``. The first of these after the call counts, also when the
        transfer is resumed before the caller runs again

        When the transfer is being removed, the removal is what is waited for:
        the transfer is gone or, when that fails, it is as it was left

        :raise StaleTransferError: the transfer was removed
        :raise ClientStoppedError: the client stops meanwhile
        """
        self.require_running()
        if record.removed:
            raise StaleTransferError(f"transfer {record.id} was removed")

        # A transfer that is being removed is aborted on the way. Whoever
        # asks now waits for the outcome of the removal like the others
        if record.state in FINISHED and record.id not in self._removing:
            return self._service.snapshot(record)

        future = asyncio.get_running_loop().create_future()
        waiting = self._waiting.setdefault(record.id, set())
        waiting.add(future)
        try:
            return cast(TransferSnapshot, await future)

        finally:
            waiting.discard(future)
            if not waiting:
                self._waiting.pop(record.id, None)

    # What the peers say

    def peer_offered(
        self, record: TransferRecord, ticket: int, size: int | None, connection: MessageConnection
    ) -> None:
        """The peer is ready to send the file of a download

        The offer is taken or refused at once, nothing is awaited between
        looking at the room there is and using it: the attempt, the ticket of
        the peer and the slots are reserved together, and the transfer goes to
        ``CONNECTING`` only then. When that fails the reservation is given
        back and the peer is told. A reservation lasts as long as the attempt
        does, which includes the finalisation of the file
        """
        if record.state in REFUSALS:
            self.refuse(connection, ticket, REFUSALS[record.state])
            return

        if record.state is TransferState.QUEUED:
            self._admit(record, ticket, size, connection)
            return

        # Busy: the try in progress goes on
        attempt = self.attempts.get(record)
        if attempt is None or attempt.ticket == ticket:
            return  # a resend, or the end of an attempt that is about to be told

        if record.activity.step is AttemptStep.TRANSFERRING:
            self.refuse(connection, ticket, REASON_QUEUED)
        else:
            logger.debug("ignoring the offer of %s from %s : a try is in progress", record.remote_path, record.username)

    def _admit(self, record: TransferRecord, ticket: int, size: int | None, connection: MessageConnection) -> None:
        if self._stopped or not self.attempts.has_room(record.username):
            # The peer keeps the file queued for us and offers it again
            self.refuse(connection, ticket, REASON_QUEUED)
            return

        if size is None:
            logger.warning("%s offers %s without a size", record.username, record.remote_path)
            self.refuse(connection, ticket, REASON_CANCELLED)
            return

        attempt = self.attempts.reserve(record, ticket, size, connection)
        if attempt is None:
            logger.debug("%s offers %s with ticket %d, which is in use", record.username, record.remote_path, ticket)
            return

        run = self._run(record)
        try:
            self.attempts.launch(attempt)
            run.attempt = attempt
            self._move(record, TransferState.CONNECTING, step=AttemptStep.NEGOTIATING)

        except ScopeClosedError:
            run.attempt = None
            self.attempts.abandon(attempt)
            self.refuse(connection, ticket, REASON_QUEUED)

        except Exception:
            logger.exception("the offer of %s from %s could not be taken", record.remote_path, record.username)
            run.attempt = None
            self.attempts.abandon(attempt)
            self._recover_admission(record)
            self.refuse(connection, ticket, REASON_CANCELLED)

    def _recover_admission(self, record: TransferRecord) -> None:
        """The state changed and something after it failed: the transfer is
        not left connecting without a worker, it waits in the queue again
        """
        if record.removed or record.state is not TransferState.CONNECTING:
            return

        try:
            self._move(record, TransferState.QUEUED)

        except Exception:
            logger.exception("transfer %d could not be queued again after a failed offer", record.id)

    def refuse(self, connection: MessageConnection, ticket: int, reason: str) -> None:
        """Tell the peer that its offer is not taken"""
        send_if_connected(
            connection,
            m.PeerTransferReply.Request(ticket=ticket, allowed=False, reason=reason),
            what=f"the refusal of ticket {ticket}",
        )

    def queue_failed(self, record: TransferRecord, reason: str) -> None:
        """The peer could not queue the file, with ``reason``"""
        if record.state is TransferState.QUEUED:
            self._failed(record, failure_for_reason(reason), f"the peer refused : {reason}", remote_reason=reason)

    def upload_failed(self, record: TransferRecord) -> None:
        """The peer says its upload failed. The peer does not have the file
        queued for us any more
        """
        if record.state is TransferState.QUEUED:
            self._failed(record, TransferFailure.INTERRUPTED, "the peer says that its upload failed")

    def place_in_queue(self, record: TransferRecord, place: int) -> None:
        """The peer told us the place of the transfer in its queue

        A reply that was on its way when the session ended or the peer went
        away is not a place any more: the peer dropped its queue for us then.
        The protocol has no id on the reply, so this is all that can be told
        """
        if record.state is TransferState.QUEUED and self._can_be_placed(record):
            queue = record.activity.queue or QueueInfo(QueueLocation.REMOTE)
            self._service.set_queue(record, replace(queue, position=place))

    def _can_be_placed(self, record: TransferRecord) -> bool:
        run = self._runtime.get(record.id)
        return run is None or not run.dropped

    # What the attempts say

    def attempt_transferring(self, attempt: TransferAttempt) -> None:
        """The first byte may be received

        :raise StaleTransferError: the attempt is not the one of the transfer
            any more, or the transfer is not connecting
        """
        record = attempt.transfer
        run = self._runtime.get(record.id)
        if run is None or run.attempt is not attempt or record.state is not TransferState.CONNECTING:
            raise StaleTransferError(f"the attempt of transfer {record.id} is not the current one")

        self._move(record, TransferState.TRANSFERRING, step=AttemptStep.TRANSFERRING)

    def attempt_finished(self, attempt: TransferAttempt, outcome: AttemptOutcome) -> None:
        """An attempt released everything it held: deliver how it ended

        The outcome is delivered by a task of the scope of its own, which
        takes the lock of the transfer. An operation that holds the lock and
        waits for the attempt to be over does not wait for its outcome
        """
        try:
            task = self._scope.spawn(
                self._attempt_ended(attempt, outcome), name=f'transfers/outcome/{attempt.transfer.id}', owning=True
            )

        except ScopeClosedError:
            return  # stop() queues the active transfers again

        self._admit_task(task)

    async def _attempt_ended(self, attempt: TransferAttempt, outcome: AttemptOutcome) -> None:
        record = attempt.transfer
        async with self._service.lock(record):
            run = self._runtime.get(record.id)
            if run is None or run.attempt is not attempt:
                return  # not the attempt of the transfer any more

            run.attempt = None
            if record.removed or record.state not in ACTIVE:
                return

            self._forget_request(record)

            if outcome.kind is OutcomeKind.FAILED and outcome.failure is not None:
                self._failed(
                    record,
                    outcome.failure,
                    outcome.message,
                    remote_reason=outcome.remote_reason,
                    progressed=outcome.progressed,
                )

    async def finalise(self, record: TransferRecord) -> None:
        """Put the file of a download in its place and complete the transfer,
        or do nothing when the transfer was aborted or paused first. The lock
        is held until the storage is done, not only until the commit

        :raise OSError: the file cannot be put in its place
        """
        async with self._service.lock(record):
            await self.finisher.complete_locked(record)

    # What the finisher asks for, under the lock

    async def commit_locked(self, record: TransferRecord, local_path: Path | None, *, recovering: bool) -> None:
        """The file is in its place: the transfer is complete. The row is
        committed first, only then the transfer is ``COMPLETE`` for the
        others

        :raise StoreError: the row could not be committed
        """
        await self._service.complete_download(record, local_path, recovering=recovering)
        self._changed(record)
        if local_path is not None:
            self._on_finished(local_path)

    def set_finished_listener(self, listener: Callable[[Path], None]) -> None:
        """Set what is told where the file of a finished download is"""
        self._on_finished = listener

    def fail_locked(self, record: TransferRecord, failure: FailureInfo) -> None:
        """What a recovery found cannot be finished: the transfer fails"""
        if record.state is not TransferState.FAILED:
            self._move(record, TransferState.FAILED, failure)

    # Applying a decision

    def _run(self, record: TransferRecord) -> _Runtime:
        run = self._runtime.get(record.id)
        if run is None:
            run = self._runtime[record.id] = _Runtime()

        return run

    def _move(
        self,
        record: TransferRecord,
        to: TransferState,
        failure: FailureInfo | None = None,
        *,
        step: AttemptStep | Keep | None = KEEP,
        retry: RetryInfo | Keep = KEEP,
    ) -> None:
        """Change the state of a transfer and tell whoever it concerns, in an
        order that does not change: what the peer holds for the state that is
        left is forgotten, a queued transfer is scheduled, progress is
        measured and the waiters, who are told what everything else settled,
        come last

        :raise InvalidTransition: the state table does not allow it
        """
        previous = self._service.move(record, to, failure, step=step, retry=retry, publish=False)
        self._changed(record, announce_from=previous)

    def _changed(self, record: TransferRecord, *, announce_from: TransferState | None = None) -> None:
        """What follows a change of state, in an order that does not change

        :param announce_from: the state that the transfer came from, when the
            change is to be published. It is published once what it implies
            is applied, so the snapshot of the event is the one that a reader
            finds afterwards
        """
        if record.state not in ACTIVE:
            # The try is not the one that decides about the transfer any
            # more. It keeps what it holds until the runner has closed it,
            # and the outcome that it delivers later decides nothing
            run = self._runtime.get(record.id)
            if run is not None:
                run.attempt = None

        # Whatever the peer holds for the transfer was for the state that it
        # left: a pause is answered with "Cancelled" and the peer drops the
        # file, and a transfer that comes back is a new request
        self._forget_request(record)
        try:
            if record.state is TransferState.QUEUED:
                self._schedule(record)

            self._progress.moved(record)

        finally:
            if announce_from is not None:
                self._service.announce(record, announce_from)

        if record.state in FINISHED and record.id not in self._removing:
            self._settle(record)

    def _removed(self, record: TransferRecord) -> None:
        self.attempts.cancel(record)
        self._forget_request(record)
        self._runtime.pop(record.id, None)
        self._progress.forget(record)
        self._wake(record.id, StaleTransferError(f"transfer {record.id} was removed"))

    def _settle(self, record: TransferRecord) -> None:
        """Give the waiters the transfer as it is now, all the same"""
        waiting = self._waiting.get(record.id)
        if waiting is None:
            return

        snapshot = self._service.snapshot(record)
        for future in tuple(waiting):
            if not future.done():
                future.set_result(snapshot)

    def _wake(self, transfer_id: int, error: Exception) -> None:
        for future in tuple(self._waiting.get(transfer_id, ())):
            if not future.done():
                future.set_exception(error)

    def _wake_all(self, error: Exception) -> None:
        for transfer_id in tuple(self._waiting):
            self._wake(transfer_id, error)

    # The session and the status of the users

    def session_started(self, info: SessionInfo) -> None:
        if self._stopped:
            return

        self._online = True
        self._generation += 1
        self._sweep.start()
        for record in self._queued():
            self._enqueue(record)

    def session_ended(self) -> None:
        # Tries do not start without a session, and the peers see us leave:
        # they drop what they held for us
        self._online = False
        self._generation += 1
        self._sweep.cancel()
        self._fanout.clear()
        self.queue.cancel_all()
        for record in self._queued():
            self._forget_request(record)
            self._lose_place(record)

    def user_status_changed(self, username: str, status: UserStatus | None, previous: UserStatus | None) -> None:
        """The status of a followed user changed: the downloads of a user who
        is online are asked for, the ones of a user who is offline wait. An
        upload waits in our own queue, which this says nothing about
        """
        if self._stopped:
            return

        downloads = [
            record for record in self._service.unfinished(username) if record.direction is TransferDirection.DOWNLOAD
        ]
        if status is UserStatus.OFFLINE or previous is UserStatus.OFFLINE:
            # A peer drops what it holds for a user who goes away, also for
            # the transfers that are paused: they ask again when they resume
            for record in downloads:
                self._forget_request(record)
                self._lose_place(record)

        # The failures from before are no reason to wait for a peer that is back
        back = previous is UserStatus.OFFLINE and status is not None and status is not UserStatus.OFFLINE
        for record in downloads:
            if record.state is TransferState.QUEUED:
                self._enqueue(record, clear_delay=back)

    def _queued(self) -> list[TransferRecord]:
        return [
            record
            for record in self._service
            if record.direction is TransferDirection.DOWNLOAD and record.state is TransferState.QUEUED
        ]

    def _enqueue(self, record: TransferRecord, *, clear_delay: bool = False) -> None:
        """Schedule a transfer from a task that does a few at a time: one task
        however many transfers there are, and what it finds is up to date
        """
        earlier = self._fanout.pop(record.id, None)
        if earlier is not None and earlier[1] == self._generation:
            # What an earlier trigger asked for is not lost to a later one
            clear_delay = clear_delay or earlier[2]

        self._fanout[record.id] = (record, self._generation, clear_delay)
        if self._draining is not None and not self._draining.done():
            return

        try:
            self._draining = self._scope.spawn(self._drain(), name='transfers/schedule')

        except ScopeClosedError:
            self._fanout.clear()

    async def _drain(self) -> None:
        while self._fanout and not self._stopped:
            for _ in range(FANOUT_BATCH):
                if not self._fanout:
                    break

                transfer_id = next(iter(self._fanout))
                record, generation, clear_delay = self._fanout.pop(transfer_id)
                if generation != self._generation or record.removed or record.state is not TransferState.QUEUED:
                    continue

                if clear_delay and record.data.retry.next_attempt_at is not None and self._is_back(record.username):
                    self._service.set_retry(record, replace(record.data.retry, next_attempt_at=None))

                self._schedule(record)

            await self._clock.sleep(0)

    def _is_back(self, username: str) -> bool:
        """The peer is there now: an old message that it came back does not
        clear the delay of a peer that went away again
        """
        status = self._users.status(username)
        return status is not None and status is not UserStatus.OFFLINE

    def _lose_place(self, record: TransferRecord) -> None:
        """The peer drops its queue for us when we or it go away: the place
        that it told us is not a place any more
        """
        self._run(record).dropped = True
        queue = record.activity.queue
        if record.state is TransferState.QUEUED and queue is not None and queue.position is not None:
            self._service.set_queue(record, replace(queue, position=None))

    # Deciding what a queued transfer does

    def _schedule(self, record: TransferRecord) -> None:
        """Decide what a queued download does now: ask, wait for a time, or
        wait for the peer. The peer asks for an upload, so there is nothing to
        ask for one
        """
        if record.direction is not TransferDirection.DOWNLOAD:
            return

        if self._stopped or record.removed or record.state is not TransferState.QUEUED:
            return

        run = self._run(record)
        next_at = record.data.retry.next_attempt_at
        decision = decide(
            SchedulingFacts(
                session=self._online,
                requested=run.phase is not _Phase.NONE,
                status=self._users.status(record.username),
                retry_at=None if next_at is None else next_at.timestamp(),
                now=self._clock.time(),
            )
        )
        if decision.next is Next.WAIT_FOR_PEER:
            self._stop_timer(run)
            self._waiting_for(record, QueueWait.PEER_ONLINE)

        elif decision.next is Next.WAIT_FOR_DELAY:
            self._waiting_for(record, QueueWait.RETRY)
            self._start_timer(record, run, decision.delay)

        elif decision.next is Next.ASK:
            self._stop_timer(run)
            self._ask(record, run)

    def _waiting_for(self, record: TransferRecord, waiting_for: QueueWait) -> None:
        queue = record.activity.queue or QueueInfo(QueueLocation.REMOTE)
        if queue.waiting_for is not waiting_for:
            self._service.set_queue(record, replace(queue, waiting_for=waiting_for))

    def _start_timer(self, record: TransferRecord, run: _Runtime, delay: float) -> None:
        self._stop_timer(run)
        token = next(self._tokens)
        run.timer_token = token
        run.timer = Timer(
            self._scope, delay, lambda: self._retry_due(record, token), name=f'transfers/retry/{record.id}'
        )
        run.timer.start()

    @staticmethod
    def _stop_timer(run: _Runtime) -> None:
        if run.timer is not None:
            run.timer.cancel()

        run.timer = None
        run.timer_token = 0

    async def _retry_due(self, record: TransferRecord, token: int) -> None:
        """The delay after a failure is over"""
        run = self._runtime.get(record.id)
        if run is None or run.timer_token != token:
            return  # the transfer moved on and set another delay or none

        run.timer = None
        run.timer_token = 0
        if self._stopped or record.removed or record.state is not TransferState.QUEUED:
            return

        self._service.set_retry(record, replace(record.data.retry, next_attempt_at=None))
        self._schedule(record)

    def _ask(self, record: TransferRecord, run: _Runtime) -> None:
        run.request = next(self._tokens)
        run.phase = _Phase.SENDING
        run.dropped = False
        self.queue.submit(record, run.request, self._request_done)

    def _request_done(self, record: TransferRecord, token: int, error: Exception | None) -> None:
        run = self._runtime.get(record.id)
        if run is None or run.request != token or run.phase is not _Phase.SENDING or record.removed:
            return  # a request of the past: the transfer has moved on since

        if error is not None:
            run.phase = _Phase.NONE
            run.request = 0
            self._failed(record, TransferFailure.CONNECTION_FAILED, f"the request could not be sent : {error}")
            return

        run.phase = _Phase.SENT
        # A place that came while the request was being sent is kept
        queue = record.activity.queue
        self._service.set_queue(
            record, QueueInfo(QueueLocation.REMOTE, position=None if queue is None else queue.position)
        )

    def _forget_request(self, record: TransferRecord) -> None:
        """Nothing is known to be asked for the transfer, and a request that
        is on its way no longer counts, it is dropped
        """
        run = self._runtime.get(record.id)
        if run is None:
            return

        self._stop_timer(run)
        if run.request:
            self.queue.cancel(run.request)

        run.request = 0
        run.phase = _Phase.NONE

    def _failed(
        self,
        record: TransferRecord,
        failure: TransferFailure,
        message: str = '',
        *,
        remote_reason: str | None = None,
        progressed: bool = False,
    ) -> None:
        """Count a failure: wait and try again, or end the transfer"""
        if record.removed:
            return

        self._forget_request(record)
        decision = decide_failure(
            self._retry(),
            record.data.retry,
            failure,
            message,
            remote_reason=remote_reason,
            progressed=progressed,
            now=self._clock.time(),
            jitter=sample_jitter(self._rng),
        )
        try:
            if isinstance(decision, GivingUp):
                self._move(record, TransferState.FAILED, decision.failure)

            elif record.state in ACTIVE:
                self._move(record, TransferState.QUEUED, retry=decision.retry)

            else:
                self._service.set_retry(record, decision.retry)
                self._schedule(record)

        except StaleTransferError:
            logger.debug("transfer %d is gone", record.id)

    # The sweep

    async def _reconcile(self) -> None:
        """What a trigger should have started, and did not: the transfers
        that really wait are left alone, whatever the checks of the memory
        can tell
        """
        for record in self._queued():
            run = self._runtime.get(record.id)
            if run is not None and (run.phase is not _Phase.NONE or run.timer is not None):
                continue

            status = self._users.status(record.username)
            if status is None or status is UserStatus.OFFLINE:
                continue

            next_at = record.data.retry.next_attempt_at
            if next_at is not None and next_at.timestamp() > self._clock.time():
                continue

            logger.warning("transfer %d was waiting and no trigger was set, starting it", record.id)
            self._schedule(record)
