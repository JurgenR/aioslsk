"""Interests: what we like and hate, and what the server makes of it"""

from __future__ import annotations

from collections.abc import Callable
import logging
from typing import Protocol

from .._model.config import Config, InterestsConfig
from .._model.events import Event, RecommendationsReceived, SimilarUsersReceived, UserInterestsReceived
from .._model.interests import Recommendation, Recommendations, SimilarUser
from .._model.users import UserInterests
from .._transport.connection import MessageConnection
from .._transport.errors import ConnectionLost
from .._transport.requests import RequestRegistry
from .._transport.router import Router
from .._util.coalescer import Coalescer
from .._util.config_view import ConfigView
from .._util.tasks import TaskScope
from ..protocol import messages as m
from ..protocol import primitives
from ..protocol.primitives import MessageDataclass
from .ask import ask
from .session import SessionInfo

__all__ = [
    'Interests',
]

logger = logging.getLogger(__name__)


class ServerLink(Protocol):
    def send_nowait(self, *messages: MessageDataclass) -> None: ...


def _recommendations(
    recommendations: list[primitives.Recommendation], unrecommendations: list[primitives.Recommendation] | None = None
) -> Recommendations:
    return Recommendations(
        tuple(Recommendation(r.recommendation, r.score) for r in recommendations),
        tuple(Recommendation(r.recommendation, r.score) for r in unrecommendations or ()),
    )


def _similar_users(users: list[primitives.SimilarUser]) -> tuple[SimilarUser, ...]:
    return tuple(SimilarUser(user.username, user.score) for user in users)


def _item_similar_users(usernames: list[str]) -> tuple[SimilarUser, ...]:
    return tuple(SimilarUser(username) for username in usernames)


def _user_interests(message: m.GetUserInterests.Response) -> UserInterests:
    return UserInterests(message.username, tuple(message.interests), tuple(message.hated_interests))


class Interests:
    """Tells the server what we like and hate, and asks it for
    recommendations and similar users

    The server forgets the interests with the session, so they are sent again
    when a session starts. While there is one, a change of the configuration
    sends the difference

    :param config: the part of the configuration with the interests
    :param publish: gives an event to the public event bus
    :param scope: where the requests that callers share are run
    """

    def __init__(
        self,
        link: ServerLink,
        requests: RequestRegistry,
        config: ConfigView[InterestsConfig],
        publish: Callable[[Event], None],
        scope: TaskScope,
    ) -> None:
        self._link: ServerLink = link
        self._requests: RequestRegistry = requests
        self._config: ConfigView[InterestsConfig] = config
        self._publish: Callable[[Event], None] = publish
        self._online: bool = False
        self._items: Coalescer[str, Recommendations] = Coalescer(scope)
        self._item_users: Coalescer[str, tuple[SimilarUser, ...]] = Coalescer(scope)
        self._user_interests: Coalescer[str, UserInterests] = Coalescer(scope)
        self._own: Coalescer[str, Recommendations] = Coalescer(scope)
        self._own_users: Coalescer[str, tuple[SimilarUser, ...]] = Coalescer(scope)

    def register_handlers(self, router: Router) -> None:
        router.register(m.GetRecommendations.Response, self._on_recommendations, owner='interests')
        router.register(m.GetGlobalRecommendations.Response, self._on_global_recommendations, owner='interests')
        router.register(m.GetItemRecommendations.Response, self._on_item_recommendations, owner='interests')
        router.register(m.GetSimilarUsers.Response, self._on_similar_users, owner='interests')
        router.register(m.GetItemSimilarUsers.Response, self._on_item_similar_users, owner='interests')
        router.register(m.GetUserInterests.Response, self._on_user_interests, owner='interests')

    # The session and the configuration

    def session_started(self, info: SessionInfo) -> None:
        self._online = True
        config = self._config()
        self._send(
            *(m.AddInterest.Request(item) for item in sorted(config.liked)),
            *(m.AddHatedInterest.Request(item) for item in sorted(config.hated)),
        )

    def session_ended(self) -> None:
        self._online = False

    def config_changed(self, old: Config, new: Config) -> None:
        before, after = old.interests, new.interests
        self._send(
            *(m.RemoveInterest.Request(item) for item in sorted(before.liked - after.liked)),
            *(m.RemoveHatedInterest.Request(item) for item in sorted(before.hated - after.hated)),
            *(m.AddInterest.Request(item) for item in sorted(after.liked - before.liked)),
            *(m.AddHatedInterest.Request(item) for item in sorted(after.hated - before.hated)),
        )

    def _send(self, *messages: MessageDataclass) -> None:
        if not self._online or not messages:
            return

        try:
            self._link.send_nowait(*messages)

        except ConnectionLost:
            # The next session sends everything again
            logger.debug("the interests were not sent, the server connection is gone")

    # Asking

    async def recommendations(self) -> Recommendations:
        """The recommendations for the interests that we have"""
        return await self._own.run('', self._ask_recommendations)

    async def _ask_recommendations(self) -> Recommendations:
        reply = await ask(self._link, self._requests, m.GetRecommendations.Response, m.GetRecommendations.Request())
        return _recommendations(reply.recommendations, reply.unrecommendations)

    async def global_recommendations(self) -> Recommendations:
        """The recommendations that go for all users"""
        return await self._own.run('global', self._ask_global_recommendations)

    async def _ask_global_recommendations(self) -> Recommendations:
        reply = await ask(
            self._link, self._requests, m.GetGlobalRecommendations.Response, m.GetGlobalRecommendations.Request()
        )
        return _recommendations(reply.recommendations, reply.unrecommendations)

    async def item_recommendations(self, item: str) -> Recommendations:
        """The recommendations that go with an item"""
        return await self._items.run(item, lambda: self._ask_item_recommendations(item))

    async def _ask_item_recommendations(self, item: str) -> Recommendations:
        reply = await ask(
            self._link,
            self._requests,
            m.GetItemRecommendations.Response,
            m.GetItemRecommendations.Request(item),
            key=item,
        )
        return _recommendations(reply.recommendations)

    async def similar_users(self, item: str | None = None) -> tuple[SimilarUser, ...]:
        """The users that are like us, or the ones that like an item"""
        if item is None:
            return await self._own_users.run('', self._ask_similar_users)

        return await self._item_users.run(item, lambda: self._ask_item_similar_users(item))

    async def _ask_similar_users(self) -> tuple[SimilarUser, ...]:
        reply = await ask(self._link, self._requests, m.GetSimilarUsers.Response, m.GetSimilarUsers.Request())
        return _similar_users(reply.users)

    async def _ask_item_similar_users(self, item: str) -> tuple[SimilarUser, ...]:
        reply = await ask(
            self._link,
            self._requests,
            m.GetItemSimilarUsers.Response,
            m.GetItemSimilarUsers.Request(item),
            key=item,
        )
        return _item_similar_users(reply.usernames)

    async def get_user_interests(self, username: str) -> UserInterests:
        """What a user likes and hates"""
        return await self._user_interests.run(username, lambda: self._ask_user_interests(username))

    async def _ask_user_interests(self, username: str) -> UserInterests:
        reply = await ask(
            self._link,
            self._requests,
            m.GetUserInterests.Response,
            m.GetUserInterests.Request(username),
            key=username,
        )
        return _user_interests(reply)

    # What the server sends

    def _on_recommendations(self, message: m.GetRecommendations.Response, connection: MessageConnection) -> None:
        self._publish(RecommendationsReceived(_recommendations(message.recommendations, message.unrecommendations)))

    def _on_global_recommendations(
        self, message: m.GetGlobalRecommendations.Response, connection: MessageConnection
    ) -> None:
        recommendations = _recommendations(message.recommendations, message.unrecommendations)
        self._publish(RecommendationsReceived(recommendations, is_global=True))

    def _on_item_recommendations(
        self, message: m.GetItemRecommendations.Response, connection: MessageConnection
    ) -> None:
        self._publish(RecommendationsReceived(_recommendations(message.recommendations), item=message.item))

    def _on_similar_users(self, message: m.GetSimilarUsers.Response, connection: MessageConnection) -> None:
        self._publish(SimilarUsersReceived(_similar_users(message.users)))

    def _on_item_similar_users(self, message: m.GetItemSimilarUsers.Response, connection: MessageConnection) -> None:
        self._publish(SimilarUsersReceived(_item_similar_users(message.usernames), item=message.item))

    def _on_user_interests(self, message: m.GetUserInterests.Response, connection: MessageConnection) -> None:
        self._publish(UserInterestsReceived(message.username, _user_interests(message)))
