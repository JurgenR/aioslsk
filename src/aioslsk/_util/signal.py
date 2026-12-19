"""Signals: how a lower service tells a higher one something

Synchronous, strong references, called in connect order. Every ``connect()``
call is in the composition root, so all the wiring is one list that can be
read
"""

from __future__ import annotations

from collections.abc import Callable
import logging
from typing import Generic, ParamSpec

logger = logging.getLogger(__name__)

P = ParamSpec('P')


class Signal(Generic[P]):
    """A list of listeners that are called, in order, by :meth:`emit`

    A listener updates state or spawns a task, it never awaits anything. An
    exception of a listener is logged and the other listeners still run. In
    strict mode the first exception is raised from :meth:`emit` once all
    listeners have run, so tests see it
    """

    def __init__(self, name: str = 'signal', *, strict: bool = False) -> None:
        self.name: str = name
        self.strict: bool = strict
        self._listeners: list[Callable[P, None]] = []

    def __len__(self) -> int:
        return len(self._listeners)

    def connect(self, fn: Callable[P, None]) -> None:
        self._listeners.append(fn)

    def emit(self, *args: P.args, **kwargs: P.kwargs) -> None:
        failures: list[Exception] = []
        for listener in tuple(self._listeners):
            try:
                listener(*args, **kwargs)
            except Exception as exc:
                logger.exception("listener %r of signal %s raised", listener, self.name)
                failures.append(exc)

        if self.strict and failures:
            raise failures[0]
