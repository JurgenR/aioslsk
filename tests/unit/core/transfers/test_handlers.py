"""What peers tell us about downloads"""

import pytest

from aioslsk._core.transfers.attempts import AttemptRegistry
from aioslsk._core.transfers.handlers import TransferHandlers
from aioslsk._core.transfers.record import TransferRecord
from aioslsk._core.transfers.requester import DownloadRequester
from aioslsk._model.transfers import FailureInfo
from aioslsk._model.enums import AttemptStep, QueueLocation, TransferDirection, TransferFailure, TransferState
from aioslsk._transport.requests import RequestRegistry
from aioslsk._transport.router import Router
from aioslsk._util.clock import ManualClock
from aioslsk._util.config_view import ConfigView
from aioslsk._util.tasks import TaskScope
from aioslsk.protocol import messages as m
from aioslsk.protocol.codec import Channel
from tests.unit.core.transfers.helpers import FakePeerConnection, Finisher, MemoryStorage, MemoryStore, lost
from tests.unit.core.transfers.test_requester import FakePeers, FakeUsers
from tests.waiting import eventually, let_the_loop_run
from aioslsk._core.transfers.service import TransferService
from aioslsk._model.config import RetryPolicy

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
    def __init__(self, clock: ManualClock, scope: TaskScope) -> None:
        self.service = TransferService(MemoryStore(), lambda event: None, clock, scope, strict=True)  # type: ignore[arg-type]
        self.requests = RequestRegistry(clock, strict=True)
        self.router = Router(self.requests, strict=True)
        self.storage = MemoryStorage()
        self.finisher = Finisher(self.service)
        self.users = FakeUsers()
        self.peers = FakePeers()
        self.requester = DownloadRequester(
            self.service, self.users, self.peers, self.requests, ConfigView.fixed(RetryPolicy()), scope, clock
        )
        self.attempts = AttemptRegistry(
            self.service, self.storage, self.finisher, self.requester.attempt_ended, scope, clock
        )
        self.service.added.connect(self.requester.on_added)
        self.service.changed.connect(self.requester.on_changed)
        self.service.changed.connect(self.attempts.on_changed)
        self.service.removed.connect(self.requester.on_removed)
        self.service.removed.connect(self.attempts.on_removed)
        self.handlers = TransferHandlers(self.service, self.attempts, self.requester)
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
        ):
            assert owners[message] == 'transfers'


class TestTransferRequest:
    async def test_a_queued_download_that_is_offered_is_started(self, s: Setup):
        record = await s.download()

        await s.offer()
        await eventually(lambda: s.connection.accepted())

        assert record.state is S.CONNECTING
        assert s.connection.accepted() == [TICKET]
        assert record.size == 1000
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
        await eventually(lambda: record.step is AttemptStep.AWAITING_CONNECTION)

        await s.offer()
        await let_the_loop_run()

        assert s.connection.accepted() == [TICKET]
        assert s.connection.refusals() == []
        s.attempts.cancel(record)
        await eventually(lambda: len(s.attempts) == 0)

    async def test_another_ticket_while_waiting_for_the_connection_is_ignored(self, s: Setup):
        record = await s.download()
        await s.offer()
        await eventually(lambda: record.step is AttemptStep.AWAITING_CONNECTION)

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
        await eventually(lambda: record.step is AttemptStep.AWAITING_CONNECTION)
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

        assert "no user" in caplog.text


class TestNews:
    async def test_the_queue_was_refused(self, s: Setup):
        record = await s.download()

        await s.send(m.PeerTransferQueueFailed.Request(FILE, 'File not shared.'))

        assert record.state is S.FAILED
        assert record.failure is not None and record.failure.reason is TransferFailure.FILE_NOT_SHARED

    async def test_another_reason_is_the_peer_that_rejects(self, s: Setup):
        record = await s.download()

        await s.send(m.PeerTransferQueueFailed.Request(FILE, 'Banned'))

        assert record.failure is not None
        assert record.failure.reason is TransferFailure.REMOTE_REJECTED
        assert record.failure.remote_reason == 'Banned'

    async def test_the_upload_failed(self, s: Setup):
        record = await s.download()

        await s.send(m.PeerUploadFailed.Request(FILE))

        assert record.state is S.QUEUED
        assert record.retry.attempts == 1
        assert record.retry.last_failure is TransferFailure.INTERRUPTED

    async def test_the_place_in_the_queue(self, s: Setup):
        record = await s.download()

        await s.send(m.PeerPlaceInQueueReply.Request(FILE, 4))

        assert record.queue is not None
        assert (record.queue.where, record.queue.position) == (QueueLocation.REMOTE, 4)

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
        assert record.retry.attempts == 0

    async def test_news_of_an_upload_is_not_news_of_a_download(self, s: Setup):
        record = await s.download()
        assert record.direction is TransferDirection.DOWNLOAD

        await s.send(m.PeerUploadFailed.Request(FILE), PeerConnection('carol'))

        assert record.retry.attempts == 0

    async def test_news_on_a_connection_without_a_user_is_ignored(self, s: Setup):
        record = await s.download()

        await s.send(m.PeerUploadFailed.Request(FILE), PeerConnection(None))

        assert record.retry.attempts == 0


class TestAdmission:
    async def test_an_offer_that_does_not_fit_is_told_we_are_queued(
        self, s: Setup, clock: ManualClock, scope: TaskScope
    ):
        s.attempts = AttemptRegistry(
            s.service, s.storage, s.finisher, s.requester.attempt_ended, scope, clock, max_per_user=1
        )
        s.service.changed.connect(s.attempts.on_changed)
        s.handlers = TransferHandlers(s.service, s.attempts, s.requester)
        s.router = Router(s.requests, strict=True)
        s.handlers.register_handlers(s.router)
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
