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

A download waits until its peer offers the file. An upload waits in our own queue
until it is its turn and there is a slot, and then it is us who offer it

An operation that the application asked for is a task of the scope and not of
the caller: a caller that goes away does not leave it half done, and stopping
waits for it
"""

from __future__ import annotations

import asyncio
from collections import Counter, OrderedDict, deque
from collections.abc import Callable, Coroutine
from dataclasses import dataclass, replace
import enum
import itertools
import logging
import random
from pathlib import Path
from typing import Any, Protocol, TypeVar, cast

from ..._model.config import Config, TransferConfig
from ..._model.enums import (
    AttemptStep,
    QueueLocation,
    QueueWait,
    RejectReason,
    TransferDirection,
    TransferFailure,
    TransferState,
    UserStatus,
)
from ..._model.errors import ClientStoppedError
from ..._model.hooks import Reject, UploadPolicy, UploadRequest
from ..._model.storage import DownloadStorage, RecoveryKind
from ..._model.transfers import FailureInfo, QueueInfo, RetryInfo, TransferSnapshot, TransferStats
from ..._model.users import UserSnapshot
from ..._transport.connection import MessageConnection
from ..._transport.requests import RequestRegistry
from ..._util.clock import Clock, epoch_to_datetime
from ..._util.config_view import ConfigView
from ..._util.tickets import TicketGenerator
from ..._util.tasks import ScopeClosedError, TaskScope
from ..._util.text import on_one_line
from ..._util.timers import BackgroundTask, Timer
from ...protocol import messages as m
from ..session import SessionInfo
from ..ask import ServerSender, send_if_connected
from ..shares.source import NotSharedError
from .attempts import (
    REASON_CANCELLED,
    REASON_COMPLETE,
    REASON_QUEUED,
    REASON_READ_ERROR,
    AttemptOutcome,
    AttemptRunner,
    OutcomeKind,
    TransferAttempt,
)
from .destination import DestinationPlanner
from .finisher import StorageFinisher
from .notices import RefusalNotices
from .peer_waits import PeerWaits
from .progress import ProgressReporter
from .record import ACTIVE, FINISHED, InvalidTransition, TransferRecord
from .requester import PeerSender, QueueRequester, Users
from .retry import (
    RETRIED,
    GivingUp,
    backoff_delay,
    decide_failure,
    failure_for_reason,
    is_temporary,
    sample_jitter,
)
from .schedule import Next, Schedule, SchedulingFacts, decide
from .service import KEEP, Keep, StaleTransferError, TransferService
from .upload_queue import UploadQueue
from .upload_rules import SharedFiles, UploadRules
from .uploads import FileConnector, UploadSender

__all__ = ['TransferController', 'TransferUsers', 'UploadAnswer', 'UploadPorts']

logger = logging.getLogger(__name__)

T = TypeVar('T')

SWEEP_INTERVAL: float = 10.0
"""Seconds between the checks for what a trigger missed"""
STATUS_TIMEOUT: float = 30.0
"""Seconds to wait for the status of a user before a download is asked for
without it
"""
FANOUT_BATCH: int = 50
"""Transfers that are scheduled before the loop is given back"""
RESUMABLE: frozenset[TransferState] = frozenset({TransferState.PAUSED, TransferState.FAILED})
"""Where a resume continues from, a finished or aborted transfer starts over"""
PAUSABLE: frozenset[TransferState] = frozenset(
    {TransferState.QUEUED, TransferState.CONNECTING, TransferState.TRANSFERRING}
)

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
    """The peer does not have the file in its queue any more: a place that
    comes is of the past until we ask again
    """
    asked: bool = False
    """The user asked for the upload again during the try"""
    refusal: str | None = None
    """What the peer said when it refused the file during the try. That and
    the end of the connection can come in any order
    """


class TransferUsers(Users, Protocol):
    """What is known of the users"""

    def describe(self, username: str) -> UserSnapshot: ...

    @property
    def username(self) -> str | None: ...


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


class TransferController:
    """Decides what happens to the transfers, see the module docstring

    :param config: the transfer settings, read when they are used
    :param rng: where the jitter of the delays comes from, tests make it a
        constant
    :param max_requests: the requests that are sent at the same time
    """

    def __init__(
        self,
        service: TransferService,
        storage: DownloadStorage,
        planner: DestinationPlanner,
        config: ConfigView[TransferConfig],
        users: TransferUsers,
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
        self._service: TransferService = service
        self._users: TransferUsers = users
        self._progress: ProgressReporter = progress
        self._scope: TaskScope = scope
        self._clock: Clock = clock
        self._config: ConfigView[TransferConfig] = config
        self._retry = config.select(lambda c: c.retry)
        self._server: ServerSender = uploads.server
        self._tickets: TicketGenerator = uploads.tickets
        self._rules: UploadRules = UploadRules(uploads.shares, uploads.policy, users.describe)
        self.uploads: UploadQueue = UploadQueue(lambda record: self._rules.rank(service.snapshot(record)), clock)
        self._refusals: RefusalNotices = RefusalNotices(peers, scope)
        self._rng: random.Random = rng if rng is not None else random.Random()
        self.finisher: StorageFinisher = StorageFinisher(
            service, storage, planner, config.select(lambda c: c.download), self
        )
        self.attempts: AttemptRunner = AttemptRunner(
            service,
            storage,
            self,
            scope,
            clock,
            sender=UploadSender(service, self._rules, peers, uploads.connector, requests, clock),
        )
        self.queue: QueueRequester = QueueRequester(peers, requests, scope, max_requests=max_requests)

        self._waits: PeerWaits = PeerWaits(clock)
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
        self._fanout: OrderedDict[int, tuple[TransferRecord, int, RetryInfo | None]] = OrderedDict()
        self._draining: asyncio.Task[None] | None = None
        self._creating_count: int = 0
        self._creating: dict[str, dict[str, UploadRequest]] = {}
        """The uploads that are being stored for the first time, by user and
        remote path. They count for the limits until they are in the queue
        """
        self._asked: set[str] = set()
        """Who asked for a file in this session: they are there, also when the
        server did not tell yet
        """
        self._unknown: dict[str, float] = {}
        """Since when the status is waited for of a user whose files we want.
        When it does not come, asking for a file tells whether they are there
        """
        self._uploads_held: bool = False
        """Starting an upload went wrong here, the sweep tries again"""
        self._unchecked: bool = False
        """The shares changed: uploads that wait may not be allowed any more"""
        self._checking: asyncio.Task[None] | None = None
        self._speeds: deque[float] = deque(maxlen=MAX_SPEEDS)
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
        for record in self._service:
            self._sync_upload(record)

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
        if record.direction is TransferDirection.UPLOAD:
            # The queue counts it from here on
            self._release(record.username, record.remote_path)

        self._sync_upload(record)
        self._schedule(record)
        self._start_uploads()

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
            self._tell_cancelled(record)

    async def resume(self, record: TransferRecord) -> None:
        """Continue a paused or failed transfer from what was received

        :raise InvalidTransition: the transfer is complete or aborted, which
            start over, or it is an upload, which the user has to ask for
        """
        await self.owned('resume', self._resume(record))

    async def _resume(self, record: TransferRecord) -> None:
        if record.direction is not TransferDirection.DOWNLOAD:
            raise InvalidTransition(record, TransferState.QUEUED, "only a download resumes")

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

    async def restart(self, record: TransferRecord) -> None:
        """Download a file again from its start. What an unfinished download
        received is deleted, a finished file is left where it is

        :raise InvalidTransition: the transfer is not over, or it is an upload
        :raise OSError: what was received cannot be deleted
        """
        await self.owned('restart', self._restart(record))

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

            self._move(record, TransferState.QUEUED, start_over=True)

    async def set_destination(self, record: TransferRecord, directory: str | None, filename: str | None) -> None:
        """Change where the file of a download goes, ``None`` leaves that part
        as it is

        :raise InvalidTransition: the download is complete, or it is an upload
        :raise OSError: a finalisation that failed cannot be taken back
        """
        await self.owned('set-destination', self._set_destination(record, directory, filename))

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

    async def abort(self, record: TransferRecord) -> None:
        """Stop a transfer for good and delete what was received. Aborting a
        transfer that is aborted does nothing

        :raise InvalidTransition: the transfer is complete, its file is the
            user's
        """
        await self.owned('abort', self._abort(record))

    async def _abort(self, record: TransferRecord) -> None:
        async with self._service.lock(record):
            await self._abort_locked(record)

    async def _abort_locked(self, record: TransferRecord) -> None:
        previous = record.state
        first = previous is not TransferState.ABORTED
        if first:
            self._move(record, TransferState.ABORTED)

        await self.attempts.stop(record)
        if record.direction is TransferDirection.DOWNLOAD:
            await self.finisher.discard_locked(record, force=first)

        elif previous in PAUSABLE:
            self._tell_cancelled(record)

    def _tell_cancelled(self, record: TransferRecord) -> None:
        """Whoever waits for an upload does not have to wait any more"""
        if record.direction is TransferDirection.UPLOAD:
            self._tell_refused(record, RejectReason.CANCELLED)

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
                    # The transfer is not forgotten before its data is gone
                    await self._abort_locked(record)

                self._service.remove(record)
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

    # What users ask of us

    def upload_requested(self, username: str, remote_path: str) -> UploadAnswer | RejectReason:
        """A user asks for a file of ours, for the first time or again

        :return: what becomes of it, or why it is refused
        """
        record = self._service.find(username, remote_path, TransferDirection.UPLOAD)
        if self._stopped:
            return UploadAnswer.BUSY

        self._reached(username)

        if record is not None and record.state in ACTIVE:
            # The connection may be gone without us knowing it yet
            self._run(record).asked = True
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

        if remote_path in self._creating.get(username, {}):
            return UploadAnswer.QUEUED

        refusal = self._over_limit(username, request.size)
        if refusal is not None:
            return refusal

        if record is None:
            self._create_upload(request)

        else:
            self._service.set_upload(record, request.local_path, request.size)
            self._move(record, TransferState.QUEUED, retry=RetryInfo(attempts=0))
            self._start_uploads()

        return UploadAnswer.QUEUED

    def _user_is_there(self, username: str) -> None:
        """The user asks for a file that waits: there is no reason to wait for
        a delay after a failure
        """
        first = self.uploads.first(username)
        if first is not None and first.data.retry.next_attempt_at is not None:
            self._service.set_retry(first, replace(first.data.retry, next_attempt_at=None))
            self._schedule(first)

        self._start_uploads()

    def _over_limit(self, username: str, size: int) -> RejectReason | None:
        """Whether one more file is too much for a user"""
        config = self._config()
        files, waiting = self.uploads.of(username)
        coming = self._creating.get(username, {})
        limit = config.max_queued_files_per_user
        most = MAX_QUEUED_UPLOADS if limit is None else min(limit, MAX_QUEUED_UPLOADS)
        if files + len(coming) >= most:
            return RejectReason.TOO_MANY_FILES

        if len(self.uploads) + self._creating_count >= MAX_ALL_QUEUED_UPLOADS:
            logger.warning("upload queue is full, refusing upload to %s", username)
            return RejectReason.TOO_MANY_FILES

        limit = config.max_queued_bytes_per_user
        if limit is not None and waiting + sum(request.size for request in coming.values()) + size > limit:
            return RejectReason.TOO_MANY_MEGABYTES

        return None

    def _create_upload(self, request: UploadRequest) -> None:
        username = request.username
        try:
            task = self._scope.spawn(self._add_upload(request), name=f'transfers/upload/{username}', owning=True)

        except ScopeClosedError:
            return

        self._creating.setdefault(username, {})[request.remote_path] = request
        self._creating_count += 1
        self._admit_task(task)

        # For the one that was not stored
        task.add_done_callback(lambda task: self._release(username, request.remote_path, request))

    def _release(self, username: str, remote_path: str, request: UploadRequest | None = None) -> None:
        """An upload is not being stored any more

        :param request: only when it is this one that is being stored, and not
            a newer one for the same file
        """
        coming = self._creating.get(username, {})
        current = coming.get(remote_path)
        if current is None or (request is not None and current is not request):
            return

        del coming[remote_path]
        self._creating_count -= 1
        if not coming:
            del self._creating[username]

    async def _add_upload(self, request: UploadRequest) -> None:
        try:
            await self._service.add_upload(
                request.username, request.remote_path, request.local_path, request.size, created=self._created
            )

        except ScopeClosedError:
            pass

        except Exception:
            path = on_one_line(request.remote_path)
            logger.exception("failed to queue upload of %s to %s", path, request.username)
            self._refusals.tell(request.username, request.remote_path, RejectReason.CANCELLED)

    def place_of_upload(self, username: str, remote_path: str) -> int | None:
        """The place in our queue of a file that a user waits for, 1 is next.
        ``None`` when it does not wait
        """
        record = self._service.find(username, remote_path, TransferDirection.UPLOAD)
        return None if record is None else self.uploads.place(record)

    # The uploads that wait

    def _sync_upload(self, record: TransferRecord) -> None:
        """Keep the queue of the uploads in line with the state of one"""
        if record.direction is not TransferDirection.UPLOAD:
            return

        if record.state is TransferState.QUEUED:
            self.uploads.add(record)

        elif record.state in ACTIVE:
            self.uploads.take(record)

        else:
            self.uploads.forget(record)

    def _can_upload(self, record: TransferRecord) -> bool:
        """Whether an upload whose turn it is can start. A user gets one file
        at a time, and waits as a whole after a failure: it is the user who
        could not be reached
        """
        if self.attempts.is_uploading(record.username) or self.attempts.get(record) is not None:
            return False

        next_at = record.data.retry.next_attempt_at
        if next_at is not None and next_at.timestamp() > self._clock.time():
            return False

        status = self._users.status(record.username)
        return status is not UserStatus.OFFLINE and (status is not None or record.username in self._asked)

    def _start_uploads(self) -> int:
        """Give the free slots to the uploads whose turn it is

        :return: how many were started
        """
        started = 0
        while (
            self._online
            and not self._stopped
            and not self._uploads_held
            and self.attempts.uploads < self._config().upload_slots
        ):
            record = self.uploads.select(self._can_upload)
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

        run = self._run(record)
        try:
            self.attempts.launch(attempt)
            run.attempt = attempt
            run.asked = False
            self._move(record, TransferState.CONNECTING, step=AttemptStep.NEGOTIATING)
            return True

        except ScopeClosedError:
            run.attempt = None
            self.attempts.abandon(attempt)

        except Exception:
            logger.exception("%s : failed to start", record)
            run.attempt = None
            self.attempts.abandon(attempt)
            self._recover_admission(record)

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

        self._move(record, TransferState.FAILED, FailureInfo(failure, None, message))

    def _tell_refused(self, record: TransferRecord, reason: RejectReason | str) -> None:
        if self._online and self._users.status(record.username) is not UserStatus.OFFLINE:
            self._refusals.tell(record.username, record.remote_path, reason)

    def shares_changed(self) -> None:
        """What is shared or who may see it can be different: the next sweep
        looks at the uploads. An upload that starts looks itself
        """
        self._rules_changed()

    def config_changed(self, old: Config, new: Config) -> None:
        self.uploads.invalidate()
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
        if self._stopped or (self._checking is not None and not self._checking.done()):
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

            for number, record in enumerate(self.uploads, start=1):
                if number % FANOUT_BATCH == 0:
                    await self._clock.sleep(0)

                if self._stopped:
                    return

                if record.removed or record.state is not TransferState.QUEUED:
                    continue

                request = self._rules.judge(record.username, record.remote_path)
                if isinstance(request, Reject):
                    self._fail_refused(record, request.reason)
                    self._tell_refused(record, request.reason)

    async def _check_running(self, record: TransferRecord) -> None:
        async with self._service.lock(record):
            if self._stopped or record.removed or record.state not in ACTIVE:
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
            and not self._stopped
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

    def stats(self) -> TransferStats:
        """What all transfers do together"""
        speeds = {TransferDirection.DOWNLOAD: 0.0, TransferDirection.UPLOAD: 0.0}
        for record in self.attempts.transfers():
            speeds[record.direction] += record.activity.speed

        slots = self._config().upload_slots
        return TransferStats(
            download_speed=speeds[TransferDirection.DOWNLOAD],
            upload_speed=speeds[TransferDirection.UPLOAD],
            average_upload_speed=self._average_speed(),
            upload_slots=slots,
            free_upload_slots=max(slots - self.attempts.uploads, 0),
            queued_uploads=len(self.uploads),
        )

    def _average_speed(self) -> float:
        if self._speeds:
            return sum(self._speeds) / len(self._speeds)

        # Nothing was sent since the start: the server knows of the past
        username = self._users.username
        stats = None if username is None else self._users.describe(username).stats
        return 0.0 if stats is None else float(stats.avg_speed)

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
        self._reached(record.username)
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
            logger.debug("%s : ignored transfer request : attempt in progress", record)

    def _admit(self, record: TransferRecord, ticket: int, size: int | None, connection: MessageConnection) -> None:
        if self._stopped:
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
            logger.exception("%s : failed to accept transfer request", record)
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
            logger.exception("%s : failed to requeue", record)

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
        self._reached(record.username)
        if record.state in ACTIVE:
            self._run(record).refusal = reason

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
        self._forget_request(record)
        # Not in the queue of the peer, a place that still comes is not one
        self._run(record).dropped = True
        self._waits.refused(record, reason)
        if record.state not in ACTIVE:
            self._schedule(record)
            return

        try:
            self._move(record, TransferState.QUEUED, retry=RetryInfo(attempts=0) if progressed else KEEP)

        except StaleTransferError:
            logger.debug("%s : transfer was removed", record)

    def upload_failed(self, record: TransferRecord) -> None:
        """The peer says its upload failed. The peer does not have the file
        queued for us any more

        Without a request this is about a try that is over, whose end was
        counted already
        """
        run = self._runtime.get(record.id)
        if record.state is TransferState.QUEUED and run is not None and run.phase is not _Phase.NONE:
            self._failed(record, TransferFailure.INTERRUPTED, "the peer says that its upload failed")

    def place_in_queue(self, record: TransferRecord, place: int) -> None:
        """The peer told us the place of the transfer in its queue

        A reply that was on its way when the session ended, the peer went away
        or the request failed is not a place any more: the peer dropped it.
        The protocol has no id on the reply, so this is all that can be told
        """
        if record.state is TransferState.QUEUED and self._can_be_placed(record):
            queue = record.activity.queue or QueueInfo(QueueLocation.LOCAL)
            # Whoever knows the place has the file in the queue
            where = QueueLocation.REMOTE if queue.waiting_for is None else queue.where
            self._service.set_queue(record, replace(queue, where=where, position=place))

    def _can_be_placed(self, record: TransferRecord) -> bool:
        run = self._runtime.get(record.id)
        return run is None or not run.dropped

    # What the attempts say

    def attempt_transferring(self, attempt: TransferAttempt) -> None:
        """The first byte may be received

        :raise StaleTransferError: the attempt is not the one of the transfer
            any more, or the transfer is not connecting
        """
        self._require_connecting(attempt)
        self._move(attempt.transfer, TransferState.TRANSFERRING, step=AttemptStep.TRANSFERRING)

    def _require_connecting(self, attempt: TransferAttempt) -> None:
        record = attempt.transfer
        run = self._runtime.get(record.id)
        if run is None or run.attempt is not attempt or record.state is not TransferState.CONNECTING:
            raise StaleTransferError(f"the attempt of transfer {record.id} is not the current one")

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
        try:
            await self._settle_attempt(attempt, outcome)

        finally:
            # Whatever became of it, an upload gave its slot back
            if attempt.is_upload:
                self._start_uploads()

    async def _settle_attempt(self, attempt: TransferAttempt, outcome: AttemptOutcome) -> None:
        record = attempt.transfer
        async with self._service.lock(record):
            run = self._runtime.get(record.id)
            if run is None or run.attempt is not attempt:
                return  # not the attempt of the transfer any more

            run.attempt = None
            if record.removed or record.state not in ACTIVE:
                return

            self._forget_request(record)
            refusal = run.refusal

            if outcome.refusal is not None:
                self._fail_refused(record, outcome.refusal)
                self._tell_refused(record, outcome.refusal)

            elif refusal is not None and outcome.failure in RETRIED:
                # It did not just fail, the peer does not want to send it
                self._refused(record, refusal, progressed=outcome.progressed)

            elif outcome.kind is OutcomeKind.FAILED and outcome.failure is not None:
                self._failed(
                    record,
                    outcome.failure,
                    outcome.message,
                    remote_reason=outcome.remote_reason,
                    progressed=outcome.progressed,
                    told=outcome.told,
                )

            elif outcome.kind is OutcomeKind.COMPLETED and attempt.is_upload:
                self._move(record, TransferState.COMPLETE, retry=RetryInfo(attempts=0))
                self._report_speed(attempt.speed)

    def _report_speed(self, speed: float) -> None:
        """The server keeps the average that others see of us"""
        if speed <= 0:
            return  # nothing had to be sent, the user had it all

        self._speeds.append(speed)
        send_if_connected(self._server, m.SendUploadSpeed.Request(min(int(speed), MAX_UINT32)), what="upload speed")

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
            self._require_connecting(attempt)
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
        await self._service.complete_download(record, local_path, version, recovering=recovering)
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
        start_over: bool = False,
    ) -> None:
        """Change the state of a transfer and tell whoever it concerns, in an
        order that does not change: what the peer holds for the state that is
        left is forgotten, a queued transfer is scheduled, progress is
        measured and the waiters, who are told what everything else settled,
        come last

        :raise InvalidTransition: the state table does not allow it
        """
        previous = self._service.move(record, to, failure, step=step, retry=retry, start_over=start_over, publish=False)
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
                run.refusal = None

        # Whatever the peer holds for the transfer was for the state that it
        # left: a pause is answered with "Cancelled" and the peer drops the
        # file, and a transfer that comes back is a new request
        self._forget_request(record)
        self._sync_upload(record)
        if record.state is TransferState.COMPLETE and record.direction is TransferDirection.DOWNLOAD:
            self._waits.completed(record.username)
            self._ask_refused()

        if record.state is not TransferState.QUEUED:
            self._waits.forget(record)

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
        self._waits.forget(record)
        self.uploads.forget(record)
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
        # What a peer said between the sessions was about the last one
        self._waits.clear()
        for record in (*self._queued(), *self.uploads):
            self._enqueue(record)

    def session_ended(self) -> None:
        # Tries do not start without a session, and the peers see us leave:
        # they drop what they held for us
        self._online = False
        self._generation += 1
        self._sweep.cancel()
        self._fanout.clear()
        self.queue.cancel_all()
        self._asked.clear()
        self._unknown.clear()
        self._waits.clear()
        for record in self._queued():
            self._forget_request(record)
            self._lose_place(record)

        for record in self.uploads:
            self._forget_request(record)

    def user_status_changed(self, username: str, status: UserStatus | None, previous: UserStatus | None) -> None:
        """The status of a followed user changed: the downloads of a user who
        is online are asked for and the uploads to them can start, and all of
        them wait for a user who is offline
        """
        if self._stopped:
            return

        self._unknown.pop(username, None)
        self.uploads.invalidate()
        unfinished = self._service.unfinished(username)
        downloads = [record for record in unfinished if record.direction is TransferDirection.DOWNLOAD]
        if status is UserStatus.OFFLINE or previous is UserStatus.OFFLINE:
            # A peer drops what it holds for a user who goes away, also for
            # the transfers that are paused: they ask again when they resume
            self._waits.forget_user(username)
            for record in downloads:
                self._forget_request(record)
                self._lose_place(record)

        # The failures from before are no reason to wait for a peer that is
        # back, or that is there in a new session
        back = previous in (None, UserStatus.OFFLINE) and status is not None and status is not UserStatus.OFFLINE
        if back:
            self._reached(username)

        for record in unfinished:
            if record.state is TransferState.QUEUED:
                self._enqueue(record, clear_delay=back)

    def _queued(self) -> list[TransferRecord]:
        return [
            record
            for record in self._service
            if record.direction is TransferDirection.DOWNLOAD and record.state is TransferState.QUEUED
        ]

    def _reached(self, username: str) -> None:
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
                and (record.state in ACTIVE or self._run(record).phase is not _Phase.NONE)
            ]
            active = any(record.state in ACTIVE for record in accepted)
            for record in self._waits.take_refused(username, accepted=bool(accepted), active=active):
                self._enqueue(record)

    def _enqueue(self, record: TransferRecord, *, clear_delay: bool = False) -> None:
        """Schedule a transfer from a task that does a few at a time: one task
        however many transfers there are, and what it finds is up to date

        :param clear_delay: do not wait for the delay that there is now. One
            of a failure that comes before the transfer has its turn stays
        """
        cleared = record.data.retry if clear_delay else None
        earlier = self._fanout.pop(record.id, None)
        if earlier is not None and earlier[1] == self._generation:
            # What an earlier trigger asked for is not lost to a later one
            cleared = cleared or earlier[2]

        self._fanout[record.id] = (record, self._generation, cleared)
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

                _, (record, generation, cleared) = self._fanout.popitem(last=False)
                if generation != self._generation or record.removed or record.state is not TransferState.QUEUED:
                    continue

                retry = record.data.retry
                if retry is cleared and retry.next_attempt_at is not None and not self._is_away(record.username):
                    self._service.set_retry(record, replace(retry, next_attempt_at=None))

                self._schedule(record)

            self._start_uploads()
            await self._clock.sleep(0)

    def _is_away(self, username: str) -> bool:
        """The peer is not there now: an old message that it came back does
        not clear the delay of a peer that went away again
        """
        return self._users.status(username) is UserStatus.OFFLINE

    def _lose_place(self, record: TransferRecord) -> None:
        """The peer drops its queue for us when we or it go away, and a file
        when it failed: the place that it told us is not a place any more
        """
        self._run(record).dropped = True
        if record.state is TransferState.QUEUED:
            self._service.set_queue(record, QueueInfo(QueueLocation.LOCAL))

    # Deciding what a queued transfer does

    def _schedule(self, record: TransferRecord) -> None:
        """Decide what a queued transfer does now: ask, wait for a time, or
        wait for the peer. The peer asks for an upload, which then waits for
        a slot: whoever calls this also gives out the slots
        """
        if self._stopped or record.removed or record.state is not TransferState.QUEUED:
            return

        refusal = self._waits.refusal(record)
        if refusal is not None:
            self._service.set_queue(
                record, QueueInfo(QueueLocation.LOCAL, waiting_for=QueueWait.TEMPORARILY_REFUSED, remote_reason=refusal)
            )
            return

        decision = self._decide(record)
        run = self._run(record)
        if decision.next is Next.WAIT_FOR_PEER:
            self._stop_timer(run)
            self._waiting_for(record, QueueWait.PEER_ONLINE)

        elif decision.next is Next.WAIT_FOR_DELAY:
            self._waiting_for(record, QueueWait.RETRY)
            self._start_timer(record, run, decision.delay)

        elif decision.next is Next.ASK:
            self._stop_timer(run)
            if record.direction is TransferDirection.UPLOAD:
                self._waiting_for(record, QueueWait.SLOT)
            else:
                self._ask(record, run)

    def _decide(self, record: TransferRecord) -> Schedule:
        """What a queued transfer can do now, without changing anything"""
        run = self._runtime.get(record.id)
        status = self._users.status(record.username)
        if status is None and (
            record.username in self._asked
            if record.direction is TransferDirection.UPLOAD
            else self._is_status_overdue(record.username)
        ):
            status = UserStatus.ONLINE

        next_at = record.data.retry.next_attempt_at
        return decide(
            SchedulingFacts(
                session=self._online,
                requested=run is not None and run.phase is not _Phase.NONE,
                status=status,
                retry_at=None if next_at is None else next_at.timestamp(),
                now=self._clock.time(),
            )
        )

    def _is_status_overdue(self, username: str) -> bool:
        since = self._unknown.get(username)
        return since is not None and self._clock.monotonic() - since >= STATUS_TIMEOUT

    def _waiting_for(self, record: TransferRecord, waiting_for: QueueWait) -> None:
        queue = record.activity.queue or QueueInfo(QueueLocation.LOCAL)
        if queue.waiting_for is not waiting_for:
            self._service.set_queue(
                record, replace(queue, where=QueueLocation.LOCAL, waiting_for=waiting_for, remote_reason=None)
            )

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
        self._start_uploads()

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

        run.phase = _Phase.SENT
        # A place that came while the request was being sent is kept
        queue = record.activity.queue
        self._service.set_queue(
            record, QueueInfo(QueueLocation.REMOTE, position=None if queue is None else queue.position)
        )
        self._reached(record.username)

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
        told: bool = False,
        retry_at: float | None = None,
    ) -> None:
        """Count a failure: wait and try again, or end the transfer

        :param told: the user knows already that an upload failed
        :param retry_at: when to try again, for a transfer that waits together
            with the others of the user. Seconds since the epoch
        """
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
                self._move(record, TransferState.FAILED, decision.failure, retry=decision.retry)
                reason = None if told else FAILURE_REASONS.get(failure)
                if record.direction is TransferDirection.UPLOAD and remote_reason is None and reason is not None:
                    self._tell_refused(record, reason)

            elif record.state in ACTIVE:
                retry = decision.retry
                if self._run(record).asked:
                    # As when the user asks while it waits, there is no reason
                    # to wait for a delay
                    retry = replace(retry, next_attempt_at=None)

                self._run(record).dropped = True
                self._move(record, TransferState.QUEUED, retry=retry)

            else:
                retry = decision.retry
                if retry_at is not None:
                    retry = replace(retry, next_attempt_at=epoch_to_datetime(retry_at))

                self._service.set_retry(record, retry)
                if record.direction is TransferDirection.DOWNLOAD:
                    self._lose_place(record)

                self._schedule(record)

        except StaleTransferError:
            logger.debug("%s : transfer was removed", record)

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
        if self._unchecked:
            self._check_uploads()

        held, self._uploads_held = self._uploads_held, False
        started = self._start_uploads()
        if started and not held:
            logger.warning("started %d queued uploads that were not scheduled", started)
