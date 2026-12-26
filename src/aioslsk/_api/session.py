"""``client.session``: our own account and what the server told about itself"""

from __future__ import annotations

from datetime import timedelta
from typing import Protocol

from .._model.distributed import DistributedSnapshot
from .._model.enums import UserStatus
from .run import RunAccess

__all__ = ['Session']


class SessionComponent(Protocol):
    @property
    def username(self) -> str | None: ...
    @property
    def status(self) -> UserStatus: ...
    def set_status(self, status: UserStatus) -> None: ...
    async def change_password(self, password: str) -> None: ...
    async def check_privileges(self) -> timedelta: ...


class SessionUsers(Protocol):
    @property
    def privileged(self) -> frozenset[str]: ...


class SessionSearches(Protocol):
    @property
    def wishlist_interval(self) -> timedelta | None: ...


class SessionListener(Protocol):
    @property
    def ports(self) -> tuple[int, int]: ...


class SessionDistributed(Protocol):
    def snapshot(self) -> DistributedSnapshot: ...


class SessionRun(Protocol):
    """What the facade needs of a run"""

    @property
    def session(self) -> SessionComponent: ...
    @property
    def users(self) -> SessionUsers: ...
    @property
    def searches(self) -> SessionSearches: ...
    @property
    def listener(self) -> SessionListener: ...
    @property
    def distributed(self) -> SessionDistributed: ...


class Session:
    """Our status, password and privileges, and what the server told

    What can be read is empty while there is no session with the server

    :param access: gives the run that is current
    """

    def __init__(self, access: RunAccess[SessionRun]) -> None:
        self._access: RunAccess[SessionRun] = access

    # Our own account

    @property
    def username(self) -> str | None:
        """Who we are logged in as, ``None`` while we are not"""
        return self._access.last().session.username

    @property
    def status(self) -> UserStatus:
        """What we tell the server: ``ONLINE``, or what :meth:`set_status` made
        of it
        """
        return self._access.last().session.status

    async def set_status(self, status: UserStatus) -> None:
        """Tell others that we are ``ONLINE`` or ``AWAY``

        It is told again after every reconnect, until the client stops: after a
        new start we are ``ONLINE``. Without a connection to the server it is
        told after the next login

        :raise ValueError: ``status`` is ``OFFLINE``, which only stopping the
            client does
        :raise ClientStoppedError: the client is stopped or stopping
        """
        self._access.current().session.set_status(status)

    async def change_password(self, new: str) -> None:
        """Change the password of the account

        When the server confirms it, the new password is put in
        ``Config.credentials`` and used from the next login on. ``ConfigChanged``
        says so, for the application to save it. A second change waits for the
        first one to end

        :raise ValueError: ``new`` is empty
        :raise RequestTimeoutError: the server did not confirm it, the old
            password is kept. It is replaced when the server still confirms it
            later
        :raise NotConnectedError: there is no connection to the server, or it
            was lost while the request waited. The server may have received it
        :raise ClientStoppedError: the client is stopped or stopping
        """
        await self._access.current().session.change_password(new)

    async def check_privileges(self) -> timedelta:
        """Ask how much is left of our privileges, zero without them

        :raise RequestTimeoutError: the server did not answer
        :raise NotConnectedError: there is no connection to the server, or it
            was lost while the request waited
        :raise ClientStoppedError: the client is stopped or stopping
        """
        return await self._access.current().session.check_privileges()

    # What the server told, and how others reach us

    @property
    def privileged_users(self) -> frozenset[str]:
        """The users with privileges, and ourselves when we have them"""
        return self._access.last().users.privileged

    @property
    def wishlist_interval(self) -> timedelta | None:
        """The time between two rounds of the wishlist, ``None`` when the
        server did not say
        """
        return self._access.last().searches.wishlist_interval

    @property
    def listening_ports(self) -> tuple[int, int]:
        """The ports that are open for others: the plain and the obfuscated
        one, 0 for one that is not open
        """
        return self._access.last().listener.ports

    @property
    def distributed(self) -> DistributedSnapshot:
        """Our parent, our children and our place in the distributed network

        It does not change, ask again for what it is later. The connections to
        other users stay when the one to the server is lost, and so does our
        place. It is empty before the first login and when the client is stopped
        """
        return self._access.last().distributed.snapshot()
