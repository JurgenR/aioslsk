"""The current upload and download speed limiters"""

from __future__ import annotations

from .._model.config import Config, LimitsConfig
from .._util.clock import Clock, SystemClock
from .._util.config_view import ConfigView
from .._util.ratelimit import AdjustableRateLimiter

__all__ = ['RateLimits']


class RateLimits:
    """Holds the limiters that file connections take their chunk size from

    There is one limiter for each direction for as long as this lives. A new
    limit is set on it, so a transfer that is waiting for tokens, or that hands
    unused ones back, deals with the same limiter before and after the change
    """

    def __init__(self, config: ConfigView[LimitsConfig], clock: Clock | None = None) -> None:
        self._config: ConfigView[LimitsConfig] = config
        clock = clock if clock is not None else SystemClock()
        limits = config()
        self._upload: AdjustableRateLimiter = AdjustableRateLimiter(limits.upload_kbps, clock)
        self._download: AdjustableRateLimiter = AdjustableRateLimiter(limits.download_kbps, clock)

    @property
    def upload(self) -> AdjustableRateLimiter:
        return self._upload

    @property
    def download(self) -> AdjustableRateLimiter:
        return self._download

    def reload(self) -> None:
        """Set the limits that are in the config now"""
        limits = self._config()
        self._upload.set_limit(limits.upload_kbps)
        self._download.set_limit(limits.download_kbps)

    def config_changed(self, old: Config, new: Config) -> None:
        """Set the new limits when the limits in the config changed"""
        if old.network.limits != new.network.limits:
            self.reload()
