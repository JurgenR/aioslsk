"""A server that speaks just enough of the protocol for the transport tests

Built on the protocol layer only, no mock server logic: it records what it
receives and does what a test scripts
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable

from aioslsk._transport.framing import read_frame
from aioslsk.protocol import codec
from aioslsk.protocol.codec import Channel
from aioslsk.protocol.messages import Login
from aioslsk.protocol.primitives import MessageDataclass

from tests.waiting import eventually

from .helpers import LOCALHOST

Reaction = Callable[['FakeServer', MessageDataclass], None]


class FakeServer:
    def __init__(self, login: Login.Response | None = None) -> None:
        self.login_reply: Login.Response | None = login or Login.Response(
            success=True, greeting='hello', ip='127.0.0.1', md5hash='', is_supporter=False
        )
        """What to answer to a login, ``None`` to say nothing"""
        self.drop_on_login: bool = False
        self.received: list[MessageDataclass] = []
        self.reactions: list[Reaction] = []
        self.port: int = 0
        self._server: asyncio.Server | None = None
        self._writers: list[asyncio.StreamWriter] = []
        self._tasks: set[asyncio.Task[None]] = set()

    async def start(self) -> int:
        self._server = await asyncio.start_server(self._accept, LOCALHOST, 0)
        self.port = self._server.sockets[0].getsockname()[1]
        return self.port

    async def stop(self) -> None:
        for writer in self._writers:
            writer.close()
        if self._server is not None:
            self._server.close()
        for task in list(self._tasks):
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        for writer in self._writers:
            try:
                await writer.wait_closed()
            except OSError:
                pass
        if self._server is not None:
            await self._server.wait_closed()

    def send(self, *messages: MessageDataclass) -> None:
        """Send to the newest connection"""
        self._writers[-1].write(b''.join(message.serialize() for message in messages))

    def drop(self) -> None:
        """Close the newest connection"""
        self._writers[-1].close()

    async def received_of(self, msg_type: type, count: int = 1) -> list[MessageDataclass]:
        """Wait until ``count`` messages of the type have arrived"""
        await eventually(lambda: len([m for m in self.received if isinstance(m, msg_type)]) >= count)
        return [m for m in self.received if isinstance(m, msg_type)]

    def _accept(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self._writers.append(writer)
        task = asyncio.get_running_loop().create_task(self._serve(reader, writer))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        while True:
            frame = await read_frame(reader, Channel.SERVER)
            if frame is None:
                return

            message = codec.decode_server_request(frame)
            self.received.append(message)

            if isinstance(message, Login.Request):
                if self.drop_on_login:
                    writer.close()
                    return
                if self.login_reply is not None:
                    writer.write(self.login_reply.serialize())

            for reaction in self.reactions:
                reaction(self, message)
