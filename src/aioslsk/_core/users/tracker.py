"""Asking the server to tell us about a user

The server only pushes the status of a user that was added, and an add can
get lost, so each user has a worker that adds it and waits for the answer. It
asks again when none comes, and gives up after a few tries: the status stays
unknown until the next session
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass

from ..._transport.errors import ConnectionLost
from ..._transport.requests import RequestRegistry
from ..._util.clock import Clock
from ..._util.log import FieldLogger
from ..._util.tasks import TaskScope
from ...protocol import messages as m
from ...protocol.primitives import MessageDataclass
from ..ask import ServerSender, send_if_connected

__all__ = [
    'Tracker',
]

logger = FieldLogger(__name__)

ADD_TIMEOUT: float = 10.0
"""Seconds to wait for the answer to an add"""
RETRY_DELAYS: tuple[float, ...] = (5.0, 15.0, 60.0)
"""Seconds to wait before asking again, one try more for each delay"""


@dataclass(slots=True)
class _Watch:
    worker: asyncio.Task[None] | None = None
    sent: bool = False
    """The server may know about the user in this session"""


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
        self._watches: dict[str, _Watch] = {}

    def __len__(self) -> int:
        return len(self._watches)

    def __contains__(self, username: object) -> bool:
        return username in self._watches

    def watch(self, username: str) -> None:
        """Have the server tell about a user, from now until :meth:`unwatch`"""
        if username in self._watches:
            return

        watch = self._watches[username] = _Watch()
        self._start(username, watch)

    def unwatch(self, username: str) -> None:
        watch = self._watches.pop(username, None)
        if watch is None:
            return

        if watch.worker is not None:
            watch.worker.cancel()

        if watch.sent:
            self._send(m.RemoveUser.Request(username))

    def session_started(self) -> None:
        self._online = True
        for username, watch in sorted(self._watches.items()):
            self._start(username, watch)

    def session_ended(self) -> None:
        """The server forgot everything, the users stay tracked"""
        self._online = False
        for watch in self._watches.values():
            watch.sent = False
            if watch.worker is not None:
                watch.worker.cancel()
                watch.worker = None

    def _start(self, username: str, watch: _Watch) -> None:
        if not self._online or watch.worker is not None:
            return

        worker = self._scope.spawn(self._run(username, watch), name=f'watch-{username}')
        watch.worker = worker
        worker.add_done_callback(lambda done: self._finished(watch, done))

    @staticmethod
    def _finished(watch: _Watch, worker: asyncio.Task[None]) -> None:
        # A watch that was started again has another worker by now
        if watch.worker is worker:
            watch.worker = None

    async def _run(self, username: str, watch: _Watch) -> None:
        for delay in (*RETRY_DELAYS, None):
            try:
                async with self._requests.expect(m.AddUser.Response, key=username) as expectation:
                    self._link.send_nowait(m.AddUser.Request(username))
                    watch.sent = True
                    await expectation.wait(ADD_TIMEOUT)

                return

            except ConnectionLost:
                # The session is over, the next one starts the watch again
                return

            except TimeoutError:
                if delay is None:
                    logger.warning(
                        "no response to tracking of user %s, giving up", username, extra={'username': username}
                    )
                    return

                logger.debug(
                    "no response to tracking of user %s, retrying in %s seconds",
                    username,
                    delay,
                    extra={'username': username},
                )
                await self._clock.sleep(delay)

    def _send(self, message: MessageDataclass) -> None:
        if self._online:
            send_if_connected(self._link, message, what=type(message).__qualname__)
