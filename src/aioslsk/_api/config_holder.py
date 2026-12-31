"""The current configuration and the way it changes

One place holds the :class:`Config`. Changes are applied one at a time, each
one derived from what is current when it is applied, so two changes made at
the same moment cannot lose each other
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Sequence
import dataclasses
from typing import Protocol

from .._model.config import Config
from .._model.events import (
    ConfigChanged,
    Event,
    FriendAdded,
    FriendRemoved,
    UserBlocked,
    UserUnblocked,
)
from .._util.config_view import ConfigView
from .._util.log import FieldLogger

__all__ = [
    'ConfigHolder',
    'ConfigHook',
    'derived_events',
    'restart_required',
]

logger = FieldLogger(__name__)


class ConfigHook(Protocol):
    """A component with state derived from the configuration

    The hook is synchronous and must not fail for a valid configuration:
    whatever can fail runs in a task and reports through its own events
    """

    def config_changed(self, old: Config, new: Config) -> None: ...


def restart_required(old: Config, new: Config) -> bool:
    """Whether ``new`` differs from ``old`` in something that only takes
    effect when the client starts again
    """
    return _with_start_settings(new, old) != new


def derived_events(old: Config, new: Config) -> list[Event]:
    """The events that follow from a change of the configuration, in
    addition to ``ConfigChanged``
    """
    events: list[Event] = []
    events.extend(FriendAdded(name) for name in sorted(new.users.friends - old.users.friends))
    events.extend(FriendRemoved(name) for name in sorted(old.users.friends - new.users.friends))
    events.extend(UserBlocked(name) for name in sorted(new.users.blocked.keys() - old.users.blocked.keys()))
    events.extend(UserUnblocked(name) for name in sorted(old.users.blocked.keys() - new.users.blocked.keys()))
    return events


def _with_start_settings(config: Config, started: Config) -> Config:
    """``config`` with the settings that only take effect at the start, taken
    from ``started``
    """
    return dataclasses.replace(
        config,
        credentials=started.credentials,
        data_dir=started.data_dir,
        network=dataclasses.replace(
            config.network,
            listening_port=started.network.listening_port,
            obfuscated_port=started.network.obfuscated_port,
        ),
    )


class ConfigHolder:
    """Holds the configuration, applies changes and tells about them

    :param publish: gives an event to the public event bus
    :param strict: raise the failure of a hook once the change is applied,
        otherwise it is logged. All tests run strict
    """

    def __init__(self, config: Config, publish: Callable[[Event], None], *, strict: bool = False) -> None:
        self.strict: bool = strict
        self._current: Config = config
        self._effective: Config | None = None
        self._merged: tuple[Config, Config, Config] | None = None
        """The effective configuration made from the current one and the one
        of the start, kept while neither changes
        """
        self._publish: Callable[[Event], None] = publish
        self._lock: asyncio.Lock = asyncio.Lock()
        self._hooks: list[ConfigHook] = []
        self._validator: Callable[[Config], None] = lambda config: None

        self.view: ConfigView[Config] = ConfigView(lambda: self._current)
        """The configuration as it is now"""
        self.effective: ConfigView[Config] = ConfigView(self._read_effective)
        """What the library works with: the current configuration, except that
        what only takes effect at the next start is what was current at the
        start
        """

    @property
    def current(self) -> Config:
        return self._current

    @property
    def started(self) -> bool:
        return self._effective is not None

    def set_hooks(self, hooks: Sequence[ConfigHook]) -> None:
        """Replace the hooks. They are called on every change, in this order"""
        self._hooks = list(hooks)

    def set_validator(self, validator: Callable[[Config], None]) -> None:
        """Set what checks a new configuration against more than itself, it
        raises to refuse it
        """
        self._validator = validator

    def capture(self) -> None:
        """Remember the values that only take effect at a start, called when
        the client starts
        """
        self._effective = self._current

    def release(self) -> None:
        """Forget them, called when the client has stopped"""
        self._effective = None

    async def update_config(self, new: Config) -> None:
        """Replace the configuration

        :raise TypeError: ``new`` is not a :class:`Config`
        :raise ShareError: an alias is in use by another shared directory
        """
        await self.mutate_config(lambda _current: new)

    async def mutate_config(self, transform: Callable[[Config], Config]) -> None:
        """Replace the configuration by what ``transform`` makes of the one
        that is current when this change is applied

        ``transform`` is called once, synchronously, and must not wait. When
        it raises or returns something invalid nothing has been applied
        """
        async with self._lock:
            old = self._current
            new = transform(old)
            if not isinstance(new, Config):
                raise TypeError(f"expected a Config, got {type(new).__name__}")
            if new == old:
                return

            self._validator(new)
            failures = self._apply(new, restart=self.started and restart_required(old, new))

        if self.strict and failures:
            raise failures[0]

    def password_changed(self, password: str) -> None:
        """The server changed the password of the account that is logged in

        It is used from the next login on, without a new start. The current
        configuration keeps its password when it is for another account

        This does not take the lock, because nobody waits while holding it
        """
        effective = self._effective
        if effective is None:
            return

        credentials = dataclasses.replace(effective.credentials, password=password)
        self._effective = dataclasses.replace(effective, credentials=credentials)
        current = self._current
        if current.credentials.username != credentials.username or current.credentials == credentials:
            return

        failures = self._apply(dataclasses.replace(current, credentials=credentials), restart=False)
        if self.strict and failures:
            raise failures[0]

    def _apply(self, new: Config, *, restart: bool) -> list[Exception]:
        """Replace the configuration and tell about it

        Nothing here waits: no one sees the new configuration without the
        hooks having run, and no change comes in between
        """
        old = self._current
        self._current = new
        failures = self._run_hooks(old, new)
        self._publish(ConfigChanged(new, old, restart_required=restart))
        for event in derived_events(old, new):
            self._publish(event)

        return failures

    def _run_hooks(self, old: Config, new: Config) -> list[Exception]:
        failures: list[Exception] = []
        for hook in tuple(self._hooks):
            try:
                hook.config_changed(old, new)
            except Exception as exc:
                logger.exception("config hook %r failed", hook)
                failures.append(exc)
        return failures

    def _read_effective(self) -> Config:
        effective = self._effective
        if effective is None:
            return self._current

        current = self._current
        merged = self._merged
        if merged is not None and merged[0] is current and merged[1] is effective:
            return merged[2]

        result = _with_start_settings(current, effective)
        self._merged = (current, effective, result)
        return result
