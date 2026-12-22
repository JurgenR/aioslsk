"""Answering the searches of others

Searches come in all the time and most of them find nothing. They wait for
their turn in a queue: one that finds it full is dropped, and so is one that
waited for so long that nobody looks at its results any more. What was found is
always sent, however long it takes to reach the user
"""

from __future__ import annotations

import asyncio
from collections import Counter, OrderedDict, deque
from collections.abc import Callable, Collection
from contextlib import AbstractContextManager
from dataclasses import dataclass
import enum
import logging
from typing import Protocol

from ..._model.config import SearchConfig
from ..._model.errors import PeerError, StoreError
from ..._model.events import Event, SearchRequestReceived
from ..._store.search_query import SearchQuery
from ..._transport.connection import MessageConnection
from ..._transport.errors import ConnectionLost
from ..._transport.router import Router
from ..._util.clock import Clock
from ..._util.config_view import ConfigView
from ..._util.tasks import TaskScope
from ...protocol import messages as m
from ..session import SessionInfo
from ..shares.replies import FoundFile, UploadLoad
from ..shares.service import VisibleShares

__all__ = ['IncomingSearch', 'SearchOutcome', 'SearchResponder', 'SearchSource']

logger = logging.getLogger(__name__)

MAX_WAITING: int = 100
"""Searches that wait for their turn, more are dropped"""
MAX_WAIT: float = 10
"""Seconds after which a search that waits is not worth answering"""
MAX_QUERY_LENGTH: int = 500
MAX_QUERY_TERMS: int = 50
DUPLICATE_INTERVAL: float = 60
"""Seconds in which the same search is the same one, that came another way"""
MAX_CONNECTING: int = 100
"""Answers that make a connection at once, the others wait for them"""
LOG_INTERVAL: float = 60
IDLE: UploadLoad = UploadLoad(has_slots_free=True, average_speed=0, queue_size=0)


class SearchSource(enum.Enum):
    """The way that a search came to us"""

    SERVER = 'server'
    DISTRIBUTED = 'distributed'


class SearchOutcome(enum.Enum):
    """What became of a search"""

    ANSWERED = 'answered'
    NOTHING_FOUND = 'nothing found'
    FAILED = 'failed'
    FULL = 'dropped, too many are waiting'
    EXPIRED = 'dropped, it waited too long'
    DUPLICATE = 'dropped, it came before'
    INVALID = 'dropped, not a query that we answer'


DROPPED: tuple[SearchOutcome, ...] = (SearchOutcome.FULL, SearchOutcome.EXPIRED)
"""What tells that there are more searches than we can answer"""


@dataclass(frozen=True, slots=True)
class IncomingSearch:
    username: str
    ticket: int
    query: str
    source: SearchSource


@dataclass(frozen=True, slots=True)
class _Waiting:
    search: IncomingSearch
    query: SearchQuery
    since: float


class SearchedShares(Protocol):
    def visible(self, username: str | None) -> VisibleShares: ...
    async def find_files(
        self, query: SearchQuery, visible: VisibleShares, limit: int, phrases: Collection[str] = ()
    ) -> list[FoundFile]: ...
    async def search_reply(
        self, username: str, found: Collection[FoundFile], own_name: str, ticket: int, load: UploadLoad
    ) -> bytes | None: ...


class PeerConnections(Protocol):
    async def get(self, username: str) -> MessageConnection: ...
    def busy(self, connection: MessageConnection) -> AbstractContextManager[None]: ...


class SearchResponder:
    """Looks in our shares for others and sends them what was found

    :param shares: what is searched, and who sees what
    :param load: tells how busy the uploads are
    """

    def __init__(
        self,
        shares: SearchedShares,
        pool: PeerConnections,
        config: ConfigView[SearchConfig],
        publish: Callable[[Event], None],
        scope: TaskScope,
        clock: Clock,
        load: Callable[[], UploadLoad] = lambda: IDLE,
    ) -> None:
        self._shares: SearchedShares = shares
        self._pool: PeerConnections = pool
        self._config: ConfigView[SearchConfig] = config
        self._publish: Callable[[Event], None] = publish
        self._scope: TaskScope = scope
        self._clock: Clock = clock
        self._load: Callable[[], UploadLoad] = load

        self._own_name: str | None = None
        """Our name, ``None`` while there is no session"""
        self._phrases: tuple[str, ...] = ()
        """What the server does not want to see in a result"""
        self._queue: deque[_Waiting] = deque()
        self._seen: OrderedDict[tuple[str, int], float] = OrderedDict()
        self._worker: asyncio.Task[None] | None = None
        self._connecting: asyncio.Semaphore = asyncio.Semaphore(MAX_CONNECTING)
        self._logged_at: float | None = None
        self._logged: Counter[SearchOutcome] = Counter()
        self.counts: Counter[tuple[SearchSource, SearchOutcome]] = Counter()
        """What became of the searches"""

    def register_handlers(self, router: Router) -> None:
        router.register(m.FileSearch.Response, self._on_file_search, owner='search_responder')
        router.register(m.ExcludedSearchPhrases.Response, self._on_excluded_phrases, owner='search_responder')

    def session_started(self, info: SessionInfo) -> None:
        self._own_name = info.username

    def session_ended(self) -> None:
        self._own_name = None
        self._phrases = ()
        self._queue.clear()
        self._seen.clear()

    def _on_excluded_phrases(self, message: m.ExcludedSearchPhrases.Response, connection: MessageConnection) -> None:
        self._phrases = tuple(message.phrases)

    def _on_file_search(self, message: m.FileSearch.Response, connection: MessageConnection) -> None:
        self.handle(IncomingSearch(message.username, message.ticket, message.query, SearchSource.SERVER))

    # Taking searches in

    def handle(self, search: IncomingSearch) -> None:
        """Take a search in, wherever it came from. Nothing waits for it"""
        if self._own_name is None or self._scope.closing or search.username == self._own_name:
            return

        visible = self._shares.visible(search.username)
        if not visible.open and not visible.locked:
            # Blocked, or there is nothing for this user
            return

        if self._is_duplicate(search):
            self._count(search, SearchOutcome.DUPLICATE)
            return

        if len(search.query) > MAX_QUERY_LENGTH or len(search.query.split()) > MAX_QUERY_TERMS:
            self._count(search, SearchOutcome.INVALID)
            return

        query = SearchQuery.parse(search.query)
        if not query.asks:
            self._count(search, SearchOutcome.INVALID)
            return

        if len(self._queue) >= MAX_WAITING:
            self._count(search, SearchOutcome.FULL)
            return

        self._queue.append(_Waiting(search, query, self._clock.monotonic()))
        if self._worker is None:
            self._worker = self._scope.spawn(self._work(), name='answer searches')

    def _is_duplicate(self, search: IncomingSearch) -> bool:
        now = self._clock.monotonic()
        while self._seen and now - next(iter(self._seen.values())) >= DUPLICATE_INTERVAL:
            self._seen.popitem(last=False)

        key = (search.username, search.ticket)
        if key in self._seen:
            return True

        self._seen[key] = now
        return False

    # Answering them

    async def _work(self) -> None:
        try:
            while self._queue:
                waiting = self._queue.popleft()
                if self._clock.monotonic() - waiting.since > MAX_WAIT:
                    self._count(waiting.search, SearchOutcome.EXPIRED)
                    continue

                await self._answer(waiting)

        finally:
            self._worker = None

    async def _answer(self, waiting: _Waiting) -> None:
        search = waiting.search
        visible = self._shares.visible(search.username)
        try:
            found = await self._shares.find_files(
                waiting.query, visible, self._config().max_results, phrases=self._phrases
            )

        except StoreError as exc:
            logger.warning("cannot search for %s", search.username, exc_info=exc)
            self._count(search, SearchOutcome.FAILED)
            return

        self._count(search, SearchOutcome.ANSWERED if found else SearchOutcome.NOTHING_FOUND)
        self._publish(SearchRequestReceived(search.username, search.query, len(found)))
        own_name = self._own_name
        if found and own_name is not None and not self._scope.closing:
            self._scope.spawn(self._send(search, found, own_name), name=f'search-reply-{search.username}')

    async def _send(self, search: IncomingSearch, found: list[FoundFile], own_name: str) -> None:
        try:
            async with self._connecting:
                connection = await self._pool.get(search.username)

            # Made now: connecting can take a minute, and who sees what can
            # have changed
            with self._pool.busy(connection):
                reply = await self._shares.search_reply(search.username, found, own_name, search.ticket, self._load())
                if reply is not None:
                    await connection.send_serialized(reply)

        except (PeerError, ConnectionLost) as exc:
            logger.debug("%s did not get the results of a search : %s", search.username, exc)

    # Counting

    def _count(self, search: IncomingSearch, outcome: SearchOutcome) -> None:
        self.counts[search.source, outcome] += 1
        self._logged[outcome] += 1
        if outcome not in DROPPED:
            return

        now = self._clock.monotonic()
        if self._logged_at is None or now - self._logged_at >= LOG_INTERVAL:
            self._logged_at = now
            counts = ', '.join(f'{count} {outcome.value}' for outcome, count in self._logged.items())
            logger.info("there are more searches than we can answer : %s", counts)
            self._logged.clear()
