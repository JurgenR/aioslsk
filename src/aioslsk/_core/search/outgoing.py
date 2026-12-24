"""One search of ours"""

from __future__ import annotations

import asyncio
from datetime import datetime

from ..._model.enums import SearchKind
from ..._model.search import SearchResult, SearchSnapshot
from ..._model.types import SearchId
from ..._util.timers import Timer

__all__ = ['OutgoingSearch']


class OutgoingSearch:
    """One search of ours and the results that came for it. The results can
    still be read when it is over
    """

    def __init__(
        self,
        search_id: SearchId,
        query: str,
        kind: SearchKind,
        started_at: datetime,
        *,
        room: str | None = None,
        username: str | None = None,
    ) -> None:
        self.id: SearchId = search_id
        self.query: str = query
        self.kind: SearchKind = kind
        self.room: str | None = room
        self.username: str | None = username
        self.started_at: datetime = started_at
        self.results: list[SearchResult] = []
        self.reading: int = 0
        """Replies that a thread is reading, they are results after that"""
        self.dropped: int = 0
        self.active: bool = True
        self.timer: Timer | None = None
        self._changed: asyncio.Event = asyncio.Event()

    def snapshot(self) -> SearchSnapshot:
        return SearchSnapshot(
            self.id,
            self.query,
            self.kind,
            self.room,
            self.username,
            self.started_at,
            len(self.results),
            self.dropped,
        )

    def add(self, result: SearchResult) -> None:
        self.results.append(result)
        self._wake()

    def end(self) -> None:
        self.active = False
        self._wake()

    async def wait_for(self, count: int) -> bool:
        """Wait until there are this many results, or the search is over

        :return: whether there are this many
        """
        while len(self.results) < count and self.active:
            await self._changed.wait()

        return len(self.results) >= count

    def _wake(self) -> None:
        # Whoever waits has this one, the next to wait gets a new one
        self._changed.set()
        self._changed = asyncio.Event()
