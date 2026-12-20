"""The current limiters"""

from aioslsk._model.config import LimitsConfig
from aioslsk._util.clock import ManualClock
from aioslsk._util.config_view import ConfigView
from aioslsk._util.ratelimit import AdjustableRateLimiter
from aioslsk._transport.limits import RateLimits


class TestRateLimits:
    def test_limiters_follow_the_config(self, clock: ManualClock):
        limits = RateLimits(ConfigView.fixed(LimitsConfig(upload_kbps=10, download_kbps=0)), clock)

        assert isinstance(limits.upload, AdjustableRateLimiter)
        assert not limits.upload.unlimited
        assert limits.download.unlimited

    def test_reload_applies_the_new_limit(self, clock: ManualClock):
        current = [LimitsConfig(upload_kbps=10)]
        limits = RateLimits(ConfigView(lambda: current[0]), clock)
        before = limits.upload

        current[0] = LimitsConfig(upload_kbps=20, download_kbps=5)
        limits.reload()

        assert limits.upload is before  # the same limiter, with a new limit
        assert limits.upload.limit_bps == 20 * 1024
        assert limits.download.limit_bps == 5 * 1024

    async def test_unused_tokens_carry_over(self, clock: ManualClock):
        current = [LimitsConfig(upload_kbps=10)]
        limits = RateLimits(ConfigView(lambda: current[0]), clock)
        await clock.advance(0.5)  # half a second of tokens at 10 KiB/s
        limits.upload.refill()
        tokens = limits.upload.bucket
        assert tokens > 0

        current[0] = LimitsConfig(upload_kbps=20)
        limits.reload()

        assert limits.upload.bucket >= tokens

    def test_removing_the_limit(self, clock: ManualClock):
        current = [LimitsConfig(download_kbps=10)]
        limits = RateLimits(ConfigView(lambda: current[0]), clock)

        current[0] = LimitsConfig()
        limits.reload()

        assert limits.download.unlimited
