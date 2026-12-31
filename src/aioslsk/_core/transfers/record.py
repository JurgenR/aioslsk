"""What is kept of a transfer and the rules for changing its state

A transfer is always in one *phase*. That is its state together with what runs
for it at that moment, and the state that users of the library see follows
from it:

==================  ================  ============================
State               Phase             What it holds
==================  ================  ============================
``QUEUED``          ``Waiting``       What it waits for, and the
                                      timer if that is a delay
``QUEUED``          ``Requested``     The request to the peer, and
                                      the place in its queue
``CONNECTING``      ``Connecting``    The try and its step
``TRANSFERRING``    ``Transferring``  The same try
``PAUSED``          The state itself  Nothing, for nothing runs
``COMPLETE``        The state itself  The same
``FAILED``          The state itself  The same
``ABORTED``         The state itself  The same
==================  ================  ============================

An upload is never ``Requested``: we ask nobody for it. A new phase replaces
the old one with everything in it, so what comes late is recognised because
its phase is not the current one

The record joins the data, which is stored, and the activity, which is what a
snapshot shows of the try in progress, with the lock of the transfer. Of the
phase only the state is stored. The record is internal and mutable, only the
:class:`.TransferService` changes it. A change of state is prepared on a copy:
when the store refuses it, what runs goes on. Handles and events see a
:class:`.TransferSnapshot`, which is built from the record at the moment
something is published
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Literal, Protocol

from ..._model.enums import (
    AttemptStep,
    QueueLocation,
    TransferDirection,
    TransferState,
)
from ..._model.transfers import FailureInfo, QueueInfo, RetryInfo, TransferSnapshot
from ..._model.types import TransferId
from ..._util.clock import epoch_to_datetime
from ..._util.log import LogFields
from ..._util.text import on_one_line

__all__ = [
    'ACTIVE',
    'FINISHED',
    'RECOVERABLE_COMPLETE',
    'TRANSITIONS',
    'Attempt',
    'Connecting',
    'InvalidTransition',
    'Phase',
    'Requested',
    'TransferActivity',
    'TransferData',
    'TransferRecord',
    'Transferring',
    'Waiting',
    'phase_for',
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
"""The states that go back to ``QUEUED`` by starting over. An upload only does
that when it is complete and the user asks for the file again
"""
ACTIVE: frozenset[TransferState] = frozenset({S.CONNECTING, S.TRANSFERRING})
FINISHED: frozenset[TransferState] = frozenset({S.COMPLETE, S.FAILED, S.ABORTED})


@dataclass(slots=True, eq=False, kw_only=True)
class _Queued:
    """What the phases of a ``QUEUED`` transfer have in common"""

    queue: QueueInfo = field(default_factory=lambda: QueueInfo(QueueLocation.LOCAL))


@dataclass(slots=True, eq=False)
class _Active:
    """What the phases of a transfer with a try in progress have in common"""

    attempt: Attempt | None = None
    step: AttemptStep | None = None


class Attempt(Protocol):
    """What the record keeps of the try in progress. What it does and the
    connections that it holds are not the business of the record
    """

    requested_again: bool
    """The user asked for the upload again during the try"""
    peer_refusal: str | None
    """What the peer said when it refused the file during the try"""


class InvalidTransition(Exception):
    """A change of state that the table does not allow, a bug of the caller"""

    def __init__(self, record: TransferRecord, to: TransferState, detail: str = '') -> None:
        if to is record.state and detail:
            message = f"transfer {record.id} is {to.value}"

        else:
            message = f"transfer {record.id} cannot go from {record.state.value} to {to.value}"

        super().__init__(f"{message} : {detail}" if detail else message)
        self.record: TransferRecord = record
        self.to: TransferState = to


@dataclass(slots=True, eq=False)
class Waiting(_Queued):
    """Nothing is asked for: the transfer waits for the user to come online,
    for a slot or for a delay after a failure
    """

    timer: asyncio.Task[None] | None = None
    """Runs while the transfer waits for a delay"""


@dataclass(slots=True, eq=False)
class Requested(_Queued):
    """We asked the peer for the download. It stays in this phase when the
    request is sent, until the peer offers the file or drops it
    """

    record: TransferRecord
    cancelled: bool = False
    """The request does not count any more, whatever becomes of sending it"""


class Connecting(_Active):
    """A try has begun and no byte was moved yet"""

    __slots__ = ()


class Transferring(_Active):
    """The bytes move, in the same try"""

    __slots__ = ()


# Nothing runs for these, the state says it all
Idle = Literal[S.PAUSED, S.COMPLETE, S.FAILED, S.ABORTED]
Phase = Waiting | Requested | Connecting | Transferring | Idle


def phase_for(state: TransferState) -> Phase:
    """The phase that a transfer begins a state with"""
    if state is S.QUEUED:
        return Waiting()

    if state is S.CONNECTING:
        return Connecting()

    if state is S.TRANSFERRING:
        return Transferring()

    return state


@dataclass(slots=True, eq=False)
class TransferData:
    """What is stored of a transfer, and its state

    Times are seconds since the epoch. Paths are absolute
    """

    id: TransferId
    direction: TransferDirection
    username: str
    remote_path: str
    created_at: float
    phase: Phase = field(default_factory=Waiting)
    size: int | None = None
    retry: RetryInfo = field(default_factory=lambda: RetryInfo(attempts=0))
    failure: FailureInfo | None = None
    started_at: float | None = None
    finished_at: float | None = None
    directory_override: str | None = None
    filename_override: str | None = None
    layout_dir: str | None = None
    incomplete_path: Path | None = None
    partial_size: int | None = None
    """The announced size that the partial data belongs to"""
    finalisation: str | None = None
    local_path: Path | None = None

    @property
    def state(self) -> TransferState:
        phase = self.phase
        if isinstance(phase, _Queued):
            return S.QUEUED

        if isinstance(phase, Connecting):
            return S.CONNECTING

        if isinstance(phase, Transferring):
            return S.TRANSFERRING

        return phase


@dataclass(slots=True, eq=False)
class TransferActivity:
    """What a snapshot shows of the try in progress

    Only ``bytes_transferred`` is stored, with every change of the state
    """

    speed: float = 0.0
    bytes_transferred: int = 0
    """What is known to be received. After a start it is what was stored last,
    until the storage tells what there is
    """
    generation: int = 0
    """Goes up when what was received so far is given up, or is replaced"""
    counted: bool = False
    """The storage told what was received in this run of the client"""
    version: object = None
    """Of the finished file, as the storage tells it"""
    ignore_positions: bool = False
    """The peer does not have the file in its queue any more: a place that
    comes is of the past until we ask again
    """


@dataclass(slots=True, eq=False)
class TransferRecord:
    """A transfer: its data, its activity and its lock

    The record is what the service indexes and what a handle looks up. It is
    not a copy: whoever holds one sees the transfer change, and ``removed``
    tells that it is not the service's any more. Its data and activity are
    replaced when the state changes, so nobody keeps those
    """

    data: TransferData
    activity: TransferActivity = field(default_factory=TransferActivity)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)
    removed: bool = False
    followed: bool = False
    """The service holds a reason to follow the user for this transfer"""

    @property
    def phase(self) -> Phase:
        return self.data.phase

    @property
    def attempt(self) -> Attempt | None:
        phase = self.phase
        return phase.attempt if isinstance(phase, _Active) else None

    @property
    def step(self) -> AttemptStep | None:
        phase = self.phase
        return phase.step if isinstance(phase, _Active) else None

    @property
    def queue(self) -> QueueInfo | None:
        phase = self.phase
        return phase.queue if isinstance(phase, _Queued) else None

    def __repr__(self) -> str:
        record = self.data
        return f"<TransferRecord {record.id} {record.direction.value} {record.state.value} {record.username!r}>"

    def __str__(self) -> str:
        """The transfer in a log, made when the line is written"""
        record = self.data
        what = f"{record.direction.value} {record.id} of {on_one_line(record.remote_path)}"
        return f"{what} {'from' if record.direction is TransferDirection.DOWNLOAD else 'to'} {record.username}"

    def log_fields(self) -> LogFields:
        record = self.data
        return {
            'transfer_id': record.id,
            'direction': record.direction.value,
            'username': record.username,
            'remote_path': record.remote_path,
            'state': record.state.value,
        }

    @property
    def id(self) -> TransferId:
        return self.data.id

    @property
    def direction(self) -> TransferDirection:
        return self.data.direction

    @property
    def username(self) -> str:
        return self.data.username

    @property
    def remote_path(self) -> str:
        return self.data.remote_path

    @property
    def state(self) -> TransferState:
        return self.data.state

    @property
    def available(self) -> int:
        """The bytes from the start of the file that are known to be stored"""
        data = self.data
        if data.state is S.COMPLETE:
            return data.size or 0

        # The peer can announce another size while the old data is there
        return self.activity.bytes_transferred if data.partial_size == data.size else 0

    @property
    def key(self) -> tuple[str, str, TransferDirection]:
        """What makes a transfer the same one, as a request for it sees it"""
        record = self.data
        return record.username, record.remote_path, record.direction


def transition(
    record: TransferRecord,
    to: TransferState,
    now: float,
    failure: FailureInfo | None = None,
    *,
    recovering: bool = False,
    start_over: bool = False,
) -> TransferState:
    """Move ``record`` to ``to``, the only place that changes a state

    Checks the table, sets the state and what goes with it (the times, the
    queue, a failure, the delay of a retry that a resume cancels), and
    returns the state it came from. Nothing is awaited and nothing is
    published, that is up to the caller. Only the service calls it

    :param failure: why the transfer failed, required for ``FAILED``
    :param recovering: a recovery found the finished file of a transfer that
        is paused or failed: it may go to ``COMPLETE`` from there, and from
        nowhere else than the table says
    :param start_over: nothing of the previous run counts any more. A transfer
        that is complete or aborted always starts over, one that failed
        continues unless this is set
    :raise InvalidTransition: the table does not allow the change, the record
        is left as it was
    """
    data = record.data
    activity = record.activity
    previous = data.state
    caught_up = recovering and to is S.COMPLETE and previous in RECOVERABLE_COMPLETE
    if to not in TRANSITIONS[previous] and not caught_up:
        raise InvalidTransition(record, to)

    if previous is S.ABORTED and data.direction is TransferDirection.UPLOAD:
        raise InvalidTransition(record, to, "an upload that was aborted does not start over")

    if (to is S.FAILED) != (failure is not None):
        raise ValueError("a failure is given when the transfer goes to FAILED, and only then")

    if start_over and (previous not in FINISHED or to is not S.QUEUED):
        raise InvalidTransition(record, to, "only a transfer that is over starts over")

    if to is S.TRANSFERRING:
        data.phase = Transferring(record.attempt, record.step)

    else:
        data.phase = phase_for(to)

    if to in FINISHED:
        data.finished_at = now

    else:
        data.finished_at = None

    if to is S.FAILED:
        data.failure = failure

    elif previous is S.FAILED:
        data.failure = None

    if to is S.TRANSFERRING and data.started_at is None:
        data.started_at = now

    if to not in ACTIVE:
        activity.speed = 0.0

    if start_over or (previous in RESTARTABLE and to is S.QUEUED):
        _start_over(record)

    elif previous is S.FAILED and to is S.QUEUED:
        # Whoever resumes gives it all its tries again
        data.retry = replace(data.retry, attempts=0, next_attempt_at=None)

    elif data.retry.next_attempt_at is not None:
        # The delay was for the state that is left: nothing is tried while a
        # transfer is paused, and whoever resumes does not want to wait. It is
        # cleared here so the row and the event that follow carry the decision
        data.retry = replace(data.retry, next_attempt_at=None)

    return previous


def _start_over(record: TransferRecord) -> None:
    """Forget what the previous run left: the data of a restart is new"""
    data = record.data
    data.started_at = None
    data.failure = None
    data.retry = RetryInfo(attempts=0)
    data.incomplete_path = None
    data.partial_size = None
    data.finalisation = None
    if data.direction is TransferDirection.DOWNLOAD:
        # Of an upload these are of the shared file, which is ours
        data.size = None
        data.local_path = None

    record.activity.bytes_transferred = 0
    record.activity.generation += 1
    record.activity.version = None


def snapshot_of(record: TransferRecord, destination: Path | None = None) -> TransferSnapshot:
    """A copy of the record, as a handle or an event shows it

    :param destination: the planned final path, which the record does not
        know: it depends on the settings of the moment
    """
    data = record.data
    activity = record.activity
    return TransferSnapshot(
        id=data.id,
        direction=data.direction,
        username=data.username,
        remote_path=data.remote_path,
        state=data.state,
        size=data.size,
        bytes_transferred=activity.bytes_transferred,
        speed=activity.speed,
        destination=destination,
        incomplete_path=data.incomplete_path,
        local_path=data.local_path,
        queue=record.queue,
        retry=data.retry,
        failure=data.failure,
        created_at=epoch_to_datetime(data.created_at),
        started_at=None if data.started_at is None else epoch_to_datetime(data.started_at),
        finished_at=None if data.finished_at is None else epoch_to_datetime(data.finished_at),
        connecting_step=record.step,
    )
