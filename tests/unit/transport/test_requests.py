"""The request registry"""

import asyncio
import dataclasses

import pytest

from aioslsk._transport.requests import KEYS, NO_KEY, PredicateError, RequestRegistry, message_key
from aioslsk._util.clock import ManualClock
from aioslsk.protocol.codec import Channel
from aioslsk.protocol.messages import (
    CannotConnect,
    CheckPrivileges,
    GetPeerAddress,
    GetUserStatus,
    PeerSharesReply,
    PeerTransferReply,
    RoomChatMessage,
)

from .helpers import FakeConnection


@pytest.fixture
def registry(clock: ManualClock, leaks) -> RequestRegistry:
    registry = RequestRegistry(clock, strict=True)
    leaks.track('requests', registry)
    return registry


def status(username: str = 'alice') -> GetUserStatus.Response:
    return GetUserStatus.Response(username=username, status=2, privileged=False)


class TestKeys:
    def test_every_key_names_fields_of_its_message(self):
        for msg_type, fields in KEYS.items():
            names = {field.name for field in dataclasses.fields(msg_type)}
            assert set(fields) <= names, msg_type

    def test_key_of_a_message(self):
        assert message_key(status('bob')) == 'bob'
        assert message_key(RoomChatMessage.Response(room='r', username='u', message='hi')) == ('r', 'u', 'hi')
        assert message_key(CheckPrivileges.Response(time_left=1)) is NO_KEY


class TestExpect:
    async def test_a_reply_wakes_its_waiter(self, registry: RequestRegistry):
        async with registry.expect(GetUserStatus.Response, key='alice') as expectation:
            assert registry.resolve(status('alice'), FakeConnection()) == 1

            assert (await expectation.wait(1)).username == 'alice'

    async def test_a_reply_for_another_key_does_not(self, registry: RequestRegistry, clock: ManualClock):
        async with registry.expect(GetUserStatus.Response, key='alice') as expectation:
            assert registry.resolve(status('bob'), FakeConnection()) == 0

            task = asyncio.create_task(expectation.wait(5))
            await clock.settle()
            await clock.advance(5)
            with pytest.raises(TimeoutError):
                await task

    async def test_everyone_waiting_for_the_same_reply_is_woken(self, registry: RequestRegistry):
        async with (
            registry.expect(GetUserStatus.Response, key='alice') as first,
            registry.expect(GetUserStatus.Response, key='alice') as second,
        ):
            assert registry.resolve(status('alice'), FakeConnection()) == 2

            assert await first.wait(1) == await second.wait(1)

    async def test_a_request_without_a_key_is_woken_by_any_reply_of_the_type(self, registry: RequestRegistry):
        async with registry.expect(GetUserStatus.Response) as expectation:
            assert registry.resolve(status('whoever'), FakeConnection()) == 1

            assert (await expectation.wait(1)).username == 'whoever'

    async def test_a_type_without_keys_is_matched_by_type(self, registry: RequestRegistry):
        async with registry.expect(CheckPrivileges.Response) as expectation:
            registry.resolve(CheckPrivileges.Response(time_left=7), FakeConnection())

            assert (await expectation.wait(1)).time_left == 7

    async def test_the_entry_is_removed_when_the_block_is_left(self, registry: RequestRegistry):
        with pytest.raises(RuntimeError):
            async with registry.expect(GetUserStatus.Response, key='alice'):
                assert len(registry) == 1
                raise RuntimeError('the request failed')

        assert len(registry) == 0

    async def test_a_reply_that_arrives_before_the_wait_is_not_missed(self, registry: RequestRegistry):
        async with registry.expect(CannotConnect.Response, key=5) as expectation:
            registry.resolve(CannotConnect.Response(ticket=5), FakeConnection())
            await asyncio.sleep(0)

            assert (await expectation.wait(1)).ticket == 5

    async def test_a_timeout_ends_the_expectation(self, registry: RequestRegistry, clock: ManualClock):
        async with registry.expect(GetUserStatus.Response, key='alice') as expectation:
            task = asyncio.create_task(expectation.wait(5))
            await clock.settle()
            await clock.advance(5)
            with pytest.raises(TimeoutError):
                await task

            assert registry.resolve(status('alice'), FakeConnection()) == 0

        assert len(registry) == 0


class TestSessions:
    async def test_a_reply_of_another_session_does_not_wake_the_request(self, registry: RequestRegistry):
        first = registry.begin_session()
        async with registry.expect(GetUserStatus.Response, key='alice') as expectation:
            second = registry.begin_session()

            assert second == first + 1
            assert registry.resolve(status(), FakeConnection(generation=second)) == 0
            assert registry.resolve(status(), FakeConnection(generation=first)) == 1
            await expectation.wait(1)

    async def test_closing_a_session_fails_only_its_requests(self, registry: RequestRegistry):
        old = registry.begin_session()
        async with registry.expect(GetUserStatus.Response, key='alice') as old_request:
            new = registry.begin_session()
            async with registry.expect(GetUserStatus.Response, key='alice') as new_request:
                assert registry.fail_server(old, ConnectionError('lost')) == 1

                with pytest.raises(ConnectionError):
                    await old_request.wait(1)
                registry.resolve(status(), FakeConnection(generation=new))
                await new_request.wait(1)

    async def test_failing_a_session_fails_every_waiter_at_once(self, registry: RequestRegistry, clock: ManualClock):
        generation = registry.begin_session()
        async with (
            registry.expect(GetUserStatus.Response, key='alice') as one,
            registry.expect(CheckPrivileges.Response) as two,
            registry.expect(CannotConnect.Response, key=1) as three,
        ):
            tasks = [asyncio.create_task(e.wait(600)) for e in (one, two, three)]
            await clock.settle()

            registry.fail_server(generation, ConnectionError('lost'))

            for task in tasks:
                with pytest.raises(ConnectionError):
                    await task
            assert clock.pending_timers == 0  # nobody is left waiting for a timeout


class TestPeers:
    async def test_failing_the_peers_fails_every_request_to_a_peer_and_nothing_else(
        self, registry: RequestRegistry, clock: ManualClock
    ):
        generation = registry.begin_session()
        async with (
            registry.expect(PeerTransferReply.Request, peer='alice', key=3) as one,
            registry.expect(PeerTransferReply.Request, peer='bob', key=4) as two,
            registry.expect(GetUserStatus.Response, key='alice') as server,
        ):
            tasks = [asyncio.create_task(e.wait(600)) for e in (one, two)]
            await clock.settle()

            assert registry.fail_peers(ConnectionError('stopped')) == 2

            for task in tasks:
                with pytest.raises(ConnectionError):
                    await task
            assert registry.resolve(status('alice'), FakeConnection(generation=generation)) == 1
            await server.wait(1)

    async def test_a_peer_reply_is_matched_on_the_name_of_the_peer(self, registry: RequestRegistry):
        reply = PeerTransferReply.Request(ticket=3, allowed=True, filesize=10)
        async with registry.expect(PeerTransferReply.Request, peer='alice', key=3) as expectation:
            assert registry.resolve(reply, FakeConnection(Channel.PEER, username='bob')) == 0
            assert registry.resolve(reply, FakeConnection(Channel.PEER, username='alice')) == 1

            assert (await expectation.wait(1)).ticket == 3

    async def test_it_does_not_matter_which_connection_the_peer_answers_on(self, registry: RequestRegistry):
        reply = PeerTransferReply.Request(ticket=3, allowed=True, filesize=10)
        async with registry.expect(PeerTransferReply.Request, peer='alice', key=3) as expectation:
            registry.resolve(reply, FakeConnection(Channel.PEER, username='alice', generation=99))

            await expectation.wait(1)

    async def test_a_server_message_never_wakes_a_peer_request(self, registry: RequestRegistry):
        async with registry.expect(GetPeerAddress.Response, peer='alice', key='alice'):
            reply = GetPeerAddress.Response('alice', '1.2.3.4', 1, 0, 0)

            assert registry.resolve(reply, FakeConnection()) == 0

    async def test_a_connection_that_has_no_name_yet_wakes_nobody(self, registry: RequestRegistry):
        reply = PeerTransferReply.Request(ticket=3, allowed=True, filesize=10)
        async with registry.expect(PeerTransferReply.Request, peer='alice', key=3):
            assert registry.resolve(reply, FakeConnection(Channel.PEER, username=None)) == 0


class TestPredicates:
    async def test_only_matching_replies_wake_the_request(self, registry: RequestRegistry):
        async with registry.expect(GetUserStatus.Response, where=lambda r: r.username == 'bob') as expectation:
            assert registry.resolve(status('alice'), FakeConnection()) == 0
            assert registry.resolve(status('bob'), FakeConnection()) == 1

            assert (await expectation.wait(1)).username == 'bob'

    async def test_the_predicate_is_only_asked_about_its_own_type(self, registry: RequestRegistry):
        asked = []

        def where(reply) -> bool:
            asked.append(reply)
            return True

        async with registry.expect(GetUserStatus.Response, where=where):
            registry.resolve(CheckPrivileges.Response(time_left=1), FakeConnection())

        assert asked == []

    @pytest.mark.parametrize('error', [ValueError, StopIteration, TimeoutError, asyncio.CancelledError])
    async def test_a_predicate_that_raises_does_not_stop_the_others(
        self, registry: RequestRegistry, error: type[BaseException]
    ):
        def broken(reply) -> bool:
            raise error('bug in the predicate')

        async with (
            registry.expect(GetUserStatus.Response, where=broken) as failing,
            registry.expect(GetUserStatus.Response, where=lambda r: True) as working,
        ):
            assert registry.resolve(status(), FakeConnection()) == 1
            await working.wait(1)
            with pytest.raises(PredicateError, match='bug in the predicate') as raised:
                await failing.wait(1)

        assert isinstance(raised.value.error, error)

    async def test_a_large_reply_is_not_waited_for_as_a_whole(self, registry: RequestRegistry):
        with pytest.raises(ValueError, match='in pieces'):
            registry.expect(PeerSharesReply.Request, peer='alice')

    async def test_two_requests_with_a_predicate_are_independent(self, registry: RequestRegistry):
        async with (
            registry.expect(GetUserStatus.Response, where=lambda r: r.username == 'a') as a,
            registry.expect(GetUserStatus.Response, where=lambda r: r.username == 'b') as b,
        ):
            registry.resolve(status('b'), FakeConnection())

            assert (await b.wait(1)).username == 'b'
            assert not a._inner.done

    async def test_the_predicate_is_forgotten_when_the_block_is_left(self, registry: RequestRegistry):
        async with registry.expect(GetUserStatus.Response, where=lambda r: True):
            pass

        assert len(registry) == 0
        assert not registry._predicates

    async def test_predicates_are_per_session(self, registry: RequestRegistry):
        generation = registry.begin_session()
        async with registry.expect(GetUserStatus.Response, where=lambda r: True):
            assert registry.resolve(status(), FakeConnection(generation=generation + 1)) == 0
