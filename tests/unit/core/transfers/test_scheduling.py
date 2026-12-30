"""What a queued download does: asking the peer, waiting, trying again"""

import asyncio
from dataclasses import replace
from datetime import timedelta

import pytest
import pytest_asyncio

from aioslsk._core.session import SessionInfo
from aioslsk._core.transfers.attempts import AttemptOutcome, TransferAttempt
from aioslsk._core.transfers.record import InvalidTransition, TransferRecord
from aioslsk._core.transfers.record import Waiting
from aioslsk._core.transfers.downloads.workflow import STATUS_TIMEOUT
from aioslsk._core.transfers.runtime import SWEEP_INTERVAL
from aioslsk._core.transfers.downloads.destination import DestinationPlanner
from aioslsk._core.transfers.downloads.peer_waits import MIN_BATCH, REFUSED_DELAY
from aioslsk._core.transfers.service import TransferService, to_stored
from aioslsk._model.config import DownloadConfig, RetryPolicy, TransferConfig
from aioslsk._model.enums import (
    QueueLocation,
    QueueWait,
    TransferDirection,
    TransferFailure,
    TransferState,
    UserStatus,
)
from aioslsk._model.errors import PeerError
from aioslsk._model.events import Event, TransferStateChanged
from aioslsk._model.transfers import QueueInfo, RetryInfo
from aioslsk._transport.requests import RequestRegistry
from aioslsk._util.clock import ManualClock
from aioslsk._util.config_view import ConfigView
from aioslsk._util.tasks import TaskScope
from aioslsk.protocol.codec import Channel
from aioslsk.protocol import messages as m
from tests.unit.core.transfers.helpers import (
    FakePeerConnection,
    FakePeers,
    FakeUsers,
    MemoryStorage,
    MemoryStore,
    lost,
    make_controller,
    make_record,
)
from tests.unit.transport.helpers import FakeConnection
from tests.waiting import let_the_loop_run

S = TransferState
F = TransferFailure
INFO = SessionInfo('me', 'hello', '127.0.0.1')
FILE = '@@a\\x.flac'


class Harness:
    def __init__(self, clock: ManualClock, scope: TaskScope, **limits: int) -> None:
        self.clock = clock
        self.scope = scope
        self.policy = RetryPolicy()
        self.slots = 2
        self.users = FakeUsers()
        self.events: list[Event] = []
        self.store = MemoryStore()
        self.service = TransferService(self.store, self.events.append, clock, scope, self.users)  # type: ignore[arg-type]
        self.peers = FakePeers()
        self.requests = RequestRegistry(clock, strict=True)
        self.controller = make_controller(
            self.service,
            MemoryStorage(),
            DestinationPlanner(ConfigView.fixed(DownloadConfig())),
            ConfigView(lambda: TransferConfig(retry=self.policy, upload_slots=self.slots)),
            scope,
            clock,
            users=self.users,
            peers=self.peers,
            requests=self.requests,
            **limits,
        )

    def online(self, username: str = 'alice', status: UserStatus = UserStatus.ONLINE) -> None:
        previous = self.users.statuses.get(username)
        self.users.statuses[username] = status
        self.controller.user_status_changed(username, status, previous)

    async def download(self, username: str = 'alice', filename: str = FILE) -> TransferRecord:
        return await self.controller.downloads.download(username, filename)

    async def upload(self, state: TransferState = S.QUEUED) -> TransferRecord:
        """An upload to alice that was stored, as it is after a start"""
        data = make_record(remote_path=FILE).data
        row = await self.store.insert(replace(to_stored(data, 0), direction=TransferDirection.UPLOAD, state=state))
        await self.service.load()
        record = self.service.get(row.id)
        assert record is not None
        return record

    async def settle(self) -> None:
        await let_the_loop_run()

    def begin_try(self, record: TransferRecord) -> TransferAttempt:
        attempt = TransferAttempt(record, 1, None, asyncio.get_running_loop().create_future(), 0)
        self.controller.workflow(record).move(record, S.CONNECTING, attempt=attempt)
        return attempt

    async def end_try(self, record: TransferRecord, outcome: AttemptOutcome) -> None:
        attempt = record.attempt
        assert isinstance(attempt, TransferAttempt)
        await self.controller._attempt_ended(attempt, outcome)

    async def fail_try(self, record: TransferRecord, failure: TransferFailure = F.CONNECTION_FAILED, **kwargs) -> None:
        """A try that was started and failed"""
        self.begin_try(record)
        await self.end_try(record, AttemptOutcome.failed(failure, 'it failed', **kwargs))

    @property
    def now(self) -> float:
        return self.clock.time()


@pytest_asyncio.fixture
async def h(clock: ManualClock, scope: TaskScope) -> Harness:
    harness = Harness(clock, scope)
    harness.controller.session_started(INFO)
    await harness.settle()
    return harness


class TestAsking:
    async def test_a_queued_download_of_an_online_user_is_asked_once(self, h: Harness):
        h.users.statuses['alice'] = UserStatus.ONLINE

        record = await h.download()
        await h.settle()

        assert h.peers.sent == [('alice', m.PeerTransferQueue.Request(FILE))]
        assert record.queue is not None and record.queue.where is QueueLocation.REMOTE
        assert h.users.followed == {'alice': 1}

    async def test_it_is_not_asked_again_by_another_trigger(self, h: Harness):
        h.users.statuses['alice'] = UserStatus.ONLINE
        await h.download()
        await h.settle()

        h.online('alice', UserStatus.AWAY)
        h.controller.session_started(INFO)
        await h.clock.advance(SWEEP_INTERVAL * 3)

        assert h.peers.asked() == 1

    async def test_it_waits_for_a_status_that_is_not_known_yet(self, h: Harness):
        await h.download()
        await h.settle()
        assert h.peers.sent == []

        h.online()
        await h.settle()

        assert h.peers.asked() == 1

    async def test_a_status_that_does_not_come_is_not_waited_for_forever(self, h: Harness):
        """Only asking tells whether the user is there"""
        await h.download(filename='a')
        await h.download(filename='b')
        await h.clock.advance(STATUS_TIMEOUT)
        await h.settle()
        assert h.peers.sent == []

        await h.clock.advance(SWEEP_INTERVAL)
        await h.settle()
        assert h.peers.asked() == 2

        # It is known to be missing, so the next one does not wait
        await h.download(filename='c')
        await h.settle()
        assert h.peers.asked() == 3

    async def test_a_request_without_a_status_that_fails_waits_for_its_delay(self, h: Harness):
        h.peers.error = lost()
        record = await h.download()

        await h.clock.advance(STATUS_TIMEOUT + SWEEP_INTERVAL)
        await h.settle()

        assert record.data.retry.attempts == 1
        assert record.queue is not None and record.queue.waiting_for is QueueWait.RETRY

    async def test_the_status_is_waited_for_again_in_the_next_session(self, h: Harness):
        await h.download()
        await h.clock.advance(STATUS_TIMEOUT + SWEEP_INTERVAL)
        await h.settle()
        assert h.peers.asked() == 1

        h.controller.session_ended()
        h.controller.session_started(INFO)
        await h.settle()

        assert h.peers.asked() == 1

    async def test_a_user_who_is_offline_is_waited_for_and_costs_nothing(self, h: Harness):
        h.users.statuses['alice'] = UserStatus.OFFLINE

        record = await h.download()
        await h.settle()

        assert h.peers.sent == []
        assert record.queue is not None and record.queue.waiting_for is QueueWait.PEER_ONLINE
        assert record.data.retry.attempts == 0

    async def test_the_user_who_comes_online_is_asked(self, h: Harness):
        h.users.statuses['alice'] = UserStatus.OFFLINE
        record = await h.download()

        h.online()
        await h.settle()

        assert h.peers.asked() == 1
        assert record.queue is not None and record.queue.waiting_for is None

    async def test_the_user_who_goes_offline_has_to_be_asked_again(self, h: Harness):
        h.users.statuses['alice'] = UserStatus.ONLINE
        record = await h.download()
        await h.settle()

        h.online('alice', UserStatus.OFFLINE)
        await h.settle()
        assert record.queue is not None and record.queue.waiting_for is QueueWait.PEER_ONLINE

        h.online('alice', UserStatus.ONLINE)
        await h.settle()

        assert h.peers.asked() == 2

    async def test_every_queued_download_of_the_user_is_asked(self, h: Harness):
        await h.download(filename='a')
        await h.download(filename='b')
        await h.download('bob', filename='c')

        h.online()
        await h.settle()

        assert [msg.filename for user, msg in h.peers.sent if user == 'alice'] == ['a', 'b']  # type: ignore[attr-defined]
        assert h.peers.asked('bob') == 0

    async def test_nothing_is_asked_without_a_session(self, clock: ManualClock, scope: TaskScope):
        h = Harness(clock, scope)
        h.users.statuses['alice'] = UserStatus.ONLINE
        await h.download()
        await h.settle()
        assert h.peers.sent == []

        h.controller.session_started(INFO)
        await h.settle()

        assert h.peers.asked() == 1

    async def test_the_end_of_the_session_stops_what_is_in_flight(self, h: Harness):
        h.users.statuses['alice'] = UserStatus.ONLINE
        h.peers.hold = asyncio.Event()
        await h.download()
        await h.settle()
        assert h.controller.in_flight() == 1

        h.controller.session_ended()
        await h.settle()

        assert h.controller.in_flight() == 0
        h.peers.hold.set()

    async def test_a_transfer_that_is_not_queued_is_not_asked(self, h: Harness):
        h.users.statuses['alice'] = UserStatus.ONLINE
        record = await h.download()
        await h.settle()
        h.controller.workflow(record).move(record, S.PAUSED)
        h.online('alice', UserStatus.AWAY)
        await h.settle()

        assert h.peers.asked() == 1


class TestCreation:
    async def test_two_downloads_of_one_file_at_once_are_one_transfer_that_is_asked_once(self, h: Harness):
        h.users.statuses['alice'] = UserStatus.ONLINE

        first, second = await asyncio.gather(h.download(), h.download())
        await h.settle()

        assert first is second
        assert len(h.service) == 1
        assert h.peers.asked() == 1

    async def test_a_download_that_exists_is_not_asked_again(self, h: Harness):
        h.users.statuses['alice'] = UserStatus.ONLINE
        record = await h.download()
        await h.settle()

        assert await h.download() is record
        await h.settle()

        assert h.peers.asked() == 1


class TestFailing:
    async def test_a_request_that_cannot_be_sent_is_a_failure_with_a_delay(self, h: Harness):
        h.users.statuses['alice'] = UserStatus.ONLINE
        h.peers.error = PeerError("cannot connect")

        record = await h.download()
        await h.settle()

        assert record.state is S.QUEUED
        assert record.data.retry.attempts == 1
        assert record.data.retry.last_failure is F.CONNECTION_FAILED
        assert record.data.retry.next_attempt_at is not None
        assert record.data.retry.next_attempt_at.timestamp() == pytest.approx(h.now + 10)
        assert record.queue is not None and record.queue.waiting_for is QueueWait.RETRY

    async def test_the_delay_over_asks_again(self, h: Harness):
        h.users.statuses['alice'] = UserStatus.ONLINE
        h.peers.error = lost()
        record = await h.download()
        await h.settle()

        h.peers.error = None
        await h.clock.advance(9)
        assert h.peers.asked() == 0
        await h.clock.advance(1)
        await h.settle()

        assert h.peers.asked() == 1
        assert record.data.retry.next_attempt_at is None
        assert record.data.retry.attempts == 1  # only a try that moves bytes clears it

    async def test_each_failure_waits_longer(self, h: Harness):
        h.users.statuses['alice'] = UserStatus.ONLINE
        h.peers.error = lost()
        record = await h.download()
        waits = []

        for _ in range(4):
            await h.settle()
            assert record.data.retry.next_attempt_at is not None
            waits.append(round(record.data.retry.next_attempt_at.timestamp() - h.now))
            await h.clock.advance(waits[-1])

        assert waits == [10, 20, 40, 80]
        assert record.data.retry.attempts == 5  # the one after the last wait failed too

    async def test_the_cap_ends_the_transfer(self, h: Harness):
        h.policy = RetryPolicy(max_failures_without_progress=2)
        h.users.statuses['alice'] = UserStatus.ONLINE
        h.peers.error = lost()
        record = await h.download()
        await h.settle()
        assert record.state is S.QUEUED

        await h.clock.advance(10)
        await h.settle()

        assert record.state is S.FAILED
        assert record.data.failure is not None and record.data.failure.reason is F.ATTEMPTS_EXHAUSTED
        assert h.controller.in_flight() == 0

    async def test_the_policy_is_read_when_it_is_used(self, h: Harness):
        h.users.statuses['alice'] = UserStatus.ONLINE
        h.peers.error = lost()
        record = await h.download()
        await h.settle()

        h.policy = RetryPolicy(max_failures_without_progress=1)
        await h.fail_try(record)

        assert record.state is S.FAILED

    async def test_a_try_that_failed_goes_back_in_the_queue(self, h: Harness):
        h.users.statuses['alice'] = UserStatus.ONLINE
        record = await h.download()
        await h.settle()

        await h.fail_try(record, F.INTERRUPTED)

        assert record.state is S.QUEUED
        assert record.data.retry.attempts == 1
        assert record.data.retry.last_failure is F.INTERRUPTED
        assert record.step is None

    async def test_a_try_that_moved_bytes_starts_the_count_over(self, h: Harness):
        h.users.statuses['alice'] = UserStatus.ONLINE
        record = await h.download()
        await h.settle()
        for _ in range(3):
            await h.fail_try(record)
            h.service.set_retry(record, record.data.retry.__class__(record.data.retry.attempts))
        assert record.data.retry.attempts == 3

        await h.fail_try(record, F.INTERRUPTED, progressed=True)

        assert record.data.retry.attempts == 0
        assert record.state is S.QUEUED
        assert record.data.retry.next_attempt_at is not None
        assert record.data.retry.next_attempt_at.timestamp() == pytest.approx(h.now + 10)

    @pytest.mark.parametrize('failure', [F.LOCAL_IO_ERROR, F.INSUFFICIENT_SPACE, F.REMOTE_REJECTED, F.FILE_NOT_SHARED])
    async def test_a_failure_that_will_not_pass_ends_the_transfer(self, h: Harness, failure: TransferFailure):
        h.users.statuses['alice'] = UserStatus.ONLINE
        record = await h.download()
        await h.settle()

        await h.fail_try(record, failure)

        assert record.state is S.FAILED
        assert record.data.failure is not None and record.data.failure.reason is failure
        assert record.data.retry.attempts == 0

    async def test_what_the_peer_said_is_kept(self, h: Harness):
        h.users.statuses['alice'] = UserStatus.ONLINE
        record = await h.download()
        await h.settle()

        await h.fail_try(record, F.REMOTE_REJECTED, remote_reason='Banned')

        assert record.data.failure is not None and record.data.failure.remote_reason == 'Banned'

    async def test_a_cancelled_try_decides_nothing(self, h: Harness):
        h.users.statuses['alice'] = UserStatus.ONLINE
        record = await h.download()
        await h.settle()
        attempt = h.begin_try(record)
        h.controller.workflow(record).move(record, S.ABORTED)

        await h.controller._attempt_ended(attempt, AttemptOutcome.cancelled())

        assert record.state is S.ABORTED

    async def test_a_try_of_a_removed_transfer_decides_nothing(self, h: Harness):
        record = await h.download()
        attempt = h.begin_try(record)
        h.service.remove(record)

        await h.controller._attempt_ended(attempt, AttemptOutcome.failed(F.INTERRUPTED, 'x'))

        assert h.controller.in_flight() == 0

    async def test_a_try_that_was_completed_decides_nothing(self, h: Harness):
        record = await h.download()
        attempt = h.begin_try(record)
        h.controller.workflow(record).move(record, S.TRANSFERRING)
        h.controller.workflow(record).move(record, S.COMPLETE)

        await h.controller._attempt_ended(attempt, AttemptOutcome.completed())

        assert record.state is S.COMPLETE

    async def test_a_retry_that_is_waited_for_is_dropped_when_the_transfer_is_paused(self, h: Harness):
        h.users.statuses['alice'] = UserStatus.ONLINE
        h.peers.error = lost()
        record = await h.download()
        await h.settle()
        assert h.controller.in_flight() == 1

        h.controller.workflow(record).move(record, S.PAUSED)

        assert h.controller.in_flight() == 0

    async def test_resuming_after_a_pause_asks_without_waiting_for_the_delay(self, h: Harness):
        h.users.statuses['alice'] = UserStatus.ONLINE
        h.peers.error = lost()
        record = await h.download()
        await h.settle()
        h.controller.workflow(record).move(record, S.PAUSED)
        h.peers.error = None

        h.controller.workflow(record).move(record, S.QUEUED)
        await h.settle()

        assert h.peers.asked() == 1

    async def test_the_peer_that_comes_back_does_not_wait_for_a_delay(self, h: Harness):
        h.users.statuses['alice'] = UserStatus.ONLINE
        h.peers.error = lost()
        record = await h.download()
        await h.settle()
        h.peers.error = None

        h.online('alice', UserStatus.OFFLINE)
        h.online('alice', UserStatus.ONLINE)
        await h.settle()

        assert h.peers.asked() == 1
        assert record.data.retry.next_attempt_at is None

    async def test_a_new_session_does_not_wait_for_a_delay(self, h: Harness):
        h.users.statuses['alice'] = UserStatus.ONLINE
        h.peers.error = lost()
        record = await h.download()
        await h.settle()
        h.peers.error = None

        h.controller.session_ended()
        h.users.statuses.clear()
        h.controller.session_started(INFO)
        await h.settle()
        assert h.peers.asked() == 0

        h.online()
        await h.settle()

        assert h.peers.asked() == 1
        assert record.data.retry.next_attempt_at is None
        assert record.data.retry.attempts == 1, "only the delay is over"

    async def test_a_stored_delay_is_not_waited_for(self, clock: ManualClock, scope: TaskScope):
        h = Harness(clock, scope)
        row = to_stored(make_record(remote_path=FILE).data, 0)
        await h.store.insert(replace(row, state=S.QUEUED, retry_attempts=9, retry_next_at=h.now + 600))
        await h.service.load()
        [record] = h.service

        h.controller.session_started(INFO)
        h.online(record.username)
        await h.settle()

        assert h.peers.asked(record.username) == 1
        assert record.data.retry.attempts == 9


class TestWhatThePeerSays:
    async def test_the_queue_was_refused(self, h: Harness):
        h.users.statuses['alice'] = UserStatus.ONLINE
        record = await h.download()
        await h.settle()

        h.controller.downloads.peer_refused(record, 'File not shared.')

        assert record.state is S.FAILED
        assert record.data.failure is not None
        assert record.data.failure.reason is F.FILE_NOT_SHARED
        assert record.data.failure.remote_reason == 'File not shared.'

    async def test_the_refusal_of_a_transfer_that_is_not_queued_is_ignored(self, h: Harness):
        record = await h.download()
        h.controller.workflow(record).move(record, S.PAUSED)

        h.controller.downloads.peer_refused(record, 'Banned')

        assert record.state is S.PAUSED

    @pytest.mark.parametrize('state', [S.CONNECTING, S.TRANSFERRING])
    async def test_a_refusal_during_a_try_counts_when_it_is_over(self, h: Harness, state: TransferState):
        """It comes on another connection than the file does"""
        h.users.statuses['alice'] = UserStatus.ONLINE
        record = await h.download()
        await h.settle()
        h.begin_try(record)
        if state is S.TRANSFERRING:
            h.controller.workflow(record).move(record, S.TRANSFERRING)

        h.controller.downloads.peer_refused(record, 'File read error.')
        assert record.state is state

        await h.end_try(record, AttemptOutcome.failed(F.INTERRUPTED, 'it ended', progressed=True))

        assert record.state is S.FAILED
        assert record.data.failure is not None
        assert record.data.failure.reason is F.REMOTE_READ_ERROR
        assert record.data.failure.remote_reason == 'File read error.'

    async def test_a_refusal_does_not_hide_what_went_wrong_here(self, h: Harness):
        record = await h.download()
        h.begin_try(record)
        h.controller.downloads.peer_refused(record, 'Cancelled')

        await h.end_try(record, AttemptOutcome.failed(F.INSUFFICIENT_SPACE, 'the disk is full'))

        assert record.data.failure is not None
        assert record.data.failure.reason is F.INSUFFICIENT_SPACE

    async def test_a_refusal_is_forgotten_with_its_try(self, h: Harness):
        record = await h.download()
        h.begin_try(record)
        h.controller.downloads.peer_refused(record, 'Cancelled')
        h.controller.workflow(record).move(record, S.PAUSED)
        h.controller.workflow(record).move(record, S.QUEUED)

        await h.fail_try(record, F.INTERRUPTED)

        assert record.state is S.QUEUED

    async def test_the_news_that_a_try_failed_is_not_a_second_failure(self, h: Harness):
        h.users.statuses['alice'] = UserStatus.ONLINE
        record = await h.download()
        await h.settle()
        await h.fail_try(record, F.INTERRUPTED)
        delay = record.data.retry

        h.controller.downloads.peer_upload_failed(record)

        assert record.data.retry == delay
        assert delay.attempts == 1

    async def test_the_upload_failed_is_a_failure_that_is_tried_again(self, h: Harness):
        h.users.statuses['alice'] = UserStatus.ONLINE
        record = await h.download()
        await h.settle()

        h.controller.downloads.peer_upload_failed(record)
        await h.clock.advance(10)
        await h.settle()

        assert record.data.retry.last_failure is F.INTERRUPTED
        assert h.peers.asked() == 2

    async def test_the_place_in_the_queue_is_shown(self, h: Harness):
        h.users.statuses['alice'] = UserStatus.ONLINE
        record = await h.download()
        await h.settle()

        h.controller.downloads.peer_told_place(record, 7)

        assert record.queue is not None
        assert (record.queue.where, record.queue.position) == (QueueLocation.REMOTE, 7)

    async def test_the_place_is_asked_for_once(self, h: Harness):
        record = await h.download()
        connection = FakeConnection(Channel.PEER, 'alice')

        async def reply() -> None:
            await h.settle()
            message = m.PeerPlaceInQueueReply.Request(FILE, 3)
            h.requests.resolve(message, connection)  # type: ignore[arg-type]

        task = h.scope.spawn(reply(), name='reply')
        place = await h.controller.downloads.requester.request_place_in_queue(record)
        await task

        assert place == 3
        assert h.peers.sent == [('alice', m.PeerPlaceInQueueRequest.Request(FILE))]
        assert len(h.requests) == 0

    async def test_the_peer_that_does_not_answer(self, h: Harness):
        record = await h.download()

        task = asyncio.ensure_future(h.controller.downloads.requester.request_place_in_queue(record))
        await h.settle()
        await h.clock.advance(30)

        with pytest.raises(TimeoutError):
            await task
        assert len(h.requests) == 0

    async def test_the_request_that_cannot_be_sent(self, h: Harness):
        record = await h.download()
        h.peers.error = PeerError("cannot connect")

        with pytest.raises(PeerError):
            await h.controller.downloads.requester.request_place_in_queue(record)

        assert len(h.requests) == 0


class TestRefusedForNow:
    """The peer can take the file later: too much is in the queue, or the
    client is closing
    """

    async def refused(self, h: Harness, count: int, reason: str = 'Too many files') -> list[TransferRecord]:
        h.users.statuses['alice'] = UserStatus.ONLINE
        records = [await h.download(filename=f'f{number}') for number in range(count)]
        await h.settle()
        for record in records:
            h.controller.downloads.peer_refused(record, reason)

        h.peers.sent.clear()
        return records

    @pytest.mark.parametrize('reason', ['Too many files', 'Too many megabytes', 'Pending shutdown.', 'too many files.'])
    async def test_the_download_waits_and_says_why(self, h: Harness, reason: str):
        h.policy = RetryPolicy(max_failures_without_progress=1)

        [record] = await self.refused(h, 1, reason)

        assert record.state is S.QUEUED
        assert record.queue == QueueInfo(
            QueueLocation.LOCAL, waiting_for=QueueWait.TEMPORARILY_REFUSED, remote_reason=reason
        )
        assert record.data.retry.attempts == 0
        assert record.data.failure is None

    async def test_it_is_asked_for_again_in_parts(self, h: Harness):
        records = await self.refused(h, MIN_BATCH + 1)

        await h.clock.advance(REFUSED_DELAY)
        await h.settle()

        assert h.peers.asked() == MIN_BATCH
        assert records[0].queue == QueueInfo(QueueLocation.REMOTE)
        last = records[-1].queue
        assert last is not None and last.waiting_for is QueueWait.TEMPORARILY_REFUSED

    async def test_the_last_accepted_download_that_completes_asks_again(self, h: Harness):
        h.users.statuses['alice'] = UserStatus.ONLINE
        accepted = await h.download(filename='accepted')
        await self.refused(h, 1)

        h.controller.workflow(accepted).move(accepted, S.CONNECTING)
        h.controller.workflow(accepted).move(accepted, S.TRANSFERRING)
        await h.settle()
        assert h.peers.asked() == 0

        h.controller.workflow(accepted).move(accepted, S.COMPLETE)
        await h.settle()
        assert h.peers.asked() == 1

    async def test_the_user_who_comes_back_is_asked_at_once(self, h: Harness):
        [record] = await self.refused(h, 1)

        h.online('alice', UserStatus.OFFLINE)
        await h.settle()
        assert record.queue == QueueInfo(QueueLocation.LOCAL, waiting_for=QueueWait.PEER_ONLINE)
        assert h.controller.in_flight() == 0

        h.online()
        await h.settle()
        assert h.peers.asked() == 1

    async def test_a_new_session_asks_at_once(self, h: Harness):
        [record] = await self.refused(h, 1)
        h.controller.session_ended()
        assert record.queue == QueueInfo(QueueLocation.LOCAL)
        h.controller.downloads.peer_refused(record, 'Too many files')  # was on its way

        h.controller.session_started(INFO)
        await h.settle()

        assert h.peers.asked() == 1

    async def test_the_sweep_leaves_it_alone(self, h: Harness, caplog: pytest.LogCaptureFixture):
        await self.refused(h, 1)
        caplog.clear()

        await h.clock.advance(SWEEP_INTERVAL * 3)
        await h.settle()

        assert h.peers.asked() == 0
        assert caplog.records == []

    async def test_the_peer_that_offers_the_file_anyway(self, h: Harness):
        [record] = await self.refused(h, 1)

        h.begin_try(record)

        assert h.controller.in_flight() == 0

    @pytest.mark.parametrize('progressed', [False, True])
    async def test_during_a_try(self, h: Harness, progressed: bool):
        h.users.statuses['alice'] = UserStatus.ONLINE
        record = await h.download()
        await h.settle()
        h.service.set_retry(record, RetryInfo(attempts=2))
        h.begin_try(record)
        h.controller.downloads.peer_refused(record, 'Pending shutdown.')
        assert record.state is S.CONNECTING

        await h.end_try(record, AttemptOutcome.failed(F.INTERRUPTED, 'it failed', progressed=progressed))

        assert record.state is S.QUEUED
        assert record.data.retry.attempts == (0 if progressed else 2)
        event = h.events[-1]
        assert isinstance(event, TransferStateChanged)
        assert event.snapshot.queue is not None
        assert event.snapshot.queue.waiting_for is QueueWait.TEMPORARILY_REFUSED
        assert event.snapshot.queue.remote_reason == 'Pending shutdown.'

    async def test_pausing_it_leaves_no_timer(self, h: Harness):
        [record] = await self.refused(h, 1)

        await h.controller.pause(record)

        assert h.controller.in_flight() == 0


class TestUnreachableUser:
    async def test_the_downloads_wait_together(self, h: Harness):
        h.users.statuses['alice'] = UserStatus.ONLINE
        h.peers.error = lost()
        first = await h.download(filename='a')
        await h.settle()
        await h.clock.advance(1)
        second = await h.download(filename='b')
        await h.settle()

        next_at = first.data.retry.next_attempt_at
        assert next_at is not None and second.data.retry.next_attempt_at == next_at

    async def test_a_request_that_is_sent_releases_the_others(self, h: Harness):
        h.users.statuses['alice'] = UserStatus.ONLINE
        h.peers.error = lost()
        first = await h.download(filename='a')
        await h.settle()
        h.peers.error = None
        h.peers.sent.clear()

        await h.download(filename='b')
        await h.settle()

        assert h.peers.asked() == 2
        assert first.data.retry.next_attempt_at is None
        assert h.controller.in_flight() == 0

    async def test_an_interrupted_download_keeps_its_own_delay(self, h: Harness):
        h.users.statuses['alice'] = UserStatus.ONLINE
        interrupted = await h.download(filename='a')
        await h.settle()
        await h.fail_try(interrupted)
        next_at = interrupted.data.retry.next_attempt_at
        assert next_at is not None

        await h.download(filename='b')
        await h.settle()

        assert interrupted.data.retry.next_attempt_at == next_at
        assert h.controller.in_flight() == 1


class TestSweep:
    async def test_what_no_trigger_started_is_started_and_said(self, h: Harness, caplog: pytest.LogCaptureFixture):
        record = await h.download()
        # The status arrives without anyone telling the requester
        h.users.statuses['alice'] = UserStatus.ONLINE
        await h.settle()
        assert h.peers.sent == []

        await h.clock.advance(SWEEP_INTERVAL)
        await h.settle()

        assert h.peers.asked() == 1
        assert f"{record} : no trigger scheduled" in caplog.text

    async def test_it_leaves_alone_what_waits_for_a_delay(self, h: Harness, caplog: pytest.LogCaptureFixture):
        h.users.statuses['alice'] = UserStatus.ONLINE
        h.peers.error = lost()
        h.policy = RetryPolicy(initial_backoff=timedelta(seconds=300), max_backoff=timedelta(seconds=300))
        await h.download()
        await h.settle()

        await h.clock.advance(SWEEP_INTERVAL * 2)

        assert "no trigger" not in caplog.text
        assert h.peers.asked() == 0

    async def test_it_leaves_alone_what_waits_for_the_peer(self, h: Harness, caplog: pytest.LogCaptureFixture):
        h.users.statuses['alice'] = UserStatus.OFFLINE
        await h.download()

        await h.clock.advance(SWEEP_INTERVAL * 2)

        assert "no trigger" not in caplog.text
        assert h.peers.sent == []

    async def test_it_leaves_a_timer_alone_when_the_time_of_the_system_jumps(
        self, h: Harness, caplog: pytest.LogCaptureFixture
    ):
        h.users.statuses['alice'] = UserStatus.ONLINE
        h.peers.error = lost()
        h.policy = RetryPolicy(initial_backoff=timedelta(seconds=300), max_backoff=timedelta(seconds=300))
        record = await h.download()
        await h.settle()
        assert isinstance(record.phase, Waiting)
        timer = record.phase.timer
        assert isinstance(timer, asyncio.Task)

        h.clock._start_time += 3600
        await h.clock.advance(SWEEP_INTERVAL * 2)

        assert record.phase.timer is timer
        assert "no trigger" not in caplog.text

    async def test_a_status_that_does_not_come_is_not_a_missing_trigger(
        self, h: Harness, caplog: pytest.LogCaptureFixture
    ):
        await h.download()

        await h.clock.advance(STATUS_TIMEOUT + SWEEP_INTERVAL)
        await h.settle()

        assert h.peers.asked() == 1
        assert "no trigger" not in caplog.text

    async def test_the_status_is_not_waited_for_while_a_request_is_out(self, h: Harness):
        h.users.statuses['alice'] = UserStatus.ONLINE
        await h.download(filename='a')
        await h.settle()
        del h.users.statuses['alice']

        await h.clock.advance(STATUS_TIMEOUT + SWEEP_INTERVAL * 2)
        await h.settle()
        assert h.peers.asked() == 1

        # The wait for the status starts with a download that needs it
        await h.download(filename='b')
        await h.settle()
        assert h.peers.asked() == 1

        await h.clock.advance(STATUS_TIMEOUT + SWEEP_INTERVAL)
        await h.settle()
        assert h.peers.asked() == 2

    async def test_it_stops_with_the_session(self, h: Harness):
        h.controller.session_ended()

        await h.clock.advance(SWEEP_INTERVAL * 2)

        assert h.controller.in_flight() == 0


class TestStaleRequests:
    """What is known about the queue of the peer goes when the transfer, or
    the peer, moves on
    """

    async def test_pause_an_offer_that_is_refused_and_resume_ask_again(self, h: Harness):
        h.users.statuses['alice'] = UserStatus.ONLINE
        record = await h.download()
        await h.settle()
        assert h.peers.asked() == 1

        h.controller.workflow(record).move(record, S.PAUSED)
        h.controller.workflow(record).move(record, S.QUEUED)
        await h.settle()

        assert h.peers.asked() == 2

    async def test_abort_and_restart_ask_again(self, h: Harness):
        h.users.statuses['alice'] = UserStatus.ONLINE
        record = await h.download()
        await h.settle()

        h.controller.workflow(record).move(record, S.ABORTED)
        h.controller.workflow(record).move(record, S.QUEUED)
        await h.settle()

        assert h.peers.asked() == 2

    async def test_a_peer_that_comes_and_goes_while_the_transfer_is_paused(self, h: Harness):
        h.users.statuses['alice'] = UserStatus.ONLINE
        record = await h.download()
        await h.settle()
        h.controller.workflow(record).move(record, S.PAUSED)

        h.online('alice', UserStatus.OFFLINE)
        h.online('alice', UserStatus.ONLINE)
        h.controller.workflow(record).move(record, S.QUEUED)
        await h.settle()

        assert h.peers.asked() == 2

    async def test_the_sweep_finds_a_resumed_transfer_that_nothing_started(self, h: Harness):
        h.users.statuses['alice'] = UserStatus.ONLINE
        record = await h.download()
        await h.settle()
        h.controller.workflow(record).move(record, S.PAUSED)
        h.controller.workflow(record).move(record, S.QUEUED)
        await h.settle()

        await h.clock.advance(SWEEP_INTERVAL * 2)

        assert h.peers.asked() == 2

    async def test_the_peers_forget_us_when_our_session_ends(self, h: Harness):
        h.users.statuses['alice'] = UserStatus.ONLINE
        await h.download()
        await h.settle()

        h.controller.session_ended()
        h.controller.session_started(INFO)
        await h.settle()

        assert h.peers.asked() == 2


class TestRequestsOnTheirWay:
    """A request that is still leaving when something happens to the transfer
    has no say any more
    """

    async def test_a_failure_of_the_peer_is_not_overwritten_by_the_send_that_ends(self, h: Harness):
        h.users.statuses['alice'] = UserStatus.ONLINE
        h.peers.hold = asyncio.Event()
        record = await h.download()
        await h.settle()

        # The peer answers before our send has drained
        h.controller.downloads.peer_upload_failed(record)
        h.peers.hold.set()
        await h.settle()

        assert record.data.retry.attempts == 1
        assert record.data.retry.next_attempt_at is not None
        assert not h.controller.downloads._requested(record)
        assert h.controller.in_flight() == 1  # the retry timer

        # And the timer asks again
        await h.clock.advance(12)
        await h.settle()
        assert h.peers.asked() == 1  # the first was dropped while it left, the second was sent

    async def test_an_offer_while_the_request_leaves_is_not_asked_again(self, h: Harness):
        h.users.statuses['alice'] = UserStatus.ONLINE
        h.peers.hold = asyncio.Event()
        record = await h.download()
        await h.settle()

        h.begin_try(record)
        h.peers.hold.set()
        await h.settle()

        assert not h.controller.downloads._requested(record)
        assert h.controller.in_flight() == 0

    async def test_a_send_that_fails_after_the_transfer_moved_on_counts_for_nothing(self, h: Harness):
        h.users.statuses['alice'] = UserStatus.ONLINE
        h.peers.hold = asyncio.Event()
        h.peers.error = lost()
        record = await h.download()
        await h.settle()

        h.controller.workflow(record).move(record, S.PAUSED)
        h.peers.hold.set()
        await h.settle()

        assert record.data.retry.attempts == 0
        assert record.state is S.PAUSED

    async def test_the_limit_on_requests_holds_the_others_back(self, clock: ManualClock, scope: TaskScope):
        h = Harness(clock, scope, max_requests=1)
        h.controller.session_started(INFO)
        h.users.statuses['alice'] = UserStatus.ONLINE
        h.peers.hold = asyncio.Event()

        await h.download(filename='a')
        await h.download(filename='b')
        await h.settle()
        assert h.peers.sent == []
        assert len(h.controller.downloads.requester) == 2

        h.peers.hold.set()
        await h.settle()

        assert h.peers.asked() == 2
        h.controller.session_ended()


class TestOutcomeOfAnOlderTry:
    """An outcome that is delivered after the transfer moved on decides
    nothing, also when the transfer is queued again by then
    """

    async def test_it_does_not_cancel_the_request_of_the_resume(self, h: Harness):
        h.users.statuses['alice'] = UserStatus.ONLINE
        h.peers.hold = asyncio.Event()
        record = await h.download()
        await h.settle()
        attempt = h.begin_try(record)

        async with h.service.lock(record):
            pausing = asyncio.ensure_future(h.controller.pause(record))
            resuming = asyncio.ensure_future(h.controller.downloads.resume(record))
            await h.settle()  # both wait for the lock, the outcome comes after them
            ending = asyncio.ensure_future(
                h.controller._attempt_ended(attempt, AttemptOutcome.failed(F.CONNECTION_FAILED, 'x'))
            )
            await h.settle()

        await asyncio.gather(pausing, resuming, ending)
        await h.settle()

        assert record.state is S.QUEUED
        assert h.controller.downloads._requested(record)
        assert record.queue == QueueInfo(QueueLocation.LOCAL)
        assert h.peers.asked() == 0
        h.peers.hold.set()
        await h.settle()
        assert h.peers.asked() == 1  # the one of the resume: the first was dropped when the try began
        assert record.queue == QueueInfo(QueueLocation.REMOTE)
        assert record.data.retry.attempts == 0  # the old failure counts for nothing

    async def test_it_is_dropped_when_the_transfer_was_paused_in_the_meantime(self, h: Harness):
        h.users.statuses['alice'] = UserStatus.ONLINE
        record = await h.download()
        await h.settle()
        attempt = h.begin_try(record)

        h.controller.workflow(record).move(record, S.PAUSED)
        await h.controller._attempt_ended(attempt, AttemptOutcome.failed(F.CONNECTION_FAILED, 'x'))

        assert record.state is S.PAUSED
        assert record.data.retry.attempts == 0


class TestWhatTheEventsShow:
    async def test_the_queued_event_of_a_retry_shows_what_the_transfer_waits_for(self, h: Harness):
        h.users.statuses['alice'] = UserStatus.ONLINE
        record = await h.download()
        await h.settle()
        h.begin_try(record)
        h.events.clear()

        await h.end_try(record, AttemptOutcome.failed(F.CONNECTION_FAILED, 'it failed'))

        changed = [e for e in h.events if isinstance(e, TransferStateChanged)]
        assert [e.snapshot.state for e in changed] == [S.QUEUED]
        event = changed[0].snapshot
        assert event.retry is not None and event.retry.next_attempt_at is not None
        assert event.queue is not None and event.queue.waiting_for is QueueWait.RETRY
        assert event == h.service.snapshot(record)

    async def test_the_queued_event_of_a_transfer_whose_peer_is_offline_says_so(self, h: Harness):
        h.users.statuses['alice'] = UserStatus.OFFLINE
        record = await h.download()
        await h.settle()
        h.begin_try(record)
        h.events.clear()

        h.controller.workflow(record).move(record, S.QUEUED)

        event = next(e for e in h.events if isinstance(e, TransferStateChanged)).snapshot
        assert event.queue is not None and event.queue.waiting_for is QueueWait.PEER_ONLINE

    async def test_the_place_is_not_kept_when_the_session_ends(self, h: Harness):
        h.users.statuses['alice'] = UserStatus.ONLINE
        record = await h.download()
        await h.settle()
        h.controller.downloads.peer_told_place(record, 7)
        assert record.queue is not None and record.queue.position == 7

        h.controller.session_ended()

        assert record.queue is not None and record.queue.position is None

    async def test_the_place_is_not_kept_when_the_peer_goes_away(self, h: Harness):
        h.users.statuses['alice'] = UserStatus.ONLINE
        record = await h.download()
        await h.settle()
        h.controller.downloads.peer_told_place(record, 7)

        h.online('alice', UserStatus.OFFLINE)

        assert record.queue is not None and record.queue.position is None


class TestRemotelyQueued:
    """Whether the peer has the file in the queue, as far as is known"""

    def where(self, record: TransferRecord) -> QueueLocation:
        assert record.queue is not None
        return record.queue.where

    async def test_only_once_the_request_is_sent(self, h: Harness):
        h.peers.hold = asyncio.Event()
        record = await h.download()
        await h.settle()
        assert self.where(record) is QueueLocation.LOCAL  # the status is not known

        h.online()
        await h.settle()
        assert self.where(record) is QueueLocation.LOCAL  # it is being sent

        h.peers.hold.set()
        await h.settle()
        assert self.where(record) is QueueLocation.REMOTE

    async def test_not_when_the_request_fails(self, h: Harness):
        h.users.statuses['alice'] = UserStatus.ONLINE
        h.peers.error = lost()

        record = await h.download()
        await h.settle()

        assert self.where(record) is QueueLocation.LOCAL

    @pytest.mark.parametrize('end', ['offline', 'session', 'refused', 'failed', 'paused'])
    async def test_not_any_more(self, h: Harness, end: str):
        h.users.statuses['alice'] = UserStatus.ONLINE
        record = await h.download()
        await h.settle()
        assert self.where(record) is QueueLocation.REMOTE

        if end == 'offline':
            h.online(status=UserStatus.OFFLINE)
        elif end == 'session':
            h.controller.session_ended()
        elif end == 'refused':
            h.controller.downloads.peer_refused(record, 'Too many files')
        elif end == 'failed':
            h.controller.downloads.peer_upload_failed(record)
        else:
            h.peers.hold = asyncio.Event()
            await h.controller.pause(record)
            await h.controller.downloads.resume(record)

        await h.settle()
        assert self.where(record) is QueueLocation.LOCAL


class TestLateReplies:
    async def test_a_place_that_comes_after_the_peer_went_away_is_ignored(self, h: Harness):
        h.users.statuses['alice'] = UserStatus.ONLINE
        record = await h.download()
        await h.settle()
        h.controller.downloads.peer_told_place(record, 7)
        h.online('alice', UserStatus.OFFLINE)
        await h.settle()

        h.controller.downloads.peer_told_place(record, 9)

        assert record.queue is not None
        assert record.queue.position is None
        assert record.queue.waiting_for is QueueWait.PEER_ONLINE

    async def test_a_place_that_comes_after_the_session_ended_is_ignored(self, h: Harness):
        h.users.statuses['alice'] = UserStatus.ONLINE
        record = await h.download()
        await h.settle()
        h.controller.session_ended()

        h.controller.downloads.peer_told_place(record, 9)

        assert record.queue is None or record.queue.position is None

    async def test_a_place_that_came_while_the_request_was_sent_is_kept(self, h: Harness):
        h.users.statuses['alice'] = UserStatus.ONLINE
        h.peers.hold = asyncio.Event()
        record = await h.download()
        await h.settle()
        h.controller.downloads.peer_told_place(record, 6)
        h.peers.hold.set()
        await h.settle()

        assert h.peers.asked() == 1
        assert record.queue is not None and record.queue.position == 6

    async def test_a_place_after_a_new_request_counts_again(self, h: Harness):
        h.users.statuses['alice'] = UserStatus.ONLINE
        record = await h.download()
        await h.settle()
        h.online('alice', UserStatus.OFFLINE)
        await h.settle()
        h.controller.downloads.peer_told_place(record, 9)
        h.online('alice', UserStatus.ONLINE)
        await h.settle()

        h.controller.downloads.peer_told_place(record, 3)

        assert record.queue is not None and record.queue.position == 3

    async def test_a_place_of_a_peer_that_is_back_counts_again(self, h: Harness):
        h.users.statuses['alice'] = UserStatus.OFFLINE
        record = await h.download()
        await h.settle()
        h.online('alice', UserStatus.ONLINE)
        await h.settle()

        h.controller.downloads.peer_told_place(record, 4)

        assert record.queue is not None and record.queue.position == 4


class TestPlacesOfAFailedRequest:
    """The peer dropped the file: the place that it had is not one any more"""

    @staticmethod
    def place(record: TransferRecord) -> int | None:
        queue = record.queue
        assert queue is not None
        return queue.position

    @pytest_asyncio.fixture
    async def placed(self, h: Harness) -> TransferRecord:
        h.users.statuses['alice'] = UserStatus.ONLINE
        record = await h.download()
        await h.settle()
        h.controller.downloads.peer_told_place(record, 7)
        assert self.place(record) == 7
        return record

    async def check_places(self, h: Harness, record: TransferRecord) -> None:
        """No place is shown until there is one for the next request"""
        assert record.queue == QueueInfo(QueueLocation.LOCAL, waiting_for=QueueWait.RETRY)

        h.controller.downloads.peer_told_place(record, 9)
        assert self.place(record) is None

        await h.clock.advance(h.policy.initial_backoff.total_seconds() * 2)
        await h.settle()
        assert h.peers.asked() == 2
        assert record.queue == QueueInfo(QueueLocation.REMOTE)

        h.controller.downloads.peer_told_place(record, 3)
        assert self.place(record) == 3

    async def test_the_peer_says_that_its_upload_failed(self, h: Harness, placed: TransferRecord):
        h.controller.downloads.peer_upload_failed(placed)

        await self.check_places(h, placed)

    async def test_a_try_that_failed(self, h: Harness, placed: TransferRecord):
        await h.fail_try(placed)

        await self.check_places(h, placed)

    async def test_the_place_that_is_asked_for_while_it_waits(self, h: Harness, placed: TransferRecord):
        h.controller.downloads.peer_upload_failed(placed)

        async def reply() -> None:
            await h.settle()
            message = m.PeerPlaceInQueueReply.Request(FILE, 4)
            h.requests.resolve(message, FakeConnection(Channel.PEER, 'alice'))  # type: ignore[arg-type]
            h.controller.downloads.peer_told_place(placed, 4)

        h.scope.spawn(reply(), name='reply')

        assert await h.controller.downloads.request_place_in_queue(placed) == 4
        assert self.place(placed) == 4


class TestStatusesThatCoalesce:
    async def test_a_peer_that_came_back_and_changed_status_still_starts_at_once(self, h: Harness):
        h.users.statuses['alice'] = UserStatus.OFFLINE
        record = await h.download()
        await h.settle()
        await h.fail_try(record)
        assert record.data.retry.next_attempt_at is not None

        h.online('alice', UserStatus.ONLINE)
        h.online('alice', UserStatus.AWAY)  # before anything was drained
        await h.settle()

        assert record.data.retry.next_attempt_at is None
        assert h.peers.asked() == 1

    async def test_a_peer_that_came_back_and_went_away_again_keeps_the_delay(self, h: Harness):
        h.users.statuses['alice'] = UserStatus.OFFLINE
        record = await h.download()
        await h.settle()
        await h.fail_try(record)

        h.online('alice', UserStatus.ONLINE)
        h.online('alice', UserStatus.OFFLINE)
        await h.settle()

        assert record.data.retry.next_attempt_at is not None
        assert record.queue is not None and record.queue.waiting_for is QueueWait.PEER_ONLINE
        assert h.peers.asked() == 0

    async def test_an_older_status_does_not_end_the_delay_of_a_new_failure(self, h: Harness):
        # Asked for without a status, so the user can still come online
        record = await h.download()
        await h.clock.advance(STATUS_TIMEOUT + SWEEP_INTERVAL)
        await h.settle()
        assert h.peers.asked() == 1

        h.online()
        h.controller.downloads.peer_upload_failed(record)
        next_at = record.data.retry.next_attempt_at
        assert next_at is not None
        await h.settle()

        assert record.data.retry.next_attempt_at == next_at
        assert h.peers.asked() == 1
        await h.clock.advance(next_at.timestamp() - h.now)
        await h.settle()
        assert h.peers.asked() == 2


class TestAdmissionThatFails:
    async def test_a_store_that_refuses_the_change_leaves_the_transfer_queued(self, h: Harness, monkeypatch):
        h.users.statuses['alice'] = UserStatus.ONLINE
        record = await h.download()
        await h.settle()
        events = len(h.events)

        def refuse(row):  # type: ignore[no-untyped-def]
            raise RuntimeError("the store is gone")

        monkeypatch.setattr(h.service._store, 'put', refuse)
        connection = FakePeerConnection()

        h.controller.downloads.peer_offered(record, 5, 100, connection)  # type: ignore[arg-type]
        await h.settle()

        assert record.state is S.QUEUED
        assert len(h.controller.attempts) == 0
        assert len(h.events) == events

    async def test_a_failure_after_the_state_changed_queues_the_transfer_again(self, h: Harness, monkeypatch):
        h.users.statuses['alice'] = UserStatus.ONLINE
        record = await h.download()
        await h.settle()
        original = h.controller._progress.moved
        calls = 0

        def failing(record):  # type: ignore[no-untyped-def]
            nonlocal calls
            calls += 1
            if calls == 1:
                raise RuntimeError("the progress reporter failed")

            original(record)

        monkeypatch.setattr(h.controller._progress, 'moved', failing)

        h.controller.downloads.peer_offered(record, 5, 100, FakePeerConnection())  # type: ignore[arg-type]
        await h.settle()

        assert record.state is S.QUEUED
        assert len(h.controller.attempts) == 0


class TestUploads:
    """The peer asks for an upload, so there is nothing that we ask the peer.
    There are no slots here, see ``test_uploads.py`` for the ones that start
    """

    @pytest.fixture(autouse=True)
    def no_slots(self, h: Harness) -> None:
        h.slots = 0

    async def test_a_peer_that_comes_online_is_not_asked(self, h: Harness):
        record = await h.upload()

        h.online('alice', UserStatus.OFFLINE)
        h.online()
        await h.settle()

        assert h.peers.sent == []
        assert h.controller.in_flight() == 0
        assert record.state is S.QUEUED
        assert record.queue == QueueInfo(QueueLocation.LOCAL, waiting_for=QueueWait.SLOT)

    async def test_a_peer_that_goes_away_leaves_the_place_in_our_queue(self, h: Harness):
        record = await h.upload()
        place = QueueInfo(QueueLocation.LOCAL, position=3)
        h.service.set_queue(record, place)

        h.online()
        h.online('alice', UserStatus.OFFLINE)
        await h.settle()

        assert record.queue == replace(place, waiting_for=QueueWait.PEER_ONLINE)

    async def test_an_upload_does_not_resume(self, h: Harness):
        h.users.statuses['alice'] = UserStatus.ONLINE
        record = await h.upload(S.PAUSED)

        with pytest.raises(InvalidTransition, match='only a download'):
            await h.controller.downloads.resume(record)

        assert record.state is S.PAUSED
        assert h.peers.sent == []

    async def test_an_upload_that_is_queued_again_does_not_ask(self, h: Harness):
        h.users.statuses['alice'] = UserStatus.ONLINE
        record = await h.upload()

        h.begin_try(record)
        h.controller.workflow(record).move(record, S.QUEUED)
        await h.settle()

        assert h.peers.sent == []

    async def test_the_download_of_the_same_user_is_still_asked(self, h: Harness):
        await h.upload()
        await h.download(filename='other')

        h.online()
        await h.settle()

        assert h.peers.sent == [('alice', m.PeerTransferQueue.Request('other'))]
