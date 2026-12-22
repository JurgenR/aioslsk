"""``client.rooms``: the rooms that we are in and the ones that exist"""

from __future__ import annotations

import builtins
from collections.abc import Awaitable, Callable
from dataclasses import replace
from typing import Protocol

from .._model.config import Config
from .._model.rooms import RoomList, RoomSnapshot
from .._model.users import UserSnapshot
from .run import RunAccess

__all__ = ['Rooms']


class RoomsComponent(Protocol):
    def get(self, name: str) -> RoomSnapshot | None: ...
    @property
    def joined(self) -> builtins.list[RoomSnapshot]: ...
    def members(self, name: str) -> builtins.list[UserSnapshot]: ...
    async def room_list(self) -> RoomList: ...
    async def join(self, name: str, private: bool = False) -> RoomSnapshot: ...
    async def leave(self, name: str) -> None: ...
    async def send_message(self, name: str, text: str) -> None: ...
    async def set_ticker(self, name: str, text: str) -> None: ...
    async def add_member(self, name: str, username: str) -> None: ...
    async def remove_member(self, name: str, username: str) -> None: ...
    async def add_operator(self, name: str, username: str) -> None: ...
    async def remove_operator(self, name: str, username: str) -> None: ...
    async def drop_membership(self, name: str) -> None: ...
    async def drop_ownership(self, name: str) -> None: ...
    async def set_public_chat(self, enabled: bool) -> None: ...
    async def set_private_room_invites(self, enabled: bool) -> None: ...


class RoomsRun(Protocol):
    """What the facade needs of a run"""

    @property
    def rooms(self) -> RoomsComponent: ...


class Rooms:
    """The rooms that the server knows and the ones that we joined

    :param access: gives the run that is current
    :param mutate: changes the configuration, see
        :meth:`.ConfigHolder.mutate_config`
    :param config: gives the configuration as it is now
    """

    def __init__(
        self,
        access: RunAccess[RoomsRun],
        mutate: Callable[[Callable[[Config], Config]], Awaitable[None]],
        config: Callable[[], Config],
    ) -> None:
        self._access: RunAccess[RoomsRun] = access
        self._mutate: Callable[[Callable[[Config], Config]], Awaitable[None]] = mutate
        self._config: Callable[[], Config] = config

    # What is known

    def get(self, name: str) -> RoomSnapshot | None:
        """A room that is in the list of the server or that we are in"""
        return self._access.last().rooms.get(name)

    @property
    def joined(self) -> builtins.list[RoomSnapshot]:
        """The rooms that we are in"""
        return self._access.last().rooms.joined

    def members(self, name: str) -> builtins.list[UserSnapshot]:
        """The members of a room that we are in"""
        return self._access.last().rooms.members(name)

    async def list(self) -> RoomList:
        """The rooms of the server with their number of users

        :raise RequestTimeoutError: the server did not answer
        :raise NotConnectedError: there is no connection to the server, or it
            was lost while the request waited. The server may have received it
        """
        return await self._access.current().rooms.room_list()

    # Our own membership

    async def join(self, name: str, private: bool = False) -> RoomSnapshot:
        """Join a room, which is created when it does not exist yet

        A room that is being left is left first

        :raise RoomJoinError: the server did not allow it
        :raise RequestTimeoutError: the server did not answer
        :raise NotConnectedError: there is no connection to the server, or it
            was lost while the request waited. The server may have received it
        """
        return await self._access.current().rooms.join(name, private)

    async def leave(self, name: str) -> None:
        """Leave a room, it is not joined again after a reconnect

        A room that is in ``auto_join`` is joined again at the next login,
        because the setting is what says which rooms to join: remove it with
        ``set_auto_join(name, False)`` to leave it for good

        A join of the room that is in progress is waited for first, and a
        join that is asked while the room is being left waits for the leave.
        When a join was not answered in time the server is told to leave the
        room as well, and the call returns when the server confirms it. When
        that is not answered either, the room is not trusted to be joined and
        the next join asks the server again

        :raise RequestTimeoutError: the server did not answer
        :raise NotConnectedError: there is no connection to the server, or it
            was lost while waiting. The room may have been left
        """
        await self._access.current().rooms.leave(name)

    @property
    def auto_join(self) -> tuple[str, ...]:
        """The rooms that are joined when the client has logged in"""
        return self._config().rooms.auto_join

    async def set_auto_join(self, name: str, enabled: bool = True) -> None:
        """Join a room every time the client has logged in, or stop doing so"""

        def change(config: Config) -> Config:
            names = tuple(n for n in config.rooms.auto_join if n != name)
            if enabled:
                names = (*names, name)

            return replace(config, rooms=replace(config.rooms, auto_join=names))

        await self._mutate(change)

    # What is said

    async def send_message(self, name: str, text: str) -> None:
        """Say something in a room that we are in

        :raise ValueError: we are not in the room
        :raise RequestTimeoutError: the server did not pass it on
        :raise NotConnectedError: there is no connection to the server, or it
            was lost while the request waited. The server may have received it
        """
        await self._access.current().rooms.send_message(name, text)

    async def set_ticker(self, name: str, text: str) -> None:
        """Set our ticker in a room that we are in, an empty text removes it

        :raise ValueError: we are not in the room
        :raise RequestTimeoutError: the server did not pass it on
        :raise NotConnectedError: there is no connection to the server, or it
            was lost while the request waited. The server may have received it
        """
        await self._access.current().rooms.set_ticker(name, text)

    async def set_public_chat(self, enabled: bool) -> None:
        """Receive what is said in every public room, as
        ``PublicChatMessageReceived``

        :raise NotConnectedError: there is no connection to the server. The
            setting is made again after a reconnect
        """
        await self._access.current().rooms.set_public_chat(enabled)

    # Private rooms

    async def add_member(self, name: str, username: str) -> None:
        """Make a user a member of a private room that we own or operate

        :raise RequestTimeoutError: the server did not answer
        :raise NotConnectedError: there is no connection to the server, or it
            was lost while the request waited. The server may have received it
        """
        await self._access.current().rooms.add_member(name, username)

    async def remove_member(self, name: str, username: str) -> None:
        """Remove a member of a private room that we own or operate

        :raise RequestTimeoutError: the server did not answer
        :raise NotConnectedError: there is no connection to the server, or it
            was lost while the request waited. The server may have received it
        """
        await self._access.current().rooms.remove_member(name, username)

    async def add_operator(self, name: str, username: str) -> None:
        """Make a member of a private room that we own an operator

        :raise RequestTimeoutError: the server did not answer
        :raise NotConnectedError: there is no connection to the server, or it
            was lost while the request waited. The server may have received it
        """
        await self._access.current().rooms.add_operator(name, username)

    async def remove_operator(self, name: str, username: str) -> None:
        """Make an operator of a private room that we own a plain member

        :raise RequestTimeoutError: the server did not answer
        :raise NotConnectedError: there is no connection to the server, or it
            was lost while the request waited. The server may have received it
        """
        await self._access.current().rooms.remove_operator(name, username)

    async def drop_membership(self, name: str) -> None:
        """Stop being a member of a private room

        :raise RequestTimeoutError: the server did not answer
        :raise NotConnectedError: there is no connection to the server, or it
            was lost while the request waited. The server may have received it
        """
        await self._access.current().rooms.drop_membership(name)

    async def drop_ownership(self, name: str) -> None:
        """Give up a private room that we own, which removes its members

        :raise NotConnectedError: there is no connection to the server. When
            it is lost while the request is written, the room may have been
            given up
        """
        await self._access.current().rooms.drop_ownership(name)

    async def set_private_room_invites(self, enabled: bool) -> None:
        """Whether others can make us a member of their private rooms

        :raise RequestTimeoutError: the server did not answer
        :raise NotConnectedError: there is no connection to the server, or it
            was lost while the request waited. The server may have received it
        """
        await self._access.current().rooms.set_private_room_invites(enabled)
