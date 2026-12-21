"""Private chat"""

from datetime import UTC, datetime

import pytest

from aioslsk._core.chat import Chat
from aioslsk._model.config import UsersConfig
from aioslsk._model.enums import BlockFlag
from aioslsk._model.errors import NotConnectedError
from aioslsk._model.events import Event, PrivateMessageReceived
from aioslsk._transport.errors import ConnectionLost
from aioslsk._util.clock import ManualClock
from aioslsk._util.config_view import ConfigView
from aioslsk._util.tasks import TaskScope
from aioslsk.protocol import messages as m
from tests.unit.core.wire import Wire

TIMESTAMP = 1_700_000_100


class Harness:
    def __init__(self, clock: ManualClock, scope: TaskScope) -> None:
        self.wire = Wire(clock, scope)
        self.config = UsersConfig()
        self.events: list[Event] = []
        self.chat = Chat(self.wire.link, ConfigView(lambda: self.config), self.events.append)
        self.chat.register_handlers(self.wire.router)

    async def message(self, username: str, text: str, chat_id: int = 7) -> None:
        await self.wire.receive(m.PrivateChatMessage.Response(chat_id, TIMESTAMP, username, text))


@pytest.fixture
def h(clock: ManualClock, scope: TaskScope) -> Harness:
    return Harness(clock, scope)


class TestReceiving:
    async def test_a_message_is_published_and_acknowledged(self, h: Harness):
        await h.message('alice', 'hello')

        assert h.events == [PrivateMessageReceived('alice', 'hello', datetime.fromtimestamp(TIMESTAMP, UTC), False)]
        assert h.wire.link.sent == [m.PrivateChatMessageAck.Request(7)]

    async def test_a_message_of_the_server_says_so(self, h: Harness):
        await h.message('server', 'maintenance')

        assert h.events[0].from_server  # type: ignore[attr-defined]

    async def test_a_blocked_user_is_acknowledged_and_not_published(self, h: Harness):
        h.config = UsersConfig(blocked={'alice': BlockFlag.MESSAGES})

        await h.message('alice', 'hello')

        assert h.events == []
        assert h.wire.link.sent == [m.PrivateChatMessageAck.Request(7)]

    async def test_a_user_blocked_for_something_else_is_published(self, h: Harness):
        h.config = UsersConfig(blocked={'alice': BlockFlag.UPLOADS})

        await h.message('alice', 'hello')

        assert len(h.events) == 1

    async def test_a_lost_connection_does_not_lose_the_message(self, h: Harness):
        h.wire.link.fail = True

        await h.message('alice', 'hello')

        assert len(h.events) == 1

    def test_the_message_is_owned_by_the_chat(self, h: Harness):
        assert h.wire.router.owners()[m.PrivateChatMessage.Response] == 'chat'


class TestSending:
    async def test_a_message_goes_to_the_user(self, h: Harness):
        await h.chat.send('alice', 'hi')

        assert h.wire.link.sent == [m.PrivateChatMessage.Request('alice', 'hi')]

    async def test_a_message_goes_to_several_users(self, h: Harness):
        await h.chat.send_many(['alice', 'bob'], 'hi')

        assert h.wire.link.sent == [m.PrivateChatMessageUsers.Request(['alice', 'bob'], 'hi')]

    async def test_sending_without_a_connection_fails(self, h: Harness):
        h.wire.link.fail = True

        with pytest.raises(NotConnectedError) as raised:
            await h.chat.send('alice', 'hi')

        assert isinstance(raised.value.__cause__, ConnectionLost)

    async def test_sending_to_several_users_without_a_connection_fails(self, h: Harness):
        h.wire.link.fail = True

        with pytest.raises(NotConnectedError):
            await h.chat.send_many(['alice', 'bob'], 'hi')
