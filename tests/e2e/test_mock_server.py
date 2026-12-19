"""The mock server starts and answers a login

It is built on the protocol package only: the clients in these tests are
plain sockets that speak the protocol
"""

import asyncio
from collections.abc import AsyncIterator
import socket

import pytest_asyncio

from aioslsk._transport.framing import read_frame
from aioslsk.protocol import codec
from aioslsk.protocol.codec import Channel
from aioslsk.protocol.messages import (
    AddUser,
    GetUserStatus,
    Login,
    ParentMinSpeed,
    PrivilegedUsers,
    SetStatus,
)
from aioslsk.protocol.primitives import MessageDataclass, calc_md5
from aioslsk._model.enums import UserStatus
from tests.e2e.mock.server import MockServer


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(('127.0.0.1', 0))
        return int(sock.getsockname()[1])


class RawClient:
    """Talks to the server with nothing but framing and the codec"""

    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.reader = reader
        self.writer = writer

    async def send(self, message: MessageDataclass) -> None:
        self.writer.write(message.serialize())
        await self.writer.drain()

    async def receive(self, timeout: float = 5) -> MessageDataclass:
        async with asyncio.timeout(timeout):
            frame = await read_frame(self.reader, Channel.SERVER)
        assert frame is not None, "server closed the connection"
        return codec.decode_server_response(frame)

    async def receive_until(self, message_class: type[MessageDataclass]) -> MessageDataclass:
        while True:
            message = await self.receive()
            if isinstance(message, message_class):
                return message

    async def close(self) -> None:
        self.writer.close()
        await self.writer.wait_closed()


@pytest_asyncio.fixture
async def mock_server() -> AsyncIterator[tuple[MockServer, int]]:
    port = free_port()
    server = MockServer(hostname='127.0.0.1', ports={port})
    await server.connect(start_serving=True)
    yield server, port
    await server.disconnect()


@pytest_asyncio.fixture
async def connect(mock_server: tuple[MockServer, int]) -> AsyncIterator:
    clients: list[RawClient] = []

    async def factory() -> RawClient:
        _, port = mock_server
        reader, writer = await asyncio.open_connection('127.0.0.1', port)
        client = RawClient(reader, writer)
        clients.append(client)
        return client

    yield factory

    for client in clients:
        await client.close()


def login_request(username: str, password: str) -> Login.Request:
    return Login.Request(
        username=username,
        password=password,
        client_version=160,
        md5hash=calc_md5(username + password),
        minor_version=1,
    )


class TestMockServerLogin:
    async def test_login_is_answered(self, connect):
        client = await connect()

        await client.send(login_request('alice', 'secret'))
        response = await client.receive_until(Login.Response)

        assert isinstance(response, Login.Response)
        assert response.success is True
        assert response.md5hash == calc_md5('secret')

    async def test_login_is_followed_by_the_post_login_messages(self, connect):
        client = await connect()

        await client.send(login_request('alice', 'secret'))
        await client.receive_until(Login.Response)

        assert isinstance(await client.receive_until(ParentMinSpeed.Response), ParentMinSpeed.Response)
        assert isinstance(await client.receive_until(PrivilegedUsers.Response), PrivilegedUsers.Response)

    async def test_wrong_password_is_refused(self, connect):
        first = await connect()
        await first.send(login_request('alice', 'secret'))
        await first.receive_until(Login.Response)

        second = await connect()
        await second.send(login_request('alice', 'other'))
        response = await second.receive_until(Login.Response)

        assert isinstance(response, Login.Response)
        assert response.success is False
        assert response.reason == 'INVALIDPASS'

    async def test_messages_of_a_logged_in_user_are_answered(self, connect):
        client = await connect()
        await client.send(login_request('alice', 'secret'))
        await client.receive_until(Login.Response)

        await client.send(SetStatus.Request(UserStatus.AWAY.value))
        await client.send(AddUser.Request('alice'))
        add_user = await client.receive_until(AddUser.Response)
        await client.send(GetUserStatus.Request('alice'))
        status = await client.receive_until(GetUserStatus.Response)

        assert isinstance(add_user, AddUser.Response)
        assert add_user.exists is True
        assert isinstance(status, GetUserStatus.Response)
        assert status.status == UserStatus.AWAY.value

    async def test_messages_are_ignored_before_login(self, connect):
        client = await connect()

        # Handled in order: the status request is dealt with (ignored) before the login is
        await client.send(GetUserStatus.Request('alice'))
        await client.send(login_request('alice', 'secret'))

        received: list[MessageDataclass] = []
        while True:
            message = await client.receive()
            received.append(message)
            if isinstance(message, Login.Response):
                break

        assert not any(isinstance(message, GetUserStatus.Response) for message in received)
