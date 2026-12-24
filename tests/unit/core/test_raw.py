"""Sending and asking messages for the application"""

import asyncio
from contextlib import AbstractContextManager, nullcontext

import pytest

from aioslsk._core.raw import RawMessages
from aioslsk._model.errors import PeerError
from aioslsk._transport.errors import ConnectionLost
from aioslsk._transport.requests import RequestRegistry
from aioslsk._transport.router import Router
from aioslsk._transport.types import CloseReason
from aioslsk.protocol import messages as m


class LostPeers:
    """The connection to a user goes while it is written to"""

    async def get(self, username: str) -> 'LostConnection':
        await asyncio.sleep(0)
        return LostConnection()

    async def send(self, username: str, *messages: object) -> None:
        await (await self.get(username)).send(*messages)

    def busy(self, connection: object) -> AbstractContextManager[None]:
        return nullcontext()


class LostConnection:
    async def send(self, *messages: object) -> None:
        await asyncio.sleep(0)
        raise ConnectionLost(CloseReason.EOF, "gone")


async def test_a_user_whose_connection_goes_while_sending():
    requests = RequestRegistry(strict=True)
    raw = RawMessages(
        None,  # type: ignore[arg-type]
        LostPeers(),  # type: ignore[arg-type]
        requests,
        Router(requests, strict=True),
        lambda message, channel, username: None,
    )
    question = m.PeerUserInfoRequest.Request()

    with pytest.raises(PeerError, match='bob was lost'):
        await raw.send_peer('bob', question)
    with pytest.raises(PeerError, match='bob was lost'):
        await raw.request_peer('bob', question, m.PeerUserInfoReply.Request, None, 10)

    assert len(requests) == 0
