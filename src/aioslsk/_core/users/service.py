"""Asking about users: their status, stats, information and address"""

from __future__ import annotations

from collections.abc import Callable, Hashable, Iterable
from datetime import datetime
import logging
from typing import Protocol, TypeVar

from ..._model.enums import UploadPermission, UserStatus
from ..._model.errors import PeerError, RequestTimeoutError
from ..._model.events import Event, UserInfoReceived
from ..._model.paths import REMOTE_SEPARATOR
from ..._model.shares import DirectoryListing, RemoteFile, SharesListing
from ..._model.users import PeerAddress, UserInfo, UserStats, UserStatusInfo
from ..._store.remote_shares import RemoteShareFiles
from ..._transport.connection import MessageConnection
from ..._transport.errors import ConnectionLost
from ..._transport.requests import NO_KEY, RequestRegistry
from ..._transport.router import Router
from ..._util.clock import Clock, epoch_to_datetime
from ..._util.coalescer import Coalescer
from ..._util.tasks import TaskScope, run_uninterruptible
from ..._util.tickets import TicketGenerator
from ...protocol import messages as m
from ...protocol.primitives import DirectoryData, MessageDataclass
from ..ask import REQUEST_TIMEOUT, ServerPort, ask, not_connected
from ..remote_files import remote_files
from .registry import FollowReason, UserRegistry, parse_status
from .remote_lists import RemoteList, RemoteLists
from .share_lists import PeerConnections, ShareLists

__all__ = [
    'UserService',
]

logger = logging.getLogger(__name__)

R = TypeVar('R', bound=MessageDataclass)

PEER_REQUEST_TIMEOUT: float = 30.0
"""Seconds to wait for the answer of a peer"""
NO_ADDRESS: str = '0.0.0.0'
"""What the server says for a user that is not online"""


class PeerSender(PeerConnections, Protocol):
    async def send(self, username: str, *messages: MessageDataclass) -> None: ...


class UserService:
    """The requests about users, and the information that peers send

    The answers of the server about followed users end up in the registry
    through its handlers, so what is returned here and what the snapshot of
    the user says are the same

    :param publish: gives an event to the public event bus
    :param scope: where the requests that callers share are run
    :param files: where the lists of shares go that are kept on disk
    """

    def __init__(
        self,
        users: UserRegistry,
        link: ServerPort,
        pool: PeerSender,
        requests: RequestRegistry,
        tickets: TicketGenerator,
        publish: Callable[[Event], None],
        scope: TaskScope,
        clock: Clock,
        files: RemoteShareFiles,
    ) -> None:
        self._users: UserRegistry = users
        self._link: ServerPort = link
        self._pool: PeerSender = pool
        self._requests: RequestRegistry = requests
        self._tickets: TicketGenerator = tickets
        self._publish: Callable[[Event], None] = publish
        self._clock: Clock = clock
        self._infos: Coalescer[str, UserInfo] = Coalescer(scope)
        self._share_lists: ShareLists = ShareLists(pool, requests, clock)
        self._shares: Coalescer[tuple[str, float, str | None], SharesListing] = Coalescer(scope, cancel_unused=True)
        self.remote_lists: RemoteLists = RemoteLists(self._share_lists, files, publish, scope, clock)
        self._directories: Coalescer[tuple[str, str], DirectoryListing] = Coalescer(scope)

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

        reply = await ask(
            self._link, m.GetUserStatus.Response, m.GetUserStatus.Request(username), key=username, share=True
        )
        status = parse_status(reply.status, username) or UserStatus.OFFLINE
        return UserStatusInfo(username, status, reply.privileged)

    async def get_stats(self, username: str) -> UserStats:
        """The stats of a user, as the server counts them"""
        reply = await ask(
            self._link, m.GetUserStats.Response, m.GetUserStats.Request(username), key=username, share=True
        )
        stats = reply.user_stats
        return UserStats(
            stats.avg_speed, stats.uploads, stats.shared_file_count, stats.shared_folder_count, self._now()
        )

    async def get_address(self, username: str) -> PeerAddress:
        """Where the server says the user can be reached

        :raise PeerError: the user is not online
        """
        reply = await ask(
            self._link, m.GetPeerAddress.Response, m.GetPeerAddress.Request(username), key=username, share=True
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
        reply = await self._ask_peer(username, m.PeerUserInfoReply.Request, m.PeerUserInfoRequest.Request())
        return to_user_info(username, reply)

    async def browse(self, username: str, timeout: float, below: str | None = None) -> SharesListing:
        """Everything that the user shares, asked from the user

        :param below: only this directory and what is below it
        :raise PeerError: the user could not be reached, or did not send a
            complete list
        """
        if below is not None:
            below = below.rstrip(REMOTE_SEPARATOR)

        return await self._shares.run(
            (username, timeout, below), lambda: self._share_lists.browse(username, timeout, below)
        )

    async def open_shares(self, username: str, timeout: float, total_timeout: float | None) -> RemoteList:
        """Ask for everything that the user shares and keep it on disk

        :raise StoreError: there is no place for it on disk
        """
        return await self.remote_lists.open(username, timeout, total_timeout)

    async def get_directory(self, username: str, directory: str) -> DirectoryListing:
        """The files directly in a directory of the user, asked from the user

        :raise PeerError: the user could not be reached
        """
        directory = directory.rstrip(REMOTE_SEPARATOR)
        return await self._directories.run((username, directory), lambda: self._ask_directory(username, directory))

    async def _ask_directory(self, username: str, directory: str) -> DirectoryListing:
        ticket = self._tickets.next()
        reply = await self._ask_peer(
            username,
            m.PeerDirectoryContentsReply.Request,
            m.PeerDirectoryContentsRequest.Request(ticket, directory),
            key=ticket,
        )
        found = [answer for answer in reply.directories if answer.name.rstrip(REMOTE_SEPARATOR) == directory]
        return await run_uninterruptible(None, _merged, directory, found)

    async def _ask_peer(
        self,
        username: str,
        reply_type: type[R],
        question: MessageDataclass,
        *,
        key: Hashable = NO_KEY,
        timeout: float = PEER_REQUEST_TIMEOUT,
    ) -> R:
        async with self._requests.expect(reply_type, peer=username, key=key) as expectation:
            try:
                await self._pool.send(username, question)
                return await expectation.wait(timeout)

            except TimeoutError as exc:
                raise RequestTimeoutError(type(question).__qualname__.partition('.')[0]) from exc

            except ConnectionLost as exc:
                # The connection to the user, not the one to the server
                raise PeerError(f"the connection to {username} was lost") from exc

    def give_privileges(self, username: str, days: int) -> None:
        """Give some of our privileged days to a user

        :raise NotConnectedError: there is no connection to the server
        """
        with not_connected():
            self._link.send_nowait(m.GiveUserPrivileges.Request(username, days))

    def _now(self) -> datetime:
        return epoch_to_datetime(self._clock.time())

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


def _listings(directories: Iterable[DirectoryData] | None) -> tuple[DirectoryListing, ...]:
    listings = []
    for directory in directories or ():
        # Some clients end it with a separator
        name = directory.name.rstrip(REMOTE_SEPARATOR)
        listings.append(DirectoryListing(name, remote_files(directory.files, name)))

    return tuple(listings)


def _merged(directory: str, answers: Iterable[DirectoryData]) -> DirectoryListing:
    """One directory of what can be sent in more than one part, a file that
    is in it twice is there once
    """
    files: dict[str, RemoteFile] = {}
    for listing in _listings(answers):
        for file in listing.files:
            files.setdefault(file.remote_path, file)

    return DirectoryListing(directory, tuple(files.values()))
