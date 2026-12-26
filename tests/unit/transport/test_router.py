"""The router"""

import asyncio
import logging

import pytest

from aioslsk._transport.errors import DuplicateOwnerError
from aioslsk._transport.requests import RequestRegistry
from aioslsk._transport.router import Router
from aioslsk._util.clock import ManualClock
from aioslsk._util.tasks import TaskScope, dispatch_active
from aioslsk._util.waiters import HandlerAwaitError
from aioslsk.protocol.messages import CheckPrivileges, GetUserStatus, Ping

from .helpers import FakeConnection


def status(username: str = 'alice') -> GetUserStatus.Response:
    return GetUserStatus.Response(username=username, status=2, privileged=False)


@pytest.fixture
def requests(clock: ManualClock, leaks) -> RequestRegistry:
    requests = RequestRegistry(clock, strict=True)
    leaks.track('requests', requests)
    return requests


@pytest.fixture
def router(requests: RequestRegistry) -> Router:
    return Router(requests, strict=True)


class TestOwners:
    def test_registering_records_the_owner(self, router: Router):
        router.register(GetUserStatus.Response, lambda message, conn: None, owner='users')

        assert router.owners() == {GetUserStatus.Response: 'users'}

    def test_a_second_owner_is_refused(self, router: Router):
        router.register(GetUserStatus.Response, lambda message, conn: None, owner='users')

        with pytest.raises(DuplicateOwnerError, match="'users'"):
            router.register(GetUserStatus.Response, lambda message, conn: None, owner='transfers')

        assert router.owners() == {GetUserStatus.Response: 'users'}


class TestDispatch:
    async def test_the_owner_gets_the_message_and_the_connection(self, router: Router):
        seen = []
        conn = FakeConnection()
        router.register(GetUserStatus.Response, lambda message, c: seen.append((message, c)), owner='users')

        await router.dispatch(status(), conn)

        assert seen == [(status(), conn)]

    async def test_a_handler_may_be_a_coroutine_function(self, router: Router):
        seen = []

        async def handler(message, conn) -> None:
            await asyncio.sleep(0)
            seen.append(message)

        router.register(GetUserStatus.Response, handler, owner='users')

        await router.dispatch(status(), FakeConnection())

        assert seen == [status()]

    async def test_the_owner_runs_before_the_waiters_are_woken(self, router: Router, requests: RequestRegistry):
        state: dict[str, str] = {}
        router.register(GetUserStatus.Response, lambda m, c: state.update(seen=m.username), owner='users')

        async with requests.expect(GetUserStatus.Response, key='alice') as expectation:
            await router.dispatch(status(), FakeConnection())
            await expectation.wait(1)

            assert state == {'seen': 'alice'}

    async def test_the_waiters_see_what_the_owner_changed(self, router: Router, requests: RequestRegistry):
        order = []
        router.register(GetUserStatus.Response, lambda m, c: order.append('handler'), owner='users')

        async with requests.expect(GetUserStatus.Response, key='alice') as expectation:
            await router.dispatch(status(), FakeConnection())
            order.append('woken')
            await expectation.wait(1)

        assert order == ['handler', 'woken']

    async def test_a_message_without_an_owner_still_wakes_the_waiters(self, router: Router, requests: RequestRegistry):
        async with requests.expect(CheckPrivileges.Response) as expectation:
            await router.dispatch(CheckPrivileges.Response(time_left=1), FakeConnection())

            assert (await expectation.wait(1)).time_left == 1

    async def test_a_message_nobody_wants_is_dropped_quietly(self, router: Router):
        await router.dispatch(Ping.Response(), FakeConnection())


class TestUnowned:
    async def test_only_what_nobody_takes_is_logged(
        self, router: Router, requests: RequestRegistry, caplog: pytest.LogCaptureFixture
    ):
        caplog.set_level(logging.DEBUG, logger='aioslsk')
        async with requests.expect(GetUserStatus.Response, key='alice') as expectation:
            await router.dispatch(status(), FakeConnection())
            await expectation.wait(1)

        assert caplog.records == []

        await router.dispatch(status(), FakeConnection())

        assert 'unhandled message GetUserStatus.Response' in caplog.text


class TestFailures:
    async def test_a_failing_handler_is_raised_in_strict_mode(self, router: Router):
        def broken(message, conn) -> None:
            raise ValueError('bug')

        router.register(GetUserStatus.Response, broken, owner='users')

        with pytest.raises(ValueError):
            await router.dispatch(status(), FakeConnection())

    async def test_a_failing_handler_is_logged_and_the_waiters_still_wake(
        self, requests: RequestRegistry, caplog: pytest.LogCaptureFixture
    ):
        router = Router(requests, strict=False)

        def broken(message, conn) -> None:
            raise ValueError('bug')

        router.register(GetUserStatus.Response, broken, owner='users')

        async with requests.expect(GetUserStatus.Response, key='alice') as expectation:
            await router.dispatch(status(), FakeConnection())
            await expectation.wait(1)

        assert any('users' in record.getMessage() for record in caplog.records)

    async def test_the_flag_is_cleared_after_a_failing_handler(self, router: Router):
        def broken(message, conn) -> None:
            raise ValueError('bug')

        router.register(GetUserStatus.Response, broken, owner='users')

        with pytest.raises(ValueError):
            await router.dispatch(status(), FakeConnection())

        assert dispatch_active.get() is False


class TestHandlersMayNotWait:
    async def test_a_task_that_a_handler_returns_is_not_awaited(
        self, router: Router, scope: TaskScope, clock: ManualClock
    ):
        release = asyncio.Event()
        router.register(GetUserStatus.Response, lambda m, c: scope.spawn(release.wait(), name='long'), owner='users')

        await router.dispatch(status(), FakeConnection())  # returns although the task runs on

        assert not release.is_set()
        release.set()
        await clock.settle()

    async def test_the_flag_is_set_while_a_handler_runs(self, router: Router):
        seen = []
        router.register(GetUserStatus.Response, lambda m, c: seen.append(dispatch_active.get()), owner='users')

        await router.dispatch(status(), FakeConnection())

        assert seen == [True]
        assert dispatch_active.get() is False

    async def test_waiting_in_a_handler_is_an_error_in_strict_mode(self, router: Router, requests: RequestRegistry):
        async def handler(message, conn) -> None:
            async with requests.expect(CheckPrivileges.Response) as expectation:
                await expectation.wait(1)

        router.register(GetUserStatus.Response, handler, owner='users')

        with pytest.raises(HandlerAwaitError):
            await router.dispatch(status(), FakeConnection())

        assert len(requests) == 0

    async def test_a_task_spawned_by_a_handler_may_wait(
        self, router: Router, requests: RequestRegistry, scope: TaskScope, clock: ManualClock
    ):
        results = []

        async def waiting() -> None:
            async with requests.expect(CheckPrivileges.Response) as expectation:
                results.append(await expectation.wait(5))

        router.register(GetUserStatus.Response, lambda m, c: scope.spawn(waiting(), name='wait'), owner='users')

        await router.dispatch(status(), FakeConnection())
        await clock.settle()
        await router.dispatch(CheckPrivileges.Response(time_left=3), FakeConnection())
        await clock.settle()

        assert [r.time_left for r in results] == [3]


class TestObserver:
    async def test_it_sees_everything_after_the_owner_and_the_waiters(self, router: Router, requests: RequestRegistry):
        seen: list[object] = []
        conn = FakeConnection()
        router.register(GetUserStatus.Response, lambda message, c: seen.append('owner'), owner='users')

        async with requests.expect(GetUserStatus.Response) as expectation:
            router.set_observer(lambda message, c: seen.append((message, c, expectation.expectation.done)))
            await router.dispatch(status(), conn)
            await router.dispatch(CheckPrivileges.Response(1), conn)

        assert seen == ['owner', (status(), conn, True), (CheckPrivileges.Response(1), conn, True)]
