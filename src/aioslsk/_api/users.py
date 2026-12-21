"""``client.users``: who is followed and what is known about them"""

from __future__ import annotations

from collections import Counter
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, replace
from types import MappingProxyType
from typing import Protocol

from .._model.config import Config
from .._model.enums import BlockFlag, UserStatus
from .._model.errors import ClientStoppedError
from .._model.users import PeerAddress, UserInfo, UserInterests, UserSnapshot, UserStats, UserStatusInfo
from .watch import Watch

__all__ = ['Users']


class UsersRegistry(Protocol):
    def snapshot(self, username: str) -> UserSnapshot | None: ...
    def status(self, username: str) -> UserStatus | None: ...


class UsersService(Protocol):
    async def watch(self, username: str) -> None: ...
    def unwatch(self, username: str) -> None: ...
    def rewatch(self, username: str) -> None: ...
    async def get_status(self, username: str) -> UserStatusInfo: ...
    async def get_stats(self, username: str) -> UserStats: ...
    async def get_info(self, username: str) -> UserInfo: ...
    async def get_address(self, username: str) -> PeerAddress: ...
    def give_privileges(self, username: str, days: int) -> None: ...


class UsersInterests(Protocol):
    async def get_user_interests(self, username: str) -> UserInterests: ...


@dataclass(frozen=True, slots=True)
class UsersParts:
    """The components of the run that is current"""

    registry: UsersRegistry
    service: UsersService
    interests: UsersInterests


class Users:
    """Users that are followed, questions about users, friends and blocking

    A user is followed while there is a reason: ourselves, a friend, a watch,
    a member of a room that we are in, or the peer of a transfer that is not
    finished. The facts about followed users are kept up to date by the
    server. Other users can be asked about, the answer is returned and not kept

    :param parts: gives the components of the run that is current
    :param mutate: changes the configuration, see
        :meth:`.ConfigHolder.mutate_config`
    :param config: gives the configuration as it is now
    :param running: tells whether the client is running
    """

    def __init__(
        self,
        parts: Callable[[], UsersParts],
        mutate: Callable[[Callable[[Config], Config]], Awaitable[None]],
        config: Callable[[], Config],
        running: Callable[[], bool],
    ) -> None:
        self._parts: Callable[[], UsersParts] = parts
        self._mutate: Callable[[Callable[[Config], Config]], Awaitable[None]] = mutate
        self._config: Callable[[], Config] = config
        self._running: Callable[[], bool] = running
        self._watches: Counter[str] = Counter()
        """The watches that are not cancelled, by user. They belong to the
        client and not to a run: each run follows them again when it is built
        """

    def _replay_watches(self) -> None:
        """Follow the watches again in the run that was just built"""
        service = self._parts().service
        for username, count in sorted(self._watches.items()):
            for _ in range(count):
                service.rewatch(username)

    def _snapshot(self, username: str) -> UserSnapshot | None:
        return self._parts().registry.snapshot(username)

    def _release(self, username: str) -> None:
        self._watches[username] -= 1
        if self._watches[username] <= 0:
            del self._watches[username]

        # Also while stopped: the run that ended is followed again only as
        # far as the count says
        self._parts().service.unwatch(username)

    def _require_running(self) -> UsersParts:
        if not self._running():
            raise ClientStoppedError("the client is not running")

        return self._parts()

    # What is known

    def get(self, username: str) -> UserSnapshot | None:
        """What is known about a followed user, ``None`` for other users and
        while there is no connection to the server. Nothing is requested
        """
        return self._parts().registry.snapshot(username)

    async def watch(self, username: str) -> Watch:
        """Follow a user until the handle is cancelled

        Returns when the server told the status of the user, or when it took
        too long: the snapshot is filled when the answer comes. The watch
        stays valid when the client is stopped and started again, the user is
        followed again after the login

        The watch also works while there is no connection to the server, the
        user is followed when the client is logged in again

        :raise ClientStoppedError: the client is stopped
        """
        parts = self._require_running()
        await parts.service.watch(username)
        current = self._parts()
        if current.service is not parts.service:
            # A new run was built while the answer was awaited. It followed
            # the watches that existed then, this one was not counted yet
            current.service.rewatch(username)

        # No await between the check and the count: a run that is built after
        # this follows the watch again
        self._watches[username] += 1
        return Watch(username, self._snapshot, self._release)

    # Asking

    async def get_status(self, username: str) -> UserStatusInfo:
        """The status of a user, the snapshot is updated for a followed user

        :raise RequestTimeoutError: the server did not answer
        :raise NotConnectedError: there is no connection to the server, or it
            was lost while the request waited. The server may have received it
        """
        return await self._require_running().service.get_status(username)

    async def get_stats(self, username: str) -> UserStats:
        """The stats of a user, the snapshot is updated for a followed user

        :raise RequestTimeoutError: the server did not answer
        :raise NotConnectedError: there is no connection to the server, or it
            was lost while the request waited. The server may have received it
        """
        return await self._require_running().service.get_stats(username)

    async def get_info(self, username: str) -> UserInfo:
        """What a user tells about itself, asked from the user. It is
        returned and published as ``UserInfoReceived``, not kept

        :raise PeerError: the user could not be reached
        :raise RequestTimeoutError: the user did not answer
        """
        return await self._require_running().service.get_info(username)

    async def get_interests(self, username: str) -> UserInterests:
        """What a user likes and hates, returned and published as
        ``UserInterestsReceived``, not kept

        :raise RequestTimeoutError: the server did not answer
        :raise NotConnectedError: there is no connection to the server, or it
            was lost while the request waited. The server may have received it
        """
        return await self._require_running().interests.get_user_interests(username)

    async def get_address(self, username: str) -> PeerAddress:
        """Where the server says the user can be reached

        :raise PeerError: the user is not online
        :raise RequestTimeoutError: the server did not answer
        :raise NotConnectedError: there is no connection to the server, or it
            was lost while the request waited. The server may have received it
        """
        return await self._require_running().service.get_address(username)

    async def give_privileges(self, username: str, days: int) -> None:
        """Give some of our privileged days to a user

        :raise NotConnectedError: there is no connection to the server
        """
        self._require_running().service.give_privileges(username, days)

    # Friends and blocked users, which are settings

    @property
    def friends(self) -> frozenset[str]:
        return self._config().users.friends

    async def add_friend(self, username: str) -> None:
        """Add a user to the friends of the configuration"""
        await self._mutate(
            lambda c: replace(c, users=replace(c.users, friends=c.users.friends | {username})),
        )

    async def remove_friend(self, username: str) -> None:
        await self._mutate(
            lambda c: replace(c, users=replace(c.users, friends=c.users.friends - {username})),
        )

    @property
    def blocked(self) -> Mapping[str, BlockFlag]:
        return MappingProxyType(dict(self._config().users.blocked))

    async def block(self, username: str, flags: BlockFlag = BlockFlag.ALL) -> None:
        """Refuse what ``flags`` says to a user, replacing what was blocked"""
        await self._mutate(
            lambda c: replace(c, users=replace(c.users, blocked={**c.users.blocked, username: flags})),
        )

    async def unblock(self, username: str) -> None:
        await self._mutate(
            lambda c: replace(
                c, users=replace(c.users, blocked={k: v for k, v in c.users.blocked.items() if k != username})
            ),
        )
