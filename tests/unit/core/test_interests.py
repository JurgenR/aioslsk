"""Interests and recommendations"""

import pytest

from aioslsk._core.interests import Interests
from aioslsk._core.session import SessionInfo
from aioslsk._model.config import Config, Credentials, InterestsConfig
from aioslsk._model.errors import RequestTimeoutError
from aioslsk._model.events import (
    Event,
    RecommendationsReceived,
    SimilarUsersReceived,
    UserInterestsReceived,
)
from aioslsk._model.interests import Recommendation, Recommendations, SimilarUser
from aioslsk._model.users import UserInterests
from aioslsk._util.clock import ManualClock
from aioslsk._util.config_view import ConfigView
from aioslsk._util.tasks import TaskScope
from aioslsk.protocol import messages as m
from aioslsk.protocol.primitives import Recommendation as WireRecommendation
from aioslsk.protocol.primitives import SimilarUser as WireSimilarUser
from tests.unit.core.wire import Wire
from tests.waiting import let_the_loop_run

INFO = SessionInfo('me', 'hello', '127.0.0.1', None)


class Harness:
    def __init__(self, scope: TaskScope, clock: ManualClock, interests: InterestsConfig | None = None) -> None:
        self.wire = Wire(clock)
        self.interests_config = interests if interests is not None else InterestsConfig()
        self.events: list[Event] = []
        self.interests = Interests(
            self.wire.link,
            self.wire.requests,
            ConfigView(lambda: self.interests_config),
            self.events.append,
            scope,
        )
        self.interests.register_handlers(self.wire.router)

    def change(self, new: InterestsConfig) -> None:
        old = Config(Credentials('me', 'x'), interests=self.interests_config)
        self.interests_config = new
        self.interests.config_changed(old, Config(Credentials('me', 'x'), interests=new))


@pytest.fixture
def h(scope: TaskScope, clock: ManualClock) -> Harness:
    return Harness(scope, clock)


class TestAdvertising:
    def test_everything_is_sent_when_the_session_starts(self, scope: TaskScope, clock: ManualClock):
        h = Harness(scope, clock, InterestsConfig(liked=frozenset({'b', 'a'}), hated=frozenset({'x'})))

        h.interests.session_started(INFO)

        assert h.wire.link.sent == [
            m.AddInterest.Request('a'),
            m.AddInterest.Request('b'),
            m.AddHatedInterest.Request('x'),
        ]

    def test_nothing_is_sent_without_interests(self, h: Harness):
        h.interests.session_started(INFO)

        assert h.wire.link.sent == []

    def test_the_difference_is_sent_while_there_is_a_session(self, scope: TaskScope, clock: ManualClock):
        h = Harness(scope, clock, InterestsConfig(liked=frozenset({'a', 'b'}), hated=frozenset({'x'})))
        h.interests.session_started(INFO)
        h.wire.link.sent.clear()

        h.change(InterestsConfig(liked=frozenset({'b', 'c'}), hated=frozenset({'y'})))

        assert h.wire.link.sent == [
            m.RemoveInterest.Request('a'),
            m.RemoveHatedInterest.Request('x'),
            m.AddInterest.Request('c'),
            m.AddHatedInterest.Request('y'),
        ]

    def test_a_change_without_a_session_is_sent_with_the_next_one(self, h: Harness):
        h.change(InterestsConfig(liked=frozenset({'a'})))
        assert h.wire.link.sent == []

        h.interests.session_started(INFO)

        assert h.wire.link.sent == [m.AddInterest.Request('a')]

    def test_a_lost_connection_does_not_fail_the_change(self, h: Harness):
        h.interests.session_started(INFO)
        h.wire.link.fail = True

        h.change(InterestsConfig(liked=frozenset({'a'})))

    def test_nothing_is_sent_after_the_session_ended(self, h: Harness):
        h.interests.session_started(INFO)
        h.interests.session_ended()

        h.change(InterestsConfig(liked=frozenset({'a'})))

        assert h.wire.link.sent == []


class TestAsking:
    async def test_recommendations_are_returned_and_published(self, h: Harness, scope: TaskScope):
        task = scope.spawn(h.interests.recommendations(), name='ask')
        await let_the_loop_run()
        assert h.wire.link.sent == [m.GetRecommendations.Request()]

        await h.wire.receive(
            m.GetRecommendations.Response([WireRecommendation('jazz', 5)], [WireRecommendation('polka', -3)])
        )

        expected = Recommendations((Recommendation('jazz', 5),), (Recommendation('polka', -3),))
        assert await task == expected
        assert h.events == [RecommendationsReceived(expected)]

    async def test_global_recommendations_say_so(self, h: Harness, scope: TaskScope):
        task = scope.spawn(h.interests.global_recommendations(), name='ask')
        await let_the_loop_run()

        await h.wire.receive(m.GetGlobalRecommendations.Response([WireRecommendation('rock', 9)], []))

        assert (await task).recommendations == (Recommendation('rock', 9),)
        assert h.events == [RecommendationsReceived(await task, is_global=True)]

    async def test_item_recommendations_are_for_the_item(self, h: Harness, scope: TaskScope):
        task = scope.spawn(h.interests.item_recommendations('jazz'), name='ask')
        await let_the_loop_run()
        assert h.wire.link.sent == [m.GetItemRecommendations.Request('jazz')]

        await h.wire.receive(m.GetItemRecommendations.Response('other', [WireRecommendation('x', 1)]))
        await let_the_loop_run()
        assert not task.done()

        await h.wire.receive(m.GetItemRecommendations.Response('jazz', [WireRecommendation('blues', 3)]))

        assert (await task).recommendations == (Recommendation('blues', 3),)

    async def test_similar_users_have_a_rating(self, h: Harness, scope: TaskScope):
        task = scope.spawn(h.interests.similar_users(), name='ask')
        await let_the_loop_run()

        await h.wire.receive(m.GetSimilarUsers.Response([WireSimilarUser('alice', 4)]))

        assert await task == (SimilarUser('alice', 4),)
        assert h.events == [SimilarUsersReceived((SimilarUser('alice', 4),))]

    async def test_similar_users_of_an_item_have_none(self, h: Harness, scope: TaskScope):
        task = scope.spawn(h.interests.similar_users('jazz'), name='ask')
        await let_the_loop_run()
        assert h.wire.link.sent == [m.GetItemSimilarUsers.Request('jazz')]

        await h.wire.receive(m.GetItemSimilarUsers.Response('jazz', ['alice']))

        assert await task == (SimilarUser('alice'),)
        assert h.events == [SimilarUsersReceived((SimilarUser('alice'),), item='jazz')]

    async def test_the_interests_of_a_user_are_filled(self, h: Harness, scope: TaskScope):
        task = scope.spawn(h.interests.get_user_interests('alice'), name='ask')
        await let_the_loop_run()
        assert h.wire.link.sent == [m.GetUserInterests.Request('alice')]

        await h.wire.receive(m.GetUserInterests.Response('alice', ['jazz', 'folk'], ['polka']))

        expected = UserInterests('alice', ('jazz', 'folk'), ('polka',))
        assert await task == expected
        assert h.events == [UserInterestsReceived('alice', expected)]

    async def test_callers_for_the_same_thing_share_a_request(self, h: Harness, scope: TaskScope):
        first = scope.spawn(h.interests.get_user_interests('alice'), name='first')
        second = scope.spawn(h.interests.get_user_interests('alice'), name='second')
        await let_the_loop_run()

        await h.wire.receive(m.GetUserInterests.Response('alice', ['jazz'], []))

        assert await first == await second
        assert h.wire.link.sent == [m.GetUserInterests.Request('alice')]

    async def test_no_answer_is_a_timeout(self, h: Harness, scope: TaskScope, clock: ManualClock):
        async def outcome() -> BaseException | None:
            try:
                await h.interests.recommendations()

            except RequestTimeoutError as exc:
                return exc

            return None

        task = scope.spawn(outcome(), name='ask')
        await let_the_loop_run()

        await clock.advance(10)

        assert isinstance(await task, RequestTimeoutError)

    def test_the_replies_are_owned_by_the_interests(self, h: Harness):
        owners = h.wire.router.owners()

        for message in (
            m.GetRecommendations.Response,
            m.GetGlobalRecommendations.Response,
            m.GetItemRecommendations.Response,
            m.GetSimilarUsers.Response,
            m.GetItemSimilarUsers.Response,
            m.GetUserInterests.Response,
        ):
            assert owners[message] == 'interests'
