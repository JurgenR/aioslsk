"""Taking turns, separately for each key"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, Hashable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Generic, TypeVar

__all__ = ['Turns']

K = TypeVar('K', bound=Hashable)


@dataclass(slots=True)
class _Turn:
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    users: int = 0


class Turns(Generic[K]):
    """A lock for each key, which is there for as long as somebody uses it"""

    def __init__(self) -> None:
        self._turns: dict[K, _Turn] = {}

    def __len__(self) -> int:
        """The keys that are in use"""
        return len(self._turns)

    def users(self, key: K) -> int:
        """Who has or waits for the turn of a key"""
        turn = self._turns.get(key)
        return 0 if turn is None else turn.users

    @asynccontextmanager
    async def take(self, key: K) -> AsyncGenerator[None, None]:
        turn = self._turns.setdefault(key, _Turn())
        turn.users += 1
        try:
            async with turn.lock:
                yield

        finally:
            turn.users -= 1
            if not turn.users:
                del self._turns[key]
