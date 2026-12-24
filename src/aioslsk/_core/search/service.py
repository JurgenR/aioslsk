"""Our own searches, and the wishlist that is searched again and again

The server passes a search on, and whoever has something connects to us with
the results. Nobody tells when the last one has answered, so a search goes on
until its time is over or it is closed
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timedelta
import logging
from typing import Protocol

from ..._model.config import SearchConfig
from ..._model.enums import SearchFinishReason, SearchKind
from ..._model.events import Event, SearchFinished, SearchResultReceived, SearchStarted
from ..._model.search import SearchResult
from ..._model.shares import RemoteFile
from ..._model.types import SearchId
from ..._transport.connection import MessageConnection
from ..._transport.router import Router
from ..._util.clock import epoch_to_datetime
from ..._util.config_view import ConfigView
from ..._util.tasks import TaskScope, run_uninterruptible
from ..._util.tickets import TicketGenerator
from ..._util.timers import BackgroundTask, Timer
from ...protocol import messages as m
from ...protocol.primitives import MessageDataclass
from ..ask import ServerSender, not_connected, send_if_connected
from ..session import SessionInfo
from ..remote_files import remote_files
from .outgoing import OutgoingSearch

__all__ = ['SearchService']

logger = logging.getLogger(__name__)

DEFAULT_WISHLIST_INTERVAL: float = 720
"""Seconds between two rounds when the server gives no usable interval"""
MAX_FILES_ON_LOOP: int = 2_000
"""Files in a reply that are read on the event loop, more go to a thread"""


class Connections(Protocol):
    def close_if_idle(self, connection: MessageConnection) -> bool: ...


class SearchService:
    """Starts searches and collects their results

    A search stays when the connection to the server is lost: whoever got it
    can still answer. It is not sent again

    :param publish: gives an event to the public event bus
    """

    def __init__(
        self,
        link: ServerSender,
        pool: Connections,
        tickets: TicketGenerator,
        config: ConfigView[SearchConfig],
        publish: Callable[[Event], None],
        scope: TaskScope,
    ) -> None:
        self._link: ServerSender = link
        self._pool: Connections = pool
        self._tickets: TicketGenerator = tickets
        self._config: ConfigView[SearchConfig] = config
        self._publish: Callable[[Event], None] = publish
        self._scope: TaskScope = scope
        self._searches: dict[int, OutgoingSearch] = {}
        self._online: bool = False
        self._interval: float = DEFAULT_WISHLIST_INTERVAL
        self._told_interval: int = 0
        """What the server told in this session, 0 when it did not"""
        self._wishlist: BackgroundTask = BackgroundTask(
            scope, lambda: self._interval, self._search_wishlist, name='wishlist'
        )

    def register_handlers(self, router: Router) -> None:
        router.register(m.PeerSearchReply.Request, self._on_reply, owner='search')
        router.register(m.WishlistInterval.Response, self._on_wishlist_interval, owner='search')
        router.register(m.SearchInactivityTimeout.Response, self._on_inactivity_timeout, owner='search')

    def session_started(self, info: SessionInfo) -> None:
        self._online = True

    def session_ended(self) -> None:
        self._online = False
        self._told_interval = 0
        self._wishlist.cancel()

    def stop(self) -> None:
        """End all searches, the client stops"""
        self._online = False
        self._wishlist.cancel()
        for search in self.active:
            self.finish(search, SearchFinishReason.CLIENT_STOPPED)

    @property
    def wishlist_interval(self) -> timedelta | None:
        """How long the server wants between two rounds of the wishlist,
        ``None`` when it did not say
        """
        return timedelta(seconds=self._told_interval) if self._told_interval else None

    @property
    def active(self) -> tuple[OutgoingSearch, ...]:
        """The searches that are not over, the oldest first"""
        return tuple(self._searches.values())

    def start(
        self, query: str, *, room: str | None = None, username: str | None = None, timeout: float | None = None
    ) -> OutgoingSearch:
        """Send a search

        :param timeout: seconds after which it is over
        :raise NotConnectedError: there is no connection to the server
        """
        ticket = self._tickets.next()
        message: MessageDataclass
        if room is not None:
            kind, message = SearchKind.ROOM, m.RoomSearch.Request(room, ticket, query)

        elif username is not None:
            kind, message = SearchKind.USER, m.UserSearch.Request(username, ticket, query)

        else:
            kind, message = SearchKind.GLOBAL, m.FileSearch.Request(ticket, query)

        # Nothing waits between sending it and keeping it, so no result can
        # come before the search is known
        with not_connected():
            self._link.send_nowait(message)

        search = OutgoingSearch(SearchId(ticket), query, kind, self._now(), room=room, username=username)
        self._keep(search)
        if timeout is not None:
            search.timer = Timer(self._scope, timeout, lambda: self._time_out(search), name=f'search-{ticket}')
            search.timer.start()

        return search

    def finish(self, search: OutgoingSearch, reason: SearchFinishReason) -> None:
        """End a search, does nothing when it is over"""
        if self._searches.pop(search.id, None) is None:
            return

        if search.timer is not None:
            search.timer.cancel()

        search.end()
        self._publish(SearchFinished(search.snapshot(), reason))

    def _keep(self, search: OutgoingSearch) -> None:
        self._searches[search.id] = search
        self._publish(SearchStarted(search.snapshot()))

    def _now(self) -> datetime:
        return epoch_to_datetime(self._scope.clock.time())

    async def _time_out(self, search: OutgoingSearch) -> None:
        self.finish(search, SearchFinishReason.TIMEOUT)

    # Results

    def _on_reply(self, message: m.PeerSearchReply.Request, connection: MessageConnection) -> None:
        search = self._searches.get(message.ticket)
        username = connection.username
        count = len(message.results) + len(message.locked_results or ())
        if count and search is not None and username is not None and search.username in (None, username):
            # Before the files are read, which is most of the work
            if len(search.results) + search.reading >= self._config().max_kept_results:
                search.dropped += 1

            elif count <= MAX_FILES_ON_LOOP:
                self._add(
                    search, username, message, remote_files(message.results), remote_files(message.locked_results)
                )

            elif not self._scope.closing:
                # Here, the next reply can come before the task starts
                search.reading += 1
                self._scope.spawn(self._read(search, username, message), name=f'search-result-{username}')

        # Most of who answers never talks to us again. With more searches the
        # same user can have more to say, then the connection ends by itself
        if len(self._searches) <= 1:
            self._pool.close_if_idle(connection)

    async def _read(self, search: OutgoingSearch, username: str, message: m.PeerSearchReply.Request) -> None:
        try:
            files = await run_uninterruptible(None, remote_files, message.results)
            locked = await run_uninterruptible(None, remote_files, message.locked_results)

        finally:
            search.reading -= 1

        # Fewer can be kept by now
        if search.active and len(search.results) >= self._config().max_kept_results:
            search.dropped += 1
            return

        self._add(search, username, message, files, locked)

    def _add(
        self,
        search: OutgoingSearch,
        username: str,
        message: m.PeerSearchReply.Request,
        files: tuple[RemoteFile, ...],
        locked: tuple[RemoteFile, ...],
    ) -> None:
        if not search.active:
            return

        result = SearchResult(username, files, locked, message.has_slots_free, message.avg_speed, message.queue_size)
        search.add(result)
        self._publish(SearchResultReceived(search.id, result))

    def _on_inactivity_timeout(
        self, message: m.SearchInactivityTimeout.Response, connection: MessageConnection
    ) -> None:
        """Nothing to do: how long a search goes on is for the application"""

    # The wishlist

    def _on_wishlist_interval(self, message: m.WishlistInterval.Response, connection: MessageConnection) -> None:
        self._told_interval = message.interval
        self._interval = message.interval or DEFAULT_WISHLIST_INTERVAL
        if self._online and not self._scope.closing:
            self._wishlist.start()

    async def _search_wishlist(self) -> None:
        """One round: the searches of the last one are over, and everything
        that is enabled is searched
        """
        for search in self.active:
            if search.kind is SearchKind.WISHLIST:
                self.finish(search, SearchFinishReason.TIMEOUT)

        for entry in self._config().wishlist:
            if not entry.enabled:
                continue

            ticket = self._tickets.next()
            if send_if_connected(self._link, m.WishlistSearch.Request(ticket, entry.query), what="a wishlist search"):
                self._keep(OutgoingSearch(SearchId(ticket), entry.query, SearchKind.WISHLIST, self._now()))
