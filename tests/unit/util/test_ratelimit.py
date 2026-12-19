import asyncio

import pytest

from aioslsk._util.clock import ManualClock
from aioslsk._util.ratelimit import (
    INTERVAL,
    LimitedRateLimiter,
    RateLimiter,
    UnlimitedRateLimiter,
)

DEFAULT_LIMIT = 50  # KiB/s


@pytest.fixture
def limiter(clock: ManualClock) -> LimitedRateLimiter:
    created = RateLimiter.create_limiter(DEFAULT_LIMIT, clock)
    assert isinstance(created, LimitedRateLimiter)
    return created


class TestCreate:
    @pytest.mark.parametrize('limit_kbps, expected', [(0, UnlimitedRateLimiter), (1, LimitedRateLimiter)])
    def test_creates_the_right_kind(self, clock: ManualClock, limit_kbps: int, expected: type[RateLimiter]):
        assert type(RateLimiter.create_limiter(limit_kbps, clock)) is expected


class TestUnlimited:
    async def test_hands_out_a_full_chunk_at_once(self):
        limiter = UnlimitedRateLimiter()

        assert await limiter.take_tokens() == UnlimitedRateLimiter.CHUNK_SIZE
        assert not limiter.is_empty()
        assert limiter.refill() is False


class TestLimited:
    @pytest.mark.parametrize('bucket', [0, 511])
    def test_bucket_below_the_chunk_size_is_empty(self, limiter: LimitedRateLimiter, bucket: int):
        limiter.bucket = bucket
        assert limiter.min_chunk_size == 512
        assert limiter.is_empty() is True

    @pytest.mark.parametrize('bucket', [512, 513])
    def test_bucket_at_or_above_the_chunk_size_is_not_empty(self, limiter: LimitedRateLimiter, bucket: int):
        limiter.bucket = bucket
        assert limiter.is_empty() is False

    async def test_is_empty_agrees_with_take_tokens(self, limiter: LimitedRateLimiter, clock: ManualClock):
        # 200 bytes is above the smallest chunk of a tiny limit but not of this one
        limiter.bucket = 200
        assert limiter.is_empty()

        task = asyncio.create_task(limiter.take_tokens())
        await clock.advance(0)
        assert not task.done()

        await clock.advance(1)
        assert task.done()

    def test_add_tokens_is_capped_at_the_limit(self, limiter: LimitedRateLimiter):
        limiter.add_tokens(limiter.limit_bps * 3)
        assert limiter.bucket == limiter.limit_bps

    def test_starts_empty(self, limiter: LimitedRateLimiter):
        assert limiter.bucket == 0

    async def test_refill_follows_the_clock(self, limiter: LimitedRateLimiter, clock: ManualClock):
        await clock.advance(0.5)
        limiter.refill()

        # Half a second of the limit
        assert limiter.bucket == pytest.approx(limiter.limit_bps * 0.5, abs=1)

    async def test_refill_rate_does_not_depend_on_the_fill_level(self, limiter: LimitedRateLimiter, clock: ManualClock):
        limiter.bucket = limiter.limit_bps // 2
        await clock.advance(0.25)
        limiter.refill()

        # A quarter of a second of the limit arrives, not a share of what is missing
        assert limiter.bucket == pytest.approx(limiter.limit_bps * 0.75, abs=1)

    async def test_idle_time_gives_at_most_one_burst(self, limiter: LimitedRateLimiter, clock: ManualClock):
        await clock.advance(3600)
        limiter.refill()
        assert limiter.bucket == limiter.limit_bps

        taken = await limiter.take_tokens()
        assert taken == limiter.max_chunk_size or taken <= limiter.limit_bps

        # Nothing of the idle hour is paid out again
        limiter.bucket = 0
        limiter.refill()
        assert limiter.bucket == 0

    async def test_fractions_of_a_token_are_kept(self, clock: ManualClock):
        limiter = LimitedRateLimiter(1, clock)  # 1024 bytes per second
        clock.settle_rounds = 1

        for _ in range(100):
            await clock.advance(0.0005)  # half a byte per step
            limiter.refill()

        # Rounding down at every step would have given nothing at all
        assert limiter.bucket == pytest.approx(51, abs=1)

    @pytest.mark.parametrize('limit', [-1, -100])
    def test_negative_limit_is_refused(self, clock: ManualClock, limit: int):
        with pytest.raises(ValueError):
            RateLimiter.create_limiter(limit, clock)
        with pytest.raises(ValueError):
            LimitedRateLimiter(limit, clock)

    def test_zero_limit_is_not_a_limited_limiter(self, clock: ManualClock):
        with pytest.raises(ValueError):
            LimitedRateLimiter(0, clock)

    async def test_take_tokens_waits_for_the_bucket_to_fill(self, limiter: LimitedRateLimiter, clock: ManualClock):
        task = asyncio.create_task(limiter.take_tokens())
        await clock.advance(INTERVAL / 2)
        assert not task.done()

        await clock.advance(INTERVAL)
        taken = await task

        assert limiter.min_chunk_size <= taken <= limiter.max_chunk_size

    async def test_the_wait_is_one_sleep_not_a_poll(self, limiter: LimitedRateLimiter, clock: ManualClock):
        task = asyncio.create_task(limiter.take_tokens())
        await clock.advance(0)

        # One timer, due when the missing tokens have arrived
        assert clock.pending_timers == 1
        assert clock.next_deadline() == pytest.approx(limiter.min_chunk_size / limiter.limit_bps)

        await clock.advance(INTERVAL)
        await task

    async def test_throughput_matches_the_limit(self, limiter: LimitedRateLimiter, clock: ManualClock):
        total = 0
        clock.settle_rounds = 4  # many timers fire: the chain of wakeups is short

        async def consume() -> None:
            nonlocal total
            while True:
                total += await limiter.take_tokens()

        task = asyncio.create_task(consume())
        for _ in range(20):  # two seconds
            await clock.advance(0.1)
        task.cancel()
        await asyncio.wait([task])

        assert total == pytest.approx(limiter.limit_bps * 2, rel=0.02)

    async def test_waiters_are_served_in_order(self, limiter: LimitedRateLimiter, clock: ManualClock):
        order: list[int] = []

        async def take(label: int) -> None:
            await limiter.take_tokens()
            order.append(label)

        tasks = [asyncio.create_task(take(label)) for label in range(3)]
        await clock.advance(0)
        for _ in range(100):
            await clock.advance(0.1)
            if all(task.done() for task in tasks):
                break

        assert order == [0, 1, 2]

    async def test_copy_tokens_keeps_what_was_left_when_a_limit_is_replaced(
        self, limiter: LimitedRateLimiter, clock: ManualClock
    ):
        limiter.bucket = 1000
        replacement = LimitedRateLimiter(100, clock)

        replacement.copy_tokens(limiter)

        assert replacement.bucket == 1000

    async def test_copy_tokens_includes_what_arrived_since_the_last_refill(
        self, limiter: LimitedRateLimiter, clock: ManualClock
    ):
        limiter.bucket = 1000
        await clock.advance(0.01)
        replacement = LimitedRateLimiter(100, clock)

        replacement.copy_tokens(limiter)

        assert replacement.bucket == pytest.approx(1000 + limiter.limit_bps * 0.01, abs=1)

    def test_copy_from_an_unlimited_limiter_adds_nothing(self, limiter: LimitedRateLimiter):
        limiter.copy_tokens(UnlimitedRateLimiter())
        assert limiter.bucket == 0
