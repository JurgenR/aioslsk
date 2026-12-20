"""Asking peers to queue downloads, and trying again when it fails"""

import asyncio
from datetime import timedelta
import random

import pytest
import pytest_asyncio

from aioslsk._core.session import SessionInfo
from aioslsk._core.transfers.attempts import AttemptOutcome
from aioslsk._core.transfers.record import TransferRecord
from aioslsk._core.transfers.requester import (
    BACKOFF_JITTER,
    SWEEP_INTERVAL,
    DownloadRequester,
    backoff_delay,
    failure_for_reason,
)
from aioslsk._core.transfers.service import TransferService
from aioslsk._core.users.registry import FollowReason
from aioslsk._model.config import RetryPolicy
from aioslsk._model.enums import QueueLocation, QueueWait, TransferFailure, TransferState, UserStatus
from aioslsk._model.errors import PeerError
from aioslsk._transport.requests import RequestRegistry
from aioslsk._util.clock import ManualClock
from aioslsk._util.config_view import ConfigView
from aioslsk._util.tasks import TaskScope
from aioslsk.protocol import messages as m
from aioslsk.protocol.codec import Channel
from tests.unit.core.transfers.helpers import MemoryStore, lost
from tests.unit.transport.helpers import FakeConnection
from tests.waiting import let_the_loop_run

S = TransferState
F = TransferFailure
INFO = SessionInfo('me', 'hello', '127.0.0.1', None)
FILE = '@@a\\x.flac'


class ConstantRandom(random.Random):
    """Jitter that is none, or the edge of what it can be"""

    def __init__(self, factor: float = 0.0) -> None:
        super().__init__(0)
        self.factor = factor

    def uniform(self, a: float, b: float) -> float:
        return b * self.factor


class FakeUsers:
    def __init__(self) -> None:
        self.statuses: dict[str, UserStatus | None] = {}
        self.followed: dict[str, int] = {}

    def status(self, username: str) -> UserStatus | None:
        return self.statuses.get(username)

    def follow(self, username: str, reason: FollowReason) -> None:
        self.followed[username] = self.followed.get(username, 0) + 1

    def unfollow(self, username: str, reason: FollowReason) -> None:
        self.followed[username] -= 1
        if self.followed[username] == 0:
            del self.followed[username]


class FakePeers:
    def __init__(self) -> None:
        self.sent: list[tuple[str, object]] = []
        self.error: Exception | None = None
        self.hold: asyncio.Event | None = None

    async def send(self, username: str, *messages: object) -> None:
        if self.hold is not None:
            await self.hold.wait()
        if self.error is not None:
            raise self.error
        self.sent.extend((username, message) for message in messages)

    def asked(self, username: str = 'alice') -> int:
        return sum(
            1 for user, message in self.sent if user == username and isinstance(message, m.PeerTransferQueue.Request)
        )


class Harness:
    def __init__(self, clock: ManualClock, scope: TaskScope) -> None:
        self.clock = clock
        self.scope = scope
        self.policy = RetryPolicy()
        self.service = TransferService(MemoryStore(), lambda event: None, clock, scope, strict=True)  # type: ignore[arg-type]
        self.users = FakeUsers()
        self.peers = FakePeers()
        self.requests = RequestRegistry(clock, strict=True)
        self.requester = DownloadRequester(
            self.service,
            self.users,
            self.peers,
            self.requests,
            ConfigView(lambda: self.policy),
            scope,
            clock,
            rng=ConstantRandom(),
        )
        self.service.added.connect(self.requester.on_added)
        self.service.changed.connect(self.requester.on_changed)
        self.service.removed.connect(self.requester.on_removed)

    def online(self, username: str = 'alice', status: UserStatus = UserStatus.ONLINE) -> None:
        previous = self.users.statuses.get(username)
        self.users.statuses[username] = status
        self.requester.on_user_status(username, status, previous)

    async def download(self, username: str = 'alice', filename: str = FILE) -> TransferRecord:
        return await self.service.add_download(username, filename)

    async def settle(self) -> None:
        await let_the_loop_run()

    def fail_try(self, record: TransferRecord, failure: TransferFailure = F.CONNECTION_FAILED, **kwargs) -> None:
        """A try that was started and failed"""
        self.service.move(record, S.CONNECTING)
        outcome = AttemptOutcome.failed(failure, 'it failed', **kwargs)
        self.requester.attempt_ended(record, outcome)

    @property
    def now(self) -> float:
        return self.clock.time()


@pytest_asyncio.fixture
async def h(clock: ManualClock, scope: TaskScope) -> Harness:
    harness = Harness(clock, scope)
    harness.requester.session_started(INFO)
    await harness.settle()
    return harness


class TestBackoff:
    def test_it_doubles_up_to_the_maximum(self):
        policy = RetryPolicy(initial_backoff=timedelta(seconds=10), max_backoff=timedelta(seconds=100))
        rng = ConstantRandom()

        delays = [backoff_delay(policy, failures, rng) for failures in range(1, 7)]

        assert delays == [10, 20, 40, 80, 100, 100]

    def test_the_first_delay_is_the_initial_one_for_any_count_below_it(self):
        assert backoff_delay(RetryPolicy(), 0, ConstantRandom()) == 10

    def test_a_huge_count_does_not_overflow(self):
        assert backoff_delay(RetryPolicy(), 10_000, ConstantRandom()) == 600

    @pytest.mark.parametrize('factor', [-1.0, 0.0, 1.0])
    def test_the_jitter_stays_within_its_bounds(self, factor: float):
        class Edge(random.Random):
            def uniform(self, a: float, b: float) -> float:
                return a if factor < 0 else b if factor > 0 else 0

        delay = backoff_delay(RetryPolicy(), 1, Edge())

        assert 10 * (1 - BACKOFF_JITTER) <= delay <= 10 * (1 + BACKOFF_JITTER)

    def test_the_real_jitter_is_within_bounds(self):
        rng = random.Random(1)
        delays = [backoff_delay(RetryPolicy(), 1, rng) for _ in range(200)]

        assert min(delays) >= 8 and max(delays) <= 12
        assert len(set(delays)) > 100


class TestReasons:
    @pytest.mark.parametrize(
        ('reason', 'failure'),
        [
            ('File not shared.', F.FILE_NOT_SHARED),
            ('file not shared', F.FILE_NOT_SHARED),
            (' File not shared. ', F.FILE_NOT_SHARED),
            ('File read error.', F.REMOTE_READ_ERROR),
            ('Cancelled', F.REMOTE_REJECTED),
            ('Banned', F.REMOTE_REJECTED),
            ('Pending shutdown.', F.REMOTE_REJECTED),
            ('', F.REMOTE_REJECTED),
        ],
    )
    def test_what_the_peer_says(self, reason: str, failure: TransferFailure):
        assert failure_for_reason(reason) is failure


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
        h.requester.session_started(INFO)
        await h.clock.advance(SWEEP_INTERVAL * 3)

        assert h.peers.asked() == 1

    async def test_it_waits_for_a_status_that_is_not_known_yet(self, h: Harness):
        await h.download()
        await h.settle()
        assert h.peers.sent == []

        h.online()
        await h.settle()

        assert h.peers.asked() == 1

    async def test_a_user_who_is_offline_is_waited_for_and_costs_nothing(self, h: Harness):
        h.users.statuses['alice'] = UserStatus.OFFLINE

        record = await h.download()
        await h.settle()

        assert h.peers.sent == []
        assert record.queue is not None and record.queue.waiting_for is QueueWait.PEER_ONLINE
        assert record.retry.attempts == 0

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

        h.requester.session_started(INFO)
        await h.settle()

        assert h.peers.asked() == 1

    async def test_the_end_of_the_session_stops_what_is_in_flight(self, h: Harness):
        h.users.statuses['alice'] = UserStatus.ONLINE
        h.peers.hold = asyncio.Event()
        await h.download()
        await h.settle()
        assert len(h.requester) == 1

        h.requester.session_ended()
        await h.settle()

        assert len(h.requester) == 0
        h.peers.hold.set()

    async def test_a_transfer_that_is_not_queued_is_not_asked(self, h: Harness):
        h.users.statuses['alice'] = UserStatus.ONLINE
        record = await h.download()
        await h.settle()
        h.service.move(record, S.PAUSED)
        h.online('alice', UserStatus.AWAY)
        await h.settle()

        assert h.peers.asked() == 1

    async def test_a_removed_transfer_is_not_followed_any_more(self, h: Harness):
        h.users.statuses['alice'] = UserStatus.ONLINE
        record = await h.download()
        await h.settle()

        h.service.move(record, S.ABORTED)

        assert h.users.followed == {}
        h.service.remove(record)
        assert h.users.followed == {}

    async def test_the_user_is_followed_once_for_each_unfinished_transfer(self, h: Harness):
        first = await h.download(filename='a')
        await h.download(filename='b')
        assert h.users.followed == {'alice': 2}

        h.service.move(first, S.ABORTED)

        assert h.users.followed == {'alice': 1}

    async def test_loaded_transfers_are_followed_on_resume(self, h: Harness):
        await h.download()
        h.users.followed.clear()
        h.requester._followed.clear()
        h.requester._by_user.clear()

        h.requester.resume()

        assert h.users.followed == {'alice': 1}


class TestFailing:
    async def test_a_request_that_cannot_be_sent_is_a_failure_with_a_delay(self, h: Harness):
        h.users.statuses['alice'] = UserStatus.ONLINE
        h.peers.error = PeerError("cannot connect")

        record = await h.download()
        await h.settle()

        assert record.state is S.QUEUED
        assert record.retry.attempts == 1
        assert record.retry.last_failure is F.CONNECTION_FAILED
        assert record.retry.next_attempt_at is not None
        assert record.retry.next_attempt_at.timestamp() == pytest.approx(h.now + 10)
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
        assert record.retry.next_attempt_at is None
        assert record.retry.attempts == 1  # only a try that moves bytes clears it

    async def test_each_failure_waits_longer(self, h: Harness):
        h.users.statuses['alice'] = UserStatus.ONLINE
        h.peers.error = lost()
        record = await h.download()
        waits = []

        for _ in range(4):
            await h.settle()
            assert record.retry.next_attempt_at is not None
            waits.append(round(record.retry.next_attempt_at.timestamp() - h.now))
            await h.clock.advance(waits[-1])

        assert waits == [10, 20, 40, 80]
        assert record.retry.attempts == 5  # the one after the last wait failed too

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
        assert record.failure is not None and record.failure.reason is F.ATTEMPTS_EXHAUSTED
        assert len(h.requester) == 0

    async def test_the_policy_is_read_when_it_is_used(self, h: Harness):
        h.users.statuses['alice'] = UserStatus.ONLINE
        h.peers.error = lost()
        record = await h.download()
        await h.settle()

        h.policy = RetryPolicy(max_failures_without_progress=1)
        h.fail_try(record)

        assert record.state is S.FAILED

    async def test_a_try_that_failed_goes_back_in_the_queue(self, h: Harness):
        h.users.statuses['alice'] = UserStatus.ONLINE
        record = await h.download()
        await h.settle()

        h.fail_try(record, F.INTERRUPTED)

        assert record.state is S.QUEUED
        assert record.retry.attempts == 1
        assert record.retry.last_failure is F.INTERRUPTED
        assert record.step is None

    async def test_a_try_that_moved_bytes_starts_the_count_over(self, h: Harness):
        h.users.statuses['alice'] = UserStatus.ONLINE
        record = await h.download()
        await h.settle()
        for _ in range(3):
            h.fail_try(record)
            h.service.set_retry(record, record.retry.__class__(record.retry.attempts))
        assert record.retry.attempts == 3

        h.fail_try(record, F.INTERRUPTED, progressed=True)

        assert record.retry.attempts == 0
        assert record.state is S.QUEUED
        assert record.retry.next_attempt_at is not None
        assert record.retry.next_attempt_at.timestamp() == pytest.approx(h.now + 10)

    @pytest.mark.parametrize('failure', [F.LOCAL_IO_ERROR, F.INSUFFICIENT_SPACE, F.REMOTE_REJECTED, F.FILE_NOT_SHARED])
    async def test_a_failure_that_will_not_pass_ends_the_transfer(self, h: Harness, failure: TransferFailure):
        h.users.statuses['alice'] = UserStatus.ONLINE
        record = await h.download()
        await h.settle()

        h.fail_try(record, failure)

        assert record.state is S.FAILED
        assert record.failure is not None and record.failure.reason is failure
        assert record.retry.attempts == 0

    async def test_what_the_peer_said_is_kept(self, h: Harness):
        h.users.statuses['alice'] = UserStatus.ONLINE
        record = await h.download()
        await h.settle()

        h.fail_try(record, F.REMOTE_REJECTED, remote_reason='Banned')

        assert record.failure is not None and record.failure.remote_reason == 'Banned'

    async def test_a_cancelled_try_decides_nothing(self, h: Harness):
        h.users.statuses['alice'] = UserStatus.ONLINE
        record = await h.download()
        await h.settle()
        h.service.move(record, S.CONNECTING)
        h.service.move(record, S.ABORTED)

        h.requester.attempt_ended(record, AttemptOutcome.cancelled())

        assert record.state is S.ABORTED

    async def test_a_try_of_a_removed_transfer_decides_nothing(self, h: Harness):
        record = await h.download()
        h.service.move(record, S.CONNECTING)
        h.service.remove(record)

        h.requester.attempt_ended(record, AttemptOutcome.failed(F.INTERRUPTED, 'x'))

        assert len(h.requester) == 0

    async def test_a_try_that_was_completed_decides_nothing(self, h: Harness):
        record = await h.download()
        h.service.move(record, S.CONNECTING)
        h.service.move(record, S.TRANSFERRING)
        h.service.move(record, S.COMPLETE)

        h.requester.attempt_ended(record, AttemptOutcome.completed())

        assert record.state is S.COMPLETE

    async def test_a_retry_that_is_waited_for_is_dropped_when_the_transfer_is_paused(self, h: Harness):
        h.users.statuses['alice'] = UserStatus.ONLINE
        h.peers.error = lost()
        record = await h.download()
        await h.settle()
        assert len(h.requester) == 1

        h.service.move(record, S.PAUSED)

        assert len(h.requester) == 0

    async def test_resuming_after_a_pause_asks_without_waiting_for_the_delay(self, h: Harness):
        h.users.statuses['alice'] = UserStatus.ONLINE
        h.peers.error = lost()
        record = await h.download()
        await h.settle()
        h.service.move(record, S.PAUSED)
        h.peers.error = None

        h.service.move(record, S.QUEUED)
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
        assert record.retry.next_attempt_at is None


class TestWhatThePeerSays:
    async def test_the_queue_was_refused(self, h: Harness):
        h.users.statuses['alice'] = UserStatus.ONLINE
        record = await h.download()
        await h.settle()

        h.requester.queue_failed(record, 'File not shared.')

        assert record.state is S.FAILED
        assert record.failure is not None
        assert record.failure.reason is F.FILE_NOT_SHARED
        assert record.failure.remote_reason == 'File not shared.'

    async def test_the_refusal_of_a_transfer_that_is_not_queued_is_ignored(self, h: Harness):
        record = await h.download()
        h.service.move(record, S.PAUSED)

        h.requester.queue_failed(record, 'Banned')

        assert record.state is S.PAUSED

    async def test_the_upload_failed_is_a_failure_that_is_tried_again(self, h: Harness):
        h.users.statuses['alice'] = UserStatus.ONLINE
        record = await h.download()
        await h.settle()

        h.requester.upload_failed(record)
        await h.clock.advance(10)
        await h.settle()

        assert record.retry.last_failure is F.INTERRUPTED
        assert h.peers.asked() == 2

    async def test_the_place_in_the_queue_is_shown(self, h: Harness):
        h.users.statuses['alice'] = UserStatus.ONLINE
        record = await h.download()
        await h.settle()

        h.requester.place_in_queue(record, 7)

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
        place = await h.requester.request_place_in_queue(record)
        await task

        assert place == 3
        assert h.peers.sent == [('alice', m.PeerPlaceInQueueRequest.Request(FILE))]
        assert len(h.requests) == 0

    async def test_the_peer_that_does_not_answer(self, h: Harness):
        record = await h.download()

        task = asyncio.ensure_future(h.requester.request_place_in_queue(record))
        await h.settle()
        await h.clock.advance(30)

        with pytest.raises(TimeoutError):
            await task
        assert len(h.requests) == 0

    async def test_the_request_that_cannot_be_sent(self, h: Harness):
        record = await h.download()
        h.peers.error = PeerError("cannot connect")

        with pytest.raises(PeerError):
            await h.requester.request_place_in_queue(record)

        assert len(h.requests) == 0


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
        assert f"transfer {record.id} was waiting" in caplog.text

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

        assert "was waiting" not in caplog.text
        assert h.peers.sent == []

    async def test_it_stops_with_the_session(self, h: Harness):
        h.requester.session_ended()

        await h.clock.advance(SWEEP_INTERVAL * 2)

        assert len(h.requester) == 0


class TestStaleRequests:
    """What is known about the queue of the peer goes when the transfer, or
    the peer, moves on
    """

    async def test_pause_an_offer_that_is_refused_and_resume_ask_again(self, h: Harness):
        h.users.statuses['alice'] = UserStatus.ONLINE
        record = await h.download()
        await h.settle()
        assert h.peers.asked() == 1

        h.service.move(record, S.PAUSED)
        h.service.move(record, S.QUEUED)
        await h.settle()

        assert h.peers.asked() == 2

    async def test_abort_and_restart_ask_again(self, h: Harness):
        h.users.statuses['alice'] = UserStatus.ONLINE
        record = await h.download()
        await h.settle()

        h.service.move(record, S.ABORTED)
        h.service.move(record, S.QUEUED)
        await h.settle()

        assert h.peers.asked() == 2

    async def test_a_peer_that_comes_and_goes_while_the_transfer_is_paused(self, h: Harness):
        h.users.statuses['alice'] = UserStatus.ONLINE
        record = await h.download()
        await h.settle()
        h.service.move(record, S.PAUSED)

        h.online('alice', UserStatus.OFFLINE)
        h.online('alice', UserStatus.ONLINE)
        h.service.move(record, S.QUEUED)
        await h.settle()

        assert h.peers.asked() == 2

    async def test_the_sweep_finds_a_resumed_transfer_that_nothing_started(self, h: Harness):
        h.users.statuses['alice'] = UserStatus.ONLINE
        record = await h.download()
        await h.settle()
        h.service.move(record, S.PAUSED)
        h.service.move(record, S.QUEUED)
        await h.settle()

        await h.clock.advance(SWEEP_INTERVAL * 2)

        assert h.peers.asked() == 2

    async def test_the_peers_forget_us_when_our_session_ends(self, h: Harness):
        h.users.statuses['alice'] = UserStatus.ONLINE
        await h.download()
        await h.settle()

        h.requester.session_ended()
        h.requester.session_started(INFO)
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
        h.requester.upload_failed(record)
        h.peers.hold.set()
        await h.settle()

        assert record.retry.attempts == 1
        assert record.retry.next_attempt_at is not None
        assert record.id not in h.requester._asked
        assert len(h.requester) == 1  # the retry timer

        # And the timer asks again
        await h.clock.advance(12)
        await h.settle()
        assert h.peers.asked() == 1  # the first was dropped while it left, the second was sent

    async def test_an_offer_while_the_request_leaves_is_not_asked_again(self, h: Harness):
        h.users.statuses['alice'] = UserStatus.ONLINE
        h.peers.hold = asyncio.Event()
        record = await h.download()
        await h.settle()

        h.service.move(record, S.CONNECTING)
        h.peers.hold.set()
        await h.settle()

        assert record.id not in h.requester._asked
        assert len(h.requester) == 0

    async def test_a_send_that_fails_after_the_transfer_moved_on_counts_for_nothing(self, h: Harness):
        h.users.statuses['alice'] = UserStatus.ONLINE
        h.peers.hold = asyncio.Event()
        h.peers.error = lost()
        record = await h.download()
        await h.settle()

        h.service.move(record, S.PAUSED)
        h.peers.hold.set()
        await h.settle()

        assert record.retry.attempts == 0
        assert record.state is S.PAUSED

    async def test_the_limit_on_requests_holds_the_others_back(self, clock: ManualClock, scope: TaskScope):
        h = Harness(clock, scope)
        h.requester = DownloadRequester(
            h.service, h.users, h.peers, h.requests, ConfigView(lambda: h.policy), scope, clock, max_requests=1
        )
        h.service.added.connect(h.requester.on_added)
        h.service.changed.connect(h.requester.on_changed)
        h.service.removed.connect(h.requester.on_removed)
        h.requester.session_started(INFO)
        h.users.statuses['alice'] = UserStatus.ONLINE
        h.peers.hold = asyncio.Event()

        await h.download(filename='a')
        await h.download(filename='b')
        await h.settle()
        assert h.peers.sent == []

        h.peers.hold.set()
        await h.settle()

        assert h.peers.asked() == 2
        h.requester.session_ended()


class TestDelayCap:
    @pytest.mark.parametrize('factor', [0.0, 1.0])
    def test_the_maximum_is_never_exceeded(self, factor: float):
        policy = RetryPolicy(initial_backoff=timedelta(seconds=10), max_backoff=timedelta(seconds=60))

        delays = [backoff_delay(policy, failures, ConstantRandom(factor)) for failures in range(1, 12)]

        assert max(delays) <= 60
