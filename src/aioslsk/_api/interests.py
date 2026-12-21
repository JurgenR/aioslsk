"""``client.interests``: what we like and what the server recommends"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import replace
from typing import Protocol

from .._model.config import Config
from .._model.errors import ClientStoppedError
from .._model.interests import Recommendations, SimilarUser

__all__ = ['Interests']


class InterestsComponent(Protocol):
    async def recommendations(self) -> Recommendations: ...
    async def global_recommendations(self) -> Recommendations: ...
    async def item_recommendations(self, item: str) -> Recommendations: ...
    async def similar_users(self, item: str | None = None) -> tuple[SimilarUser, ...]: ...


class Interests:
    """Interests are settings: they are kept in the configuration and told to
    the server, again after every reconnect

    :param source: gives the interests of the run that is current
    :param mutate: changes the configuration, see
        :meth:`.ConfigHolder.mutate_config`
    :param running: tells whether the client is running
    """

    def __init__(
        self,
        source: Callable[[], InterestsComponent],
        mutate: Callable[[Callable[[Config], Config]], Awaitable[None]],
        running: Callable[[], bool],
    ) -> None:
        self._source: Callable[[], InterestsComponent] = source
        self._mutate: Callable[[Callable[[Config], Config]], Awaitable[None]] = mutate
        self._running: Callable[[], bool] = running

    def _interests(self) -> InterestsComponent:
        if not self._running():
            raise ClientStoppedError("the client is not running")

        return self._source()

    # What we like and hate

    async def add(self, item: str) -> None:
        """Like an item, it is no longer hated"""
        await self._mutate(lambda c: _with(c, liked=c.interests.liked | {item}, hated=c.interests.hated - {item}))

    async def add_hated(self, item: str) -> None:
        """Hate an item, it is no longer liked"""
        await self._mutate(lambda c: _with(c, liked=c.interests.liked - {item}, hated=c.interests.hated | {item}))

    async def remove(self, item: str) -> None:
        await self._mutate(lambda c: _with(c, liked=c.interests.liked - {item}))

    async def remove_hated(self, item: str) -> None:
        await self._mutate(lambda c: _with(c, hated=c.interests.hated - {item}))

    # What the server says

    async def recommendations(self) -> Recommendations:
        """The recommendations for our interests

        :raise RequestTimeoutError: the server did not answer
        :raise NotConnectedError: there is no connection to the server, or it
            was lost while the request waited. The server may have received it
        """
        return await self._interests().recommendations()

    async def global_recommendations(self) -> Recommendations:
        """The recommendations that go for all users

        :raise RequestTimeoutError: the server did not answer
        :raise NotConnectedError: there is no connection to the server, or it
            was lost while the request waited. The server may have received it
        """
        return await self._interests().global_recommendations()

    async def item_recommendations(self, item: str) -> Recommendations:
        """The recommendations that go with an item

        :raise RequestTimeoutError: the server did not answer
        :raise NotConnectedError: there is no connection to the server, or it
            was lost while the request waited. The server may have received it
        """
        return await self._interests().item_recommendations(item)

    async def similar_users(self, item: str | None = None) -> tuple[SimilarUser, ...]:
        """The users that are like us, or the ones that like an item

        :raise RequestTimeoutError: the server did not answer
        :raise NotConnectedError: there is no connection to the server, or it
            was lost while the request waited. The server may have received it
        """
        return await self._interests().similar_users(item)


def _with(config: Config, **changes: frozenset[str]) -> Config:
    return replace(config, interests=replace(config.interests, **changes))
