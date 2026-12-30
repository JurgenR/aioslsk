"""Sending the requests that ask a peer to queue our downloads

Only the sending is here: when a request is sent, what its answer means and
what a failure leads to is up to the downloads, which hand in the request and
get it back with the result. The number of requests that are being sent at the
same time is bounded before a task is made for them: a request that has to wait
is only remembered
"""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from collections.abc import Callable
import logging
from typing import Protocol

from ..._model.enums import UserStatus
from ..._model.errors import PeerError
from ..._transport.errors import ConnectionLost
from ..._transport.requests import RequestRegistry
from ..._util.tasks import ScopeClosedError, TaskScope
from ...protocol import messages as m
from ...protocol.primitives import MessageDataclass
from .record import Requested, TransferRecord

__all__ = ['QueueRequester', 'RequestDone']

logger = logging.getLogger(__name__)

PLACE_IN_QUEUE_TIMEOUT: float = 30.0
"""Seconds that a peer has to tell us the place in its queue"""


class PeerSender(Protocol):
    async def send(self, username: str, *messages: MessageDataclass) -> None: ...


class Users(Protocol):
    def status(self, username: str) -> UserStatus | None: ...


RequestDone = Callable[[Requested, Exception | None], None]
"""Told how a request ended: the request and the error, if any"""


class QueueRequester:
    """Sends the requests to queue a file, and asks for the place in a queue

    :param max_requests: the requests to peers that are sent at the same
        time, ``None`` for no limit
    """

    def __init__(
        self, peers: PeerSender, requests: RequestRegistry, scope: TaskScope, *, max_requests: int | None = None
    ) -> None:
        self._peers: PeerSender = peers
        self._requests: RequestRegistry = requests
        self._scope: TaskScope = scope
        self._max: int | None = max_requests
        self._sending: dict[Requested, asyncio.Task[Exception | None]] = {}
        """The tasks that run, also those that were cancelled and are not over:
        a request holds its place until its task is
        """
        self._deferred: OrderedDict[Requested, RequestDone] = OrderedDict()
        """Requests that wait for a place to send, in the order they came"""

    def __len__(self) -> int:
        """What is in flight or waits to be: empty when idle"""
        return len(self._sending) + len(self._deferred)

    def submit(self, request: Requested, done: RequestDone) -> None:
        """Send a request as soon as there is a place. ``done`` is told how it
        ended, unless the request is cancelled first
        """
        if self._max is not None and len(self._sending) >= self._max:
            self._deferred[request] = done

        else:
            self._start(request, done)

    def cancel(self, request: Requested) -> None:
        """Drop a request: it is not sent, or what becomes of it is not wanted,
        and nobody is told about it
        """
        if request.cancelled:
            return

        request.cancelled = True
        self._deferred.pop(request, None)
        task = self._sending.get(request)
        if task is not None:
            # The place is given to the next request when the task is over,
            # not before: a send that takes time to cancel still counts
            task.cancel()

    def cancel_all(self) -> None:
        self._deferred.clear()
        for request in tuple(self._sending):
            self.cancel(request)

    def _start(self, request: Requested, done: RequestDone) -> None:
        try:
            task = self._scope.spawn(self._send(request.record), name=f'transfers/queue/{request.record.id}')

        except ScopeClosedError:
            logger.debug("%s : request not sent : client is stopping", request.record)
            return

        self._sending[request] = task
        task.add_done_callback(lambda finished: self._ended(request, done, finished))

    async def _send(self, record: TransferRecord) -> Exception | None:
        try:
            await self._peers.send(record.username, m.PeerTransferQueue.Request(record.remote_path))

        except (PeerError, ConnectionLost) as exc:
            logger.debug("%s : failed to send request : %r", record, exc)
            return exc

        return None

    def _ended(self, request: Requested, done: RequestDone, task: asyncio.Task[Exception | None]) -> None:
        self._sending.pop(request, None)
        self._pump()
        if task.cancelled():
            return

        if request.cancelled:
            if task.exception() is not None:
                logger.debug("cancelled request failed", exc_info=task.exception())

            return  # nobody wants to know

        try:
            error = task.result()
            done(request, error)

        except Exception:
            logger.exception("%s : failed to process the result of the request", request.record)
            if self._scope.strict:
                raise

    def _pump(self) -> None:
        while self._deferred and (self._max is None or len(self._sending) < self._max):
            self._start(*self._deferred.popitem(last=False))

    async def request_place_in_queue(self, record: TransferRecord) -> int:
        """Ask the peer for the place of the transfer in its queue

        :raise PeerError: the peer could not be reached, or the connection to
            it was lost
        :raise TimeoutError: the peer did not answer in time
        """
        try:
            async with self._requests.expect(
                m.PeerPlaceInQueueReply.Request, peer=record.username, key=record.remote_path
            ) as reply:
                await self._peers.send(record.username, m.PeerPlaceInQueueRequest.Request(record.remote_path))
                message = await reply.wait(PLACE_IN_QUEUE_TIMEOUT)

        except ConnectionLost as exc:
            raise PeerError(f"the connection to {record.username} was lost") from exc

        return int(message.place)
