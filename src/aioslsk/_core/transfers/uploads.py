"""The uploads: who gets a file, which one is next, and whether what waits or
is being sent is still allowed
"""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, replace
import enum
import logging

from ..._model.config import Config
from ..._model.enums import (
    AttemptStep,
    QueueWait,
    RejectReason,
    TransferDirection,
    TransferFailure,
    TransferState,
    UserStatus,
)
from ..._model.hooks import Reject, UploadPolicy, UploadRequest
from ..._model.transfers import FailureInfo, RetryInfo
from ..._util.tasks import ScopeClosedError
from ..._util.text import on_one_line
from ..._util.tickets import TicketGenerator
from ...protocol import messages as m
from ..ask import ServerSender, send_if_connected
from ..shares.source import NotSharedError
from .attempts import REASON_READ_ERROR, AttemptOutcome, OutcomeKind, TransferAttempt
from .notices import RefusalNotices
from .record import ACTIVE, TransferRecord
from .requester import PeerSender
from .retry import GivingUp, decide_failure, sample_jitter
from .service import KEEP, Keep
from .upload_queue import UploadQueue
from .upload_rules import SharedFiles, UploadRules
from .sender import FileConnector
from .workflow import FANOUT_BATCH, Workflow, WorkflowHost

__all__ = ['UploadAnswer', 'UploadPorts', 'Uploads']

logger = logging.getLogger(__name__)

MAX_QUEUED_UPLOADS: int = 1_000
"""Files that one user can have waiting whatever the settings say, each of them
is a row in the database
"""
MAX_ALL_QUEUED_UPLOADS: int = 50_000
"""The same for all users together, whoever they say they are"""
MAX_SPEEDS: int = 50
"""Uploads that the average speed is taken of, the last ones"""
MAX_UINT32: int = 2**32 - 1

# What a user is told when an upload fails for good
FAILURE_REASONS: dict[TransferFailure, str] = {
    TransferFailure.FILE_NOT_SHARED: RejectReason.FILE_NOT_SHARED,
    TransferFailure.LOCAL_IO_ERROR: REASON_READ_ERROR,
}


class UploadAnswer(enum.Enum):
    """What becomes of a request for a file of ours that is not refused"""

    QUEUED = 'queued'
    BUSY = 'busy'
    """It is being offered or sent already, there is nothing to say"""


@dataclass(frozen=True, slots=True)
class UploadPorts:
    """What only the uploads need of the rest of the client"""

    shares: SharedFiles
    policy: UploadPolicy
    connector: FileConnector
    server: ServerSender
    tickets: TicketGenerator


class Uploads(Workflow):
    """Decides what happens to the uploads"""

    def __init__(
        self,
        host: WorkflowHost,
        ports: UploadPorts,
        rules: UploadRules,
        peers: PeerSender,
        reached: Callable[[str], None],
    ) -> None:
        super().__init__(host)
        self._server = ports.server
        self._tickets = ports.tickets

        self._rules = rules
        self._reached = reached

        self.queue = UploadQueue(lambda record: rules.rank(host.service.snapshot(record)), host.clock)
        self._refusals = RefusalNotices(peers, host.scope)
        self._serving: dict[str, TransferAttempt] = {}
        """The upload that each user is busy with, until its outcome is
        applied. The slot can be free before that
        """

        self._asked: set[str] = set()
        """Who asked for a file in this session: they are there, also when the
        server did not tell yet
        """

        self._uploads_held: bool = False
        """Starting an upload went wrong here, the sweep tries again"""
        self._unchecked: bool = False
        """The shares changed: uploads that wait may not be allowed any more"""
        self._checking: asyncio.Task[None] | None = None

        self._speeds: deque[float] = deque(maxlen=MAX_SPEEDS)

    def connected(self) -> None:
        self._fanout.clear()

        for record in self.queue:
            self._enqueue(record)

    def disconnected(self) -> None:
        self._fanout.clear()
        self._asked.clear()

        for record in self.queue:
            self.cancel_timer(record.phase)

    def status_changed(self, username: str, status: UserStatus | None, previous: UserStatus | None) -> None:
        self.queue.invalidate()
        back = previous in (None, UserStatus.OFFLINE) and status is not None and status is not UserStatus.OFFLINE

        for record in self._service.unfinished(username):
            if record.direction is TransferDirection.UPLOAD and record.state is TransferState.QUEUED:
                self._enqueue(record, clear_delay=back)

    def _created(self, record: TransferRecord) -> None:
        self.queue.add(record)
        self._schedule(record)
        self.pump()

    def _schedule(self, record: TransferRecord) -> None:
        """Note what a queued upload waits for, and wait for a delay"""
        if self._host.stopped or not self._host.online or record.removed or record.state is not TransferState.QUEUED:
            return

        status = self._users.status(record.username)
        if status is None and record.username not in self._asked:
            return

        self.cancel_timer(record.phase)
        if status is UserStatus.OFFLINE:
            self._waiting_for(record, QueueWait.PEER_ONLINE)
            return

        deadline = record.data.retry.next_attempt_at
        delay = 0.0 if deadline is None else deadline.timestamp() - self._clock.time()
        if delay > 0:
            self._waiting_for(record, QueueWait.RETRY)
            self._delay(record, delay)

        else:
            self._waiting_for(record, QueueWait.SLOT)

    def pump(self) -> None:
        self._start_uploads()

    def reconcile(self) -> None:
        if self._unchecked:
            self._check_uploads()

        held, self._uploads_held = self._uploads_held, False
        started = self._start_uploads()
        if started and not held:
            logger.warning("started %d queued uploads that were not scheduled", started)

    def upload_requested(self, username: str, remote_path: str) -> UploadAnswer | RejectReason:
        """A user asks for a file of ours, for the first time or again

        :return: what becomes of it, or why it is refused
        """
        record = self._service.find(username, remote_path, TransferDirection.UPLOAD)
        if self._host.stopped:
            return UploadAnswer.BUSY

        self._reached(username)

        if record is not None and record.state in ACTIVE:
            # The connection may be gone without us knowing it yet
            attempt = record.attempt
            if attempt is not None:
                attempt.requested_again = True

            return UploadAnswer.BUSY

        if record is not None and record.state in (TransferState.PAUSED, TransferState.ABORTED):
            return RejectReason.CANCELLED

        request = self._rules.judge(username, remote_path)
        if isinstance(request, Reject):
            if record is not None and record.state is TransferState.QUEUED:
                self._fail_refused(record, request.reason)

            return request.reason

        self._asked.add(username)
        if record is not None and record.state is TransferState.QUEUED:
            self._user_is_there(username)
            return UploadAnswer.QUEUED

        if self.queue.pending(username, remote_path) is not None:
            return UploadAnswer.QUEUED

        refusal = self._over_limit(username, request.size)
        if refusal is not None:
            return refusal

        if record is None:
            self._create_upload(request)

        else:
            self._service.set_upload(record, request.local_path, request.size)
            self.move(record, TransferState.QUEUED, retry=RetryInfo(attempts=0))
            self._start_uploads()

        return UploadAnswer.QUEUED

    def _user_is_there(self, username: str) -> None:
        """The user asks for a file that waits: there is no reason to wait for
        a delay after a failure
        """
        first = self.queue.first(username)
        if first is not None and first.data.retry.next_attempt_at is not None:
            self._service.set_retry(first, replace(first.data.retry, next_attempt_at=None))
            self._schedule(first)

        self._start_uploads()

    def _over_limit(self, username: str, size: int) -> RejectReason | None:
        """Whether one more file is too much for a user"""
        config = self._config()
        files, waiting = self.queue.usage(username)
        limit = config.max_queued_files_per_user
        most = MAX_QUEUED_UPLOADS if limit is None else min(limit, MAX_QUEUED_UPLOADS)
        if files >= most:
            return RejectReason.TOO_MANY_FILES

        if self.queue.occupied >= MAX_ALL_QUEUED_UPLOADS:
            logger.warning("upload queue is full, refusing upload to %s", username)
            return RejectReason.TOO_MANY_FILES

        limit = config.max_queued_bytes_per_user
        if limit is not None and waiting + size > limit:
            return RejectReason.TOO_MANY_MEGABYTES

        return None

    def _create_upload(self, request: UploadRequest) -> None:
        self.queue.reserve(request)
        try:
            result = self._service.begin_upload(
                request.username, request.remote_path, request.local_path, request.size, created=self._created
            )

        except ScopeClosedError:
            self.queue.release(request)
            return

        except BaseException:
            self.queue.release(request)
            raise

        self._host.track(result)

        def finished(done: asyncio.Future[TransferRecord]) -> None:
            self.queue.release(request)
            if done.cancelled():
                return

            error = done.exception()
            if error is not None and not isinstance(error, ScopeClosedError):
                path = on_one_line(request.remote_path)
                logger.error("failed to queue upload of %s to %s", path, request.username, exc_info=error)
                self._refusals.tell(request.username, request.remote_path, RejectReason.CANCELLED)

        result.add_done_callback(finished)

    def place_of_upload(self, username: str, remote_path: str) -> int | None:
        """The place in our queue of a file that a user waits for, 1 is next.
        ``None`` when it does not wait
        """
        record = self._service.find(username, remote_path, TransferDirection.UPLOAD)
        return None if record is None else self.queue.place(record)

    # The uploads that wait

    def sync(self, record: TransferRecord) -> None:
        """Keep the queue of the uploads in line with the state of one"""
        if record.direction is not TransferDirection.UPLOAD:
            return

        if record.state is TransferState.QUEUED:
            self.queue.add(record)

        elif record.state in ACTIVE:
            self.queue.take(record)

        else:
            self.queue.forget(record)

    def _can_upload(self, record: TransferRecord) -> bool:
        """Whether an upload whose turn it is can start. A user gets one file
        at a time, and waits as a whole after a failure: it is the user who
        could not be reached
        """
        if record.username in self._serving or self.attempts.is_uploading(record.username):
            return False

        deadline = record.data.retry.next_attempt_at
        if deadline is not None and deadline.timestamp() > self._clock.time():
            return False

        status = self._users.status(record.username)
        return status is not UserStatus.OFFLINE and (status is not None or record.username in self._asked)

    def _start_uploads(self) -> int:
        """Give the free slots to the uploads whose turn it is

        :return: how many were started
        """
        started = 0
        while (
            self._host.online
            and not self._host.stopped
            and not self._uploads_held
            and self.attempts.uploads < self._config().upload_slots
        ):
            record = self.queue.select(self._can_upload)
            if record is None:
                break

            if not self._start_upload(record):
                # Not again at once: it would go wrong again
                self._uploads_held = True
                break

            started += 1

        return started

    def _start_upload(self, record: TransferRecord) -> bool:
        """Take a slot for an upload and start it, in one step like an offer
        that is taken
        """
        attempt = self.attempts.reserve(record, self._tickets.next(), record.data.size or 0)
        if attempt is None:
            return False

        self._serving[record.username] = attempt
        if self._launch(attempt) is None:
            return True

        del self._serving[record.username]
        return False

    def _fail_refused(self, record: TransferRecord, reason: RejectReason, *, shared: bool = True) -> None:
        """An upload is not allowed any more

        :param shared: ``False`` when the disk says that the file is not
        """
        failure = (
            TransferFailure.BLOCKED
            if shared and self._rules.has_access(record.username, record.remote_path)
            else TransferFailure.FILE_NOT_SHARED
        )
        # The user is told that the file is not shared, the application is not
        message = f"refused : {reason.value}"
        if failure is TransferFailure.BLOCKED and self._rules.is_blocked(record.username):
            message = "the user is blocked"

        self.move(record, TransferState.FAILED, FailureInfo(failure, None, message))

    def cancelled(self, record: TransferRecord) -> None:
        self._tell_refused(record, RejectReason.CANCELLED)

    def _tell_refused(self, record: TransferRecord, reason: RejectReason | str) -> None:
        if self._host.online and self._users.status(record.username) is not UserStatus.OFFLINE:
            self._refusals.tell(record.username, record.remote_path, reason)

    def shares_changed(self) -> None:
        """What is shared or who may see it can be different: the next sweep
        looks at the uploads. An upload that starts looks itself
        """
        self._rules_changed()

    def config_changed(self, old: Config, new: Config) -> None:
        self.queue.invalidate()
        if old.users != new.users or old.shares != new.shares:
            self._check_uploads()

        if old.transfers.upload_slots != new.transfers.upload_slots:
            self._start_uploads()

    def _rules_changed(self) -> None:
        """What the checks that are running find is about the rules of before.
        That is noted at once and not by the sweep, which can be late
        """
        self._unchecked = True
        for record in self.attempts.transfers():
            attempt = self.attempts.get(record)
            if attempt is not None:
                attempt.unchecked = True

    def _check_uploads(self) -> None:
        self._rules_changed()
        if self._host.stopped or (self._checking is not None and not self._checking.done()):
            return

        try:
            self._checking = self._scope.spawn(self._check_waiting(), name='transfers/check-uploads')

        except ScopeClosedError:
            pass

    async def _check_waiting(self) -> None:
        """Refuse the uploads that are not allowed any more, also the ones that
        are being sent
        """
        while self._unchecked:
            self._unchecked = False
            for record in tuple(self.attempts.transfers()):
                if record.direction is TransferDirection.UPLOAD:
                    await self._check_running(record)
                    self._check_file(record)

            for number, record in enumerate(self.queue, start=1):
                if number % FANOUT_BATCH == 0:
                    await self._clock.sleep(0)

                if self._host.stopped:
                    return

                if record.removed or record.state is not TransferState.QUEUED:
                    continue

                request = self._rules.judge(record.username, record.remote_path)
                if isinstance(request, Reject):
                    self._fail_refused(record, request.reason)
                    self._tell_refused(record, request.reason)

    async def _check_running(self, record: TransferRecord) -> None:
        async with self._service.lock(record):
            if self._host.stopped or record.removed or record.state not in ACTIVE:
                return

            request = self._rules.judge(record.username, record.remote_path)
            if isinstance(request, Reject):
                await self._refuse_running(record, request.reason)

    def _check_file(self, record: TransferRecord) -> None:
        """Look on the disk whether the file of an upload may still be sent"""
        attempt = self.attempts.get(record)
        if attempt is None or attempt.source is None:
            # It looks itself before it sends anything
            return

        attempt.unchecked = True
        if attempt.checking:
            return

        try:
            # By itself, a disk that does not answer holds up no other
            self._scope.spawn(self._check_attempt(attempt), name=f'transfers/check-file/{record.id}')
            attempt.checking = True

        except ScopeClosedError:
            pass

    async def _check_attempt(self, attempt: TransferAttempt) -> None:
        """End an upload when its file cannot be opened with the rules of now:
        only the disk tells where a link leads to

        What is found for rules that changed meanwhile says nothing, then it is
        looked at again
        """
        record = attempt.transfer
        assert attempt.source is not None
        try:
            while attempt.unchecked and attempt.outcome is None:
                attempt.unchecked = False
                shared = same = True
                try:
                    same = await self._rules.check(record.username, record.remote_path, attempt.source)

                except (NotSharedError, FileNotFoundError):
                    shared = False

                except OSError as exc:
                    logger.warning("%s : failed to verify the file", record, exc_info=exc)

                if shared and same:
                    continue

                async with self._service.lock(record):
                    if not self._counts_for(attempt):
                        continue

                    if shared:
                        # Another file is there. This one may not be shared any
                        # more, and the next try sends the other one
                        logger.info("%s : file was replaced, interrupting transfer", record)
                        self.attempts.drop_connection(record)

                    else:
                        await self._refuse_running(record, RejectReason.FILE_NOT_SHARED, shared=False)

        finally:
            attempt.checking = False

    def _counts_for(self, attempt: TransferAttempt) -> bool:
        """Whether what a check found still says something: the attempt is the
        one that runs, and the rules did not change since
        """
        record = attempt.transfer
        return (
            not attempt.unchecked
            and not self._host.stopped
            and not record.removed
            and record.state in ACTIVE
            and attempt.outcome is None
            and self.attempts.get(record) is attempt
        )

    async def _refuse_running(self, record: TransferRecord, reason: RejectReason, *, shared: bool = True) -> None:
        self._fail_refused(record, reason, shared=shared)
        self._tell_refused(record, reason)
        self.attempts.drop_connection(record)
        await self.attempts.stop(record)

    def average_speed(self) -> float:
        if self._speeds:
            return sum(self._speeds) / len(self._speeds)

        # Nothing was sent since the start: the server knows of the past
        username = self._users.username
        stats = None if username is None else self._users.describe(username).stats
        return 0.0 if stats is None else float(stats.avg_speed)

    def _report_speed(self, speed: float) -> None:
        """The server keeps the average that others see of us"""
        if speed <= 0:
            return  # nothing had to be sent, the user had it all

        self._speeds.append(speed)
        send_if_connected(self._server, m.SendUploadSpeed.Request(min(int(speed), MAX_UINT32)), what="upload speed")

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

        self.cancel_timer(old)
        self.sync(record)

        try:
            if to is TransferState.QUEUED:
                self._schedule(record)

        finally:
            self._host.publish(record, previous)

    def released(self, attempt: TransferAttempt) -> None:
        username = attempt.transfer.username
        if self._serving.get(username) is attempt:
            del self._serving[username]

        self.pump()

    def apply_result(self, attempt: TransferAttempt, outcome: AttemptOutcome) -> None:
        record = attempt.transfer
        if outcome.refusal is not None:
            self._fail_refused(record, outcome.refusal)
            self._tell_refused(record, outcome.refusal)

        elif outcome.kind is OutcomeKind.COMPLETED:
            self.move(record, TransferState.COMPLETE, retry=RetryInfo(attempts=0))
            self._report_speed(attempt.speed)

        elif outcome.kind is OutcomeKind.FAILED and outcome.failure is not None:
            decision = decide_failure(
                self._retry(),
                record.data.retry,
                outcome.failure,
                outcome.message,
                remote_reason=outcome.remote_reason,
                progressed=outcome.progressed,
                now=self._clock.time(),
                jitter=sample_jitter(self._rng),
            )

            if isinstance(decision, GivingUp):
                self.move(record, TransferState.FAILED, decision.failure, retry=decision.retry)

                reason = FAILURE_REASONS.get(outcome.failure)
                if reason is not None and not outcome.told and outcome.remote_reason is None:
                    self._tell_refused(record, reason)

            else:
                retry = decision.retry
                if attempt.requested_again:
                    retry = replace(retry, next_attempt_at=None)

                self.move(record, TransferState.QUEUED, retry=retry)
