"""The downloads: when a peer is asked for a file, and what its offers and
refusals and the end of a try lead to
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
import logging
from pathlib import Path

from ..._model.enums import (
    AttemptStep,
    QueueLocation,
    QueueWait,
    TransferDirection,
    TransferFailure,
    TransferState,
    UserStatus,
)
from ..._model.storage import DownloadStorage, RecoveryKind
from ..._model.transfers import FailureInfo, QueueInfo, RetryInfo
from ..._transport.connection import MessageConnection
from ..._transport.requests import RequestRegistry
from ..._util.clock import epoch_to_datetime
from ...protocol import messages as m
from ..ask import send_if_connected
from .attempts import REASON_CANCELLED, REASON_COMPLETE, REASON_QUEUED, AttemptOutcome, OutcomeKind, TransferAttempt
from .destination import DestinationPlanner
from .finisher import StorageFinisher
from .peer_waits import PeerWaits
from .record import ACTIVE, FINISHED, InvalidTransition, Phase, Requested, TransferRecord, Waiting
from .requester import PeerSender, QueueRequester
from .retry import RETRIED, GivingUp, backoff_delay, decide_failure, failure_for_reason, is_temporary, sample_jitter
from .schedule import Next, Schedule, SchedulingFacts, decide
from .service import KEEP, Keep, StaleTransferError
from .workflow import Workflow, WorkflowHost

__all__ = ['STATUS_TIMEOUT', 'Downloads']

logger = logging.getLogger(__name__)

STATUS_TIMEOUT: float = 30.0
"""Seconds to wait for the status of a user before a download is asked for
without it
"""
RESUMABLE: frozenset[TransferState] = frozenset({TransferState.PAUSED, TransferState.FAILED})
"""Where a resume continues from, a finished or aborted transfer starts over"""

# What a peer is told when it is ready to send a file in a state of ours
REFUSALS: dict[TransferState, str] = {
    TransferState.PAUSED: REASON_CANCELLED,
    TransferState.ABORTED: REASON_CANCELLED,
    TransferState.FAILED: REASON_CANCELLED,
    TransferState.COMPLETE: REASON_COMPLETE,
}


class Downloads(Workflow):
    """Decides what happens to the downloads"""

    def __init__(
        self,
        host: WorkflowHost,
        storage: DownloadStorage,
        planner: DestinationPlanner,
        peers: PeerSender,
        requests: RequestRegistry,
        max_requests: int | None,
    ) -> None:
        super().__init__(host)
        self.finisher = StorageFinisher(
            self._service, storage, planner, self._config.select(lambda c: c.download), self
        )

        self.queue = QueueRequester(peers, requests, self._scope, max_requests=max_requests)
        self._waits = PeerWaits(self._clock)

        self._on_finished: Callable[[Path], None] = lambda path: None
        self._unknown: dict[str, float] = {}
        """Since when the status is waited for of a user whose files we want.
        When it does not come, asking for a file tells whether they are there
        """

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
        self._host.require_running()
        return await self._host.owned(
            'download',
            self._service.add_download(
                username,
                remote_path,
                directory_override=directory_override,
                filename_override=filename_override,
                layout_dir=layout_dir,
                paused=paused,
                created=self._schedule,
            ),
        )

    async def resume(self, record: TransferRecord) -> None:
        """Continue a paused or failed transfer from what was received

        :raise InvalidTransition: the transfer is complete or aborted, which
            start over, or it is an upload, which the user has to ask for
        """
        await self._host.owned('resume', self._resume(record))

    async def _resume(self, record: TransferRecord) -> None:
        if record.direction is not TransferDirection.DOWNLOAD:
            raise InvalidTransition(record, TransferState.QUEUED, "only a download resumes")

        async with self._service.lock(record):
            if record.state in ACTIVE or record.state is TransferState.QUEUED:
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

            self.move(record, TransferState.QUEUED)

    async def restart(self, record: TransferRecord) -> None:
        """Download a file again from its start. What an unfinished download
        received is deleted, a finished file is left where it is

        :raise InvalidTransition: the transfer is not over, or it is an upload
        :raise OSError: what was received cannot be deleted
        """
        await self._host.owned('restart', self._restart(record))

    async def _restart(self, record: TransferRecord) -> None:
        if record.direction is not TransferDirection.DOWNLOAD:
            raise InvalidTransition(record, TransferState.QUEUED, "only a download starts over")

        async with self._service.lock(record):
            if record.state not in FINISHED:
                raise InvalidTransition(record, TransferState.QUEUED, "only a transfer that is over starts over")

            # The end of the last try can still be on its way out
            await self.attempts.stop(record)
            if record.state is not TransferState.COMPLETE:
                await self.finisher.discard_locked(record, force=record.state is TransferState.FAILED)

            self.move(record, TransferState.QUEUED, start_over=True)

    async def set_destination(self, record: TransferRecord, directory: str | None, filename: str | None) -> None:
        """Change where the file of a download goes, ``None`` leaves that part
        as it is

        :raise InvalidTransition: the download is complete, or it is an upload
        :raise OSError: a finalisation that failed cannot be taken back
        """
        await self._host.owned('set-destination', self._set_destination(record, directory, filename))

    async def _set_destination(self, record: TransferRecord, directory: str | None, filename: str | None) -> None:
        if record.direction is not TransferDirection.DOWNLOAD:
            raise InvalidTransition(record, record.state, "only a download has a destination")

        # A finalisation that is under way is waited for: the file is in its
        # place afterwards
        async with self._service.lock(record):
            if record.state is not TransferState.COMPLETE and (
                directory in (None, record.data.directory_override)
                and filename in (None, record.data.filename_override)
            ):
                return  # it goes there already, a finalisation can go on

            if record.state is TransferState.COMPLETE or not await self.finisher.give_up_place_locked(record):
                raise InvalidTransition(record, record.state, "its file is in its place")

            self._service.set_destination(record, directory, filename)

    async def request_place_in_queue(self, record: TransferRecord) -> int:
        """Ask the peer for the place of the download in its queue

        :raise InvalidTransition: the transfer is not waiting in a queue
        :raise PeerError: the peer could not be reached
        :raise TimeoutError: the peer did not answer in time
        """
        self._host.require_running()
        if record.direction is not TransferDirection.DOWNLOAD or record.state is not TransferState.QUEUED:
            raise InvalidTransition(record, TransferState.QUEUED, "the transfer is not waiting in a queue")

        # The handler of the reply updates the record, a newer position that
        # came in the meantime must not be overwritten by this one
        self._service.accept_positions(record, accept=True)
        place = await self.queue.request_place_in_queue(record)
        self._host.require_running()
        return place

    def peer_offered(
        self, record: TransferRecord, ticket: int, size: int | None, connection: MessageConnection
    ) -> None:
        """The peer is ready to send the file of a download

        The offer is taken or refused at once, nothing is awaited in between:
        the attempt and the ticket of the peer are reserved together, and only
        then the transfer goes to ``CONNECTING``. When that fails the
        reservation is given back and the peer is told. A reservation lasts as
        long as the attempt does, which includes the finalisation of the file
        """
        self.reached(record.username)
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

        if record.step is AttemptStep.TRANSFERRING:
            self.refuse(connection, ticket, REASON_QUEUED)

        else:
            logger.debug("%s : ignored transfer request : attempt in progress", record)

    def _admit(self, record: TransferRecord, ticket: int, size: int | None, connection: MessageConnection) -> None:
        if self._host.stopped:
            # The peer keeps the file queued for us and offers it again
            self.refuse(connection, ticket, REASON_QUEUED)
            return

        if size is None:
            logger.debug("%s : refused transfer request : no file size", record)
            self.refuse(connection, ticket, REASON_CANCELLED)
            return

        attempt = self.attempts.reserve(record, ticket, size, connection)
        if attempt is None:
            logger.debug("%s : ignored transfer request : ticket %d is in use", record, ticket)
            return

        reason = self._launch(attempt)
        if reason is not None:
            self.refuse(connection, ticket, reason)

    def refuse(self, connection: MessageConnection, ticket: int, reason: str) -> None:
        """Tell the peer that its offer is not taken"""
        send_if_connected(
            connection,
            m.PeerTransferReply.Request(ticket=ticket, allowed=False, reason=reason),
            what=f"refusal of ticket {ticket}",
        )

    def queue_failed(self, record: TransferRecord, reason: str) -> None:
        """The peer could not queue the file or stopped sending it, with
        ``reason``. During a try it is kept until the try is over
        """
        self.reached(record.username)
        if record.state in ACTIVE:
            attempt = record.attempt
            if attempt is not None:
                attempt.peer_refusal = reason

        elif record.state is TransferState.QUEUED:
            self._refused(record, reason)

    def _refused(self, record: TransferRecord, reason: str, *, progressed: bool = False) -> None:
        """The peer does not send the file, now or at all"""
        if is_temporary(reason):
            self._refused_for_now(record, reason, progressed)
            return

        self._failed(record, failure_for_reason(reason), f"the peer refused : {reason}", remote_reason=reason)

    def _refused_for_now(self, record: TransferRecord, reason: str, progressed: bool) -> None:
        """The file is asked for again later. This is not a failure: it says
        nothing about whether the peer or the file is there
        """
        logger.debug("%s : refused for now : %s", record, reason)
        self._retire(record)

        # Not in the queue of the peer, a place that still comes is not one
        self._service.accept_positions(record, accept=False)

        self._waits.refused(record, reason)
        if record.state not in ACTIVE:
            self._schedule(record)
            return

        try:
            self.move(record, TransferState.QUEUED, retry=RetryInfo(attempts=0) if progressed else KEEP)

        except StaleTransferError:
            logger.debug("%s : transfer was removed", record)

    def upload_failed(self, record: TransferRecord) -> None:
        """The peer says its upload failed. The peer does not have the file
        queued for us any more

        Without a request this is about a try that is over, whose end was
        counted already
        """
        if record.state is TransferState.QUEUED and self._requested(record):
            self._failed(record, TransferFailure.INTERRUPTED, "the peer says that its upload failed")

    def place_in_queue(self, record: TransferRecord, place: int) -> None:
        """The peer told us the place of the transfer in its queue

        A reply that was on its way when the session ended, the peer went away
        or the request failed is not a place any more: the peer dropped it.
        The protocol has no id on the reply, so this is all that can be told
        """
        if record.state is TransferState.QUEUED and not record.activity.ignore_positions:
            queue = record.queue or QueueInfo(QueueLocation.LOCAL)
            # Whoever knows the place has the file in the queue
            where = QueueLocation.REMOTE if queue.waiting_for is None else queue.where
            self._service.set_queue(record, replace(queue, where=where, position=place))

    # What the attempts say
    async def complete_existing(self, attempt: TransferAttempt) -> bool:
        """Complete a download with the file that is there already, when the
        settings ask for that and there is one of the announced size

        :raise StaleTransferError: the attempt is not the one of the transfer
            any more
        :raise OSError: the completion could not be stored
        """
        if not self._config().download.skip_existing:
            return False

        record = attempt.transfer
        async with self._service.lock(record):
            if record.attempt is not attempt or record.state is not TransferState.CONNECTING:
                raise StaleTransferError(f"attempt of transfer {record.id} is over")

            return await self.finisher.adopt_existing_locked(record, attempt.size)

    async def finalise(self, record: TransferRecord) -> None:
        """Put the file of a download in its place and complete the transfer,
        or do nothing when the transfer was aborted or paused first. The lock
        is held until the storage is done, not only until the commit

        :raise OSError: the file cannot be put in its place
        """
        async with self._service.lock(record):
            await self.finisher.complete_locked(record)

    # What the finisher asks for, under the lock

    async def commit_locked(
        self, record: TransferRecord, local_path: Path | None, version: object, *, recovering: bool
    ) -> None:
        """The file is in its place: the transfer is complete. The row is
        committed first, only then the transfer is ``COMPLETE`` for the
        others

        :raise StoreError: the row could not be committed
        """
        old = record.phase
        await self._service.complete_download(record, local_path, version, recovering=recovering)
        self._changed(record, old, None)
        if local_path is not None:
            self._on_finished(local_path)

    def set_finished_listener(self, listener: Callable[[Path], None]) -> None:
        """Set what is told where the file of a finished download is"""
        self._on_finished = listener

    def fail_locked(self, record: TransferRecord, failure: FailureInfo) -> None:
        """What a recovery found cannot be finished: the transfer fails"""
        if record.state is not TransferState.FAILED:
            self.move(record, TransferState.FAILED, failure)

    def apply_result(self, attempt: TransferAttempt, outcome: AttemptOutcome) -> None:
        record = attempt.transfer
        if attempt.peer_refusal is not None and outcome.failure in RETRIED:
            self._refused(record, attempt.peer_refusal, progressed=outcome.progressed)

        elif outcome.kind is OutcomeKind.FAILED and outcome.failure is not None:
            self._failed(
                record,
                outcome.failure,
                outcome.message,
                remote_reason=outcome.remote_reason,
                progressed=outcome.progressed,
            )

    def _requested(self, record: TransferRecord) -> bool:
        return isinstance(record.phase, Requested)

    def _cancel(self, phase: Phase) -> None:
        if isinstance(phase, Requested):
            self.queue.cancel(phase)

        else:
            self.cancel_timer(phase)

    def _retire(self, record: TransferRecord) -> None:
        phase = record.phase
        self._service.set_waiting(record)
        self._cancel(phase)

    def forget(self, record: TransferRecord) -> None:
        self._cancel(record.phase)
        self._waits.forget(record)

    def move(
        self,
        record: TransferRecord,
        to: TransferState,
        failure: FailureInfo | None = None,
        *,
        step: AttemptStep | Keep | None = KEEP,
        attempt: TransferAttempt | None = None,
        retry: RetryInfo | Keep = KEEP,
        start_over: bool = False,
    ) -> None:
        old = record.phase
        previous = self._service.move(
            record, to, failure, step=step, attempt=attempt, retry=retry, start_over=start_over, publish=False
        )
        self._changed(record, old, previous)

    def _changed(self, record: TransferRecord, old: Phase, previous: TransferState | None) -> None:
        self._cancel(old)

        if record.state is TransferState.COMPLETE:
            self._waits.completed(record.username)
            self._ask_refused()

        try:
            if record.state is TransferState.QUEUED:
                self._schedule(record)

            else:
                self._waits.forget(record)

        finally:
            self._host.publish(record, previous)

    def connected(self) -> None:
        self._fanout.clear()
        self._waits.clear()

        for record in self._queued():
            self._enqueue(record)

    def disconnected(self) -> None:
        self._fanout.clear()
        self.queue.cancel_all()
        self._unknown.clear()
        self._waits.clear()

        for record in self._queued():
            self._retire(record)
            self._lose_place(record)

    def status_changed(self, username: str, status: UserStatus | None, previous: UserStatus | None) -> None:
        self._unknown.pop(username, None)

        downloads = [r for r in self._service.unfinished(username) if r.direction is TransferDirection.DOWNLOAD]

        if status is UserStatus.OFFLINE or previous is UserStatus.OFFLINE:
            # A peer drops what it holds for a user who goes away, also for
            # the transfers that are paused: they ask again when they resume
            self._waits.forget_user(username)
            for record in downloads:
                if record.state is TransferState.QUEUED:
                    self._retire(record)

                self._lose_place(record)

        # The failures from before are no reason to wait for a peer that is
        # back, or that is there in a new session
        back = previous in (None, UserStatus.OFFLINE) and status is not None and status is not UserStatus.OFFLINE
        if back:
            self.reached(username)

        for record in downloads:
            if record.state is TransferState.QUEUED:
                self._enqueue(record, clear_delay=back)

    def _queued(self) -> list[TransferRecord]:
        return [
            record
            for record in self._service
            if record.direction is TransferDirection.DOWNLOAD and record.state is TransferState.QUEUED
        ]

    def pump(self) -> None:
        """The peer decides when a download starts, there are no slots"""

    def reached(self, username: str) -> None:
        """There is contact with a user: nothing waits for that any more"""
        for record in self._waits.reached(username):
            self._enqueue(record, clear_delay=True)

    def _ask_refused(self) -> None:
        """Ask again for what users refused for now, when it is time"""
        for username in self._waits.refusing:
            accepted = [
                record
                for record in self._service.unfinished(username)
                if record.direction is TransferDirection.DOWNLOAD
                and (record.state in ACTIVE or self._requested(record))
            ]

            active = any(record.state in ACTIVE for record in accepted)
            for record in self._waits.take_refused(username, accepted=bool(accepted), active=active):
                self._enqueue(record)

    def _lose_place(self, record: TransferRecord) -> None:
        """The peer drops its queue for us when we or it go away, and a file
        when it failed: the place that it told us is not a place any more
        """
        self._service.accept_positions(record, accept=False)
        if record.state is TransferState.QUEUED:
            self._service.set_queue(record, QueueInfo(QueueLocation.LOCAL))

    # Deciding what a queued transfer does

    def _schedule(self, record: TransferRecord) -> None:
        """Ask the peer for a queued download, or note what it waits for"""
        if self._host.stopped or record.removed or record.state is not TransferState.QUEUED:
            return

        refusal = self._waits.refusal(record)
        if refusal is not None:
            self._service.set_queue(
                record, QueueInfo(QueueLocation.LOCAL, waiting_for=QueueWait.TEMPORARILY_REFUSED, remote_reason=refusal)
            )
            return

        decision = self._decide(record)
        if decision.next is Next.NOTHING:
            return

        self._retire(record)
        if decision.next is Next.WAIT_FOR_PEER:
            self._waiting_for(record, QueueWait.PEER_ONLINE)

        elif decision.next is Next.WAIT_FOR_DELAY:
            self._waiting_for(record, QueueWait.RETRY)
            self._delay(record, decision.delay)

        else:
            self._ask(record)

    def _decide(self, record: TransferRecord) -> Schedule:
        """What a queued transfer can do now, without changing anything"""
        status = self._users.status(record.username)
        if status is None and self._is_status_overdue(record.username):
            status = UserStatus.ONLINE

        next_at = record.data.retry.next_attempt_at
        return decide(
            SchedulingFacts(
                session=self._host.online,
                requested=self._requested(record),
                status=status,
                retry_at=None if next_at is None else next_at.timestamp(),
                now=self._clock.time(),
            )
        )

    def _is_status_overdue(self, username: str) -> bool:
        since = self._unknown.get(username)
        return since is not None and self._clock.monotonic() - since >= STATUS_TIMEOUT

    def _ask(self, record: TransferRecord) -> None:
        request = self._service.set_requested(record)
        self._service.accept_positions(record, accept=True)
        self.queue.submit(request, self._request_done)

    def _request_done(self, request: Requested, error: Exception | None) -> None:
        record = request.record
        if record.phase is not request or record.removed:
            return

        if error is not None:
            retry_at = self._waits.unreachable(
                record, lambda failures: backoff_delay(self._retry(), failures, sample_jitter(self._rng))
            )

            self._failed(
                record,
                TransferFailure.CONNECTION_FAILED,
                f"the request could not be sent : {error}",
                retry_at=retry_at,
            )
            return

        # A place that came while the request was being sent is kept
        self._service.set_queue(record, QueueInfo(QueueLocation.REMOTE, position=request.queue.position))
        self.reached(record.username)

    def _failed(
        self,
        record: TransferRecord,
        failure: TransferFailure,
        message: str = '',
        *,
        remote_reason: str | None = None,
        progressed: bool = False,
        retry_at: float | None = None,
    ) -> None:
        """Count a failure: wait and try again, or end the transfer

        :param retry_at: when to try again, for a transfer that waits together
            with the others of the user. Seconds since the epoch
        """
        if record.removed:
            return

        self._retire(record)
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
                self.move(record, TransferState.FAILED, decision.failure, retry=decision.retry)

            elif record.state in ACTIVE:
                retry = decision.retry
                self._service.accept_positions(record, accept=False)
                self.move(record, TransferState.QUEUED, retry=retry)

            else:
                retry = decision.retry
                if retry_at is not None:
                    retry = replace(retry, next_attempt_at=epoch_to_datetime(retry_at))

                self._service.set_retry(record, retry)
                self._lose_place(record)

                self._schedule(record)

        except StaleTransferError:
            logger.debug("%s : transfer was removed", record)

    # The sweep
    def reconcile(self) -> None:
        """What a trigger should have started, and did not: the transfers
        that really wait are left alone, whatever the checks of the memory
        can tell
        """
        for record in self._queued():
            if not isinstance(record.phase, Waiting) or record.phase.timer is not None:
                continue

            if self._waits.refusal(record) is not None:
                continue

            status = self._users.status(record.username)
            if status is None:
                # A user is waited for from the first round that needs the status
                self._unknown.setdefault(record.username, self._clock.monotonic())

            if self._decide(record).next is not Next.ASK:
                continue

            if status is None:
                logger.debug("%s : status of user is unknown, requesting anyway", record)

            else:
                logger.warning("%s : no trigger scheduled for queued transfer, starting it", record)

            self._schedule(record)

        self._ask_refused()
