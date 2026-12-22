"""``client.chat``: private messages"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Protocol

from .run import RunAccess

__all__ = ['Chat']


class ChatComponent(Protocol):
    async def send(self, username: str, text: str) -> None: ...
    async def send_many(self, usernames: Sequence[str], text: str) -> None: ...


class ChatRun(Protocol):
    """What the facade needs of a run"""

    @property
    def chat(self) -> ChatComponent: ...


class Chat:
    """Private messages, the ones that arrive are ``PrivateMessageReceived``

    :param access: gives the run that is current
    """

    def __init__(self, access: RunAccess[ChatRun]) -> None:
        self._access: RunAccess[ChatRun] = access

    async def send(self, username: str, text: str) -> None:
        """Send a private message to a user

        :raise ClientStoppedError: the client is stopped
        :raise NotConnectedError: there is no connection to the server. When
            it is lost while the message is written, the message may or may
            not have arrived
        """
        await self._access.current().chat.send(username, text)

    async def send_many(self, usernames: Sequence[str], text: str) -> None:
        """Send the same private message to several users

        :raise ClientStoppedError: the client is stopped
        :raise NotConnectedError: see :meth:`send`
        """
        await self._access.current().chat.send_many(usernames, text)
