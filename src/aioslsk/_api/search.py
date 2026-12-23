"""``client.search``: our own searches and the wishlist"""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import replace
from datetime import datetime
from types import TracebackType
from typing import Protocol, Self

from .._core.search.outgoing import OutgoingSearch
from .._model.config import Config, WishlistEntry
from .._model.enums import SearchFinishReason, SearchKind
from .._model.search import SearchResult
from .._model.types import SearchId
from .run import RunAccess

__all__ = ['Search', 'Searches', 'Wishlist']


class SearchComponent(Protocol):
    @property
    def active(self) -> tuple[OutgoingSearch, ...]: ...
    def start(
        self, query: str, *, room: str | None = None, username: str | None = None, timeout: float | None = None
    ) -> OutgoingSearch: ...
    def finish(self, search: OutgoingSearch, reason: SearchFinishReason) -> None: ...


class SearchRun(Protocol):
    """What the facade needs of a run"""

    @property
    def searches(self) -> SearchComponent: ...


class _Results:
    """Goes through the results of a search, and waits for the next one"""

    def __init__(self, search: OutgoingSearch) -> None:
        self._search: OutgoingSearch = search
        self._position: int = 0

    def __aiter__(self) -> Self:
        return self

    async def __anext__(self) -> SearchResult:
        if not await self._search.wait_for(self._position + 1):
            raise StopAsyncIteration

        self._position += 1
        return self._search.results[self._position - 1]


class Search:
    """A search that goes on until its time is over or it is closed

    Close it or use it as an ``async with`` block, a search without a timeout
    goes on otherwise. Going through it with ``async for`` gives every result
    from the first one on, and ends when the search does. What was found can
    still be read after that

    A search goes on when the connection to the server is lost, but it is not
    sent again. It ends when the client stops
    """

    __slots__ = ('_search', '_service')

    def __init__(self, service: SearchComponent, search: OutgoingSearch) -> None:
        self._service: SearchComponent = service
        self._search: OutgoingSearch = search

    @property
    def id(self) -> SearchId:
        return self._search.id

    @property
    def query(self) -> str:
        return self._search.query

    @property
    def kind(self) -> SearchKind:
        return self._search.kind

    @property
    def room(self) -> str | None:
        """The room that is searched, ``None`` for another kind of search"""
        return self._search.room

    @property
    def username(self) -> str | None:
        """The user that is searched, ``None`` for another kind of search"""
        return self._search.username

    @property
    def started_at(self) -> datetime:
        return self._search.started_at

    @property
    def active(self) -> bool:
        """Results can still come in"""
        return self._search.active

    @property
    def results(self) -> tuple[SearchResult, ...]:
        """What was found until now, one for every user that answered"""
        return tuple(self._search.results)

    @property
    def dropped(self) -> int:
        """Results that came after there were ``SearchConfig.max_kept_results``
        of them. They are only counted
        """
        return self._search.dropped

    async def collect(self, max_results: int | None = None) -> tuple[SearchResult, ...]:
        """Wait for the search to end and give what was found

        A search without a timeout only ends when it is closed

        :param max_results: do not wait any more when there are this many. The
            search goes on
        """
        if max_results is None:
            async for _ in self:
                pass

        elif max_results < 1:
            raise ValueError("max_results must be at least 1")

        else:
            await self._search.wait_for(max_results)

        return self.results[:max_results]

    async def close(self) -> None:
        """End the search. Closing again does nothing"""
        self._service.finish(self._search, SearchFinishReason.CLOSED)

    def __aiter__(self) -> AsyncIterator[SearchResult]:
        return _Results(self._search)

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.close()

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, Search):
            return NotImplemented

        return self._search is other._search

    def __hash__(self) -> int:
        return hash(self._search)

    def __repr__(self) -> str:
        return f"<Search {self.id} {self.query!r} {self.kind.value}>"


class Wishlist:
    """What is searched again and again while the client is connected

    The server decides how often. All entries that are enabled are searched
    then, and the searches of the round before end. The results come as
    ``SearchResultReceived`` events, and the searches are in
    :attr:`Searches.active`

    The entries are settings, they are kept in ``SearchConfig.wishlist``. A
    change counts from the next round on
    """

    def __init__(
        self, mutate: Callable[[Callable[[Config], Config]], Awaitable[None]], config: Callable[[], Config]
    ) -> None:
        self._mutate: Callable[[Callable[[Config], Config]], Awaitable[None]] = mutate
        self._config: Callable[[], Config] = config

    @property
    def entries(self) -> tuple[WishlistEntry, ...]:
        return self._config().search.wishlist

    async def add(self, query: str) -> None:
        """Add a query, one that is there already stays as it is

        :raise ValueError: it is not a query
        """
        entry = WishlistEntry(query)

        def add(entries: tuple[WishlistEntry, ...]) -> tuple[WishlistEntry, ...]:
            return entries if any(other.query == query for other in entries) else (*entries, entry)

        await self._mutate(lambda config: _with(config, add(config.search.wishlist)))

    async def remove(self, query: str) -> None:
        """Remove a query, does nothing when it is not there"""
        await self._mutate(
            lambda config: _with(config, tuple(entry for entry in config.search.wishlist if entry.query != query))
        )

    async def set_enabled(self, query: str, enabled: bool) -> None:
        """Search a query or leave it out, without removing it

        :raise ValueError: the query is not in the wishlist
        """

        def change(config: Config) -> Config:
            entries = config.search.wishlist
            if all(entry.query != query for entry in entries):
                raise ValueError(f"{query!r} is not in the wishlist")

            changed = WishlistEntry(query, enabled)
            return _with(config, tuple(changed if entry.query == query else entry for entry in entries))

        await self._mutate(change)


class Searches:
    """Searching the files of others

    :param access: gives the run that is current
    :param mutate: changes the configuration, see
        :meth:`.ConfigHolder.mutate_config`
    :param config: gives the configuration as it is now
    """

    def __init__(
        self,
        access: RunAccess[SearchRun],
        mutate: Callable[[Callable[[Config], Config]], Awaitable[None]],
        config: Callable[[], Config],
    ) -> None:
        self._access: RunAccess[SearchRun] = access
        self._wishlist: Wishlist = Wishlist(mutate, config)

    @property
    def wishlist(self) -> Wishlist:
        """What is searched again and again"""
        return self._wishlist

    @property
    def active(self) -> tuple[Search, ...]:
        """The searches that go on, the oldest first, with the ones of the
        wishlist
        """
        service = self._access.last().searches
        return tuple(Search(service, search) for search in service.active)

    async def start(
        self, query: str, *, room: str | None = None, user: str | None = None, timeout: float | None = None
    ) -> Search:
        """Search the files of everybody, or of one room or user

        All words have to be in the path of a file. ``*word`` is a word that
        ends like that and ``-word`` is one that is not in it

        :param room: only the users in this room, which we have to be in
        :param user: only this user
        :param timeout: seconds after which the search ends, ``None`` goes on
            until it is closed
        :raise ValueError: there is nothing to search for, both a room and a
            user are given, or the timeout is not more than 0
        :raise NotConnectedError: there is no connection to the server
        :raise ClientStoppedError: the client is stopped
        """
        if not query.strip():
            raise ValueError("there is nothing to search for")

        if room is not None and user is not None:
            raise ValueError("a search is in a room or at a user, not both")

        if timeout is not None and not timeout > 0:
            raise ValueError("timeout must be more than 0")

        service = self._access.current().searches
        return Search(service, service.start(query, room=room, username=user, timeout=timeout))


def _with(config: Config, wishlist: tuple[WishlistEntry, ...]) -> Config:
    return replace(config, search=replace(config.search, wishlist=wishlist))
