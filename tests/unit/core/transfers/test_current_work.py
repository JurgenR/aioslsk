"""What comes late, or in an unusual order, for the work of a transfer"""

import asyncio
from pathlib import Path
from unittest.mock import patch

from aioslsk._core.transfers.uploads.workflow import UploadAnswer
from aioslsk._core.transfers.workflow import BATCH_SIZE
from aioslsk._core.transfers.record import Requested
from aioslsk._model.config import RetryPolicy
from aioslsk._model.enums import QueueLocation, TransferFailure, TransferState, UserStatus
from aioslsk._model.hooks import UploadRequest
from aioslsk._store.transfer_store import StoredTransfer
from aioslsk._util.clock import ManualClock
from aioslsk._util.tasks import TaskScope
from tests.unit.core.transfers.helpers import FakePeerConnection, FakeShares, lost
from tests.unit.core.transfers.helpers import INFO, RuntimeHarness
from tests.waiting import eventually, let_the_loop_run


async def test_refusal_after_ticket_release_before_settlement(clock: ManualClock, scope: TaskScope):
    h = RuntimeHarness(clock, scope)
    c = h.runtime
    c.session_started(INFO)
    h.online()

    record = await h.download()

    peer = FakePeerConnection()
    peer.fail_with = lost()

    async with h.service.lock(record):
        c.downloads.peer_offered(record, 7, 100, peer)  # type: ignore[arg-type]
        attempt = c.attempts.get(record)
        assert attempt is not None

        await eventually(lambda: attempt.released)

        assert c.attempts.get(record) is None
        assert record.state is TransferState.CONNECTING

        c.downloads.peer_refused(record, 'File read error.')

    await h.settle()

    assert record.state is TransferState.FAILED
    assert record.data.failure is not None
    assert record.data.failure.reason is TransferFailure.REMOTE_READ_ERROR
    assert record.attempt is None


async def test_status_changes_leave_active_attempt_alone(clock: ManualClock, scope: TaskScope):
    h = RuntimeHarness(clock, scope)
    c = h.runtime
    c.session_started(INFO)
    h.online()

    record = await h.download()

    peer = FakePeerConnection()
    peer.hold = asyncio.Event()

    c.downloads.peer_offered(record, 8, 100, peer)  # type: ignore[arg-type]
    attempt = c.attempts.get(record)
    assert attempt is not None

    h.online(status=UserStatus.OFFLINE)
    c.session_ended()
    c.session_started(INFO)
    h.online()
    await h.settle()

    assert record.attempt is attempt

    await c.pause(record)
    await h.settle()

    assert attempt.released
    assert record.attempt is None
    assert record.state is TransferState.PAUSED


async def test_old_send_cannot_displace_resumed_request(clock: ManualClock, scope: TaskScope):
    h = RuntimeHarness(clock, scope)
    c = h.runtime
    c.session_started(INFO)
    h.online()

    record = await h.download()
    await h.settle()

    previous = record.phase
    assert isinstance(previous, Requested)

    await c.pause(record)
    await c.downloads.resume(record)
    await h.settle()

    new = record.phase
    assert isinstance(new, Requested)
    assert new is not previous

    c.downloads._request_done(previous, lost())

    assert record.phase is new
    assert record.data.retry.attempts == 0
    assert record.queue is not None
    assert record.queue.where is QueueLocation.REMOTE


async def test_reconnect_partway_through_scheduling(clock: ManualClock, scope: TaskScope):
    h = RuntimeHarness(clock, scope)
    c = h.runtime
    c.session_started(INFO)

    count = 3 * BATCH_SIZE + 1
    for number in range(count):
        await h.download(filename=str(number))

    h.online()
    await let_the_loop_run(1)

    assert 0 < len(c.downloads._to_schedule) < count

    c.session_ended()
    h.peers.sent.clear()
    c.session_started(INFO)
    await clock.settle()

    assert h.peers.asked() == count
    assert len({message.filename for _, message in h.peers.sent}) == count  # type: ignore[attr-defined]


async def test_shutdown_waits_for_pending_insert(clock: ManualClock, scope: TaskScope):
    h = RuntimeHarness(clock, scope)
    h.slots = 0
    c = h.runtime

    shares = FakeShares()
    shares.add('a', Path('/a'), 3)

    entered, finish = asyncio.Event(), asyncio.Event()
    insert = h.store.insert

    async def delayed(row: StoredTransfer) -> StoredTransfer:
        entered.set()
        await finish.wait()
        return await insert(row)

    with patch.object(c.uploads._rules, '_shares', shares), patch.object(h.store, 'insert', delayed):
        assert c.uploads.upload_requested('alice', 'a') is UploadAnswer.QUEUED
        await entered.wait()

        assert c.uploads.queue.usage('alice') == (1, 3)
        assert len(c.uploads.queue) == 0

        assert c.uploads.upload_requested('alice', 'a') is UploadAnswer.QUEUED

        stopping = asyncio.create_task(c.stop())
        await h.settle()

        assert not stopping.done()

        finish.set()
        await stopping

    assert len(c.uploads.queue) == c.uploads.queue.occupied == 1
    assert c.uploads.queue.pending('alice', 'a') is None


async def test_failed_insert_leaves_no_reservation(clock: ManualClock, scope: TaskScope):
    h = RuntimeHarness(clock, scope)
    c = h.runtime

    shares = FakeShares()
    shares.add('a', Path('/a'), 3)
    with (
        patch.object(c.uploads._rules, '_shares', shares),
        patch.object(h.store, 'insert', side_effect=OSError('disk')),
    ):
        assert c.uploads.upload_requested('alice', 'a') is UploadAnswer.QUEUED
        await h.settle()

    assert c.uploads.queue.occupied == 0
    assert c.uploads.queue.pending('alice', 'a') is None


async def test_old_cleanup_cannot_release_replacement(clock: ManualClock, scope: TaskScope):
    queue = RuntimeHarness(clock, scope).runtime.uploads.queue
    old = UploadRequest('alice', 'x', Path('/x'), 3)
    new = UploadRequest('alice', 'x', Path('/x'), 3)

    queue.reserve(old)
    queue.release(old)
    queue.reserve(new)

    queue.release(old)

    assert queue.usage('alice') == (1, 3)

    queue.release(new)

    assert queue.occupied == 0


async def test_insert_cancelled_before_start_releases_place(clock: ManualClock, scope: TaskScope):
    h = RuntimeHarness(clock, scope)
    c = h.runtime

    shares = FakeShares()
    shares.add('a', Path('/a'), 3)
    with patch.object(c.uploads._rules, '_shares', shares):
        assert c.uploads.upload_requested('alice', 'a') is UploadAnswer.QUEUED
        assert c.uploads.queue.occupied == 1

        [task] = [t for t in scope._all_tasks() if t.get_name().endswith('/transfers/create/alice')]
        task.cancel()
        await h.settle()

    assert c.uploads.queue.occupied == 0
    assert not c._operations
    assert not h.store.rows


async def test_cancelled_observer_cannot_cancel_upload_creation(clock: ManualClock, scope: TaskScope):
    h = RuntimeHarness(clock, scope)

    first = h.service.begin_upload('alice', 'a', Path('/a'), 3)
    second = h.service.begin_upload('alice', 'a', Path('/a'), 3)

    first.cancel()
    record = await second

    assert record.remote_path == 'a'
    assert len(h.store.rows) == 1


async def test_resume_after_retry_exhaustion_keeps_partial_bytes(clock: ManualClock, scope: TaskScope):
    h = RuntimeHarness(clock, scope)
    h.policy = RetryPolicy(max_failures_without_progress=1)
    c = h.runtime

    c.session_started(INFO)
    h.online()

    record = await h.download()
    await h.settle()

    h.service.set_size(record, 100)
    h.service.set_partial(record, None, 100, 37)

    peer = FakePeerConnection()
    peer.fail_with = lost()
    c.downloads.peer_offered(record, 9, 100, peer)  # type: ignore[arg-type]
    await h.settle()

    failed = h.store.rows[record.id]
    assert failed.state is TransferState.FAILED
    assert failed.failure is TransferFailure.ATTEMPTS_EXHAUSTED
    assert failed.retry_last_failure is TransferFailure.CONNECTION_FAILED
    assert (failed.retry_attempts, failed.retry_next_at, failed.bytes_transferred) == (1, None, 37)
    assert record.attempt is None

    await c.downloads.resume(record)
    await h.settle()

    resumed = h.store.rows[record.id]
    assert resumed.state is TransferState.QUEUED
    assert (resumed.retry_attempts, resumed.retry_next_at, resumed.bytes_transferred) == (0, None, 37)
    assert isinstance(record.phase, Requested)
    assert h.peers.asked() == 2
