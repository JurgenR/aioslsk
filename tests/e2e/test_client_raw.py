"""Messages of the protocol themselves, through real clients and the mock server

Time is the test's: the timeouts and the delay before a reconnect pass with
``clock.advance()``, the sockets are real
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
import gc
from typing import Any
import weakref

import pytest

from aioslsk import ClientState, RawMessage
from aioslsk._api.raw import OBSERVE_MAXSIZE, TOO_LARGE
from aioslsk._model.config import UserInfoConfig
from aioslsk._transport.connection import MessageConnection
from aioslsk._transport.errors import ConnectionLost
from aioslsk._transport.requests import IN_PIECES
from aioslsk._transport.types import CloseReason
from aioslsk._util.clock import ManualClock
from aioslsk.errors import (
    ClientStoppedError,
    NotConnectedError,
    PeerError,
    RequestTimeoutError,
    SubscriptionOverflowError,
)
from aioslsk.events import OverflowPolicy, PrivateMessageReceived, PrivilegesChanged
from aioslsk.protocol import messages as m
from aioslsk.protocol.codec import Channel
from aioslsk.protocol.primitives import SearchCorrelation
from tests.e2e.mock.server import MockServer
from tests.e2e.test_client_session import ignore
from tests.e2e.test_client_social import ENOUGH, drop, mock_server, reconnected, start
from tests.waiting import eventually, let_the_loop_run

__all__ = ['mock_server', 'start']


class Picture:
    """Tells whether the message that it is in is still kept"""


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

    @pytest.mark.parametrize(
        'error', [TimeoutError, asyncio.CancelledError, NotConnectedError, ConnectionLost(CloseReason.EOF), PeerError]
    )
    @pytest.mark.parametrize('of', ['server', 'peer'])
    async def test_what_a_match_raises_is_told_as_it_is(self, start: Callable, error: Any, of: str):
        """It looks like something else that can go wrong, and nothing did"""
        alice, _ = await start('alice'), await start('bob')
        raw, link = alice.client.raw, alice.client._run.link
        generation = link.generation

        def match(reply: object) -> bool:
            raise error

        async with raw.observe(m.CheckPrivileges.Response, m.PeerUserInfoReply.Request) as messages:
            with pytest.raises(BaseException) as raised:
                if of == 'server':
                    await raw.request_server(
                        m.CheckPrivileges.Request(), expect=m.CheckPrivileges.Response, match=match
                    )
                else:
                    await raw.request_peer(
                        'bob', m.PeerUserInfoRequest.Request(), expect=m.PeerUserInfoReply.Request, match=match
                    )

            # The others get the message all the same
            assert (await anext(messages)).username == (None if of == 'server' else 'bob')

        assert raised.type is (error if isinstance(error, type) else type(error))
        assert (alice.client.state, link.generation) == (ClientState.READY, generation)
        assert len(alice.client._run.requests) == 0
        assert await alice.client.session.check_privileges() is not None

    async def test_what_is_not_for_the_server_is_not_sent(
        self, start: Callable, mock_server: tuple[MockServer, int], monkeypatch: pytest.MonkeyPatch
    ):
        """The same number is another message there"""
        alice = await start('alice')
        await alice.saw(PrivilegesChanged)
        raw = alice.client.raw
        got = ignore(mock_server[0], monkeypatch, m.CheckPrivileges.Request)
        user = mock_server[0].find_peer_by_name('alice').user
        good = m.CheckPrivileges.Request()

        for wrong in (
            m.PeerPlaceInQueueRequest.Request('not-an-interest'),
            m.CheckPrivileges.Response(1),
            m.DistributedPing.Request(),
            m.CheckPrivileges.Request,
            object(),
        ):
            with pytest.raises(ValueError, match='not a message that is sent to the server'):
                await raw.send_server(good, wrong)
            with pytest.raises(ValueError, match='not a message that is sent to the server'):
                await raw.request_server(wrong, expect=m.CheckPrivileges.Response)

        await alice.client.raw.send_server(m.AddInterest.Request('an-interest'))
        await eventually(lambda: bool(user.interests))
        assert (set(user.interests), got) == ({'an-interest'}, [])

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

    async def test_a_list_of_shares_is_for_the_methods_that_are_made_for_it(self, start: Callable):
        """Nothing tells which question a list is the answer to"""
        alice = await start('alice')
        await start('bob')
        raw = alice.client.raw

        with pytest.raises(ValueError, match='browse'):
            await raw.request_peer('bob', m.PeerSharesRequest.Request(), expect=m.PeerUserInfoReply.Request)
        with pytest.raises(ValueError, match='browse'):
            await raw.request_peer('bob', m.PeerUserInfoRequest.Request(), expect=m.PeerSharesReply.Request)
        with pytest.raises(ValueError, match='browse'):
            await raw.send_peer('bob', m.PeerUserInfoRequest.Request(), m.PeerSharesRequest.Request())

        assert not alice.client._run.pool.connections('bob')
        assert (await alice.client.users.browse('bob')).directories == ()

    async def test_what_is_not_for_a_user_is_not_sent(self, start: Callable):
        alice = await start('alice')
        await start('bob')
        raw = alice.client.raw

        for wrong in (m.AddInterest.Request('a'), m.PeerInit.Request('alice', 'P', 1), m.DistributedPing.Request()):
            with pytest.raises(ValueError, match='not a message that is sent to a user'):
                await raw.send_peer('bob', m.PeerUserInfoRequest.Request(), wrong)
            with pytest.raises(ValueError, match='not a message that is sent to a user'):
                await raw.request_peer('bob', wrong, expect=m.PeerUserInfoReply.Request)

        assert not alice.client._run.pool.connections('bob')

    @pytest.mark.parametrize('how', ['raw', 'users'])
    async def test_what_comes_before_the_question_is_not_the_answer(
        self, start: Callable, monkeypatch: pytest.MonkeyPatch, how: str
    ):
        """Making the connection can take long"""
        alice = await start('alice')
        bob = await start('bob', info=UserInfoConfig(description='the answer'))
        pool = alice.client._run.pool
        get = pool.get

        async def get_later(username: str) -> MessageConnection:
            connection = await get(username)
            async with alice.client.raw.observe(m.PeerUserInfoReply.Request) as messages:
                early = m.PeerUserInfoReply.Request('too early', False, None, 0, 0, False)
                await bob.client.raw.send_peer('alice', early)
                assert (await anext(messages)).message.description == 'too early'

            return connection

        monkeypatch.setattr(pool, 'get', get_later)
        if how == 'raw':
            reply = await alice.client.raw.request_peer(
                'bob', m.PeerUserInfoRequest.Request(), expect=m.PeerUserInfoReply.Request
            )
        else:
            reply = await alice.client.users.get_info('bob')

        assert reply.description == 'the answer'

    async def test_giving_up_while_the_connection_is_made(self, start: Callable, monkeypatch: pytest.MonkeyPatch):
        alice = await start('alice')
        run = alice.client._run
        reached = asyncio.Event()

        async def get(username: str) -> MessageConnection:
            reached.set()
            await asyncio.Event().wait()
            raise AssertionError

        monkeypatch.setattr(run.pool, 'get', get)
        asking = asyncio.ensure_future(
            alice.client.raw.request_peer(
                'bob', m.PeerUserInfoRequest.Request(), expect=m.PeerUserInfoReply.Request
            )
        )
        await reached.wait()
        assert run.requests.pending_for_peer('bob') == 0
        asking.cancel()

        with pytest.raises(asyncio.CancelledError):
            await asking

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
        unhandled = m.GetSearchCorrelations.Response('query', [SearchCorrelation('related', 1)])

        async with alice.client.raw.observe(m.GetSearchCorrelations.Response, m.CheckPrivileges.Response) as messages:
            await peer.send_message(m.AdminMessage.Response('not this one'))
            await peer.send_message(unhandled)
            await peer.send_message(m.CheckPrivileges.Response(5))

            assert await anext(messages) == RawMessage(unhandled, Channel.SERVER, None)
            assert (await anext(messages)).message == m.CheckPrivileges.Response(5)

        assert not alice.client._observers.streams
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
            async with raw.observe(m.AdminMessage.Response, m.GetSearchCorrelations.Response) as two:
                await peer.send_message(m.GetSearchCorrelations.Response('for two', []))
                await peer.send_message(m.AdminMessage.Response('a'))
                assert (await anext(two)).message == m.GetSearchCorrelations.Response('for two', [])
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

            # Nothing is made for it any more, while the block goes on
            assert not alice.client._observers.is_wanted(m.AdminMessage.Response)
            with pytest.raises(SubscriptionOverflowError):
                await anext(messages)

    async def test_what_waits_to_be_read_is_limited_and_let_go(self, start: Callable):
        """These messages can be large"""
        alice = await start('alice')
        raw, observers = alice.client.raw, alice.client._observers
        kept: weakref.WeakSet[Picture] = weakref.WeakSet()

        def send(count: int) -> None:
            for number in range(count):
                picture = Picture()
                kept.add(picture)
                reply = m.PeerUserInfoReply.Request(str(number), True, picture, 0, 0, False)
                observers.seen(reply, Channel.PEER, 'bob')

        async with raw.observe(m.PeerUserInfoReply.Request, overflow=OverflowPolicy.DROP_OLDEST) as newest:
            async with raw.observe(m.PeerUserInfoReply.Request) as strict:
                send(OBSERVE_MAXSIZE + 5)
                assert (newest.dropped, len(kept)) == (5, OBSERVE_MAXSIZE)
                assert (await anext(newest)).message.description == '5'
                with pytest.raises(SubscriptionOverflowError):
                    await anext(strict)

        gc.collect()
        assert len(kept) == 0
        async with raw.observe(m.PeerUserInfoReply.Request, maxsize=OBSERVE_MAXSIZE * 2) as larger:
            send(OBSERVE_MAXSIZE + 5)
            assert (await anext(larger)).message.description == '0'

    async def test_messages_are_not_merged(self, start: Callable):
        raw = (await start('alice')).client.raw

        with pytest.raises(ValueError, match='COALESCE'):
            raw.observe(m.AdminMessage.Response, overflow=OverflowPolicy.COALESCE)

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
