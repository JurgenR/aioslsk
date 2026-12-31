"""Answering the searches of others

Searches come in all the time and most of them find nothing. They wait for
their turn in a queue: one that finds it full is dropped, and so is one that
waited for so long that nobody looks at its results any more. What was found is
sent however long it takes to reach the user, as long as the session lasts. When
too many answers are on their way no more searches are done, and the queue fills
"""

from __future__ import annotations

import asyncio
from collections import Counter, OrderedDict, deque
from collections.abc import Callable, Collection
from contextlib import AbstractContextManager
from dataclasses import dataclass
import enum
from functools import partial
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
from ..._util.log import FieldLogger
from ..._util.tasks import TaskScope
from ...protocol import messages as m
from ..session import SessionInfo
from ..shares.replies import FoundFiles, Reply, UploadLoad
from ..shares.service import VisibleShares

__all__ = ['IncomingSearch', 'SearchOutcome', 'SearchResponder', 'SearchSource']

logger = FieldLogger(__name__)

MAX_WAITING: int = 5_000
"""Searches that wait for their turn, more are dropped. There are about a hundred
a second, with peaks of more than a thousand
"""
MAX_WAIT: float = 10
"""Seconds after which a search that waits is not worth answering"""
MAX_QUERY_LENGTH: int = 500
MAX_QUERY_TERMS: int = 50
DUPLICATE_INTERVAL: float = 60
"""Seconds in which the same search is the same one, that came another way"""
MAX_CONNECTING: int = 500
"""Answers that make a connection at once, the others wait for them. It can take
a minute before it is clear that a user cannot be reached. This is never more
than half of the connections that there can be
"""
MAX_ANSWERING: int = 2_000
"""Answers that are on their way, with what was found in memory"""
LOG_INTERVAL: float = 60
IDLE: UploadLoad = UploadLoad(has_slots_free=True, average_speed=0, queue_size=0)


class SearchSource(enum.Enum):
    """The way that a search came to us"""

    SERVER = 'server'
    DISTRIBUTED = 'distributed'


class SearchOutcome(enum.Enum):
    """What became of a search"""

    ANSWERED = 'answered'
    NOT_SENT = 'not delivered'
    NOTHING_FOUND = 'without results'
    FAILED = 'failed'
    FULL = 'dropped (queue full)'
    EXPIRED = 'dropped (expired)'
    DUPLICATE = 'dropped (duplicate)'
    INVALID = 'dropped (invalid query)'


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
    ) -> FoundFiles: ...
    def is_current(self, found: FoundFiles) -> bool: ...
    async def search_reply(
        self, username: str, found: FoundFiles, own_name: str, ticket: int, load: UploadLoad
    ) -> Reply | None: ...


class PeerConnections(Protocol):
    @property
    def limit(self) -> int: ...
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
        self._session: int = 0
        """Goes up when a session starts and when it ends"""
        self._phrases: tuple[str, ...] = ()
        """What the server does not want to see in a result"""
        self._queue: deque[_Waiting] = deque()
        self._seen: OrderedDict[tuple[str, int], float] = OrderedDict()
        self._worker: asyncio.Task[None] | None = None
        self._connecting: asyncio.Semaphore = asyncio.Semaphore(MAX_CONNECTING)
        self._answering: asyncio.Semaphore = asyncio.Semaphore(MAX_ANSWERING)
        self._logged_at: float | None = None
        self._logged: Counter[SearchOutcome] = Counter()
        self.counts: Counter[tuple[SearchSource, SearchOutcome]] = Counter()
        """What became of the searches"""

    def register_handlers(self, router: Router) -> None:
        router.register(m.FileSearch.Response, self._on_file_search, owner='search_responder')
        router.register(m.ExcludedSearchPhrases.Response, self._on_excluded_phrases, owner='search_responder')

    def session_started(self, info: SessionInfo) -> None:
        self._own_name = info.username
        self._session += 1
        # Here because the pool only knows its limit on a running loop
        self._connecting = asyncio.Semaphore(max(1, min(MAX_CONNECTING, self._pool.limit // 2)))

    def session_ended(self) -> None:
        self._own_name = None
        self._session += 1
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

        # Only now: one that was dropped can still come another way
        now = self._clock.monotonic()
        self._seen[search.username, search.ticket] = now
        self._queue.append(_Waiting(search, query, now))
        if self._worker is None:
            self._worker = self._scope.spawn(self._work(), name='answer searches')

    def _is_duplicate(self, search: IncomingSearch) -> bool:
        now = self._clock.monotonic()
        while self._seen and now - next(iter(self._seen.values())) >= DUPLICATE_INTERVAL:
            self._seen.popitem(last=False)

        return (search.username, search.ticket) in self._seen

    # Answering them

    async def _work(self) -> None:
        try:
            while self._queue:
                # Before the search, so the ones that come in wait in the queue
                # when the answers do not get away
                await self._answering.acquire()
                task: asyncio.Task[None] | None = None
                try:
                    task = await self._answer_next()

                finally:
                    if task is None:
                        self._answering.release()

                    else:
                        task.add_done_callback(lambda _: self._answering.release())

        finally:
            self._worker = None

    async def _answer_next(self) -> asyncio.Task[None] | None:
        """Do the search that waits the longest

        :return: what sends the answer, if there is one
        """
        if not self._queue:
            # The session ended meanwhile
            return None

        waiting = self._queue.popleft()
        search, session = waiting.search, self._session
        if self._clock.monotonic() - waiting.since > MAX_WAIT:
            self._count(search, SearchOutcome.EXPIRED)
            return None

        phrases = self._phrases
        try:
            found = await self._find(waiting, phrases)

        except StoreError as exc:
            logger.warning(
                "failed to process search from %s", search.username, exc_info=exc, extra={'username': search.username}
            )
            self._count(search, SearchOutcome.FAILED)
            return None

        if self._session != session:
            return None

        self._publish(SearchRequestReceived(search.username, search.query, len(found.files)))
        if not found.files:
            self._count(search, SearchOutcome.NOTHING_FOUND)
            return None

        if self._scope.closing:
            return None

        return self._scope.spawn(self._send(waiting, found, phrases, session), name=f'search-reply-{search.username}')

    async def _find(self, waiting: _Waiting, phrases: tuple[str, ...]) -> FoundFiles:
        visible = self._shares.visible(waiting.search.username)
        return await self._shares.find_files(waiting.query, visible, self._config().max_results, phrases=phrases)

    async def _send(self, waiting: _Waiting, found: FoundFiles, phrases: tuple[str, ...], session: int) -> None:
        search = waiting.search
        outcome = SearchOutcome.NOT_SENT
        try:
            async with self._connecting:
                if self._session != session:
                    return

                connection = await self._pool.get(search.username)

            with self._pool.busy(connection):
                if await self._deliver(connection, waiting, found, phrases, session):
                    outcome = SearchOutcome.ANSWERED

        except (PeerError, ConnectionLost) as exc:
            logger.debug(
                "failed to deliver search results to %s : %s", search.username, exc, extra={'username': search.username}
            )

        except StoreError as exc:
            logger.warning(
                "failed to process search from %s", search.username, exc_info=exc, extra={'username': search.username}
            )
            outcome = SearchOutcome.FAILED

        finally:
            self._count(search, outcome)

    async def _deliver(
        self,
        connection: MessageConnection,
        waiting: _Waiting,
        found: FoundFiles,
        phrases: tuple[str, ...],
        session: int,
    ) -> bool:
        """Send what was found, as it is when it is sent: connecting and waiting
        for other messages can take minutes

        :return: whether there was still something to send
        """
        search = waiting.search
        while self._session == session and self._own_name is not None:
            if phrases != self._phrases or not self._shares.is_current(found):
                phrases = self._phrases
                found = await self._find(waiting, phrases)
                continue

            reply = await self._shares.search_reply(search.username, found, self._own_name, search.ticket, self._load())
            if reply is None:
                return False

            valid = partial(self._is_current, reply, phrases, session)
            if await connection.send_serialized(reply.data, valid=valid):
                return True

        return False

    def _is_current(self, reply: Reply, phrases: tuple[str, ...], session: int) -> bool:
        return self._session == session and self._phrases == phrases and reply.is_current()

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
            logger.info("incoming searches exceed capacity : %s", counts)
            self._logged.clear()
