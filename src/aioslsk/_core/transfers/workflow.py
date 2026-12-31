"""What the downloads and the uploads do the same way: scheduling what waits,
the delay after a failure and starting a try
"""

from __future__ import annotations

from abc import ABC, abstractmethod
import asyncio
from collections import OrderedDict
from collections.abc import Coroutine
from dataclasses import replace
import random
from typing import Any, Protocol, TypeVar

from ..._model.config import TransferConfig
from ..._model.enums import AttemptStep, QueueLocation, QueueWait, TransferState, UserStatus
from ..._model.transfers import FailureInfo, QueueInfo, RetryInfo
from ..._model.users import UserSnapshot
from ..._transport.connection import MessageConnection
from ..._util.clock import Clock
from ..._util.config_view import ConfigView
from ..._util.log import FieldLogger
from ..._util.tasks import ScopeClosedError, TaskScope
from ...protocol import messages as m
from ..ask import send_if_connected
from .attempts import AttemptOutcome, AttemptRunner, TransferAttempt
from .reasons import REASON_CANCELLED, REASON_QUEUED
from .record import Phase, Requested, TransferRecord, Waiting
from .schedule import Schedule, SchedulingFacts, decide
from .service import KEEP, Keep, TransferService

__all__ = ['BATCH_SIZE', 'UserLookup', 'Workflow', 'WorkflowHost', 'refuse']

logger = FieldLogger(__name__)

T = TypeVar('T')

BATCH_SIZE: int = 50
"""Transfers that are scheduled before the loop is given back"""


class UserLookup(Protocol):
    """What is known of the users"""

    def status(self, username: str) -> UserStatus | None: ...

    def describe(self, username: str) -> UserSnapshot: ...

    @property
    def username(self) -> str | None: ...


class WorkflowHost(Protocol):
    """What a workflow uses of the runtime that it is a part of"""

    service: TransferService
    attempts: AttemptRunner
    config: ConfigView[TransferConfig]
    scope: TaskScope
    clock: Clock
    users: UserLookup
    rng: random.Random
    online: bool
    stopped: bool

    def track(self, result: asyncio.Future[Any]) -> None: ...

    def require_running(self) -> None: ...

    async def run_operation(self, name: str, operation: Coroutine[Any, Any, T]) -> T: ...

    def publish(self, record: TransferRecord, previous: TransferState | None) -> None: ...


class Workflow(ABC):
    """Decides what happens to the transfers of one direction"""

    def __init__(self, host: WorkflowHost) -> None:
        self._host = host
        self._service = host.service
        self._users = host.users

        self._scope = host.scope

        self._config = host.config
        self._clock = host.clock
        self._retry = host.config.select(lambda c: c.retry)
        self._rng = host.rng

        self._to_schedule: OrderedDict[int, tuple[TransferRecord, RetryInfo | None]] = OrderedDict()
        """A transfer to schedule and the retry whose delay may be cleared"""
        self._scheduling: asyncio.Task[None] | None = None

    @property
    def attempts(self) -> AttemptRunner:
        return self._host.attempts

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
        """Change the state of a transfer, and do what goes with it before the
        change is published

        :raise InvalidTransition: the state table does not allow it
        :raise StaleTransferError: the transfer was removed
        """
        old = record.phase
        previous = self._service.move(
            record, to, failure, step=step, attempt=attempt, retry=retry, start_over=start_over, publish=False
        )
        self._changed(record, old, previous)

    @abstractmethod
    def _changed(self, record: TransferRecord, old: Phase, previous: TransferState | None) -> None:
        """The transfer changed: end what ran for the phase that it left,
        schedule it when it is queued, and publish the change
        """

    @abstractmethod
    def forget(self, record: TransferRecord) -> None:
        """The transfer is removed: end what runs for it and drop what is
        remembered of it
        """

    @abstractmethod
    def _schedule(self, record: TransferRecord) -> None:
        """Do what a queued transfer can do now, or note what it waits for"""

    @abstractmethod
    def _presumed_online(self, username: str) -> bool:
        """Whether to go on as if a user is online when the status is not known"""

    @abstractmethod
    def apply_outcome(self, attempt: TransferAttempt, outcome: AttemptOutcome) -> None: ...

    @abstractmethod
    def fill_slots(self) -> None:
        """Start what a free slot allows"""

    def _decide(self, record: TransferRecord) -> Schedule:
        """What a queued transfer can do now, without changing anything"""
        status = self._users.status(record.username)
        if status is None and self._presumed_online(record.username):
            status = UserStatus.ONLINE

        next_at = record.data.retry.next_attempt_at
        return decide(
            SchedulingFacts(
                session=self._host.online,
                requested=isinstance(record.phase, Requested),
                status=status,
                retry_at=None if next_at is None else next_at.timestamp(),
                now=self._clock.time(),
            )
        )

    @staticmethod
    def cancel_timer(phase: Phase) -> None:
        if isinstance(phase, Waiting) and phase.timer is not None:
            phase.timer.cancel()
            phase.timer = None

    def _delay(self, record: TransferRecord, delay: float) -> None:
        phase = record.phase
        if isinstance(phase, Waiting) and not self._scope.closing:
            phase.timer = self._scope.spawn(self._retry_due(record, delay), name=f'transfers/retry/{record.id}')

    async def _retry_due(self, record: TransferRecord, delay: float) -> None:
        await self._clock.sleep(delay)
        phase = record.phase
        if not isinstance(phase, Waiting) or phase.timer is not asyncio.current_task():
            return

        phase.timer = None
        if self._host.stopped or record.removed:
            return

        self._service.set_retry(record, replace(record.data.retry, next_attempt_at=None))
        self._schedule(record)
        self.fill_slots()

    def _waiting_for(self, record: TransferRecord, waiting_for: QueueWait) -> None:
        queue = record.queue or QueueInfo(QueueLocation.LOCAL)
        if queue.waiting_for is not waiting_for:
            self._service.set_queue(
                record, replace(queue, where=QueueLocation.LOCAL, waiting_for=waiting_for, remote_reason=None)
            )

    def _schedule_soon(self, record: TransferRecord, *, clear_delay: bool = False) -> None:
        """Schedule a transfer from a task that does a few at a time: one task
        however many transfers there are, and what it finds is up to date

        :param clear_delay: do not wait for the delay that there is now. One
            of a failure that comes before the transfer has its turn stays
        """
        cleared = record.data.retry if clear_delay else None
        earlier = self._to_schedule.pop(record.id, None)
        if earlier is not None:
            # What an earlier trigger asked for is not lost to a later one
            cleared = cleared or earlier[1]

        self._to_schedule[record.id] = (record, cleared)
        if self._scheduling is not None and not self._scheduling.done():
            return

        try:
            self._scheduling = self._scope.spawn(self._schedule_batches(), name='transfers/schedule')

        except ScopeClosedError:
            self._to_schedule.clear()

    async def _schedule_batches(self) -> None:
        while self._to_schedule and not self._host.stopped:
            for _ in range(BATCH_SIZE):
                if not self._to_schedule:
                    break

                _, (record, cleared) = self._to_schedule.popitem(last=False)
                if record.removed or record.state is not TransferState.QUEUED:
                    continue

                retry = record.data.retry
                if retry is cleared and retry.next_attempt_at is not None and not self._is_offline(record.username):
                    self._service.set_retry(record, replace(retry, next_attempt_at=None))

                self._schedule(record)

            self.fill_slots()
            await self._clock.sleep(0)

    def _is_offline(self, username: str) -> bool:
        """An old message that the peer came online does not clear the delay
        of a peer that is offline again
        """
        return self._users.status(username) is UserStatus.OFFLINE

    def _launch(self, attempt: TransferAttempt) -> str | None:
        """Start a try that is reserved, nothing is awaited in between. When that
        fails the reservation is given back

        :return: why it did not start, to tell the peer
        """
        record = attempt.transfer
        try:
            self.attempts.launch(attempt)
            self.move(record, TransferState.CONNECTING, step=AttemptStep.NEGOTIATING, attempt=attempt)
            return None

        except ScopeClosedError:
            reason = REASON_QUEUED

        except Exception:
            logger.exception("%s : failed to start", record)
            reason = REASON_CANCELLED

        self.attempts.abandon(attempt)
        self._recover_admission(record)
        return reason

    def _recover_admission(self, record: TransferRecord) -> None:
        """The state changed and something after it failed: the transfer is
        not left connecting without a worker, it waits in the queue again
        """
        if record.removed or record.state is not TransferState.CONNECTING:
            return

        try:
            self.move(record, TransferState.QUEUED)

        except Exception:
            logger.exception("%s : failed to requeue", record)


def refuse(connection: MessageConnection, ticket: int, reason: str) -> None:
    """Tell the peer that its request to transfer a file is not taken"""
    send_if_connected(
        connection,
        m.PeerTransferReply.Request(ticket=ticket, allowed=False, reason=reason),
        what=f"refusal of ticket {ticket}",
    )
