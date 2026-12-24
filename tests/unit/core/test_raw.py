"""Sending and asking messages for the application"""

import asyncio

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

    async def send(self, username: str, *messages: object) -> None:
        await asyncio.sleep(0)
        raise ConnectionLost(CloseReason.EOF, "gone")


async def test_a_user_whose_connection_goes_while_sending():
    requests = RequestRegistry(strict=True)
    raw = RawMessages(
        None,  # type: ignore[arg-type]
        LostPeers(),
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
