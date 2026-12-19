"""A budget of bytes that readers reserve before they read a frame body"""

from __future__ import annotations

import asyncio
from collections import deque

__all__ = ['ByteBudget']


class ByteBudget:
    """Bounds the memory that frames occupy while they wait to be decoded

    A reader reserves the length of a frame after it has read the header and
    before it reads the body. When the budget is used up the reader waits, so
    it stops reading from its connection. Reservations are granted in the order
    they were asked for

    A frame that is larger than the whole budget is granted when nothing else
    is reserved, so that the largest frame the protocol allows can always pass

    :param limit: the bytes that can be reserved at once
    """

    def __init__(self, limit: int) -> None:
        if limit < 1:
            raise ValueError("the budget must be at least 1 byte")

        self.limit: int = limit
        self._used: int = 0
        self._waiting: deque[tuple[int, asyncio.Future[None]]] = deque()

    @property
    def used(self) -> int:
        """Bytes that are reserved"""
        return self._used

    @property
    def waiting(self) -> int:
        """Reservations that wait for room"""
        return len(self._waiting)

    async def reserve(self, size: int) -> None:
        """Reserve ``size`` bytes, waiting until there is room

        A reservation that is cancelled while waiting is not made
        """
        if not self._waiting and self._fits(size):
            self._used += size
            return

        future: asyncio.Future[None] = asyncio.Future()
        entry = (size, future)
        self._waiting.append(entry)
        try:
            await future
        except BaseException:
            if future.done() and not future.cancelled():
                # Granted at the moment that the caller was cancelled
                self.release(size)
            else:
                # _grant() may have dropped the entry already, now that the future is done
                if entry in self._waiting:
                    self._waiting.remove(entry)
                self._grant()
            raise

    def release(self, size: int) -> None:
        """Give back bytes that were reserved"""
        self._used = max(0, self._used - size)
        self._grant()

    def _fits(self, size: int) -> bool:
        return self._used == 0 or self._used + size <= self.limit

    def _grant(self) -> None:
        while self._waiting:
            size, future = self._waiting[0]
            if future.done():  # cancelled, and about to remove itself
                self._waiting.popleft()
                continue
            if not self._fits(size):
                return
            self._waiting.popleft()
            self._used += size
            future.set_result(None)
