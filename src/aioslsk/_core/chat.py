"""Private chat: messages to and from users"""

from __future__ import annotations

from collections.abc import Callable, Sequence

from .._model.config import UsersConfig
from .._model.enums import BlockFlag
from .._model.events import Event, PrivateMessageReceived
from .._transport.connection import MessageConnection
from .._transport.router import Router
from .._util.clock import epoch_to_datetime
from .._util.config_view import ConfigView
from .._util.log import FieldLogger
from ..protocol import messages as m
from .ask import ServerPort, not_connected, send_if_connected

__all__ = [
    'Chat',
]

logger = FieldLogger(__name__)

SERVER_USERNAME: str = 'server'
"""The name that the messages of the server itself come from"""


class Chat:
    """Sends private messages and publishes the ones that arrive

    :param users: the part of the configuration with the blocked users
    :param publish: gives an event to the public event bus
    """

    def __init__(
        self,
        link: ServerPort,
        users: ConfigView[UsersConfig],
        publish: Callable[[Event], None],
    ) -> None:
        self._link: ServerPort = link
        self._config: ConfigView[UsersConfig] = users
        self._publish: Callable[[Event], None] = publish

    def register_handlers(self, router: Router) -> None:
        router.register(m.PrivateChatMessage.Response, self._on_private_message, owner='chat')

    async def send(self, username: str, text: str) -> None:
        """Send a private message to a user

        :raise NotConnectedError: there is no connection to the server. When
            the connection is lost while the message is written, it may or may
            not have arrived
        """
        with not_connected():
            await self._link.send(m.PrivateChatMessage.Request(username, text))

    async def send_many(self, usernames: Sequence[str], text: str) -> None:
        """Send the same private message to several users

        :raise NotConnectedError: see :meth:`send`
        """
        with not_connected():
            await self._link.send(m.PrivateChatMessageUsers.Request(list(usernames), text))

    def _on_private_message(self, message: m.PrivateChatMessage.Response, connection: MessageConnection) -> None:
        # The server repeats a message until it is acknowledged, also for the
        # ones we drop
        send_if_connected(
            self._link,
            m.PrivateChatMessageAck.Request(message.chat_id),
            what=f"acknowledgement of message {message.chat_id}",
        )

        if BlockFlag.MESSAGES in self._config().blocked.get(message.username, BlockFlag.NONE):
            logger.debug(
                "ignored private message from blocked user %s", message.username, extra={'username': message.username}
            )
            return

        self._publish(
            PrivateMessageReceived(
                message.username,
                message.message,
                epoch_to_datetime(message.timestamp),
                from_server=message.username == SERVER_USERNAME,
            )
        )
