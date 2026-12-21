"""Asking about users: their status, stats, information and address"""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime
import logging
from typing import Protocol

from ..._model.enums import UploadPermission, UserStatus
from ..._model.errors import PeerError, RequestTimeoutError
from ..._model.events import Event, UserInfoReceived
from ..._model.users import PeerAddress, UserInfo, UserStats, UserStatusInfo
from ..._transport.connection import MessageConnection
from ..._transport.errors import ConnectionLost
from ..._transport.requests import RequestRegistry
from ..._transport.router import Router
from ..._util.clock import Clock
from ..._util.coalescer import Coalescer
from ..._util.tasks import TaskScope
from ...protocol import messages as m
from ...protocol.primitives import MessageDataclass
from ..ask import REQUEST_TIMEOUT, ask, not_connected
from .registry import FollowReason, UserRegistry

__all__ = [
    'UserService',
]

logger = logging.getLogger(__name__)

PEER_REQUEST_TIMEOUT: float = 30.0
"""Seconds to wait for the answer of a peer"""
NO_ADDRESS: str = '0.0.0.0'
"""What the server says for a user that is not online"""


class ServerLink(Protocol):
    def send_nowait(self, *messages: MessageDataclass) -> None: ...


class PeerSender(Protocol):
    async def send(self, username: str, *messages: MessageDataclass) -> None: ...


class UserService:
    """The requests about users, and the information that peers send

    The answers of the server about followed users end up in the registry
    through its handlers, so what is returned here and what the snapshot of
    the user says are the same

    :param publish: gives an event to the public event bus
    :param scope: where the requests that callers share are run
    """

    def __init__(
        self,
        users: UserRegistry,
        link: ServerLink,
        pool: PeerSender,
        requests: RequestRegistry,
        publish: Callable[[Event], None],
        scope: TaskScope,
        clock: Clock,
    ) -> None:
        self._users: UserRegistry = users
        self._link: ServerLink = link
        self._pool: PeerSender = pool
        self._requests: RequestRegistry = requests
        self._publish: Callable[[Event], None] = publish
        self._clock: Clock = clock
        self._statuses: Coalescer[str, UserStatusInfo] = Coalescer(scope)
        self._stats: Coalescer[str, UserStats] = Coalescer(scope)
        self._infos: Coalescer[str, UserInfo] = Coalescer(scope)
        self._addresses: Coalescer[str, PeerAddress] = Coalescer(scope)

    def register_handlers(self, router: Router) -> None:
        router.register(m.PeerUserInfoReply.Request, self._on_user_info, owner='users')

    # Watching

    async def watch(self, username: str) -> None:
        """Follow a user for a watch, with the status known when this returns
        unless the server does not answer in time
        """
        async with self._requests.expect(m.AddUser.Response, key=username) as expectation:
            known = self._users.status(username) is not None
            self._users.follow(username, FollowReason.WATCH)
            if known or self._users.username is None:
                return

            try:
                await expectation.wait(REQUEST_TIMEOUT)

            except (TimeoutError, ConnectionLost):
                # The tracker goes on asking, the snapshot is filled when
                # the answer comes
                logger.debug("no answer yet for the watch of %s", username)

            except BaseException:
                # The caller never gets a handle to give the reference back
                self._users.unfollow(username, FollowReason.WATCH)
                raise

    def unwatch(self, username: str) -> None:
        self._users.unfollow(username, FollowReason.WATCH)

    def rewatch(self, username: str) -> None:
        """Follow a user for a watch that exists already, without waiting"""
        self._users.follow(username, FollowReason.WATCH, announce=False)

    # Asking

    async def get_status(self, username: str) -> UserStatusInfo:
        """The status of a user, the server is asked unless it is ourselves

        The server does not answer a question about ourselves
        """
        if username == self._users.username:
            return UserStatusInfo(username, UserStatus.ONLINE, self._users.is_privileged(username))

        return await self._statuses.run(username, lambda: self._ask_status(username))

    async def _ask_status(self, username: str) -> UserStatusInfo:
        reply = await ask(
            self._link, self._requests, m.GetUserStatus.Response, m.GetUserStatus.Request(username), key=username
        )
        try:
            status = UserStatus(reply.status)

        except ValueError:
            logger.warning("unknown status %d for %s", reply.status, username)
            status = UserStatus.OFFLINE

        return UserStatusInfo(username, status, reply.privileged)

    async def get_stats(self, username: str) -> UserStats:
        """The stats of a user, as the server counts them"""
        return await self._stats.run(username, lambda: self._ask_stats(username))

    async def _ask_stats(self, username: str) -> UserStats:
        reply = await ask(
            self._link, self._requests, m.GetUserStats.Response, m.GetUserStats.Request(username), key=username
        )
        stats = reply.user_stats
        return UserStats(
            stats.avg_speed, stats.uploads, stats.shared_file_count, stats.shared_folder_count, self._now()
        )

    async def get_address(self, username: str) -> PeerAddress:
        """Where the server says the user can be reached

        :raise PeerError: the user is not online
        """
        return await self._addresses.run(username, lambda: self._ask_address(username))

    async def _ask_address(self, username: str) -> PeerAddress:
        reply = await ask(
            self._link, self._requests, m.GetPeerAddress.Response, m.GetPeerAddress.Request(username), key=username
        )
        if reply.ip == NO_ADDRESS:
            raise PeerError(f"no address for user {username}")

        return PeerAddress(reply.ip, reply.port, reply.obfuscated_port)

    async def get_info(self, username: str) -> UserInfo:
        """What the user tells about itself, asked from the user

        :raise PeerError: the user could not be reached
        """
        return await self._infos.run(username, lambda: self._ask_info(username))

    async def _ask_info(self, username: str) -> UserInfo:
        async with self._requests.expect(m.PeerUserInfoReply.Request, peer=username) as expectation:
            try:
                await self._pool.send(username, m.PeerUserInfoRequest.Request())
                reply = await expectation.wait(PEER_REQUEST_TIMEOUT)

            except TimeoutError as exc:
                raise RequestTimeoutError('PeerUserInfoRequest') from exc

            except ConnectionLost as exc:
                # The connection to the user, not the one to the server
                raise PeerError(f"the connection to {username} was lost") from exc

        return to_user_info(username, reply)

    def give_privileges(self, username: str, days: int) -> None:
        """Give some of our privileged days to a user

        :raise NotConnectedError: there is no connection to the server
        """
        with not_connected():
            self._link.send_nowait(m.GiveUserPrivileges.Request(username, days))

    def _now(self) -> datetime:
        return datetime.fromtimestamp(self._clock.time(), UTC)

    # What peers send

    def _on_user_info(self, message: m.PeerUserInfoReply.Request, connection: MessageConnection) -> None:
        username = connection.username
        if username is None:
            return

        self._publish(UserInfoReceived(username, to_user_info(username, message)))


def to_user_info(username: str, message: m.PeerUserInfoReply.Request) -> UserInfo:
    permissions = None
    if message.upload_permissions is not None:
        try:
            permissions = UploadPermission(message.upload_permissions)

        except ValueError:
            logger.debug("unknown upload permission %d of %s", message.upload_permissions, username)

    return UserInfo(
        username,
        message.description,
        message.picture if message.has_picture else None,
        message.upload_slots,
        message.queue_size,
        message.has_slots_free,
        permissions,
    )
