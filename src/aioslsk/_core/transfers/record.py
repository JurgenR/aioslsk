"""The record of a transfer and the rules for changing its state

A record is internal and mutable, only the :class:`TransferService` changes
it. Handles and events see a :class:`TransferSnapshot`, which is built from the
record at the moment something is published
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path

from ..._model.enums import (
    AttemptStep,
    QueueLocation,
    TransferDirection,
    TransferState,
)
from ..._model.transfers import FailureInfo, QueueInfo, RetryInfo, TransferSnapshot
from ..._model.types import TransferId

__all__ = [
    'RECOVERABLE_COMPLETE',
    'TRANSITIONS',
    'InvalidTransition',
    'TransferRecord',
    'snapshot_of',
    'transition',
]

S = TransferState

TRANSITIONS: dict[TransferState, frozenset[TransferState]] = {
    S.QUEUED: frozenset({S.CONNECTING, S.PAUSED, S.COMPLETE, S.FAILED, S.ABORTED}),
    S.CONNECTING: frozenset({S.QUEUED, S.TRANSFERRING, S.PAUSED, S.COMPLETE, S.FAILED, S.ABORTED}),
    S.TRANSFERRING: frozenset({S.QUEUED, S.PAUSED, S.COMPLETE, S.FAILED, S.ABORTED}),
    S.PAUSED: frozenset({S.QUEUED, S.FAILED, S.ABORTED}),
    S.COMPLETE: frozenset({S.QUEUED}),
    S.FAILED: frozenset({S.QUEUED, S.ABORTED}),
    S.ABORTED: frozenset({S.QUEUED}),
}
"""Where a transfer can go from each state"""

RECOVERABLE_COMPLETE: frozenset[TransferState] = frozenset({S.PAUSED, S.FAILED})
"""The states that a recovery may complete when it finds the file in its place.
This is not a move of the user: the state only catches up with the disk
"""
RESTARTABLE: frozenset[TransferState] = frozenset({S.COMPLETE, S.ABORTED})
"""The states that go back to ``QUEUED`` by starting over, for downloads only"""
ACTIVE: frozenset[TransferState] = frozenset({S.CONNECTING, S.TRANSFERRING})
FINISHED: frozenset[TransferState] = frozenset({S.COMPLETE, S.FAILED, S.ABORTED})


class InvalidTransition(Exception):
    """A change of state that the table does not allow, a bug of the caller"""

    def __init__(self, record: TransferRecord, to: TransferState, detail: str = '') -> None:
        message = f"transfer {record.id} cannot go from {record.state.value} to {to.value}"
        super().__init__(f"{message} : {detail}" if detail else message)
        self.record: TransferRecord = record
        self.to: TransferState = to


@dataclass(slots=True, eq=False)
class TransferRecord:
    """Everything the library knows of one transfer

    Times are seconds since the epoch. Paths are absolute
    """

    id: TransferId
    direction: TransferDirection
    username: str
    remote_path: str
    created_at: float
    state: TransferState = S.QUEUED
    size: int | None = None
    bytes_transferred: int = 0
    speed: float = 0.0
    queue: QueueInfo | None = None
    retry: RetryInfo = field(default_factory=lambda: RetryInfo(attempts=0))
    failure: FailureInfo | None = None
    started_at: float | None = None
    finished_at: float | None = None
    step: AttemptStep | None = None
    """The step of the try in progress, ``None`` while there is none"""
    directory_override: str | None = None
    filename_override: str | None = None
    layout_dir: str | None = None
    incomplete_path: Path | None = None
    partial_size: int | None = None
    """The announced size that the partial data belongs to"""
    finalisation: str | None = None
    local_path: Path | None = None
    generation: int = 0
    """Goes up each time the transfer starts over, so a reader can tell that
    the data it follows is gone
    """
    removed: bool = False

    def __post_init__(self) -> None:
        # A transfer that is created or loaded as queued waits like one that
        # was moved there
        if self.queue is None and self.state is S.QUEUED:
            self.queue = _waiting_queue(self.direction)

    def __repr__(self) -> str:
        return f"<TransferRecord {self.id} {self.direction.value} {self.state.value} {self.username!r}>"

    @property
    def key(self) -> tuple[str, str, TransferDirection]:
        """What makes a transfer the same one, as a request for it sees it"""
        return self.username, self.remote_path, self.direction


def _waiting_queue(direction: TransferDirection) -> QueueInfo:
    where = QueueLocation.REMOTE if direction is TransferDirection.DOWNLOAD else QueueLocation.LOCAL
    return QueueInfo(where=where)


def transition(
    record: TransferRecord,
    to: TransferState,
    now: float,
    failure: FailureInfo | None = None,
    *,
    recovering: bool = False,
) -> TransferState:
    """Move ``record`` to ``to``, the only place that changes a state

    Checks the table, sets the state and what goes with it (the times, the
    queue, a failure, the delay of a retry that a resume cancels), and
    returns the state it came from. Nothing is awaited and nothing is
    published, that is up to the caller

    :param failure: why the transfer failed, required for ``FAILED``
    :param recovering: a recovery found the finished file of a transfer that
        is paused or failed: it may go to ``COMPLETE`` from there, and from
        nowhere else than the table says
    :raise InvalidTransition: the table does not allow the change, the record
        is left as it was
    """
    previous = record.state
    caught_up = recovering and to is S.COMPLETE and previous in RECOVERABLE_COMPLETE
    if to not in TRANSITIONS[previous] and not caught_up:
        raise InvalidTransition(record, to)

    if previous in RESTARTABLE and record.direction is not TransferDirection.DOWNLOAD:
        raise InvalidTransition(record, to, "only a download can start over")

    if (to is S.FAILED) != (failure is not None):
        raise ValueError("a failure is given when the transfer goes to FAILED, and only then")

    record.state = to

    if to in FINISHED:
        record.finished_at = now
    else:
        record.finished_at = None

    if to is S.FAILED:
        record.failure = failure
    elif previous is S.FAILED:
        record.failure = None

    if to is S.TRANSFERRING and record.started_at is None:
        record.started_at = now

    if to is S.QUEUED:
        record.queue = _waiting_queue(record.direction)
    else:
        record.queue = None

    if to not in ACTIVE:
        record.step = None
        record.speed = 0.0

    if previous in RESTARTABLE and to is S.QUEUED:
        _start_over(record)

    elif previous is S.PAUSED and to is S.QUEUED and record.retry.next_attempt_at is not None:
        # Whoever resumes does not want to wait for the delay. It is cleared
        # here so the row and the event that follow carry the decision
        record.retry = replace(record.retry, next_attempt_at=None)

    return previous


def _start_over(record: TransferRecord) -> None:
    """Forget what the previous run left: the data of a restart is new"""
    record.generation += 1
    record.size = None
    record.bytes_transferred = 0
    record.started_at = None
    record.failure = None
    record.retry = RetryInfo(attempts=0)
    record.incomplete_path = None
    record.partial_size = None
    record.finalisation = None
    record.local_path = None


def _datetime(value: float | None) -> datetime | None:
    return None if value is None else datetime.fromtimestamp(value, tz=timezone.utc)


def snapshot_of(record: TransferRecord, destination: Path | None = None) -> TransferSnapshot:
    """A copy of the record, as a handle or an event shows it

    :param destination: the planned final path, which the record does not
        know: it depends on the settings of the moment
    """
    created_at = _datetime(record.created_at)
    assert created_at is not None
    return TransferSnapshot(
        id=record.id,
        direction=record.direction,
        username=record.username,
        remote_path=record.remote_path,
        state=record.state,
        size=record.size,
        bytes_transferred=record.bytes_transferred,
        speed=record.speed,
        destination=destination,
        incomplete_path=record.incomplete_path,
        local_path=record.local_path,
        queue=record.queue,
        retry=record.retry,
        failure=record.failure,
        created_at=created_at,
        started_at=_datetime(record.started_at),
        finished_at=_datetime(record.finished_at),
        connecting_step=record.step,
    )
