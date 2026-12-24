"""Messages of the protocol themselves, through real clients and the mock server

Time is the test's: the timeouts and the delay before a reconnect pass with
``clock.advance()``, the sockets are real
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable

import pytest

from aioslsk import ClientState, RawMessage
from aioslsk._api.raw import TOO_LARGE
from aioslsk._model.config import UserInfoConfig
from aioslsk._transport.requests import IN_PIECES
from aioslsk._util.clock import ManualClock
from aioslsk.errors import (
    ClientStoppedError,
    NotConnectedError,
    PeerError,
    RequestTimeoutError,
    SubscriptionOverflowError,
)
from aioslsk.events import PrivateMessageReceived
from aioslsk.protocol import messages as m
from aioslsk.protocol.codec import Channel
from tests.e2e.mock.server import MockServer
from tests.e2e.test_client_session import ignore
from tests.e2e.test_client_social import ENOUGH, drop, mock_server, reconnected, start
from tests.waiting import eventually, let_the_loop_run

__all__ = ['mock_server', 'start']


class TestServer:
    async def test_sending_keeps_the_order(self, start: Callable):
        alice, bob = await start('alice'), await start('bob')

        await alice.client.raw.send_server(
            m.PrivateChatMessage.Request('bob', 'one'), m.PrivateChatMessage.Request('bob', 'two')
        )

        await bob.saw(PrivateMessageReceived, 2)
        assert [event.text for event in bob.of(PrivateMessageReceived)] == ['one', 'two']

    async def test_the_answer_is_the_first_that_matches(self, start: Callable):
        alice = await start('alice')
        await start('bob')
        raw = alice.client.raw

        async def ask(name: str) -> m.GetPeerAddress.Response:
            return await raw.request_server(
                m.GetPeerAddress.Request(name), expect=m.GetPeerAddress.Response, match=lambda r: r.username == name
            )

        bob, alice_too = await asyncio.gather(ask('bob'), ask('alice'))

        assert (bob.username, alice_too.username) == ('bob', 'alice')
        reply = await raw.request_server(m.CheckPrivileges.Request(), expect=m.CheckPrivileges.Response)
        assert reply.time_left == 0

    async def test_no_answer(
        self,
        start: Callable,
        mock_server: tuple[MockServer, int],
        clock: ManualClock,
        monkeypatch: pytest.MonkeyPatch,
    ):
        alice = await start('alice')
        got = ignore(mock_server[0], monkeypatch, m.CheckPrivileges.Request)

        asking = asyncio.ensure_future(
            alice.client.raw.request_server(
                m.CheckPrivileges.Request(), expect=m.CheckPrivileges.Response, timeout=100
            )
        )
        await eventually(lambda: bool(got))
        await clock.advance(99)
        assert not asking.done()
        await clock.advance(2)

        with pytest.raises(RequestTimeoutError, match='CheckPrivileges'):
            await asking

    async def test_a_match_that_raises_ends_the_request(self, start: Callable):
        alice = await start('alice')

        with pytest.raises(ZeroDivisionError):
            await alice.client.raw.request_server(
                m.CheckPrivileges.Request(), expect=m.CheckPrivileges.Response, match=lambda r: 1 // r.time_left > 0
            )

    async def test_without_a_connection(self, start: Callable, mock_server: tuple[MockServer, int]):
        alice = await start('alice')
        await drop(mock_server[0], 'alice')
        await eventually(lambda: alice.client.state is ClientState.RECONNECTING)

        with pytest.raises(NotConnectedError):
            await alice.client.raw.send_server(m.CheckPrivileges.Request())
        with pytest.raises(NotConnectedError):
            await alice.client.raw.request_server(m.CheckPrivileges.Request(), expect=m.CheckPrivileges.Response)

        await alice.client.stop()
        with pytest.raises(ClientStoppedError):
            await alice.client.raw.send_server(m.CheckPrivileges.Request())

    async def test_the_connection_that_goes_while_waiting(
        self, start: Callable, mock_server: tuple[MockServer, int], monkeypatch: pytest.MonkeyPatch
    ):
        alice = await start('alice')
        got = ignore(mock_server[0], monkeypatch, m.CheckPrivileges.Request)
        asking = asyncio.ensure_future(
            alice.client.raw.request_server(m.CheckPrivileges.Request(), expect=m.CheckPrivileges.Response)
        )
        await eventually(lambda: bool(got))

        await drop(mock_server[0], 'alice')

        with pytest.raises(NotConnectedError):
            await asking

    @pytest.mark.parametrize('wrong', [m.CheckPrivileges.Request, m.PeerUserInfoReply.Request, m.Login.Response, int])
    async def test_an_answer_that_never_comes_is_refused(self, start: Callable, wrong: type):
        alice = await start('alice')

        with pytest.raises(ValueError, match='not a message that is received'):
            await alice.client.raw.request_server(m.CheckPrivileges.Request(), expect=wrong)


class TestPeer:
    async def test_asking_and_sending(self, start: Callable):
        alice = await start('alice')
        await start('bob', info=UserInfoConfig(description='hello'))

        reply = await alice.client.raw.request_peer(
            'bob', m.PeerUserInfoRequest.Request(), expect=m.PeerUserInfoReply.Request
        )

        assert reply.description == 'hello'
        async with alice.client.raw.observe(m.PeerUserInfoReply.Request) as messages:
            await alice.client.raw.send_peer('bob', m.PeerUserInfoRequest.Request())
            raw = await anext(messages)
        assert (raw.message, raw.channel, raw.username) == (reply, Channel.PEER, 'bob')

    async def test_a_list_of_shares_can_be_asked_for(self, start: Callable):
        alice = await start('alice')
        await start('bob')

        reply = await alice.client.raw.request_peer(
            'bob', m.PeerSharesRequest.Request(), expect=m.PeerSharesReply.Request
        )

        assert reply.directories == []

    async def test_a_user_that_is_not_there_or_does_not_answer(self, start: Callable, clock: ManualClock):
        alice, _ = await start('alice'), await start('bob')
        raw = alice.client.raw
        question = m.PeerUserInfoRequest.Request()

        with pytest.raises(PeerError):
            await raw.send_peer('nobody', question)
        with pytest.raises(PeerError):
            await raw.request_peer('nobody', question, expect=m.PeerUserInfoReply.Request)

        asking = asyncio.ensure_future(
            raw.request_peer('bob', question, expect=m.PeerUserInfoReply.Request, match=lambda r: False)
        )
        await eventually(lambda: bool(alice.client._run.pool.connections('bob')))
        for _ in range(20):
            await let_the_loop_run()
            await clock.advance(5)
        with pytest.raises(RequestTimeoutError, match='PeerUserInfoRequest'):
            await asking
        assert len(alice.client._run.requests) == 0

    async def test_what_the_server_sends_is_not_an_answer_of_a_user(self, start: Callable):
        alice = await start('alice')

        with pytest.raises(ValueError, match='not a message that is received'):
            await alice.client.raw.request_peer(
                'bob', m.PeerUserInfoRequest.Request(), expect=m.GetUserStatus.Response
            )


class TestObserving:
    async def test_messages_that_nobody_handles_too_and_only_the_wanted_ones(
        self, start: Callable, mock_server: tuple[MockServer, int]
    ):
        alice = await start('alice')
        peer = mock_server[0].find_peer_by_name('alice')
        assert peer is not None
        unhandled = m.GetRelatedSearches.Response('query', ['related'])

        async with alice.client.raw.observe(m.GetRelatedSearches.Response, m.CheckPrivileges.Response) as messages:
            await peer.send_message(m.AdminMessage.Response('not this one'))
            await peer.send_message(unhandled)
            await peer.send_message(m.CheckPrivileges.Response(5))

            assert await anext(messages) == RawMessage(unhandled, Channel.SERVER, None)
            assert (await anext(messages)).message == m.CheckPrivileges.Response(5)

        assert not alice.client._observers.wanted
        with pytest.raises(StopAsyncIteration):
            await anext(messages)

    async def test_two_streams_do_not_get_in_each_others_way(
        self, start: Callable, mock_server: tuple[MockServer, int]
    ):
        alice = await start('alice')
        peer = mock_server[0].find_peer_by_name('alice')
        assert peer is not None
        raw = alice.client.raw

        async with raw.observe(m.AdminMessage.Response, m.AdminMessage.Response) as one:
            async with raw.observe(m.AdminMessage.Response, m.GetRelatedSearches.Response) as two:
                await peer.send_message(m.GetRelatedSearches.Response('for two', []))
                await peer.send_message(m.AdminMessage.Response('a'))
                assert (await anext(two)).message == m.GetRelatedSearches.Response('for two', [])
                assert (await anext(one)).message == (await anext(two)).message == m.AdminMessage.Response('a')

            await peer.send_message(m.AdminMessage.Response('b'))
            assert (await anext(one)).message == m.AdminMessage.Response('b')

    async def test_it_goes_on_after_a_reconnect_and_ends_with_the_client(
        self, start: Callable, mock_server: tuple[MockServer, int], clock: ManualClock
    ):
        server, _ = mock_server
        alice = await start('alice')

        async with alice.client.raw.observe(m.CheckPrivileges.Response) as messages:
            await drop(server, 'alice')
            await reconnected(alice, clock)
            await eventually(lambda: bool(messages._stream._entries))

            # What came in can still be read when the client has stopped
            await alice.client.stop()
            assert [raw.message async for raw in messages] == [m.CheckPrivileges.Response(0)]

        async with alice.client.raw.observe(m.CheckPrivileges.Response) as messages:
            await alice.client.start()
            assert (await anext(messages)).message == m.CheckPrivileges.Response(0)

    async def test_one_that_is_not_read_does_not_hold_up_the_client(
        self, start: Callable, mock_server: tuple[MockServer, int]
    ):
        alice = await start('alice')
        peer = mock_server[0].find_peer_by_name('alice')
        assert peer is not None

        async with alice.client.raw.observe(m.AdminMessage.Response, maxsize=2) as messages:
            for number in range(4):
                await peer.send_message(m.AdminMessage.Response(str(number)))
            assert await alice.client.session.check_privileges() is not None

            with pytest.raises(SubscriptionOverflowError):
                await anext(messages)

    async def test_what_cannot_be_observed(self, start: Callable):
        raw = (await start('alice')).client.raw

        with pytest.raises(TypeError, match='at least one'):
            raw.observe()
        for wrong in (m.SetStatus.Request, m.Login.Response, m.PeerInit.Request):
            with pytest.raises(ValueError, match='not a message that is received'):
                raw.observe(wrong)
        with pytest.raises(ValueError, match='too large'):
            raw.observe(m.PeerSharesReply.Request)
        assert TOO_LARGE == IN_PIECES
