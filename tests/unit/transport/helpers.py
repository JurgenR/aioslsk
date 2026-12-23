"""Real sockets on localhost for the transport tests"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass

LOCALHOST = '127.0.0.1'


@dataclass
class Streams:
    reader: asyncio.StreamReader
    writer: asyncio.StreamWriter


@asynccontextmanager
async def socket_pair() -> AsyncIterator[tuple[Streams, Streams]]:
    """Two connected ends: ``(client, server)``, both closed afterwards"""
    accepted: asyncio.Future[Streams] = asyncio.get_running_loop().create_future()

    def accept(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        accepted.set_result(Streams(reader, writer))

    server = await asyncio.start_server(accept, LOCALHOST, 0)
    port = server.sockets[0].getsockname()[1]
    reader, writer = await asyncio.open_connection(LOCALHOST, port)
    client = Streams(reader, writer)
    peer = await accepted

    try:
        yield client, peer
    finally:
        for streams in (client, peer):
            streams.writer.close()
        server.close()
        for streams in (client, peer):
            try:
                await streams.writer.wait_closed()
            except OSError:
                pass
        await server.wait_closed()


class FakeConnection:
    """What the router and the registry look at of a connection"""

    def __init__(self, kind=None, username: str | None = None, generation: int = 0) -> None:
        from aioslsk.protocol.codec import Channel

        self.kind = kind if kind is not None else Channel.SERVER
        self.username = username
        self.generation = generation
        self.closed: asyncio.Future[object] = asyncio.Future()
