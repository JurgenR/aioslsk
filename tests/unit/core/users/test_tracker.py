"""Asking the server about users, and asking again"""

import pytest

from aioslsk._core.users.tracker import ADD_TIMEOUT, RETRY_DELAYS, Tracker
from aioslsk._transport.requests import RequestRegistry
from aioslsk._util.clock import ManualClock
from aioslsk._util.tasks import TaskScope
from aioslsk.protocol import messages as m
from tests.unit.core.wire import Link
from tests.unit.transport.helpers import FakeConnection
from tests.waiting import let_the_loop_run


class Harness:
    def __init__(self, scope: TaskScope, clock: ManualClock) -> None:
        self.requests = RequestRegistry(clock, strict=True)
        self.link = Link(self.requests, scope)
        self.tracker = Tracker(self.link, self.requests, scope, clock)

    def answer(self, username: str) -> int:
        return self.requests.resolve(m.AddUser.Response(username, True, 2), FakeConnection())  # type: ignore[arg-type]


@pytest.fixture
def h(scope: TaskScope, clock: ManualClock) -> Harness:
    return Harness(scope, clock)


class TestWatching:
    async def test_a_user_is_added_when_there_is_a_session(self, h: Harness):
        h.tracker.session_started()

        h.tracker.watch('alice')
        await let_the_loop_run()

        assert h.link.sent == [m.AddUser.Request('alice')]
        h.answer('alice')
        await let_the_loop_run()

    async def test_nothing_is_sent_before_the_session(self, h: Harness):
        h.tracker.watch('alice')
        await let_the_loop_run()

        assert h.link.sent == []
        assert 'alice' in h.tracker

    async def test_the_users_are_added_when_the_session_starts(self, h: Harness):
        h.tracker.watch('bob')
        h.tracker.watch('alice')

        h.tracker.session_started()
        await let_the_loop_run()

        assert h.link.sent == [m.AddUser.Request('alice'), m.AddUser.Request('bob')]
        h.answer('alice')
        h.answer('bob')
        await let_the_loop_run()

    async def test_a_user_is_removed_once_it_was_added(self, h: Harness):
        h.tracker.session_started()
        h.tracker.watch('alice')
        await let_the_loop_run()
        h.answer('alice')
        await let_the_loop_run()

        h.tracker.unwatch('alice')

        assert h.link.sent[-1] == m.RemoveUser.Request('alice')
        assert 'alice' not in h.tracker

    async def test_a_user_that_was_never_added_is_not_removed(self, h: Harness):
        h.tracker.watch('alice')

        h.tracker.unwatch('alice')
        h.tracker.session_started()
        await let_the_loop_run()

        assert h.link.sent == []

    async def test_a_watch_is_made_once(self, h: Harness):
        h.tracker.session_started()
        h.tracker.watch('alice')
        h.tracker.watch('alice')
        await let_the_loop_run()

        assert h.link.sent == [m.AddUser.Request('alice')]
        h.answer('alice')
        await let_the_loop_run()


class TestWatchAgain:
    async def test_a_worker_that_ends_does_not_replace_the_one_of_a_new_watch(self, h: Harness):
        h.tracker.session_started()
        h.tracker.watch('alice')
        await let_the_loop_run()
        old = h.tracker._watches['alice'].worker

        h.tracker.unwatch('alice')
        h.tracker.watch('alice')
        await let_the_loop_run()
        new = h.tracker._watches['alice'].worker

        assert new is not old
        assert old is not None and old.cancelled()
        h.answer('alice')
        await let_the_loop_run()
        assert h.tracker._watches['alice'].worker is None  # the new one is done
        assert h.link.sent.count(m.AddUser.Request('alice')) == 2
        assert m.RemoveUser.Request('alice') in h.link.sent

    async def test_a_new_session_starts_the_watch_again(self, h: Harness):
        h.tracker.session_started()
        h.tracker.watch('alice')
        await let_the_loop_run()
        h.answer('alice')
        await let_the_loop_run()
        h.tracker.session_ended()
        h.link.sent.clear()

        h.tracker.session_started()
        await let_the_loop_run()

        assert h.link.sent == [m.AddUser.Request('alice')]
        h.tracker.unwatch('alice')
        assert h.link.sent[-1] == m.RemoveUser.Request('alice')


class TestRetries:
    async def test_an_add_without_answer_is_sent_again(self, h: Harness, clock: ManualClock):
        h.tracker.session_started()
        h.tracker.watch('alice')
        await let_the_loop_run()

        await clock.advance(ADD_TIMEOUT)
        await clock.advance(RETRY_DELAYS[0])

        assert h.link.sent == [m.AddUser.Request('alice')] * 2
        h.answer('alice')
        await let_the_loop_run()

    async def test_it_gives_up_after_the_last_try(
        self, h: Harness, clock: ManualClock, caplog: pytest.LogCaptureFixture
    ):
        h.tracker.session_started()
        h.tracker.watch('alice')

        for delay in RETRY_DELAYS:
            await clock.advance(ADD_TIMEOUT)
            await clock.advance(delay)
        await clock.advance(ADD_TIMEOUT)

        assert len(h.link.sent) == len(RETRY_DELAYS) + 1
        assert "giving up" in caplog.text
        assert 'alice' in h.tracker  # the next session tries again

    async def test_the_end_of_the_session_stops_the_tries(self, h: Harness):
        h.tracker.session_started()
        h.tracker.watch('alice')
        await let_the_loop_run()

        h.tracker.session_ended()
        await let_the_loop_run()

        assert h.link.sent == [m.AddUser.Request('alice')]

    async def test_a_lost_connection_ends_the_try(self, h: Harness):
        h.link.fail = True
        h.tracker.session_started()

        h.tracker.watch('alice')
        await let_the_loop_run()

        assert h.link.sent == []
