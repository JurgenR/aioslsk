"""A server connection that records what is sent, delivers what a test says"""

from __future__ import annotations

from typing import Any

from aioslsk._transport.errors import ConnectionLost
from aioslsk._transport.requests import RequestRegistry
from aioslsk._transport.router import Router
from aioslsk._transport.server_requests import ServerRequests
from aioslsk._transport.types import CloseReason
from aioslsk._util.clock import ManualClock
from aioslsk._util.tasks import TaskScope
from tests.unit.transport.helpers import FakeConnection


class Link:
    """What the server connection is for the services: it records what is
    written and asks through the same code as the real one
    """

    def __init__(self, requests: RequestRegistry, scope: TaskScope) -> None:
        self.sent: list[object] = []
        self.fail: bool = False
        self._asker = ServerRequests(self, requests, scope)

    async def request(self, message: object, reply_type: type, **options: Any) -> Any:
        return await self._asker.request(message, reply_type, **options)  # type: ignore[arg-type]

    def send_nowait(self, *messages: object) -> None:
        if self.fail:
            raise ConnectionLost(CloseReason.EOF)

        self.sent.extend(messages)

    async def send(self, *messages: object) -> None:
        self.send_nowait(*messages)


class Wire:
    """The link, the registry of requests and the router of one test"""

    def __init__(self, clock: ManualClock, scope: TaskScope) -> None:
        self.requests = RequestRegistry(clock, strict=True)
        self.link = Link(self.requests, scope)
        self.router = Router(self.requests, strict=True)
        self.connection = FakeConnection()

    async def receive(self, message: object) -> None:
        await self.router.dispatch(message, self.connection)  # type: ignore[arg-type]

    async def receive_from_peer(self, username: str, message: object) -> None:
        from aioslsk.protocol.codec import Channel

        connection = FakeConnection(kind=Channel.PEER, username=username)
        await self.router.dispatch(message, connection)  # type: ignore[arg-type]
