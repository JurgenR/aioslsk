"""What the downloads and the uploads share: starting and stopping, the
operations of the application on either, and waiting for a transfer
"""

from __future__ import annotations

import asyncio
from collections import Counter
from collections.abc import Coroutine
import random
from typing import Any, TypeVar, cast

from ..._model.config import TransferConfig
from ..._model.enums import AttemptStep, TransferDirection, TransferState, UserStatus
from ..._model.errors import ClientStoppedError
from ..._model.storage import DownloadStorage
from ..._model.transfers import TransferSnapshot, TransferStats
from ..._transport.requests import RequestRegistry
from ..._util.clock import Clock
from ..._util.config_view import ConfigView
from ..._util.tasks import ScopeClosedError, TaskScope
from ..._util.timers import BackgroundTask
from ..ask import PeerSender
from ..session import SessionInfo
from .attempts import AttemptOutcome, AttemptRunner, TransferAttempt
from .downloads.destination import DestinationPlanner
from .downloads.receiver import DownloadReceiver
from .downloads.workflow import Downloads
from .progress import ProgressReporter
from .record import ACTIVE, FINISHED, InvalidTransition, TransferRecord, Waiting
from .service import StaleTransferError, TransferService
from .uploads.rules import UploadRules
from .uploads.sender import UploadSender
from .uploads.workflow import UploadPorts, Uploads
from .workflow import UserLookup, Workflow

__all__ = ['SWEEP_INTERVAL', 'TransferRuntime']

T = TypeVar('T')

SWEEP_INTERVAL: float = 10.0
"""Seconds between the checks for what a trigger missed"""
PAUSABLE: frozenset[TransferState] = frozenset(
    {TransferState.QUEUED, TransferState.CONNECTING, TransferState.TRANSFERRING}
)


class TransferRuntime:
    """Builds the downloads and the uploads and runs them together. What happens
    to a transfer is decided by the workflow of its direction
    """

    def __init__(
        self,
        service: TransferService,
        storage: DownloadStorage,
        planner: DestinationPlanner,
        config: ConfigView[TransferConfig],
        users: UserLookup,
        peers: PeerSender,
        requests: RequestRegistry,
        uploads: UploadPorts,
        progress: ProgressReporter,
        scope: TaskScope,
        clock: Clock,
        *,
        rng: random.Random | None = None,
        max_requests: int | None = None,
    ) -> None:
        self.service = service
        self.users = users
        self.scope = scope
        self.clock = clock
        self.config = config
        self.rng = rng if rng is not None else random.Random()

        self._progress = progress
        rules = UploadRules(uploads.shares, uploads.policy, users.describe)

        self._waiting: dict[int, set[asyncio.Future[Any]]] = {}
        self._removing: Counter[int] = Counter()
        self._operations: set[asyncio.Future[Any]] = set()

        self.stopped: bool = False
        self.online: bool = False

        self._sweep: BackgroundTask = BackgroundTask(
            scope, SWEEP_INTERVAL, self._reconcile, name='transfers/sweep', preempt_wait=True
        )

        self.downloads = Downloads(self, storage, planner, peers, requests, max_requests)
        self.uploads = Uploads(self, uploads, rules, peers, self.downloads.reached)

        receiver = DownloadReceiver(service, storage, self.downloads, clock)
        sender = UploadSender(service, rules, peers, uploads.connector, requests, clock)
        self.attempts = AttemptRunner(service, self, scope, receive=receiver.receive, send=sender.send)

    def workflow(self, record: TransferRecord) -> Workflow:
        return self.downloads if record.direction is TransferDirection.DOWNLOAD else self.uploads

    def in_flight(self) -> int:
        timers = sum(isinstance(r.phase, Waiting) and r.phase.timer is not None for r in self.service)
        return len(self.downloads.requester) + timers

    def session_started(self, info: SessionInfo) -> None:
        if self.stopped:
            return

        self.online = True
        self._sweep.start()

        self.downloads.connected()
        self.uploads.connected()

    def session_ended(self) -> None:
        self.online = False
        self._sweep.cancel()

        self.downloads.disconnected()
        self.uploads.disconnected()

    def user_status_changed(self, username: str, status: UserStatus | None, previous: UserStatus | None) -> None:
        if not self.stopped:
            self.downloads.status_changed(username, status, previous)
            self.uploads.status_changed(username, status, previous)

    async def _reconcile(self) -> None:
        self.downloads.reconcile()
        self.uploads.reconcile()

    async def start(self) -> None:
        """Settle what a crash left half way, before anything is scheduled.
        The stored transfers are loaded
        """
        self.stopped = False
        await self.downloads.finisher.recover()
        await self.downloads.finisher.cleanup()
        for record in self.service:
            self.uploads.sync(record)

        self._progress.start()

    async def stop(self) -> None:
        """Stop the tries that run and queue their transfers again, with what
        was received kept, and tell whoever waits that the client is going

        No new work starts: no offer is taken, no request sent, no delay
        waited for. The operations that were admitted are finished, their
        completions, commits and discards included, before anything that they
        use is closed
        """
        self.stopped = True
        self.attempts.close()
        self.session_ended()

        self._progress.stop()
        self._wake_all(ClientStoppedError("the client is stopping"))

        # What the application asked for and is not done is finished first:
        # it uses the storage and the database, which are closed after this
        await self._quiesce()

        for record in tuple(self.service):
            if record.state not in ACTIVE:
                continue

            # A finalisation that is under way is waited for, not cut in half
            async with self.service.lock(record):
                if record.removed or record.state not in ACTIVE:
                    continue

                self.workflow(record).move(record, TransferState.QUEUED)
                await self.attempts.stop(record)

        await self._quiesce()

    async def _quiesce(self) -> None:
        while self._operations:
            await asyncio.wait(tuple(self._operations))

    def require_running(self) -> None:
        if self.stopped:
            raise ClientStoppedError("the transfers are stopped")

    async def run_operation(self, name: str, operation: Coroutine[Any, Any, T]) -> T:
        """Run what the application asked for as a task of the scope

        The operation is the scope's, not the caller's: a caller that is
        cancelled does not leave it half done, and :meth:`stop` and the close
        of the storage and the database wait for it. It is admitted before
        anything is awaited, and not at all once the transfers are stopped

        :raise ClientStoppedError: the transfers are stopped, or stop before
            the operation ends
        """
        if self.stopped:
            operation.close()
            raise ClientStoppedError("the transfers are stopped")

        async def run() -> tuple[T | None, Exception | None]:
            # What the operation raises is for the caller, not a failure of the scope
            try:
                return await operation, None

            except Exception as exc:
                return None, exc

        try:
            task = self.scope.spawn(run(), name=f'transfers/{name}', owning=True)

        except ScopeClosedError as exc:
            operation.close()
            raise ClientStoppedError("the client is stopping") from exc

        self.track(task)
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

    def track(self, result: asyncio.Future[Any]) -> None:
        self._operations.add(result)
        result.add_done_callback(self._operations.discard)

    async def pause(self, record: TransferRecord) -> None:
        """Stop a transfer and keep what was received

        :raise InvalidTransition: the transfer is over
        """
        await self.run_operation('pause', self._pause(record))

    async def _pause(self, record: TransferRecord) -> None:
        async with self.service.lock(record):
            if record.state is TransferState.PAUSED:
                return

            if record.state not in PAUSABLE:
                raise InvalidTransition(record, TransferState.PAUSED)

            self.workflow(record).move(record, TransferState.PAUSED)
            await self.attempts.stop(record)
            if record.direction is TransferDirection.UPLOAD:
                self.uploads.tell_cancelled(record)

    async def abort(self, record: TransferRecord) -> None:
        """Stop a transfer for good and delete what was received. Aborting a
        transfer that is aborted does nothing

        :raise InvalidTransition: the transfer is complete, its file is the
            user's
        """
        await self.run_operation('abort', self._abort(record))

    async def _abort(self, record: TransferRecord) -> None:
        async with self.service.lock(record):
            await self._abort_locked(record)

    async def _abort_locked(self, record: TransferRecord) -> None:
        previous = record.state
        first = previous is not TransferState.ABORTED
        if first:
            self.workflow(record).move(record, TransferState.ABORTED)

        await self.attempts.stop(record)
        if record.direction is TransferDirection.DOWNLOAD:
            await self.downloads.finisher.discard_locked(record, force=first)

        elif previous in PAUSABLE:
            self.uploads.tell_cancelled(record)

    async def remove(self, record: TransferRecord) -> None:
        """Forget a transfer. One that is not over is aborted first, a
        finished file is kept
        """
        await self.run_operation('remove', self._remove(record))

    async def _remove(self, record: TransferRecord) -> None:
        # The abort on the way is not what a waiter is told about, the removal is
        self._removing[record.id] += 1
        try:
            async with self.service.lock(record):
                if record.state is not TransferState.COMPLETE:
                    # The transfer is not forgotten before its data is gone
                    await self._abort_locked(record)

                self.service.remove(record)
                self._removed(record)

        finally:
            self._removing[record.id] -= 1
            if not self._removing[record.id]:
                del self._removing[record.id]
                # The removal failed: the transfer is what it is now
                if not record.removed and record.state in FINISHED:
                    self._settle(record)

    def is_removing(self, record: TransferRecord) -> bool:
        """Whether an abort of the transfer is the first step of its removal"""
        return record.id in self._removing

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
            return self.service.snapshot(record)

        future = asyncio.get_running_loop().create_future()
        waiting = self._waiting.setdefault(record.id, set())
        waiting.add(future)
        try:
            return cast(TransferSnapshot, await future)

        finally:
            waiting.discard(future)
            if not waiting:
                self._waiting.pop(record.id, None)

    def stats(self) -> TransferStats:
        """What all transfers do together"""
        speeds = {TransferDirection.DOWNLOAD: 0.0, TransferDirection.UPLOAD: 0.0}
        for record in self.attempts.transfers():
            speeds[record.direction] += record.activity.speed

        slots = self.config().upload_slots
        return TransferStats(
            download_speed=speeds[TransferDirection.DOWNLOAD],
            upload_speed=speeds[TransferDirection.UPLOAD],
            average_upload_speed=self.uploads.average_speed(),
            upload_slots=slots,
            free_upload_slots=max(slots - self.attempts.uploads, 0),
            queued_uploads=len(self.uploads.queue),
        )

    def attempt_transferring(self, attempt: TransferAttempt) -> None:
        record = attempt.transfer
        if record.attempt is not attempt or record.state is not TransferState.CONNECTING:
            raise StaleTransferError(f"attempt of transfer {record.id} is over")

        self.workflow(record).move(record, TransferState.TRANSFERRING, step=AttemptStep.TRANSFERRING)

    def attempt_finished(self, attempt: TransferAttempt, outcome: AttemptOutcome) -> None:
        """An attempt released everything it held: deliver how it ended

        The outcome is delivered by a task of the scope of its own, which
        takes the lock of the transfer. An operation that holds the lock and
        waits for the attempt to be over does not wait for its outcome
        """
        try:
            task = self.scope.spawn(
                self._attempt_ended(attempt, outcome), name=f'transfers/outcome/{attempt.transfer.id}', owning=True
            )

        except ScopeClosedError:
            return  # stop() queues the active transfers again

        self.track(task)

    async def _attempt_ended(self, attempt: TransferAttempt, outcome: AttemptOutcome) -> None:
        record = attempt.transfer
        try:
            if attempt.is_upload and record.lock.locked():
                # This user waits for the outcome, others can use the slot
                self.uploads.fill_slots()

            async with self.service.lock(record):
                if not record.removed and record.attempt is attempt:
                    self.workflow(record).apply_outcome(attempt, outcome)

        finally:
            if attempt.is_upload:
                self.uploads.released(attempt)

    def publish(self, record: TransferRecord, previous: TransferState | None) -> None:
        """Tell that a transfer changed, before whoever waits for it is woken"""
        try:
            self._progress.moved(record)

        finally:
            if previous is not None:
                self.service.announce(record, previous)

        if record.state in FINISHED and not self.is_removing(record):
            self._settle(record)

    def _removed(self, record: TransferRecord) -> None:
        self.attempts.cancel(record)
        if record.direction is TransferDirection.DOWNLOAD:
            self.downloads.forget(record)

        else:
            self.uploads.cancel_timer(record.phase)
            self.uploads.queue.forget(record)

        self._progress.forget(record)
        self._wake(record.id, StaleTransferError(f"transfer {record.id} was removed"))

    def _settle(self, record: TransferRecord) -> None:
        """Give the waiters the transfer as it is now, all the same"""
        waiting = self._waiting.get(record.id)
        if waiting is None:
            return

        snapshot = self.service.snapshot(record)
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
