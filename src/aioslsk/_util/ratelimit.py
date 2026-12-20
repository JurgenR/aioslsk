"""Token bucket rate limiter for transfers, on the controllable clock"""

from __future__ import annotations

from abc import ABC, abstractmethod
import asyncio

from .clock import Clock, SystemClock

INTERVAL: float = 0.01
"""Seconds worth of the limit that make the smallest chunk"""

MIN_WAIT: float = 0.0001
"""Shortest sleep of a limiter that is waiting for tokens

Without it a shortfall of a rounding error is a sleep that is no sleep at
all, and the limiter would spin until the clock has moved on
"""


class RateLimiter(ABC):
    def __init__(self, limit_bps: int) -> None:
        self.limit_bps: int = limit_bps
        self.last_refill: float = 0.0

    @property
    @abstractmethod
    def bucket(self) -> int:
        """The number of whole tokens (bytes) that can be taken now"""

    @classmethod
    def create_limiter(cls, limit_kbps: int, clock: Clock | None = None) -> RateLimiter:
        """Create a limiter for ``limit_kbps`` KiB/s, 0 means unlimited

        :raise ValueError: the limit is negative
        """
        if limit_kbps < 0:
            raise ValueError("the limit cannot be negative")

        if limit_kbps == 0:
            return UnlimitedRateLimiter()

        return LimitedRateLimiter(limit_kbps, clock)

    @abstractmethod
    def is_empty(self) -> bool:
        """Return if :meth:`take_tokens` would have to wait"""

    @abstractmethod
    def refill(self) -> bool:
        """Refill the bucket, returns :meth:`is_empty`"""

    @abstractmethod
    async def take_tokens(self) -> int:
        """Take tokens from the bucket"""

    @abstractmethod
    def add_tokens(self, token_amount: int) -> None:
        """Add tokens to the bucket"""

    @abstractmethod
    def copy_tokens(self, other: RateLimiter) -> None:
        """Take over the tokens of another limiter when a limit is replaced"""


class UnlimitedRateLimiter(RateLimiter):
    CHUNK_SIZE: int = 256 * 1024
    """Amount of bytes handed out per :meth:`take_tokens` call

    Larger chunks mean fewer reads and writes per transferred byte
    """

    def __init__(self) -> None:
        super().__init__(limit_bps=0)

    @property
    def bucket(self) -> int:
        return 0

    def is_empty(self) -> bool:
        return False

    def refill(self) -> bool:
        return False

    async def take_tokens(self) -> int:
        return self.CHUNK_SIZE

    def add_tokens(self, token_amount: int) -> None:
        pass

    def copy_tokens(self, other: RateLimiter) -> None:
        pass


class LimitedRateLimiter(RateLimiter):
    """A token bucket

    Tokens are bytes. They arrive at a constant rate of ``limit_bps`` per
    second and the bucket holds at most one second worth of them, so that is
    the biggest burst. The bucket starts empty. Fractions of a token are kept
    between refills, so nothing is lost to rounding
    """

    MIN_CHUNK_SIZE: int = 128
    """Smallest chunk :meth:`take_tokens` will hand out

    Only has an effect below a limit of 12.5 KiB/s, where a polling interval
    worth of tokens is less than this. It keeps very low limits from
    producing a chunk, and thus a file read and a socket write, every few
    bytes
    """

    MAX_CHUNK_SIZE: int = 64 * 1024
    MAX_CHUNK_DURATION: float = 0.1
    """Upper bound for a single chunk in seconds worth of the limit

    Keeps transfers smooth when the limit is low
    """

    def __init__(self, limit_kbps: int, clock: Clock | None = None) -> None:
        if limit_kbps <= 0:
            raise ValueError("the limit has to be positive")

        super().__init__(limit_bps=limit_kbps * 1024)
        self._clock: Clock = clock if clock is not None else SystemClock()
        self._tokens: float = 0.0
        self.last_refill = self._clock.monotonic()
        self.capacity: int = 0
        self.min_chunk_size: int = 0
        self.max_chunk_size: int = 0
        self._lock: asyncio.Lock = asyncio.Lock()
        self._sleepers: set[asyncio.Future[None]] = set()
        self._apply(self.limit_bps)

    def _apply(self, limit_bps: int) -> None:
        self.limit_bps = limit_bps
        self.capacity = limit_bps
        self.min_chunk_size = self._clamp_chunk_size(limit_bps * INTERVAL)
        self.max_chunk_size = self._clamp_chunk_size(limit_bps * self.MAX_CHUNK_DURATION)

    def _clamp_chunk_size(self, size: float) -> int:
        return max(self.MIN_CHUNK_SIZE, min(self.MAX_CHUNK_SIZE, int(size)))

    @property
    def bucket(self) -> int:
        return int(self._tokens)

    @bucket.setter
    def bucket(self, value: int) -> None:
        self._tokens = float(min(value, self.capacity))

    def is_empty(self) -> bool:
        return self._tokens < self.min_chunk_size

    def refill(self) -> bool:
        now = self._clock.monotonic()
        elapsed = max(0.0, now - self.last_refill)

        # The time is counted from now on also when the bucket is full, or
        # the idle time would be paid out again after the next take
        self.last_refill = now
        self._tokens = min(float(self.capacity), self._tokens + self.limit_bps * elapsed)

        return self.is_empty()

    async def take_tokens(self) -> int:
        """Take a chunk of tokens from the bucket, waiting until available

        The limiter is shared between connections. Waiters are served one at
        a time in FIFO order (``asyncio.Lock`` wakes waiters in order) and a
        transfer asking for its next chunk queues behind the others, so the
        bandwidth is shared round-robin. Without this, whichever waiter
        happens to poll first takes everything that accumulated and waiters
        polling in a fixed phase just behind it can be starved indefinitely

        Chunks are between :attr:`min_chunk_size` and :attr:`max_chunk_size`
        (both scale with the limit) instead of a fixed small amount:
        per-chunk overhead would otherwise cap throughput and waste CPU.
        Everything available is taken, leaving nothing just below the
        threshold for the next caller to find

        The wait is as long as it takes the missing tokens to arrive
        """
        async with self._lock:
            while True:
                if not self.refill():
                    amount = min(int(self._tokens), self.max_chunk_size)
                    self._tokens -= amount
                    return amount

                missing = self.min_chunk_size - self._tokens
                await self._sleep(max(MIN_WAIT, missing / self.limit_bps))

    async def _sleep(self, delay: float) -> None:
        """Sleep, or until the limit changes: the wait was worked out for the
        old limit
        """
        future: asyncio.Future[None] = asyncio.Future()
        self._sleepers.add(future)
        handle = self._clock.call_later(delay, _wake, future)
        try:
            await future
        finally:
            handle.cancel()
            self._sleepers.discard(future)

    def _wake_sleepers(self) -> None:
        for future in tuple(self._sleepers):
            _wake(future)

    def add_tokens(self, token_amount: int) -> None:
        self._tokens = min(float(self.capacity), self._tokens + token_amount)

    def copy_tokens(self, other: RateLimiter) -> None:
        other.refill()
        self.add_tokens(other.bucket)


def _wake(future: asyncio.Future[None]) -> None:
    if not future.done():
        future.set_result(None)


class AdjustableRateLimiter(LimitedRateLimiter):
    """A limiter whose limit can change while transfers are using it

    One limiter lives for a direction, so a transfer that holds on to it, and
    tokens that it hands back later, always meet the same bucket. Changing the
    limit:

    * settles the tokens that arrived under the old limit first
    * keeps the tokens that are there, up to the new capacity
    * wakes whoever is waiting, who then waits as long as the new limit needs
    * makes the limiter unlimited when the limit is 0, and the other way round
      (an unlimited limiter has no tokens, nothing to give back)
    """

    def __init__(self, limit_kbps: int, clock: Clock | None = None) -> None:
        if limit_kbps < 0:
            raise ValueError("the limit cannot be negative")

        super().__init__(limit_kbps if limit_kbps > 0 else 1, clock)
        if limit_kbps == 0:
            self._apply(0)

    @property
    def unlimited(self) -> bool:
        return self.limit_bps == 0

    def set_limit(self, limit_kbps: int) -> None:
        """Change the limit

        :raise ValueError: the limit is negative
        """
        if limit_kbps < 0:
            raise ValueError("the limit cannot be negative")

        if not self.unlimited:
            self.refill()
        else:
            self.last_refill = self._clock.monotonic()

        self._apply(limit_kbps * 1024)
        self._tokens = min(self._tokens, float(self.capacity))
        self._wake_sleepers()

    def _apply(self, limit_bps: int) -> None:
        super()._apply(limit_bps)
        if limit_bps == 0:
            self._tokens = 0.0
            self.min_chunk_size = 0
            self.max_chunk_size = UnlimitedRateLimiter.CHUNK_SIZE

    @property
    def bucket(self) -> int:
        return 0 if self.unlimited else super().bucket

    @bucket.setter
    def bucket(self, value: int) -> None:
        if not self.unlimited:
            self._tokens = float(min(value, self.capacity))

    def is_empty(self) -> bool:
        return False if self.unlimited else super().is_empty()

    def refill(self) -> bool:
        if self.unlimited:
            self.last_refill = self._clock.monotonic()
            return False
        return super().refill()

    async def take_tokens(self) -> int:
        """Like :meth:`LimitedRateLimiter.take_tokens`, and the limit may
        change, also to unlimited, while this waits
        """
        async with self._lock:
            while True:
                if self.unlimited:
                    return UnlimitedRateLimiter.CHUNK_SIZE
                if not self.refill():
                    amount = min(int(self._tokens), self.max_chunk_size)
                    self._tokens -= amount
                    return amount

                missing = self.min_chunk_size - self._tokens
                await self._sleep(max(MIN_WAIT, missing / self.limit_bps))

    def add_tokens(self, token_amount: int) -> None:
        if not self.unlimited:
            super().add_tokens(token_amount)
