"""Asking the server to tell us about a user

The server only pushes the status of a user that was added, and an add can
get lost, so each user has a worker that adds it and waits for the answer. It
asks again when none comes, and gives up after a few tries: the status stays
unknown until the next session
"""

from __future__ import annotations

import asyncio
import logging
from typing import Protocol

from ..._transport.errors import ConnectionLost
from ..._transport.requests import RequestRegistry
from ..._util.clock import Clock
from ..._util.tasks import TaskScope
from ...protocol import messages as m
from ...protocol.primitives import MessageDataclass

__all__ = [
    'ServerSender',
    'Tracker',
]

logger = logging.getLogger(__name__)

ADD_TIMEOUT: float = 10.0
"""Seconds to wait for the answer to an add"""
RETRY_DELAYS: tuple[float, ...] = (5.0, 15.0, 60.0)
"""Seconds to wait before asking again, one try more for each delay"""


class ServerSender(Protocol):
    def send_nowait(self, *messages: MessageDataclass) -> None: ...


class Tracker:
    """Keeps the server-side watch of the users that were asked for

    Nothing is sent while there is no session, the watches are made again when
    the next one starts. What the server answers is handled by the registry,
    the worker only waits to know that the answer came
    """

    def __init__(self, link: ServerSender, requests: RequestRegistry, scope: TaskScope, clock: Clock) -> None:
        self._link: ServerSender = link
        self._requests: RequestRegistry = requests
        self._scope: TaskScope = scope
        self._clock: Clock = clock
        self._online: bool = False
        self._tracked: set[str] = set()
        self._workers: dict[str, asyncio.Task[None]] = {}
        self._sent: set[str] = set()
        """The users that the server may know about in this session"""

    def __len__(self) -> int:
        return len(self._tracked)

    def __contains__(self, username: object) -> bool:
        return username in self._tracked

    def watch(self, username: str) -> None:
        """Have the server tell about a user, from now until :meth:`unwatch`"""
        if username in self._tracked:
            return

        self._tracked.add(username)
        self._start(username)

    def unwatch(self, username: str) -> None:
        if username not in self._tracked:
            return

        self._tracked.discard(username)
        worker = self._workers.pop(username, None)
        if worker is not None:
            worker.cancel()

        if username in self._sent:
            self._sent.discard(username)
            self._send(m.RemoveUser.Request(username))

    def session_started(self) -> None:
        self._online = True
        for username in sorted(self._tracked):
            self._start(username)

    def session_ended(self) -> None:
        """The server forgot everything, the users stay tracked"""
        self._online = False
        self._sent.clear()
        for worker in self._workers.values():
            worker.cancel()

        self._workers.clear()

    def _start(self, username: str) -> None:
        if not self._online or username in self._workers:
            return

        worker = self._scope.spawn(self._run(username), name=f'watch-{username}')
        self._workers[username] = worker
        worker.add_done_callback(lambda done: self._finished(username, done))

    def _finished(self, username: str, worker: asyncio.Task[None]) -> None:
        if self._workers.get(username) is worker:
            del self._workers[username]

    async def _run(self, username: str) -> None:
        for delay in (*RETRY_DELAYS, None):
            try:
                async with self._requests.expect(m.AddUser.Response, key=username) as expectation:
                    self._link.send_nowait(m.AddUser.Request(username))
                    self._sent.add(username)
                    await expectation.wait(ADD_TIMEOUT)

                return

            except ConnectionLost:
                # The session is over, the next one starts the watch again
                return

            except TimeoutError:
                if delay is None:
                    logger.warning("the server did not answer for user %s, giving up", username)
                    return

                logger.debug("no answer for user %s, asking again in %s s", username, delay)
                await self._clock.sleep(delay)

    def _send(self, message: MessageDataclass) -> None:
        if not self._online:
            return

        try:
            self._link.send_nowait(message)

        except ConnectionLost:
            logger.debug("%s not sent, the server connection is gone", type(message).__qualname__)
