"""What the snapshot of a transfer has to be, with every field of it

A test only names what is special about its transfer. The rest follows from the
state: a complete one has all its bytes and nothing that it waits for. Compare
with ``==``, pytest then shows the fields that are different::

    assert transfer.snapshot() == a_download(
        TransferState.COMPLETE, SONG, destination=downloads / 'song.flac', size=len(DATA)
    )

What cannot be known is a matcher, such as the time that it was created
"""

from __future__ import annotations

from datetime import UTC
from pathlib import Path
from typing import Any

from dirty_equals import FunctionCheck, IsFloat, IsInt, IsNow, IsPositiveInt

from aioslsk import AttemptStep, QueueInfo, QueueLocation, RetryInfo, TransferDirection, TransferSnapshot, TransferState

RECENT: int = 60
"""Seconds, more than a test takes"""
INCOMPLETE: str = '.incomplete'
STARTED: frozenset[TransferState] = frozenset(
    {TransferState.TRANSFERRING, TransferState.PAUSED, TransferState.COMPLETE}
)
"""States that have a start time, the others only when bytes were transferred"""
FINISHED: frozenset[TransferState] = frozenset({TransferState.COMPLETE, TransferState.FAILED, TransferState.ABORTED})


def recently() -> Any:
    return IsNow(tz=UTC, delta=RECENT)


def a_part_of(size: int | None) -> Any:
    """Some of the bytes, not none and not all"""
    return IsInt(gt=0, lt=size)


def partial_data_of(destination: Path) -> Any:
    """The file that a download is kept in until it is complete"""

    def is_partial_data(path: Path) -> bool:
        return path.parent == destination.parent / INCOMPLETE and path.name.endswith(destination.name)

    return FunctionCheck(is_partial_data)


def a_download(
    state: TransferState, remote_path: str, *, destination: Path, username: str = 'alice', **fields: Any
) -> TransferSnapshot:
    """
    :param fields: the other fields of the snapshot, when they are not what the
        state says
    """
    is_complete = state is TransferState.COMPLETE
    expected = _by_state(state, fields)
    is_partial = expected['bytes_transferred'] != 0 and not is_complete
    return TransferSnapshot(
        **{
            'direction': TransferDirection.DOWNLOAD,
            'username': username,
            'remote_path': remote_path,
            'destination': destination,
            'incomplete_path': partial_data_of(destination) if is_partial else None,
            'local_path': destination if is_complete else None,
            **expected,
        }
    )


def an_upload(
    state: TransferState, remote_path: str, *, local_path: Path, username: str = 'bob', **fields: Any
) -> TransferSnapshot:
    """
    :param fields: the other fields of the snapshot, when they are not what the
        state says
    """
    return TransferSnapshot(
        **{
            'direction': TransferDirection.UPLOAD,
            'username': username,
            'remote_path': remote_path,
            'destination': None,
            'incomplete_path': None,
            'local_path': local_path,
            **_by_state(state, fields),
        }
    )


def times_are_in_order(snapshot: TransferSnapshot) -> bool:
    times = [time for time in (snapshot.created_at, snapshot.started_at, snapshot.finished_at) if time is not None]
    return times == sorted(times)


def _by_state(state: TransferState, fields: dict[str, Any]) -> dict[str, Any]:
    size = fields.get('size')
    is_transferring = state is TransferState.TRANSFERRING
    if state is TransferState.COMPLETE:
        transferred: Any = size

    elif is_transferring or state is TransferState.PAUSED:
        transferred = a_part_of(size)

    else:
        transferred = 0

    transferred = fields.get('bytes_transferred', transferred)
    return {
        'id': IsPositiveInt,
        'state': state,
        'size': None,
        'bytes_transferred': transferred,
        'speed': IsFloat(ge=0) if is_transferring else 0.0,
        'queue': QueueInfo(QueueLocation.LOCAL) if state is TransferState.QUEUED else None,
        'retry': RetryInfo(attempts=0),
        'failure': None,
        'created_at': recently(),
        'started_at': recently() if state in STARTED or transferred != 0 else None,
        'finished_at': recently() if state in FINISHED else None,
        'connecting_step': AttemptStep.TRANSFERRING if is_transferring else None,
        **fields,
    }
