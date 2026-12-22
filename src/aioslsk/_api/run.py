"""How the facades find the components of the run that is current

The client builds its components again for every start. The facades live as
long as the client, so they look the run up each time and never keep one
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Generic, TypeVar

from .._model.errors import ClientStoppedError

__all__ = ['RunAccess']

RunT_co = TypeVar('RunT_co', covariant=True)


class RunAccess(Generic[RunT_co]):
    """Gives the run of the client at the moment that it is asked for

    :param run: gives the current run, or the last one while the client is
        stopped
    :param running: tells whether the client is running
    """

    def __init__(self, run: Callable[[], RunT_co], running: Callable[[], bool]) -> None:
        self._run: Callable[[], RunT_co] = run
        self._running: Callable[[], bool] = running

    def current(self) -> RunT_co:
        """The run, for what needs the client to run

        :raise ClientStoppedError: the client is stopped or stopping
        """
        if not self._running():
            raise ClientStoppedError("the client is not running")

        return self._run()

    def last(self) -> RunT_co:
        """The run whether or not it ended, for what can be read or given up
        while the client is stopped
        """
        return self._run()
