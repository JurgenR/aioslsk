"""``client.users``: who is followed and what is known about them"""

from __future__ import annotations

from collections import Counter
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import replace
from types import MappingProxyType
from typing import Protocol

from .._model.config import Config
from .._model.enums import BlockFlag, UserStatus
from .._model.shares import DirectoryListing, SharesListing
from .._model.users import PeerAddress, UserInfo, UserInterests, UserSnapshot, UserStats, UserStatusInfo
from .remote_shares import OpenedList, RemoteShares
from .run import RunAccess
from .watch import Watch

__all__ = ['Users']

BROWSE_TIMEOUT: float = 300
"""Seconds, a list of all shares can be large and the user has to make it"""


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
    async def browse(self, username: str, timeout: float) -> SharesListing: ...
    async def open_shares(self, username: str, timeout: float, total_timeout: float | None) -> OpenedList: ...
    async def get_directory(self, username: str, directory: str) -> DirectoryListing: ...
    def give_privileges(self, username: str, days: int) -> None: ...


class UsersInterests(Protocol):
    async def get_user_interests(self, username: str) -> UserInterests: ...


class UsersRun(Protocol):
    """What the facade needs of a run"""

    @property
    def users(self) -> UsersRegistry: ...
    @property
    def user_service(self) -> UsersService: ...
    @property
    def interests(self) -> UsersInterests: ...


class Users:
    """Users that are followed, questions about users, friends and blocking

    A user is followed while there is a reason: ourselves, a friend, a watch,
    a member of a room that we are in, or the peer of a transfer that is not
    finished. The facts about followed users are kept up to date by the
    server. Other users can be asked about, the answer is returned and not kept

    :param access: gives the run that is current
    :param mutate: changes the configuration, see
        :meth:`.ConfigHolder.mutate_config`
    :param config: gives the configuration as it is now
    """

    def __init__(
        self,
        access: RunAccess[UsersRun],
        mutate: Callable[[Callable[[Config], Config]], Awaitable[None]],
        config: Callable[[], Config],
    ) -> None:
        self._access: RunAccess[UsersRun] = access
        self._mutate: Callable[[Callable[[Config], Config]], Awaitable[None]] = mutate
        self._config: Callable[[], Config] = config
        self._watches: Counter[str] = Counter()
        """The watches that are not cancelled, by user. They belong to the
        client and not to a run: each run follows them again when it is built
        """

    def _replay_watches(self) -> None:
        """Follow the watches again in the run that was just built"""
        service = self._access.last().user_service
        for username, count in sorted(self._watches.items()):
            for _ in range(count):
                service.rewatch(username)

    def _snapshot(self, username: str) -> UserSnapshot | None:
        return self._access.last().users.snapshot(username)

    def _release(self, username: str) -> None:
        self._watches[username] -= 1
        if self._watches[username] <= 0:
            del self._watches[username]

        # Also while stopped: the run that ended is followed again only as
        # far as the count says
        self._access.last().user_service.unwatch(username)

    # What is known

    def get(self, username: str) -> UserSnapshot | None:
        """What is known about a followed user, ``None`` for other users and
        while there is no connection to the server. Nothing is requested
        """
        return self._access.last().users.snapshot(username)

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
        run = self._access.current()
        await run.user_service.watch(username)
        current = self._access.last()
        if current is not run:
            # A new run was built while the answer was awaited. It followed
            # the watches that existed then, this one was not counted yet
            current.user_service.rewatch(username)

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
        return await self._access.current().user_service.get_status(username)

    async def get_stats(self, username: str) -> UserStats:
        """The stats of a user, the snapshot is updated for a followed user

        :raise RequestTimeoutError: the server did not answer
        :raise NotConnectedError: there is no connection to the server, or it
            was lost while the request waited. The server may have received it
        """
        return await self._access.current().user_service.get_stats(username)

    async def get_info(self, username: str) -> UserInfo:
        """What a user tells about itself, asked from the user. It is
        returned and published as ``UserInfoReceived``, not kept

        :raise PeerError: the user could not be reached
        :raise RequestTimeoutError: the user did not answer
        """
        return await self._access.current().user_service.get_info(username)

    async def browse(self, username: str, *, timeout: float = BROWSE_TIMEOUT) -> SharesListing:
        """Everything that a user shares, asked from the user. It is returned
        and not kept, and can be large

        :param timeout: seconds to wait for all of it, from the moment that the
            user was asked
        :raise ValueError: the timeout is not more than 0
        :raise PeerError: the user could not be reached, or what it sent is
            not a complete list
        :raise RequestTimeoutError: the list was not there in time
        """
        if not timeout > 0:
            raise ValueError("timeout must be more than 0")

        return await self._access.current().user_service.browse(username, timeout)

    async def open_shares(
        self, username: str, *, timeout: float = BROWSE_TIMEOUT, total_timeout: float | None = None
    ) -> RemoteShares:
        """Everything that a user shares, asked from the user and kept in a
        temporary file. For lists that are too large for :meth:`browse`

        This returns before the user was reached. What came in can be looked
        at while the rest is still coming, ``RemoteSharesChanged`` tells how
        far it is. A user that cannot be reached is not an error here, the
        status becomes ``FAILED``

        A user is asked for one list at a time and four lists come in at once,
        others wait for that

        :param timeout: seconds for the list to begin, from the moment that the
            user was asked. After that it ends when nothing comes in for a
            minute
        :param total_timeout: seconds for all of it, from the same moment
        :raise ValueError: a timeout is not more than 0
        :raise StoreError: the temporary file cannot be made, or 100 lists are
            open already
        :raise ClientStoppedError: the client is stopped
        """
        if not timeout > 0 or (total_timeout is not None and not total_timeout > 0):
            raise ValueError("timeout must be more than 0")

        return RemoteShares(await self._access.current().user_service.open_shares(username, timeout, total_timeout))

    async def get_directory(self, username: str, remote_directory: str) -> DirectoryListing:
        """The files directly in one directory of a user, asked from the user.
        There are none when the user does not share the directory

        :param remote_directory: as the user calls it, such as ``Music\\Album``
        :raise PeerError: the user could not be reached
        :raise RequestTimeoutError: the user did not answer
        """
        return await self._access.current().user_service.get_directory(username, remote_directory)

    async def get_interests(self, username: str) -> UserInterests:
        """What a user likes and hates, returned and published as
        ``UserInterestsReceived``, not kept

        :raise RequestTimeoutError: the server did not answer
        :raise NotConnectedError: there is no connection to the server, or it
            was lost while the request waited. The server may have received it
        """
        return await self._access.current().interests.get_user_interests(username)

    async def get_address(self, username: str) -> PeerAddress:
        """Where the server says the user can be reached

        :raise PeerError: the user is not online
        :raise RequestTimeoutError: the server did not answer
        :raise NotConnectedError: there is no connection to the server, or it
            was lost while the request waited. The server may have received it
        """
        return await self._access.current().user_service.get_address(username)

    async def give_privileges(self, username: str, days: int) -> None:
        """Give some of our privileged days to a user

        :raise NotConnectedError: there is no connection to the server
        """
        self._access.current().user_service.give_privileges(username, days)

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
