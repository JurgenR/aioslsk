"""Asking the server, and the error for a connection that is gone"""

from __future__ import annotations

import pytest

from aioslsk._core.ask import ask, not_connected, send_if_connected
from aioslsk._model.errors import NotConnectedError, RequestTimeoutError
from aioslsk._transport.errors import ConnectionLost
from aioslsk._transport.types import CloseReason
from aioslsk._util.clock import ManualClock
from aioslsk._util.tasks import TaskScope
from aioslsk.protocol import messages as m
from tests.unit.core.wire import Wire
from tests.waiting import let_the_loop_run


class TestAsking:
    async def test_the_reply_is_returned(self, clock: ManualClock, scope: TaskScope):
        wire = Wire(clock, scope)
        task = scope.spawn(ask(wire.link, m.RoomList.Response, m.RoomList.Request()), name='ask')
        await let_the_loop_run()
        assert wire.link.sent == [m.RoomList.Request()]

        reply = m.RoomList.Response([], [], [], [], [], [], [])
        wire.requests.resolve(reply, wire.connection)  # type: ignore[arg-type]

        assert await task is reply

    async def test_no_connection_is_not_connected(self, clock: ManualClock, scope: TaskScope):
        wire = Wire(clock, scope)
        wire.link.fail = True

        with pytest.raises(NotConnectedError) as raised:
            await ask(wire.link, m.RoomList.Response, m.RoomList.Request())

        assert isinstance(raised.value.__cause__, ConnectionLost)
        assert len(wire.requests) == 0

    async def test_a_connection_lost_while_waiting_is_not_connected(self, clock: ManualClock, scope: TaskScope):
        wire = Wire(clock, scope)

        async def outcome() -> object:
            try:
                return await ask(wire.link, m.RoomList.Response, m.RoomList.Request())

            except Exception as exc:
                return exc

        task = scope.spawn(outcome(), name='ask')
        await let_the_loop_run()

        wire.requests.fail_server(wire.requests.generation, ConnectionLost(CloseReason.EOF))

        result = await task
        assert isinstance(result, NotConnectedError)
        assert isinstance(result.__cause__, ConnectionLost)
        assert len(wire.requests) == 0

    async def test_a_timeout_stays_a_timeout(self, clock: ManualClock, scope: TaskScope):
        wire = Wire(clock, scope)

        async def outcome() -> object:
            try:
                return await ask(wire.link, m.RoomList.Response, m.RoomList.Request(), timeout=5)

            except Exception as exc:
                return exc

        task = scope.spawn(outcome(), name='ask')
        await let_the_loop_run()
        await clock.advance(6)

        assert isinstance(await task, RequestTimeoutError)


class TestTranslating:
    def test_the_cause_is_kept(self):
        lost = ConnectionLost(CloseReason.EOF, 'gone')

        with pytest.raises(NotConnectedError) as raised, not_connected():
            raise lost

        assert raised.value.__cause__ is lost

    def test_other_errors_pass(self):
        with pytest.raises(ValueError), not_connected():
            raise ValueError('other')


class TestSendIfConnected:
    async def test_the_messages_are_written(self, clock: ManualClock, scope: TaskScope):
        wire = Wire(clock, scope)

        assert send_if_connected(wire.link, m.Ping.Request(), m.Ping.Request(), what="the pings")
        assert wire.link.sent == [m.Ping.Request(), m.Ping.Request()]

    async def test_a_connection_that_is_gone_is_no_error(self, clock: ManualClock, scope: TaskScope):
        wire = Wire(clock, scope)
        wire.link.fail = True

        assert not send_if_connected(wire.link, m.Ping.Request(), what="the ping")
        assert wire.link.sent == []

    async def test_nothing_to_send_is_not_sent(self, clock: ManualClock, scope: TaskScope):
        wire = Wire(clock, scope)
        wire.link.fail = True

        assert send_if_connected(wire.link, what="nothing")


class TestSharedAsk:
    async def test_callers_that_ask_the_same_share_the_request(self, clock: ManualClock, scope: TaskScope):
        wire = Wire(clock, scope)
        tasks = [
            scope.spawn(ask(wire.link, m.RoomList.Response, m.RoomList.Request(), share=True), name=f'ask-{n}')
            for n in range(2)
        ]
        await let_the_loop_run()

        assert wire.link.sent == [m.RoomList.Request()]
        reply = m.RoomList.Response([], [], [], [], [], [], [])
        wire.requests.resolve(reply, wire.connection)  # type: ignore[arg-type]

        assert [await task for task in tasks] == [reply, reply]
