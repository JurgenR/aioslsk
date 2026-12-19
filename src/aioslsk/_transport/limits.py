"""The current upload and download speed limiters"""

from __future__ import annotations

from .._model.config import LimitsConfig
from .._util.clock import Clock, SystemClock
from .._util.config_view import ConfigView
from .._util.ratelimit import RateLimiter

__all__ = ['RateLimits']


class RateLimits:
    """Holds the limiters that file connections take their chunk size from

    A file connection asks for :attr:`upload` or :attr:`download` for every
    chunk and never keeps the limiter, so a new limit applies to the transfers
    that are running. Tokens that were not used carry over to the new limiter
    """

    def __init__(self, config: ConfigView[LimitsConfig], clock: Clock | None = None) -> None:
        self._config: ConfigView[LimitsConfig] = config
        self._clock: Clock = clock if clock is not None else SystemClock()
        limits = config()
        self._upload: RateLimiter = RateLimiter.create_limiter(limits.upload_kbps, self._clock)
        self._download: RateLimiter = RateLimiter.create_limiter(limits.download_kbps, self._clock)

    @property
    def upload(self) -> RateLimiter:
        return self._upload

    @property
    def download(self) -> RateLimiter:
        return self._download

    def reload(self) -> None:
        """Replace the limiters by ones for the limits in the config now"""
        limits = self._config()
        self._upload = self._replace(self._upload, limits.upload_kbps)
        self._download = self._replace(self._download, limits.download_kbps)

    def _replace(self, old: RateLimiter, limit_kbps: int) -> RateLimiter:
        new = RateLimiter.create_limiter(limit_kbps, self._clock)
        new.copy_tokens(old)
        return new
