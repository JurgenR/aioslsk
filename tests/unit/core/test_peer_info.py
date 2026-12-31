"""Answering who looks at our shares, over real sockets"""

import asyncio
from contextlib import nullcontext
from dataclasses import replace

import pytest

from aioslsk._core.peer_info import MAX_WAITING, PeerInfo
from aioslsk._model.config import UserInfoConfig, UsersConfig
from aioslsk._model.enums import ShareAccess
from aioslsk._model.transfers import TransferStats
from aioslsk._transport.connection import MessageConnection
from aioslsk._util.clock import ManualClock
from aioslsk._util.config_view import ConfigView
from aioslsk.protocol import messages as m
from aioslsk.protocol.primitives import MessageDataclass
from tests.unit.core.shares.test_shares import (  # ruff: ignore[unused-import]
    FRIEND,
    Harness,
    database,
    h,
    shared,
)
from tests.unit.transport.test_connection import connection, socket_pair
from tests.waiting import let_the_loop_run


INFO = ConfigView.fixed(UserInfoConfig('hello', b'image'))
STATS = TransferStats(0.0, 0.0, 0.0, upload_slots=3, free_upload_slots=0, queued_uploads=7)


class Pool:
    def busy(self, connection: MessageConnection):
        return nullcontext()


async def next_message(reader: asyncio.StreamReader) -> bytes:
    size = await reader.readexactly(4)
    return size + await reader.readexactly(int.from_bytes(size, 'little'))


@pytest.mark.parametrize('question', ['shares', 'directory'])
async def test_a_friend_who_is_removed_while_the_reply_waits(h: Harness, clock: ManualClock, question: str):
    await h.open(shared('/Private', access=ShareAccess.FRIENDS))
    await h.add('/Private', 'song')
    info = PeerInfo(h.queries, INFO, lambda: STATS, Pool(), h.scope)
    async with socket_pair() as (a, b):
        conn = connection(a, clock, username=FRIEND)
        # As when another large message is sent
        await conn._large.acquire()
        if question == 'shares':
            info._on_shares_request(m.PeerSharesRequest.Request(), conn)

        else:
            info._on_directory_request(m.PeerDirectoryContentsRequest.Request(1, 'Private'), conn)

        while not conn._large._waiters:
            await asyncio.sleep(0)

        h.apply(replace(h.config, users=UsersConfig()))
        conn._large.release()
        data = await next_message(b.reader)
        await h.settle()

        reply: MessageDataclass = (
            m.PeerSharesReply.Request.deserialize(0, data)
            if question == 'shares'
            else m.PeerDirectoryContentsReply.Request.deserialize(0, data)
        )
        assert reply.directories == []  # type: ignore[attr-defined]
        await conn.close()


async def test_one_reply_at_a_time_for_a_connection(h: Harness, clock: ManualClock, monkeypatch: pytest.MonkeyPatch):
    await h.open(shared('/Music'))
    await h.add('/Music', 'song')
    info = PeerInfo(h.queries, INFO, lambda: STATS, Pool(), h.scope)
    made: list[int] = []
    make = h.queries.directory_reply

    async def counted(username: str, ticket: int, directory: str):
        made.append(ticket)
        return await make(username, ticket, directory)

    monkeypatch.setattr(h.queries, 'directory_reply', counted)
    async with socket_pair() as (a, b):
        conn = connection(a, clock, username=FRIEND)
        await conn._large.acquire()
        for ticket in range(5):
            info._on_directory_request(m.PeerDirectoryContentsRequest.Request(ticket, 'Music'), conn)

        while not conn._large._waiters:
            await asyncio.sleep(0)

        await let_the_loop_run()
        assert made == [0]

        conn._large.release()
        tickets = [
            m.PeerDirectoryContentsReply.Request.deserialize(0, await next_message(b.reader)).ticket for _ in range(5)
        ]
        assert tickets == list(range(5))
        await h.settle()
        assert not info._turns or conn in info._turns
        await conn.close()


async def test_a_connection_that_closes(h: Harness, clock: ManualClock):
    await h.open(shared('/Music'))
    info = PeerInfo(h.queries, INFO, lambda: STATS, Pool(), h.scope)
    async with socket_pair() as (a, _):
        conn = connection(a, clock, username=FRIEND)
        await conn.close()
        info._on_shares_request(m.PeerSharesRequest.Request(), conn)
        await h.settle()

        assert h.queries.replies.misses == 0


@pytest.mark.parametrize('picture', [b'image', None])
async def test_who_we_are(h: Harness, clock: ManualClock, picture: bytes | None):
    config = ConfigView.fixed(UserInfoConfig('hello', picture))
    info = PeerInfo(h.queries, config, lambda: STATS, Pool(), h.scope)
    async with socket_pair() as (a, b):
        conn = connection(a, clock, username=FRIEND)
        info._on_info_request(m.PeerUserInfoRequest.Request(), conn)
        reply = m.PeerUserInfoReply.Request.deserialize(0, await next_message(b.reader))
        await conn.close()

    assert reply == m.PeerUserInfoReply.Request('hello', picture is not None, picture, 3, 7, False, 0)


async def test_the_same_question_over_and_over(h: Harness, clock: ManualClock, monkeypatch: pytest.MonkeyPatch):
    await h.open(shared('/Music'))
    await h.add('/Music', 'song')
    monkeypatch.setitem(MAX_WAITING, 'directory', 3)
    info = PeerInfo(h.queries, INFO, lambda: STATS, Pool(), h.scope)
    async with socket_pair() as (a, b):
        conn = connection(a, clock, username=FRIEND)
        await conn._large.acquire()
        for ticket in range(100):
            info._on_shares_request(m.PeerSharesRequest.Request(), conn)
            info._on_directory_request(m.PeerDirectoryContentsRequest.Request(ticket, 'Music'), conn)

        assert info._waiting[conn] == {'shares': 1, 'directory': 3}
        await let_the_loop_run()
        info._on_shares_request(m.PeerSharesRequest.Request(), conn)
        info._on_shares_request(m.PeerSharesRequest.Request(), conn)
        assert info._waiting[conn] == {'shares': 1, 'directory': 3}

        conn._large.release()
        for _ in range(5):
            await next_message(b.reader)

        await h.settle()
        await conn.close()
