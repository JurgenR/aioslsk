"""``client.chat``: private messages"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import Protocol

from .._model.errors import ClientStoppedError

__all__ = ['Chat']


class ChatComponent(Protocol):
    async def send(self, username: str, text: str) -> None: ...
    async def send_many(self, usernames: Sequence[str], text: str) -> None: ...


class Chat:
    """Private messages, the ones that arrive are ``PrivateMessageReceived``

    :param source: gives the chat of the run that is current
    :param running: tells whether the client is running
    """

    def __init__(self, source: Callable[[], ChatComponent], running: Callable[[], bool]) -> None:
        self._source: Callable[[], ChatComponent] = source
        self._running: Callable[[], bool] = running

    def _chat(self) -> ChatComponent:
        if not self._running():
            raise ClientStoppedError("the client is not running")

        return self._source()

    async def send(self, username: str, text: str) -> None:
        """Send a private message to a user

        :raise ClientStoppedError: the client is stopped
        :raise NotConnectedError: there is no connection to the server. When
            it is lost while the message is written, the message may or may
            not have arrived
        """
        await self._chat().send(username, text)

    async def send_many(self, usernames: Sequence[str], text: str) -> None:
        """Send the same private message to several users

        :raise ClientStoppedError: the client is stopped
        :raise NotConnectedError: see :meth:`send`
        """
        await self._chat().send_many(usernames, text)
