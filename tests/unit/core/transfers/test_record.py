"""The state table of a transfer and what a change of state does to a record"""

from datetime import timezone

import pytest

from aioslsk._core.transfers.record import (
    TRANSITIONS,
    InvalidTransition,
    TransferRecord,
    snapshot_of,
    transition,
)
from aioslsk._model.enums import (
    AttemptStep,
    QueueLocation,
    TransferDirection,
    TransferFailure,
    TransferState,
)
from aioslsk._model.transfers import FailureInfo, RetryInfo
from aioslsk._model.types import TransferId

S = TransferState
D = TransferDirection
FAILURE = FailureInfo(TransferFailure.REMOTE_REJECTED, 'Banned', 'the peer said no')

# 04 D.2, written out once more so that a change of the table is a change here
ALLOWED: set[tuple[TransferState, TransferState]] = {
    (S.QUEUED, S.CONNECTING),
    (S.QUEUED, S.PAUSED),
    (S.QUEUED, S.COMPLETE),
    (S.QUEUED, S.FAILED),
    (S.QUEUED, S.ABORTED),
    (S.CONNECTING, S.QUEUED),
    (S.CONNECTING, S.TRANSFERRING),
    (S.CONNECTING, S.PAUSED),
    (S.CONNECTING, S.COMPLETE),
    (S.CONNECTING, S.FAILED),
    (S.CONNECTING, S.ABORTED),
    (S.TRANSFERRING, S.QUEUED),
    (S.TRANSFERRING, S.PAUSED),
    (S.TRANSFERRING, S.COMPLETE),
    (S.TRANSFERRING, S.FAILED),
    (S.TRANSFERRING, S.ABORTED),
    (S.PAUSED, S.QUEUED),
    (S.PAUSED, S.FAILED),
    (S.PAUSED, S.ABORTED),
    (S.COMPLETE, S.QUEUED),
    (S.FAILED, S.QUEUED),
    (S.FAILED, S.ABORTED),
    (S.ABORTED, S.QUEUED),
}


def make(state: TransferState = S.QUEUED, direction: TransferDirection = D.DOWNLOAD) -> TransferRecord:
    return TransferRecord(
        id=TransferId(7),
        direction=direction,
        username='alice',
        remote_path='@@a\\x.flac',
        created_at=1000.0,
        state=state,
    )


def go(record: TransferRecord, to: TransferState, now: float = 2000.0) -> TransferState:
    return transition(record, to, now, FAILURE if to is S.FAILED else None)


@pytest.mark.parametrize('previous', list(S))
@pytest.mark.parametrize('to', list(S))
def test_the_table_is_the_one_of_the_design(previous: TransferState, to: TransferState) -> None:
    record = make(previous)

    if (previous, to) in ALLOWED:
        assert go(record, to) is previous
        assert record.state is to

    else:
        with pytest.raises(InvalidTransition):
            go(record, to)

        assert record.state is previous


def test_the_table_has_no_other_entries() -> None:
    assert {(a, b) for a, targets in TRANSITIONS.items() for b in targets} == ALLOWED


@pytest.mark.parametrize('previous', [S.COMPLETE, S.ABORTED])
def test_an_upload_does_not_start_over(previous: TransferState) -> None:
    record = make(previous, D.UPLOAD)

    with pytest.raises(InvalidTransition, match='start over'):
        go(record, S.QUEUED)

    assert record.state is previous


def test_a_failed_upload_can_be_queued_again() -> None:
    record = make(S.FAILED, D.UPLOAD)

    go(record, S.QUEUED)

    assert record.state is S.QUEUED


def test_a_failure_goes_with_failed_and_only_with_failed() -> None:
    record = make(S.TRANSFERRING)

    with pytest.raises(ValueError):
        transition(record, S.FAILED, 2000.0)

    with pytest.raises(ValueError):
        transition(record, S.QUEUED, 2000.0, FAILURE)

    assert record.state is S.TRANSFERRING
    assert record.failure is None


def test_a_refused_change_leaves_the_record_alone() -> None:
    record = make(S.COMPLETE)
    record.finished_at = 1500.0

    with pytest.raises(InvalidTransition):
        go(record, S.PAUSED)

    assert (record.state, record.finished_at) == (S.COMPLETE, 1500.0)


class TestFields:
    def test_failing_sets_the_failure_and_the_time(self) -> None:
        record = make(S.CONNECTING)

        go(record, S.FAILED, 1234.0)

        assert record.failure == FAILURE
        assert record.finished_at == pytest.approx(1234.0)

    def test_leaving_failed_forgets_the_failure(self) -> None:
        record = make(S.FAILED)
        record.failure = FAILURE
        record.finished_at = 1500.0

        go(record, S.QUEUED)

        assert record.failure is None
        assert record.finished_at is None

    @pytest.mark.parametrize('to', [S.COMPLETE, S.ABORTED])
    def test_a_finished_transfer_has_a_time(self, to: TransferState) -> None:
        record = make(S.TRANSFERRING)

        go(record, to, 1234.0)

        assert record.finished_at == pytest.approx(1234.0)

    def test_the_first_byte_of_the_first_try_sets_the_start(self) -> None:
        record = make(S.CONNECTING)
        go(record, S.TRANSFERRING, 1100.0)
        go(record, S.QUEUED, 1200.0)
        go(record, S.CONNECTING, 1300.0)
        go(record, S.TRANSFERRING, 1400.0)

        assert record.started_at == pytest.approx(1100.0)

    def test_waiting_has_a_queue_and_nothing_else_has(self) -> None:
        record = make(S.CONNECTING)
        record.step = AttemptStep.NEGOTIATING
        record.speed = 10.0

        go(record, S.QUEUED)

        assert record.queue is not None
        assert record.queue.where is QueueLocation.REMOTE
        assert (record.step, record.speed) == (None, 0.0)

        go(record, S.CONNECTING)

        assert record.queue is None

    def test_an_upload_waits_in_our_queue(self) -> None:
        record = make(S.PAUSED, D.UPLOAD)

        go(record, S.QUEUED)

        assert record.queue is not None
        assert record.queue.where is QueueLocation.LOCAL

    def test_the_step_stays_while_transferring(self) -> None:
        record = make(S.CONNECTING)
        record.step = AttemptStep.EXCHANGING_OFFSET

        go(record, S.TRANSFERRING)

        assert record.step is AttemptStep.EXCHANGING_OFFSET

    def test_resuming_keeps_the_partial_data(self) -> None:
        record = make(S.FAILED)
        record.size = 100
        record.bytes_transferred = 40
        record.partial_size = 100
        record.generation = 2

        go(record, S.QUEUED)

        assert (record.size, record.bytes_transferred, record.partial_size) == (100, 40, 100)
        assert record.generation == 2


@pytest.mark.parametrize('previous', [S.COMPLETE, S.ABORTED])
def test_a_restart_forgets_the_previous_run(previous: TransferState) -> None:
    record = make(previous)
    record.size = 100
    record.bytes_transferred = 100
    record.started_at = 1100.0
    record.partial_size = 100
    record.retry = RetryInfo(attempts=3, last_failure=TransferFailure.INTERRUPTED)
    record.generation = 1

    go(record, S.QUEUED)

    assert record.state is S.QUEUED
    assert (record.size, record.bytes_transferred, record.started_at, record.partial_size) == (None, 0, None, None)
    assert record.retry == RetryInfo(attempts=0)
    assert (record.incomplete_path, record.local_path, record.finalisation) == (None, None, None)
    assert record.generation == 2


def test_the_snapshot_is_a_copy_of_what_the_record_says() -> None:
    record = make(S.TRANSFERRING)
    record.size = 100
    record.bytes_transferred = 25
    record.started_at = 1100.0
    record.step = AttemptStep.TRANSFERRING

    snapshot = snapshot_of(record)
    record.bytes_transferred = 50

    assert snapshot.id == 7
    assert (snapshot.state, snapshot.size, snapshot.bytes_transferred) == (S.TRANSFERRING, 100, 25)
    assert snapshot.connecting_step is AttemptStep.TRANSFERRING
    assert snapshot.created_at.tzinfo is timezone.utc
    assert snapshot.created_at.timestamp() == pytest.approx(1000.0)
    assert snapshot.started_at is not None and snapshot.started_at.timestamp() == pytest.approx(1100.0)
    assert snapshot.finished_at is None


def test_records_are_compared_by_identity() -> None:
    assert make() != make()
