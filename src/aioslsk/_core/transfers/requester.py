"""Asking peers to queue our downloads, and trying again when it fails

A download waits in ``QUEUED`` until the peer is ready to send it. The
requester asks the peer to queue the file, once, and then there is nothing to
do but wait for the peer's ``PeerTransferRequest``. What starts a request, or
starts it again:

* a transfer is created or put back in the queue
* the user comes online, or the session with the server starts again
* the delay after a failure is over
* the sweep, which finds what the others missed and says so

A peer that is offline costs no attempt: the transfer waits for it. A request
that fails, or a try that ends in a failure that can pass, counts as a failure
without progress and the next request waits for a delay that grows with each
one. A try that moved a byte starts the count over
"""

from __future__ import annotations

import asyncio
import contextlib
from dataclasses import replace
from datetime import datetime, timezone
import logging
import random
from typing import Protocol

from ..._model.config import RetryPolicy
from ..._model.enums import QueueLocation, QueueWait, TransferDirection, TransferFailure, TransferState, UserStatus
from ..._model.errors import PeerError
from ..._model.transfers import FailureInfo, QueueInfo, RetryInfo
from ..._transport.errors import ConnectionLost
from ..._transport.requests import RequestRegistry
from ..._util.clock import Clock
from ..._util.config_view import ConfigView
from ..._util.tasks import TaskScope
from ..._util.timers import BackgroundTask, Timer
from ...protocol import messages as m
from ...protocol.primitives import MessageDataclass
from ..session import SessionInfo
from ..users.registry import FollowReason
from .attempts import AttemptOutcome, OutcomeKind
from .record import ACTIVE, FINISHED, TransferRecord
from .service import StaleTransferError, TransferService

__all__ = [
    'DownloadRequester',
    'backoff_delay',
    'failure_for_reason',
]

logger = logging.getLogger(__name__)

SWEEP_INTERVAL: float = 60.0
"""Seconds between the checks for what a trigger missed"""
BACKOFF_JITTER: float = 0.2
"""The delay varies by this fraction, either way"""
BACKOFF_FACTOR: float = 2.0
BACKOFF_MAX_DOUBLINGS: int = 32
PLACE_IN_QUEUE_TIMEOUT: float = 30.0
"""Seconds that a peer has to tell us the place in its queue"""

RETRIED: frozenset[TransferFailure] = frozenset({TransferFailure.CONNECTION_FAILED, TransferFailure.INTERRUPTED})
"""The failures that can pass, the others end the transfer"""

# What a peer says when it refuses, compared in lower case and without the
# dot at the end
REASONS: dict[str, TransferFailure] = {
    'file not shared': TransferFailure.FILE_NOT_SHARED,
    'file read error': TransferFailure.REMOTE_READ_ERROR,
}


class PeerSender(Protocol):
    async def send(self, username: str, *messages: MessageDataclass) -> None: ...


class Users(Protocol):
    def status(self, username: str) -> UserStatus | None: ...
    def follow(self, username: str, reason: FollowReason) -> None: ...
    def unfollow(self, username: str, reason: FollowReason) -> None: ...


def backoff_delay(policy: RetryPolicy, failures: int, rng: random.Random) -> float:
    """Seconds to wait after ``failures`` failures in a row, with jitter

    The delay is never above ``max_backoff``
    """
    maximum = policy.max_backoff.total_seconds()
    doublings = min(max(failures - 1, 0), BACKOFF_MAX_DOUBLINGS)
    delay = min(policy.initial_backoff.total_seconds() * BACKOFF_FACTOR**doublings, maximum)
    return min(float(delay * (1 + rng.uniform(-BACKOFF_JITTER, BACKOFF_JITTER))), maximum)


def failure_for_reason(reason: str) -> TransferFailure:
    """What kind of failure a reason of the peer is"""
    return REASONS.get(reason.strip().rstrip('.').casefold(), TransferFailure.REMOTE_REJECTED)


def _datetime(seconds: float) -> datetime:
    return datetime.fromtimestamp(seconds, tz=timezone.utc)


class DownloadRequester:
    """Gets the downloads that are queued asked for, and asked again

    :param retry: the policy, read when it is used
    :param rng: where the jitter comes from, tests make it a constant
    :param max_requests: the requests to peers that are sent at the same
        time, ``None`` for no limit
    """

    def __init__(
        self,
        service: TransferService,
        users: Users,
        peers: PeerSender,
        requests: RequestRegistry,
        retry: ConfigView[RetryPolicy],
        scope: TaskScope,
        clock: Clock,
        *,
        rng: random.Random | None = None,
        max_requests: int | None = None,
    ) -> None:
        self._service: TransferService = service
        self._users: Users = users
        self._peers: PeerSender = peers
        self._requests: RequestRegistry = requests
        self._retry: ConfigView[RetryPolicy] = retry
        self._scope: TaskScope = scope
        self._clock: Clock = clock
        self._rng: random.Random = rng if rng is not None else random.Random()
        self._online: bool = False
        self._followed: dict[int, str] = {}
        """The transfers that hold a reason to follow their user, by id"""
        self._by_user: dict[str, set[int]] = {}
        self._asked: set[int] = set()
        """The transfers that a request was sent for, and that nothing has
        invalidated since. The peer is not known to still hold them, only
        not known to have dropped them
        """
        self._gate: asyncio.Semaphore | None = None if max_requests is None else asyncio.Semaphore(max_requests)
        self._asking: dict[int, asyncio.Task[None]] = {}
        self._timers: dict[int, Timer] = {}
        self._sweep: BackgroundTask = BackgroundTask(
            scope, SWEEP_INTERVAL, self._reconcile, name='transfers/sweep', preempt_wait=True
        )

    def __len__(self) -> int:
        """What is in flight: empty when idle"""
        return len(self._asking) + len(self._timers)

    # What the others tell us

    def resume(self) -> None:
        """Follow the users of the transfers that were loaded"""
        for record in self._service:
            self._sync(record)

    def on_added(self, record: TransferRecord) -> None:
        self._sync(record)
        self._schedule(record)

    def on_changed(self, record: TransferRecord, previous: TransferState) -> None:
        if record.direction is not TransferDirection.DOWNLOAD:
            return

        self._sync(record)
        # Whatever the peer holds for the transfer was for the state that it
        # left: a pause is answered with "Cancelled" and the peer drops the
        # file, and a transfer that comes back is a new request
        self._forget_request(record)

        if record.state is TransferState.QUEUED:
            if previous is TransferState.PAUSED and record.retry.next_attempt_at is not None:
                # Whoever resumes does not want to wait for the delay
                self._service.set_retry(record, replace(record.retry, next_attempt_at=None))

            self._schedule(record)

    def on_removed(self, record: TransferRecord) -> None:
        self._forget_request(record)
        self._sync(record)

    def on_user_status(self, username: str, status: UserStatus | None, previous: UserStatus | None) -> None:
        """``users.status_changed``: online asks, offline waits"""
        if status is UserStatus.OFFLINE or previous is UserStatus.OFFLINE:
            # A peer drops what it holds for a user who goes away, also for
            # the transfers that are paused: they ask again when they resume
            for transfer_id in tuple(self._by_user.get(username, ())):
                self._forget_request_of(transfer_id)

        for record in self._queued(username):
            if status is UserStatus.OFFLINE:
                self._wait_for(record, QueueWait.PEER_ONLINE)

            elif status is not None:
                if previous is UserStatus.OFFLINE:
                    # The failures from before are no reason to wait now
                    self._service.set_retry(record, replace(record.retry, next_attempt_at=None))

                self._schedule(record)

    def session_started(self, info: SessionInfo) -> None:
        self._online = True
        self._sweep.start()
        for record in self._all_queued():
            self._schedule(record)

    def session_ended(self) -> None:
        # Tries do not start without a session, and the peers see us leave:
        # they drop what they held for us
        self._online = False
        self._sweep.cancel()
        for record in self._all_queued():
            self._forget_request(record)

    # How a try ended

    def attempt_ended(self, record: TransferRecord, outcome: AttemptOutcome) -> None:
        """Told by the attempts: decide what is next for the transfer"""
        self._asked.discard(record.id)
        if outcome.kind is not OutcomeKind.FAILED or outcome.failure is None:
            return

        if record.removed or record.state not in ACTIVE:
            return

        self._failed(
            record, outcome.failure, outcome.message, remote_reason=outcome.remote_reason, progressed=outcome.progressed
        )

    def queue_failed(self, record: TransferRecord, reason: str) -> None:
        """The peer could not queue the file, with ``reason``"""
        if record.state is TransferState.QUEUED:
            self._failed(record, failure_for_reason(reason), f"the peer refused : {reason}", remote_reason=reason)

    def upload_failed(self, record: TransferRecord) -> None:
        """The peer says its upload failed. The peer does not have the file
        queued for us any more
        """
        self._asked.discard(record.id)
        if record.state is TransferState.QUEUED:
            self._failed(record, TransferFailure.INTERRUPTED, "the peer says that its upload failed")

    def place_in_queue(self, record: TransferRecord, place: int) -> None:
        """The peer told us the place of the transfer in its queue"""
        if record.state is TransferState.QUEUED:
            queue = record.queue or QueueInfo(QueueLocation.REMOTE)
            self._service.set_queue(record, replace(queue, position=place))

    async def request_place_in_queue(self, record: TransferRecord) -> int:
        """Ask the peer for the place of the transfer in its queue

        :raise PeerError: the peer could not be reached
        :raise ConnectionLost: the request could not be sent
        :raise TimeoutError: the peer did not answer in time
        """
        async with self._requests.expect(
            m.PeerPlaceInQueueReply.Request, peer=record.username, key=record.remote_path
        ) as reply:
            await self._peers.send(record.username, m.PeerPlaceInQueueRequest.Request(record.remote_path))
            message = await reply.wait(PLACE_IN_QUEUE_TIMEOUT)

        return int(message.place)

    # Following the user of a transfer

    def _sync(self, record: TransferRecord) -> None:
        """Hold a reason to follow the user for as long as the transfer is
        not over
        """
        wanted = record.direction is TransferDirection.DOWNLOAD and not record.removed and record.state not in FINISHED
        held = record.id in self._followed
        if wanted and not held:
            self._followed[record.id] = record.username
            self._by_user.setdefault(record.username, set()).add(record.id)
            self._users.follow(record.username, FollowReason.TRANSFER)

        elif held and not wanted:
            username = self._followed.pop(record.id)
            ids = self._by_user[username]
            ids.discard(record.id)
            if not ids:
                del self._by_user[username]

            self._users.unfollow(username, FollowReason.TRANSFER)

    def _queued(self, username: str) -> list[TransferRecord]:
        records = (self._service.get(transfer_id) for transfer_id in tuple(self._by_user.get(username, ())))
        return [r for r in records if r is not None and r.state is TransferState.QUEUED]

    def _all_queued(self) -> list[TransferRecord]:
        return [
            record
            for record in self._service
            if record.direction is TransferDirection.DOWNLOAD and record.state is TransferState.QUEUED
        ]

    # Deciding

    def _schedule(self, record: TransferRecord) -> None:
        """Decide what a queued transfer does now: ask, wait for a time, or
        wait for the peer
        """
        if record.removed or record.state is not TransferState.QUEUED or not self._online:
            return

        if record.id in self._asked or record.id in self._asking:
            return

        status = self._users.status(record.username)
        if status is UserStatus.OFFLINE:
            self._stop_waiting(record)
            self._wait_for(record, QueueWait.PEER_ONLINE)
            return

        if status is None:
            # The server has not told us yet, which comes as a status change
            return

        next_at = record.retry.next_attempt_at
        delay = 0.0 if next_at is None else next_at.timestamp() - self._clock.time()
        if delay > 0:
            self._wait_for(record, QueueWait.RETRY)
            self._start_timer(record, delay)
            return

        self._stop_timer(record)
        self._ask(record)

    def _wait_for(self, record: TransferRecord, waiting_for: QueueWait) -> None:
        queue = record.queue or QueueInfo(QueueLocation.REMOTE)
        if queue.waiting_for is not waiting_for:
            self._service.set_queue(record, replace(queue, waiting_for=waiting_for))

    def _start_timer(self, record: TransferRecord, delay: float) -> None:
        self._stop_timer(record)
        timer = Timer(self._scope, delay, lambda: self._fire(record), name=f'transfers/retry/{record.id}')
        self._timers[record.id] = timer
        timer.start()

    def _stop_timer(self, record: TransferRecord) -> None:
        timer = self._timers.pop(record.id, None)
        if timer is not None:
            timer.cancel()

    async def _fire(self, record: TransferRecord) -> None:
        """The delay after a failure is over"""
        if self._timers.get(record.id) is None:
            return

        del self._timers[record.id]
        if record.removed or record.state is not TransferState.QUEUED:
            return

        self._service.set_retry(record, replace(record.retry, next_attempt_at=None))
        self._schedule(record)

    def _stop_waiting(self, record: TransferRecord) -> None:
        self._stop_timer(record)
        task = self._asking.pop(record.id, None)
        if task is not None:
            task.cancel()

    def _forget_request(self, record: TransferRecord) -> None:
        """Nothing is known to be asked for the transfer, and a request that
        is on its way no longer counts, it is dropped
        """
        self._stop_waiting(record)
        self._asked.discard(record.id)

    def _forget_request_of(self, transfer_id: int) -> None:
        record = self._service.get(transfer_id)
        if record is not None:
            self._forget_request(record)

    # Asking

    def _ask(self, record: TransferRecord) -> None:
        task = self._scope.spawn(self._send_request(record), name=f'transfers/queue/{record.id}')
        self._asking[record.id] = task
        task.add_done_callback(lambda done: self._asked_done(record, done))

    def _asked_done(self, record: TransferRecord, task: asyncio.Task[None]) -> None:
        if self._asking.get(record.id) is task:
            self._asking.pop(record.id, None)

    async def _send_request(self, record: TransferRecord) -> None:
        me = asyncio.current_task()
        try:
            async with self._gate or contextlib.nullcontext():
                await self._peers.send(record.username, m.PeerTransferQueue.Request(record.remote_path))

        except (PeerError, ConnectionLost) as exc:
            if self._asking.get(record.id) is not me:
                return  # something happened to the transfer since, it decided

            del self._asking[record.id]
            logger.debug("could not ask %s to queue %s : %r", record.username, record.remote_path, exc)
            self._failed(record, TransferFailure.CONNECTION_FAILED, f"the request could not be sent : {exc}")
            return

        if self._asking.get(record.id) is not me:
            # The peer answered, or the transfer changed, while the request
            # was leaving: what the request says is not true any more
            return

        del self._asking[record.id]
        self._asked.add(record.id)
        self._service.set_queue(record, QueueInfo(QueueLocation.REMOTE))

    # Failing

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
        policy = self._retry()
        attempts = 0 if progressed else record.retry.attempts + 1

        if failure not in RETRIED:
            self._end(record, FailureInfo(failure, remote_reason, message))
            return

        limit = policy.max_failures_without_progress
        if limit is not None and attempts >= limit:
            text = f"{attempts} failures without progress, the last : {failure.value}"
            self._end(record, FailureInfo(TransferFailure.ATTEMPTS_EXHAUSTED, remote_reason, text))
            return

        delay = backoff_delay(policy, attempts, self._rng)
        retry = RetryInfo(attempts, _datetime(self._clock.time() + delay), failure)
        try:
            self._service.set_retry(record, retry)
            if record.state in ACTIVE:
                self._service.move(record, TransferState.QUEUED)  # told to _schedule through on_changed
            else:
                self._service.save(record)
                self._stop_timer(record)
                self._schedule(record)
        except StaleTransferError:
            logger.debug("transfer %d is gone", record.id)

    def _end(self, record: TransferRecord, failure: FailureInfo) -> None:
        try:
            self._service.move(record, TransferState.FAILED, failure)
        except StaleTransferError:
            logger.debug("transfer %d is gone", record.id)

    # The sweep

    async def _reconcile(self) -> None:
        """What a trigger should have started, and did not"""
        for record in self._all_queued():
            if record.id in self._asked or record.id in self._asking or record.id in self._timers:
                continue

            status = self._users.status(record.username)
            if status is None or status is UserStatus.OFFLINE:
                continue

            next_at = record.retry.next_attempt_at
            if next_at is not None and next_at.timestamp() > self._clock.time():
                continue

            logger.warning("transfer %d was waiting and no trigger was set, starting it", record.id)
            self._schedule(record)
