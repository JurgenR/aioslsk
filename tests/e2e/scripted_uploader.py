"""A peer that uploads what a test tells it to, built on the protocol layer

Real uploads come with their own phase. This is a client that is logged in to
the mock server and answers a request to queue with the messages and the file
connection that a peer sends, and nothing else
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import logging

from aioslsk import Client
from aioslsk._transport.connection import FileConnection, MessageConnection
from aioslsk._transport.errors import ConnectionLost
from aioslsk._transport.types import PeerKind
from aioslsk.protocol import messages as m

logger = logging.getLogger(__name__)

REQUEST_TO_UPLOAD = 1


@dataclass
class Offer:
    """What the uploader did for one request to queue"""

    username: str
    filename: str
    ticket: int
    reply: m.PeerTransferReply.Request | None = None
    offset: int | None = None
    sent: int = 0


@dataclass
class ScriptedUploader:
    """Uploads ``files`` to whoever asks for them

    :param cut_at: the number of bytes after which the file connection is
        dropped, for the first offer only
    :param refuse: the reason that is sent instead of the file, when set
    """

    client: Client
    files: dict[str, bytes]
    cut_at: int | None = None
    refuse: str | None = None
    offers: list[Offer] = field(default_factory=list)
    queued: list[str] = field(default_factory=list)
    _tickets: int = 1000
    _replies: dict[int, asyncio.Future[m.PeerTransferReply.Request]] = field(default_factory=dict)

    def __post_init__(self) -> None:
        router = self.client._run.router
        # It answers in place of the client, which would look at its shares
        del router._handlers[m.PeerTransferQueue.Request]
        router.register(m.PeerTransferQueue.Request, self._on_queue, owner='scripted-uploader')
        router.register(m.PeerTransferReply.Request, self._on_reply, owner='scripted-uploader')

    def _on_queue(self, message: m.PeerTransferQueue.Request, connection: MessageConnection) -> None:
        self.queued.append(message.filename)
        if connection.username is None:
            return

        self.client._run.scope.spawn(self._offer(connection, connection.username, message.filename), name='offer')

    def _on_reply(self, message: m.PeerTransferReply.Request, connection: MessageConnection) -> None:
        future = self._replies.get(message.ticket)
        if future is not None and not future.done():
            future.set_result(message)

    async def _offer(self, connection: MessageConnection, username: str, filename: str) -> None:
        data = self.files.get(filename)
        if data is None or self.refuse is not None:
            reason = self.refuse or 'File not shared.'
            connection.send_nowait(m.PeerTransferQueueFailed.Request(filename=filename, reason=reason))
            return

        self._tickets += 1
        offer = Offer(username, filename, self._tickets)
        self.offers.append(offer)
        reply = self._replies[offer.ticket] = asyncio.get_running_loop().create_future()
        try:
            connection.send_nowait(
                m.PeerTransferRequest.Request(
                    direction=REQUEST_TO_UPLOAD, ticket=offer.ticket, filename=filename, filesize=len(data)
                )
            )
            async with asyncio.timeout(20):
                offer.reply = await reply

        finally:
            del self._replies[offer.ticket]

        if not offer.reply.allowed:
            return

        file = await self.client._run.connector.connect(username, PeerKind.FILE)
        assert isinstance(file, FileConnection)
        try:
            await file.send_ticket(offer.ticket)
            offer.offset = await file.read_offset()
            body = data[offer.offset :]
            if self.cut_at is not None and len(self.offers) == 1:
                body = body[: max(self.cut_at - offer.offset, 0)]

            await file.send_from(_Source(body), len(body), lambda count: None)
            offer.sent = len(body)

        except ConnectionLost:
            logger.debug("the downloader does not want %s any more", filename)

        finally:
            await file.close()


class _Source:
    def __init__(self, data: bytes) -> None:
        self._data = memoryview(data)
        self._position = 0

    async def read(self, size: int) -> bytes:
        chunk = bytes(self._data[self._position : self._position + size])
        self._position += len(chunk)
        return chunk
