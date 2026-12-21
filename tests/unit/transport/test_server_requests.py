"""Asking the server, alone and with other callers"""

import asyncio

import pytest

from aioslsk._model.errors import RequestTimeoutError
from aioslsk._transport.constants import SERVER_REQUEST_TIMEOUT
from aioslsk._transport.errors import ConnectionLost
from aioslsk._transport.requests import RequestRegistry
from aioslsk._transport.router import Router
from aioslsk._transport.server_requests import ServerRequests
from aioslsk._transport.types import CloseReason
from aioslsk._util.clock import ManualClock
from aioslsk._util.tasks import TaskScope
from aioslsk.protocol import messages as m
from tests.unit.transport.helpers import FakeConnection
from tests.waiting import let_the_loop_run


class Link:
    def __init__(self) -> None:
        self.sent: list[object] = []
        self.lost: bool = False

    def send_nowait(self, *messages: object) -> None:
        if self.lost:
            raise ConnectionLost(CloseReason.EOF)

        self.sent.extend(messages)


class Rig:
    def __init__(self, clock: ManualClock, scope: TaskScope) -> None:
        self.link = Link()
        self.requests = RequestRegistry(clock, strict=True)
        self.requests.begin_session()
        self.asker = ServerRequests(self.link, self.requests, scope)  # type: ignore[arg-type]
        self.scope = scope

    def status(self, username: str = 'alice') -> m.GetUserStatus.Response:
        return m.GetUserStatus.Response(username, 2, False)

    def ask(self, username: str = 'alice', *, share: bool = True) -> asyncio.Task[m.GetUserStatus.Response]:
        return asyncio.ensure_future(
            self.asker.request(m.GetUserStatus.Request(username), m.GetUserStatus.Response, key=username, share=share)
        )

    def reply(self, message: object, generation: int | None = None) -> int:
        connection = FakeConnection(generation=self.requests.generation if generation is None else generation)
        return self.requests.resolve(message, connection)  # type: ignore[arg-type]


@pytest.fixture
def rig(clock: ManualClock, scope: TaskScope) -> Rig:
    return Rig(clock, scope)


class TestAnswer:
    async def test_the_reply_is_returned_and_nothing_is_left(self, rig: Rig):
        task = rig.ask(share=False)
        await let_the_loop_run()
        assert rig.link.sent == [m.GetUserStatus.Request('alice')]

        rig.reply(rig.status())

        assert (await task).username == 'alice'
        assert len(rig.requests) == 0 and len(rig.asker) == 0

    async def test_no_connection_is_connection_lost(self, rig: Rig):
        rig.link.lost = True

        with pytest.raises(ConnectionLost):
            await rig.ask(share=False)

        assert len(rig.requests) == 0

    async def test_a_reply_that_does_not_come_is_a_timeout(self, rig: Rig, clock: ManualClock):
        task = rig.ask()
        await let_the_loop_run()

        await clock.advance(SERVER_REQUEST_TIMEOUT)

        with pytest.raises(RequestTimeoutError, match='GetUserStatus'):
            await task
        assert len(rig.requests) == 0 and len(rig.asker) == 0

    async def test_the_timeout_is_the_one_asked_for(self, rig: Rig, clock: ManualClock):
        task = asyncio.ensure_future(
            rig.asker.request(m.GetUserStatus.Request('alice'), m.GetUserStatus.Response, key='alice', timeout=3)
        )
        await let_the_loop_run()

        await clock.advance(3)

        with pytest.raises(RequestTimeoutError):
            await task

    async def test_a_connection_lost_while_waiting_ends_every_caller(self, rig: Rig):
        tasks = [rig.ask(), rig.ask(), rig.ask('bob')]
        await let_the_loop_run()

        rig.requests.fail_server(rig.requests.generation, ConnectionLost(CloseReason.EOF))

        for task in tasks:
            with pytest.raises(ConnectionLost):
                await task
        assert len(rig.asker) == 0

    async def test_a_scope_that_closes_ends_what_is_shared(self, clock: ManualClock):
        scope = TaskScope('test', strict=True, clock=clock)
        rig = Rig(clock, scope)
        task = rig.ask()
        await let_the_loop_run()

        await scope.close(timeout=1)

        with pytest.raises(asyncio.CancelledError):
            await task
        assert len(rig.asker) == 0


class TestSharing:
    async def test_the_same_question_at_the_same_time_is_one_request(self, rig: Rig):
        tasks = [rig.ask() for _ in range(3)]
        await let_the_loop_run()
        assert rig.link.sent == [m.GetUserStatus.Request('alice')]

        rig.reply(rig.status())

        assert [(await task).username for task in tasks] == ['alice'] * 3
        assert len(rig.asker) == 0

    async def test_another_key_is_another_request(self, rig: Rig):
        tasks = [rig.ask('alice'), rig.ask('bob')]
        await let_the_loop_run()

        assert rig.link.sent == [m.GetUserStatus.Request('alice'), m.GetUserStatus.Request('bob')]
        rig.reply(rig.status('alice'))
        rig.reply(rig.status('bob'))
        assert [(await task).username for task in tasks] == ['alice', 'bob']

    async def test_another_type_is_another_request(self, rig: Rig):
        status = rig.ask()
        stats = asyncio.ensure_future(
            rig.asker.request(m.GetUserStats.Request('alice'), m.GetUserStats.Response, key='alice', share=True)
        )
        await let_the_loop_run()

        assert len(rig.link.sent) == 2
        rig.reply(rig.status())
        assert (await status).username == 'alice'
        assert not stats.done()
        stats.cancel()

    async def test_what_is_not_shared_is_sent_every_time(self, rig: Rig):
        tasks = [rig.ask(share=False), rig.ask(share=False)]
        await let_the_loop_run()

        assert rig.link.sent == [m.GetUserStatus.Request('alice')] * 2
        rig.reply(rig.status())
        await asyncio.gather(*tasks)

    async def test_a_caller_that_leaves_does_not_stop_the_others(self, rig: Rig):
        leaving, staying = rig.ask(), rig.ask()
        await let_the_loop_run()

        leaving.cancel()
        await let_the_loop_run()
        rig.reply(rig.status())

        assert (await staying).username == 'alice'
        assert leaving.cancelled()

    async def test_the_next_question_is_a_new_request(self, rig: Rig):
        first = rig.ask()
        await let_the_loop_run()
        rig.reply(rig.status())
        await first

        second = rig.ask()
        await let_the_loop_run()

        assert len(rig.link.sent) == 2
        rig.reply(rig.status())
        await second


class TestSessions:
    async def test_a_request_of_the_old_session_is_not_joined_by_the_new_one(self, rig: Rig):
        old = rig.ask()
        await let_the_loop_run()
        rig.requests.fail_server(rig.requests.generation, ConnectionLost(CloseReason.EOF))
        rig.requests.begin_session()

        new = rig.ask()
        await let_the_loop_run()

        assert rig.link.sent == [m.GetUserStatus.Request('alice')] * 2
        rig.reply(rig.status())
        assert (await new).username == 'alice'
        with pytest.raises(ConnectionLost):
            await old

    async def test_the_reply_of_the_old_session_does_not_answer_the_new_one(self, rig: Rig):
        old_generation = rig.requests.generation
        rig.ask()
        rig.requests.begin_session()
        new = rig.ask()
        await let_the_loop_run()

        assert rig.reply(rig.status(), generation=old_generation) == 0
        assert not new.done()
        rig.reply(rig.status())
        await new

    async def test_a_request_that_starts_after_its_session_is_not_sent(self, rig: Rig):
        task = rig.ask()
        await asyncio.sleep(0)  # admitted in this session, the task of the request has not run
        rig.requests.begin_session()  # the next session starts before it does

        with pytest.raises(ConnectionLost):
            await task

        assert rig.link.sent == []
        assert len(rig.requests) == 0


class TestOwnerFirst:
    async def test_the_owner_has_the_reply_before_the_waiter_wakes(self, rig: Rig):
        router = Router(rig.requests, strict=True)
        seen: list[str] = []
        router.register(m.GetUserStatus.Response, lambda message, connection: seen.append('owner'), owner='users')
        task = rig.ask()
        await let_the_loop_run()

        await router.dispatch(rig.status(), FakeConnection(generation=rig.requests.generation))  # type: ignore[arg-type]
        await task
        seen.append('waiter')

        assert seen == ['owner', 'waiter']
