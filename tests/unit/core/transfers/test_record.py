"""The state table of a transfer and what a change of state does to a record"""

from pathlib import Path
from datetime import datetime, timezone

import pytest

from aioslsk._core.transfers.record import Connecting, Transferring, phase_for
from aioslsk._core.transfers.record import (
    TRANSITIONS,
    InvalidTransition,
    TransferData,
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
        TransferData(
            id=TransferId(7),
            direction=direction,
            username='alice',
            remote_path='@@a\\x.flac',
            created_at=1000.0,
            phase=phase_for(state),
        )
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


def test_an_upload_that_was_aborted_does_not_start_over() -> None:
    record = make(S.ABORTED, D.UPLOAD)

    with pytest.raises(InvalidTransition, match='start over'):
        go(record, S.QUEUED)

    assert record.state is S.ABORTED


def test_a_complete_upload_that_starts_over_keeps_its_file() -> None:
    record = make(S.COMPLETE, D.UPLOAD)
    record.data.local_path, record.data.size = Path('/shared/file'), 5
    record.activity.bytes_transferred = 5

    go(record, S.QUEUED)

    assert (record.state, record.data.local_path, record.data.size) == (S.QUEUED, Path('/shared/file'), 5)
    assert record.activity.bytes_transferred == 0 and record.data.finished_at is None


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
    assert record.data.failure is None


def test_a_refused_change_leaves_the_record_alone() -> None:
    record = make(S.COMPLETE)
    record.data.finished_at = 1500.0

    with pytest.raises(InvalidTransition):
        go(record, S.PAUSED)

    assert (record.state, record.data.finished_at) == (S.COMPLETE, 1500.0)


class TestFields:
    def test_failing_sets_the_failure_and_the_time(self) -> None:
        record = make(S.CONNECTING)

        go(record, S.FAILED, 1234.0)

        assert record.data.failure == FAILURE
        assert record.data.finished_at == pytest.approx(1234.0)

    def test_leaving_failed_forgets_the_failure(self) -> None:
        record = make(S.FAILED)
        record.data.failure = FAILURE
        record.data.finished_at = 1500.0

        go(record, S.QUEUED)

        assert record.data.failure is None
        assert record.data.finished_at is None

    @pytest.mark.parametrize('to', [S.COMPLETE, S.ABORTED])
    def test_a_finished_transfer_has_a_time(self, to: TransferState) -> None:
        record = make(S.TRANSFERRING)

        go(record, to, 1234.0)

        assert record.data.finished_at == pytest.approx(1234.0)

    def test_the_first_byte_of_the_first_try_sets_the_start(self) -> None:
        record = make(S.CONNECTING)
        go(record, S.TRANSFERRING, 1100.0)
        go(record, S.QUEUED, 1200.0)
        go(record, S.CONNECTING, 1300.0)
        go(record, S.TRANSFERRING, 1400.0)

        assert record.data.started_at == pytest.approx(1100.0)

    def test_waiting_has_a_queue_and_nothing_else_has(self) -> None:
        record = make(S.CONNECTING)
        assert isinstance(record.phase, Connecting | Transferring)
        record.phase.step = AttemptStep.NEGOTIATING
        record.activity.speed = 10.0

        go(record, S.QUEUED)

        assert record.queue is not None
        assert record.queue.where is QueueLocation.LOCAL
        assert (record.step, record.activity.speed) == (None, 0.0)

        go(record, S.CONNECTING)

        assert record.queue is None

    def test_an_upload_waits_in_our_queue(self) -> None:
        record = make(S.PAUSED, D.UPLOAD)

        go(record, S.QUEUED)

        assert record.queue is not None
        assert record.queue.where is QueueLocation.LOCAL

    def test_the_step_stays_while_transferring(self) -> None:
        record = make(S.CONNECTING)
        assert isinstance(record.phase, Connecting | Transferring)
        record.phase.step = AttemptStep.EXCHANGING_OFFSET

        go(record, S.TRANSFERRING)

        assert record.step is AttemptStep.EXCHANGING_OFFSET

    def test_resuming_keeps_the_partial_data(self) -> None:
        record = make(S.FAILED)
        record.data.size = 100
        record.activity.bytes_transferred = 40
        record.data.partial_size = 100

        go(record, S.QUEUED)

        assert (record.data.size, record.activity.bytes_transferred, record.data.partial_size) == (100, 40, 100)


def test_resuming_a_paused_transfer_cancels_the_delay_of_its_retry() -> None:
    record = make(S.PAUSED)
    when = datetime(2026, 1, 1, tzinfo=timezone.utc)
    record.data.retry = RetryInfo(attempts=2, next_attempt_at=when, last_failure=TransferFailure.INTERRUPTED)

    go(record, S.QUEUED)

    assert record.data.retry == RetryInfo(attempts=2, next_attempt_at=None, last_failure=TransferFailure.INTERRUPTED)


def test_nothing_is_tried_at_a_time_while_a_transfer_is_paused() -> None:
    record = make(S.QUEUED)
    when = datetime(2026, 1, 1, tzinfo=timezone.utc)
    record.data.retry = RetryInfo(attempts=2, next_attempt_at=when, last_failure=TransferFailure.INTERRUPTED)

    go(record, S.PAUSED)

    assert record.data.retry == RetryInfo(attempts=2, next_attempt_at=None, last_failure=TransferFailure.INTERRUPTED)


def test_resuming_a_failed_transfer_gives_it_all_its_tries() -> None:
    record = make(S.FAILED)
    record.data.retry = RetryInfo(attempts=3, last_failure=TransferFailure.INTERRUPTED)

    go(record, S.QUEUED)

    assert record.data.retry == RetryInfo(attempts=0, next_attempt_at=None, last_failure=TransferFailure.INTERRUPTED)


@pytest.mark.parametrize('previous', [S.COMPLETE, S.ABORTED])
def test_a_restart_forgets_the_previous_run(previous: TransferState) -> None:
    record = make(previous)
    record.data.size = 100
    record.activity.bytes_transferred = 100
    record.data.started_at = 1100.0
    record.data.partial_size = 100
    record.data.retry = RetryInfo(attempts=3, last_failure=TransferFailure.INTERRUPTED)

    go(record, S.QUEUED)

    assert record.state is S.QUEUED
    assert (record.data.size, record.activity.bytes_transferred, record.data.started_at, record.data.partial_size) == (
        None,
        0,
        None,
        None,
    )
    assert record.data.retry == RetryInfo(attempts=0)
    assert (record.data.incomplete_path, record.data.local_path, record.data.finalisation) == (None, None, None)


def test_the_snapshot_is_a_copy_of_what_the_record_says() -> None:
    record = make(S.TRANSFERRING)
    record.data.size = 100
    record.activity.bytes_transferred = 25
    record.data.started_at = 1100.0
    assert isinstance(record.phase, Connecting | Transferring)
    record.phase.step = AttemptStep.TRANSFERRING

    snapshot = snapshot_of(record)
    record.activity.bytes_transferred = 50

    assert snapshot.id == 7
    assert (snapshot.state, snapshot.size, snapshot.bytes_transferred) == (S.TRANSFERRING, 100, 25)
    assert snapshot.connecting_step is AttemptStep.TRANSFERRING
    assert snapshot.created_at.tzinfo is timezone.utc
    assert snapshot.created_at.timestamp() == pytest.approx(1000.0)
    assert snapshot.started_at is not None and snapshot.started_at.timestamp() == pytest.approx(1100.0)
    assert snapshot.finished_at is None


def test_records_are_compared_by_identity() -> None:
    assert make() != make()


class TestStartingOver:
    def failed(self) -> TransferRecord:
        record = make(S.FAILED)
        data = record.data
        data.failure = FAILURE
        data.size = data.partial_size = 10
        data.incomplete_path = Path('/incomplete/7')
        data.finalisation = '{}'
        data.retry = RetryInfo(3)
        record.activity.bytes_transferred = 5
        return record

    def test_a_failed_download_that_starts_over_forgets_what_it_had(self) -> None:
        record = self.failed()

        transition(record, S.QUEUED, 2000.0, start_over=True)

        data = record.data
        assert (data.size, data.partial_size, data.incomplete_path, data.finalisation) == (None, None, None, None)
        assert (data.failure, data.retry, record.activity.bytes_transferred) == (None, RetryInfo(0), 0)

    def test_a_failed_download_continues_otherwise(self) -> None:
        record = self.failed()

        transition(record, S.QUEUED, 2000.0)

        assert (record.data.partial_size, record.activity.bytes_transferred) == (10, 5)

    @pytest.mark.parametrize('state', [S.QUEUED, S.CONNECTING, S.TRANSFERRING, S.PAUSED])
    def test_what_is_not_over_does_not_start_over(self, state: TransferState) -> None:
        record = make(state)

        with pytest.raises(InvalidTransition):
            transition(record, S.QUEUED, 2000.0, start_over=True)

        assert record.state is state
