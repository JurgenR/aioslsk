"""What peers tell us about downloads"""

import pytest

from aioslsk._core.transfers.destination import DestinationPlanner
from aioslsk._core.transfers.handlers import TransferHandlers
from aioslsk._core.transfers.record import TransferRecord
from aioslsk._model.transfers import FailureInfo
from aioslsk._model.enums import (
    AttemptStep,
    QueueLocation,
    TransferDirection,
    TransferFailure,
    TransferState,
    UserStatus,
)
from aioslsk._transport.requests import RequestRegistry
from aioslsk._transport.router import Router
from aioslsk._util.clock import ManualClock
from aioslsk._util.config_view import ConfigView
from aioslsk._util.tasks import TaskScope
from aioslsk.protocol import messages as m
from aioslsk.protocol.codec import Channel
from tests.unit.core.transfers.helpers import (
    FakePeers,
    FakeUsers,
    FakePeerConnection,
    Finisher,
    MemoryStorage,
    MemoryStore,
    lost,
    make_controller,
)
from tests.unit.core.transfers.test_scheduling import INFO
from tests.waiting import eventually, let_the_loop_run
from aioslsk._core.transfers.service import TransferService
from aioslsk._model.config import DownloadConfig, TransferConfig

S = TransferState
FAILURE = FailureInfo(TransferFailure.REMOTE_REJECTED, None, 'x')
FILE = '@@a\\x.flac'
TICKET = 12


class PeerConnection(FakePeerConnection):
    """What the router and the request registry need of a peer connection"""

    kind = Channel.PEER
    generation = 0

    def refusals(self) -> list[tuple[int, str | None]]:
        return [(r.ticket, r.reason) for r in self.sent if isinstance(r, m.PeerTransferReply.Request) and not r.allowed]

    def accepted(self) -> list[int]:
        return [r.ticket for r in self.sent if isinstance(r, m.PeerTransferReply.Request) and r.allowed]


class Setup:
    def __init__(self, clock: ManualClock, scope: TaskScope, **limits: int) -> None:
        self.users = FakeUsers()
        self.peers = FakePeers()
        self.service = TransferService(MemoryStore(), lambda event: None, clock, scope, self.users)  # type: ignore[arg-type]
        self.requests = RequestRegistry(clock, strict=True)
        self.router = Router(self.requests, strict=True)
        self.storage = MemoryStorage()
        self.controller = make_controller(
            self.service,
            self.storage,
            DestinationPlanner(ConfigView.fixed(DownloadConfig())),
            ConfigView.fixed(TransferConfig()),
            scope,
            clock,
            users=self.users,
            peers=self.peers,
            requests=self.requests,
            **limits,
        )
        self.attempts = self.controller.attempts
        self.handlers = TransferHandlers(self.service, self.controller)
        self.handlers.register_handlers(self.router)
        self.connection = PeerConnection('alice')

    async def send(self, message: object, connection: PeerConnection | None = None) -> None:
        await self.router.dispatch(message, connection or self.connection)  # type: ignore[arg-type]

    async def offer(self, ticket: int = TICKET, filename: str = FILE, size: int = 1000, direction: int = 1) -> None:
        await self.send(m.PeerTransferRequest.Request(direction, ticket, filename, size))

    async def download(self) -> TransferRecord:
        return await self.service.add_download('alice', FILE)


@pytest.fixture
def s(clock: ManualClock, scope: TaskScope) -> Setup:
    return Setup(clock, scope)


class TestOwners:
    def test_the_messages_are_owned_by_the_transfers(self, s: Setup):
        owners = s.router.owners()

        for message in (
            m.PeerTransferRequest.Request,
            m.PeerTransferQueueFailed.Request,
            m.PeerUploadFailed.Request,
            m.PeerPlaceInQueueReply.Request,
            m.PeerPlaceInQueueRequest.Request,
            m.PeerTransferQueue.Request,
        ):
            assert owners[message] == 'transfers'


class TestTransferRequest:
    async def test_a_queued_download_that_is_offered_is_started(self, s: Setup):
        record = await s.download()

        await s.offer()
        await eventually(lambda: s.connection.accepted())

        assert record.state is S.CONNECTING
        assert s.connection.accepted() == [TICKET]
        assert record.data.size == 1000
        s.attempts.cancel(record)
        await eventually(lambda: len(s.attempts) == 0)

    async def test_a_download_that_is_not_known_is_refused(self, s: Setup):
        await s.offer()

        assert s.connection.refusals() == [(TICKET, 'Cancelled')]
        assert len(s.attempts) == 0

    async def test_a_download_of_another_user_is_not_the_one(self, s: Setup):
        await s.download()

        await s.send(m.PeerTransferRequest.Request(1, TICKET, FILE, 1000), PeerConnection('bob'))

        assert len(s.attempts) == 0

    @pytest.mark.parametrize(
        ('state', 'reason'),
        [
            (S.PAUSED, 'Cancelled'),
            (S.ABORTED, 'Cancelled'),
            (S.FAILED, 'Cancelled'),
            (S.COMPLETE, 'Complete'),
        ],
    )
    async def test_a_download_that_is_not_wanted_is_refused(self, s: Setup, state: TransferState, reason: str):
        record = await s.download()
        if state is S.COMPLETE:
            s.service.move(record, S.CONNECTING)
            s.service.move(record, S.TRANSFERRING)
        s.service.move(record, state, FAILURE if state is S.FAILED else None)

        await s.offer()

        assert s.connection.refusals() == [(TICKET, reason)]
        assert len(s.attempts) == 0
        assert record.state is state

    async def test_the_offer_to_download_from_us_is_refused(self, s: Setup):
        await s.offer(direction=0)

        assert s.connection.refusals() == [(TICKET, 'File not shared.')]

    async def test_an_offer_without_a_size_is_refused(self, s: Setup):
        record = await s.download()

        await s.send(m.PeerTransferRequest.Request(1, TICKET, FILE, None))

        assert s.connection.refusals() == [(TICKET, 'Cancelled')]
        assert record.state is S.QUEUED

    async def test_the_same_ticket_again_is_ignored(self, s: Setup):
        record = await s.download()
        await s.offer()
        await eventually(lambda: record.activity.step is AttemptStep.AWAITING_CONNECTION)

        await s.offer()
        await let_the_loop_run()

        assert s.connection.accepted() == [TICKET]
        assert s.connection.refusals() == []
        s.attempts.cancel(record)
        await eventually(lambda: len(s.attempts) == 0)

    async def test_another_ticket_while_waiting_for_the_connection_is_ignored(self, s: Setup):
        record = await s.download()
        await s.offer()
        await eventually(lambda: record.activity.step is AttemptStep.AWAITING_CONNECTION)

        await s.offer(ticket=TICKET + 1)
        await let_the_loop_run()

        assert s.connection.accepted() == [TICKET]
        assert s.connection.refusals() == []
        assert s.attempts.find('alice', TICKET + 1) is None
        s.attempts.cancel(record)
        await eventually(lambda: len(s.attempts) == 0)

    async def test_another_ticket_while_transferring_is_told_we_are_busy(self, s: Setup):
        record = await s.download()
        await s.offer()
        await eventually(lambda: record.activity.step is AttemptStep.AWAITING_CONNECTION)
        s.service.move(record, S.TRANSFERRING)
        s.service.set_step(record, AttemptStep.TRANSFERRING)

        await s.offer(ticket=TICKET + 1)

        assert s.connection.refusals() == [(TICKET + 1, 'Queued')]
        s.attempts.cancel(record)
        await eventually(lambda: len(s.attempts) == 0)

    async def test_a_refusal_that_cannot_be_sent_is_tolerated(self, s: Setup):
        s.connection.fail_with = lost()

        await s.offer()

        assert len(s.attempts) == 0

    async def test_a_connection_without_a_user_is_ignored(self, s: Setup, caplog: pytest.LogCaptureFixture):
        await s.send(m.PeerTransferRequest.Request(1, TICKET, FILE, 10), PeerConnection(None))

        assert "without a username" in caplog.text


class TestNews:
    async def test_the_queue_was_refused(self, s: Setup):
        record = await s.download()

        await s.send(m.PeerTransferQueueFailed.Request(FILE, 'File not shared.'))

        assert record.state is S.FAILED
        assert record.data.failure is not None and record.data.failure.reason is TransferFailure.FILE_NOT_SHARED

    async def test_another_reason_is_the_peer_that_rejects(self, s: Setup):
        record = await s.download()

        await s.send(m.PeerTransferQueueFailed.Request(FILE, 'Banned'))

        assert record.data.failure is not None
        assert record.data.failure.reason is TransferFailure.REMOTE_REJECTED
        assert record.data.failure.remote_reason == 'Banned'

    async def test_the_upload_failed(self, s: Setup):
        s.users.statuses['alice'] = UserStatus.ONLINE
        record = await s.download()
        s.controller.session_started(INFO)
        await let_the_loop_run()

        await s.send(m.PeerUploadFailed.Request(FILE))

        assert record.state is S.QUEUED
        assert record.data.retry.attempts == 1
        assert record.data.retry.last_failure is TransferFailure.INTERRUPTED

    async def test_the_place_in_the_queue(self, s: Setup):
        record = await s.download()

        await s.send(m.PeerPlaceInQueueReply.Request(FILE, 4))

        assert record.activity.queue is not None
        assert (record.activity.queue.where, record.activity.queue.position) == (QueueLocation.REMOTE, 4)

    @pytest.mark.parametrize(
        'message',
        [
            m.PeerTransferQueueFailed.Request('other', 'Banned'),
            m.PeerUploadFailed.Request('other'),
            m.PeerPlaceInQueueReply.Request('other', 4),
        ],
    )
    async def test_news_of_a_file_that_is_not_a_download_is_ignored(self, s: Setup, message: object):
        record = await s.download()

        await s.send(message)

        assert record.state is S.QUEUED
        assert record.data.retry.attempts == 0

    async def test_news_of_an_upload_is_not_news_of_a_download(self, s: Setup):
        record = await s.download()
        assert record.direction is TransferDirection.DOWNLOAD

        await s.send(m.PeerUploadFailed.Request(FILE), PeerConnection('carol'))

        assert record.data.retry.attempts == 0

    async def test_news_on_a_connection_without_a_user_is_ignored(self, s: Setup):
        record = await s.download()

        await s.send(m.PeerUploadFailed.Request(FILE), PeerConnection(None))

        assert record.data.retry.attempts == 0


class TestAdmission:
    async def test_an_offer_that_does_not_fit_is_told_we_are_queued(
        self, s: Setup, clock: ManualClock, scope: TaskScope
    ):
        s = Setup(clock, scope, max_per_user=1)
        first = await s.service.add_download('alice', 'a')
        second = await s.service.add_download('alice', 'b')

        await s.offer(ticket=1, filename='a')
        await s.offer(ticket=2, filename='b')
        await let_the_loop_run()

        assert s.connection.accepted() == [1]
        assert s.connection.refusals() == [(2, 'Queued')]
        assert second.state is S.QUEUED
        s.attempts.cancel(first)
        await eventually(lambda: len(s.attempts) == 0)


class TestAdmissionAtomically:
    async def test_a_scope_that_is_closing_refuses_before_anything_changed(self, s: Setup, scope: TaskScope):
        record = await s.download()
        await scope.close(timeout=1)

        await s.offer()

        assert s.connection.refusals() == [(TICKET, 'Queued')]
        assert record.state is S.QUEUED
        assert record.activity.step is None
        assert len(s.attempts) == 0
        assert s.attempts.get(record) is None
        assert s.attempts.has_room('alice')

    async def test_a_transfer_that_cannot_connect_gives_the_reservation_back(self, s: Setup):
        record = await s.download()

        def refuse(*args: object, **kwargs: object) -> None:
            raise ValueError("the row cannot be stored")

        s.service.move = refuse  # type: ignore[method-assign]
        await s.offer()
        await let_the_loop_run()

        assert s.connection.refusals() == [(TICKET, 'Cancelled')]
        assert record.state is S.QUEUED
        assert len(s.attempts) == 0
        assert s.connection.accepted() == []  # the task never ran

    async def test_two_offers_for_the_last_slot_take_it_once(self, s: Setup):
        s.attempts._max_active = 1
        first = await s.download()
        second = await s.service.add_download('bob', FILE)

        await s.offer()
        await s.send(m.PeerTransferRequest.Request(1, TICKET, FILE, 1000), PeerConnection('bob'))

        assert (first.state, second.state) == (S.CONNECTING, S.QUEUED)
        assert len(s.attempts) == 1

    async def test_two_offers_with_one_ticket_start_one_attempt(self, s: Setup):
        s.attempts._max_per_user = None
        first = await s.download()
        second = await s.service.add_download('alice', 'other')

        await s.offer()
        await s.offer(filename='other')

        assert [first.state, second.state].count(S.CONNECTING) == 1
        assert len(s.attempts) == 1
