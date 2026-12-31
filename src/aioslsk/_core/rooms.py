"""Rooms: joining, leaving, what is said in them and who is in them"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from types import MappingProxyType

from .._model.config import RoomsConfig, UsersConfig
from .._model.enums import BlockFlag, RoomLeftReason, RoomRole
from .._model.errors import AioSlskError, NotConnectedError, RequestTimeoutError, RoomJoinError
from .._model.events import (
    Event,
    PublicChatMessageReceived,
    RoomJoined,
    RoomLeft,
    RoomListUpdated,
    RoomMembershipChanged,
    RoomMessageReceived,
    RoomOperatorChanged,
    RoomTickerChanged,
    RoomUserJoined,
    RoomUserLeft,
)
from .._model.rooms import RoomList, RoomMember, RoomSnapshot
from .._model.users import UserSnapshot
from .._transport.connection import MessageConnection
from .._transport.errors import ConnectionLost
from .._transport.requests import RequestRegistry
from .._transport.router import Router
from .._util.clock import Clock, epoch_to_datetime
from .._util.coalescer import Coalescer
from .._util.config_view import ConfigView
from .._util.log import FieldLogger
from .._util.tasks import TaskScope
from .._util.waiters import wait_first
from ..protocol import messages as m
from ..protocol.primitives import MessageDataclass
from .ask import REQUEST_TIMEOUT, ServerPort, ask, not_connected, send_if_connected
from .session import SessionInfo
from .users.registry import FollowReason, UserRegistry

__all__ = [
    'Rooms',
]

logger = FieldLogger(__name__)


@dataclass(slots=True)
class _Room:
    name: str
    private: bool = False
    joined: bool = False
    user_count: int = 0
    members: dict[str, RoomMember] = field(default_factory=dict)
    tickers: dict[str, str] = field(default_factory=dict)
    owner: str | None = None
    operators: set[str] = field(default_factory=set)
    private_members: set[str] = field(default_factory=set)
    joined_at: int = 0
    """When the server confirmed the join, counted over all rooms"""


class Rooms:
    """The rooms that the server knows of and the ones that we are in

    The members of a room that we are in are followed users, the room only
    keeps what is about the room: the country of a member and how many slots
    it has free

    :param config: the parts of the configuration with the rooms and with the
        blocked users
    :param publish: gives an event to the public event bus
    :param scope: where the requests that callers share are run
    """

    def __init__(
        self,
        link: ServerPort,
        requests: RequestRegistry,
        users: UserRegistry,
        config: ConfigView[RoomsConfig],
        blocked: ConfigView[UsersConfig],
        publish: Callable[[Event], None],
        scope: TaskScope,
        clock: Clock,
    ) -> None:
        self._link: ServerPort = link
        self._requests: RequestRegistry = requests
        self._users: UserRegistry = users
        self._config: ConfigView[RoomsConfig] = config
        self._blocked: ConfigView[UsersConfig] = blocked
        self._publish: Callable[[Event], None] = publish
        self._scope: TaskScope = scope
        self._clock: Clock = clock
        self._rooms: dict[str, _Room] = {}
        self._wanted: dict[str, bool] = {}
        """The rooms that we asked to be in, by whether they are private. The
        server may not have confirmed them yet. A room is dropped when it is
        left or when the server refuses it, a session that ends keeps them
        """
        self._confirmed: int = 0
        self._online: bool = False
        self._invites: bool | None = None
        self._public_chat: bool | None = None
        self._joins: Coalescer[tuple[str, bool], RoomSnapshot] = Coalescer(scope)
        self._leaves: Coalescer[str, None] = Coalescer(scope)

    def register_handlers(self, router: Router) -> None:
        owner = 'rooms'
        router.register(m.RoomList.Response, self._on_room_list, owner=owner)
        router.register(m.JoinRoom.Response, self._on_joined, owner=owner)
        router.register(m.LeaveRoom.Response, self._on_left, owner=owner)
        router.register(m.CannotCreateRoom.Response, self._on_cannot_create, owner=owner)
        router.register(m.UserJoinedRoom.Response, self._on_user_joined, owner=owner)
        router.register(m.UserLeftRoom.Response, self._on_user_left, owner=owner)
        router.register(m.RoomChatMessage.Response, self._on_room_message, owner=owner)
        router.register(m.PublicChatMessage.Response, self._on_public_message, owner=owner)
        router.register(m.RoomTickers.Response, self._on_tickers, owner=owner)
        router.register(m.RoomTickerAdded.Response, self._on_ticker_added, owner=owner)
        router.register(m.RoomTickerRemoved.Response, self._on_ticker_removed, owner=owner)
        router.register(m.TogglePrivateRoomInvites.Response, self._on_invites, owner=owner)
        router.register(m.PrivateRoomMembers.Response, self._on_private_members, owner=owner)
        router.register(m.PrivateRoomOperators.Response, self._on_private_operators, owner=owner)
        router.register(m.PrivateRoomGrantMembership.Response, self._on_grant_membership, owner=owner)
        router.register(m.PrivateRoomRevokeMembership.Response, self._on_revoke_membership, owner=owner)
        router.register(m.PrivateRoomGrantOperator.Response, self._on_grant_operator, owner=owner)
        router.register(m.PrivateRoomRevokeOperator.Response, self._on_revoke_operator, owner=owner)
        router.register(m.PrivateRoomMembershipGranted.Response, self._on_membership_granted, owner=owner)
        router.register(m.PrivateRoomMembershipRevoked.Response, self._on_membership_revoked, owner=owner)
        router.register(m.PrivateRoomOperatorGranted.Response, self._on_operator_granted, owner=owner)
        router.register(m.PrivateRoomOperatorRevoked.Response, self._on_operator_revoked, owner=owner)

    # What is known

    def get(self, name: str) -> RoomSnapshot | None:
        """A room that is in the list of the server, or that we are in"""
        room = self._rooms.get(name)
        return None if room is None else self._snapshot(room)

    @property
    def joined(self) -> list[RoomSnapshot]:
        """The rooms that we are in, in the order that they were joined"""
        rooms = sorted((room for room in self._rooms.values() if room.joined), key=lambda room: room.joined_at)
        return [self._snapshot(room) for room in rooms]

    def members(self, name: str) -> list[UserSnapshot]:
        """The members of a room that we are in"""
        room = self._rooms.get(name)
        if room is None or not room.joined:
            return []

        return [snapshot for member in room.members if (snapshot := self._users.snapshot(member)) is not None]

    def _snapshot(self, room: _Room) -> RoomSnapshot:
        return RoomSnapshot(
            room.name,
            room.private,
            room.joined,
            len(room.members) if room.joined else room.user_count,
            MappingProxyType(dict(room.members)),
            MappingProxyType(dict(room.tickers)),
            room.owner,
            frozenset(room.operators),
            frozenset(room.private_members),
            self._role(room),
            room.name in self._config().auto_join,
        )

    def _role(self, room: _Room) -> RoomRole:
        me = self._users.username
        if me is None:
            return RoomRole.NONE

        if room.owner == me:
            return RoomRole.OWNER

        if me in room.operators:
            return RoomRole.OPERATOR

        if me in room.private_members:
            return RoomRole.MEMBER

        return RoomRole.NONE

    # The session

    def session_started(self, info: SessionInfo) -> None:
        self._online = True
        # What the server knew of us is gone: it needs to be told again
        messages: list[MessageDataclass] = []
        if self._invites is not None:
            messages.append(m.TogglePrivateRoomInvites.Request(self._invites))
        if self._public_chat is not None:
            messages.append(m.EnablePublicChat.Request() if self._public_chat else m.DisablePublicChat.Request())
        send_if_connected(self._link, *messages, what="room messages")

        # What we want to be in stays until it is left or refused: a session
        # that ends before the rooms are joined must not lose them
        config = self._config()
        wanted = dict.fromkeys(config.auto_join, False)
        if config.rejoin_on_reconnect:
            for name, private in self._wanted.items():
                wanted.setdefault(name, private)

        else:
            self._wanted.clear()

        for name, private in wanted.items():
            self._scope.spawn(self._rejoin_room(name, private), name=f'rejoin-{name}')

    def session_ended(self) -> None:
        self._online = False
        for room in list(self._rooms.values()):
            if room.joined:
                self._unfollow_members(room)
                room.joined = False
                self._publish(RoomLeft(room.name, RoomLeftReason.DISCONNECTED))

        # What the server told cannot be trusted anymore
        self._rooms.clear()

    async def _rejoin_room(self, name: str, private: bool) -> None:
        try:
            await self.join(name, private)

        except (AioSlskError, ConnectionLost) as exc:
            logger.warning("failed to join room %s : %s", name, exc)

    # Asking

    async def room_list(self) -> RoomList:
        """The list of rooms, as the server sends it now"""
        reply = await ask(self._link, m.RoomList.Response, m.RoomList.Request(), share=True)
        return _room_list(reply)

    async def join(self, name: str, private: bool = False) -> RoomSnapshot:
        """Join a room, the room is created when it does not exist

        ``private`` only counts when the room is created: a room that exists
        is joined as it is, ``RoomSnapshot.private`` tells what it is. Callers
        that join the same room at the same time share the request when they
        ask for the same privacy

        :raise RoomJoinError: the server did not allow it, or a join of the
            same room with other privacy is in progress
        :raise RequestTimeoutError: the server did not answer
        :raise NotConnectedError: there is no connection to the server, or it
            was lost while waiting. The room may have been joined
        """
        # A room that is being left is left first: the order of the calls is
        # the order of the outcome
        while name in self._leaves:
            await self._leaves.wait(name)

        room = self._rooms.get(name)
        if room is not None and room.joined:
            return self._snapshot(room)

        # The server creates the room with the first request and the answers
        # cannot be told apart, so the other caller would get a room that it
        # did not ask for
        if (name, not private) in self._joins:
            raise RoomJoinError(name, f"room {name!r} is being joined as {'public' if private else 'private'}")

        return await self._joins.run((name, private), lambda: self._join(name, private))

    async def _join(self, name: str, private: bool) -> RoomSnapshot:
        asked_before = name in self._wanted
        self._wanted[name] = private
        try:
            return await self._ask_join(name, private)

        except RequestTimeoutError:
            # The answer may still come and then the room is ours
            raise

        except BaseException:
            if not asked_before:
                self._wanted.pop(name, None)

            raise

    async def _ask_join(self, name: str, private: bool) -> RoomSnapshot:
        async with (
            self._requests.expect(m.JoinRoom.Response, key=name) as joined,
            self._requests.expect(m.CannotCreateRoom.Response, key=name) as refused,
        ):
            with not_connected():
                self._link.send_nowait(m.JoinRoom.Request(name, private))
                try:
                    winner, _ = await wait_first(joined.expectation, refused.expectation, timeout=REQUEST_TIMEOUT)

                except TimeoutError as exc:
                    raise RequestTimeoutError('JoinRoom') from exc

        if winner is refused.expectation:
            raise RoomJoinError(name)

        room = self._rooms.get(name)
        if room is None:
            # The session ended in between
            raise RoomJoinError(name, f"left room {name!r} again")

        return self._snapshot(room)

    async def leave(self, name: str) -> None:
        """Leave a room, it is not joined again after a reconnect unless it is
        one of the rooms to join of the settings (``auto_join``)

        A join of the room that is in progress is waited for first, its
        outcome is not the concern of the caller. A join that was not
        answered may still join the room, so the server is told to leave it
        in any case, and the leave is done when the server answers it. Join
        and leave of one room do not overtake each other

        :raise RequestTimeoutError: the server did not answer
        :raise NotConnectedError: there is no connection to the server, or it
            was lost while waiting. The room may have been left
        """
        self._wanted.pop(name, None)
        room = self._rooms.get(name)
        if (room is None or not room.joined) and not self._joining(name):
            return

        await self._leaves.run(name, lambda: self._leave_when_joined(name))

    def _joining(self, name: str) -> bool:
        return (name, False) in self._joins or (name, True) in self._joins

    async def _leave_when_joined(self, name: str) -> None:
        unanswered = False
        for private in (False, True):
            error = await self._joins.wait((name, private))
            unanswered = unanswered or isinstance(error, RequestTimeoutError)

        # A join that was not answered may still join the room, the server
        # answers in order: the leave is done when its answer is in, which is
        # after the join's. A join of the room waits for it
        room = self._rooms.get(name)
        if unanswered or (room is not None and room.joined):
            await self._leave(name)

    async def _leave(self, name: str) -> None:
        try:
            await ask(self._link, m.LeaveRoom.Response, m.LeaveRoom.Request(name), key=name)

        except RequestTimeoutError:
            # Nothing is known of the room: the next join asks again instead of
            # trusting what a late answer made of it
            self._forget_membership(name, RoomLeftReason.REQUESTED)
            raise

    async def _leave_unwanted(self, name: str) -> None:
        try:
            await self._leave(name)

        except (RequestTimeoutError, NotConnectedError) as exc:
            # Not asked again: the next session starts without the room
            logger.warning("failed to leave room %s after a late join : %s", name, exc)

    async def send_message(self, name: str, text: str) -> None:
        """Say something in a room that we are in, returns when the server
        repeats the message to us. The same text said twice at once is
        acknowledged by the first echo

        :raise ValueError: we are not in the room
        """
        self._require_joined(name)
        await ask(
            self._link,
            m.RoomChatMessage.Response,
            m.RoomChatMessage.Request(name, text),
            key=(name, self._require_username(), text),
        )

    async def set_ticker(self, name: str, text: str) -> None:
        """Set our ticker in a room that we are in, an empty text removes it

        :raise ValueError: we are not in the room
        """
        self._require_joined(name)
        if not text:
            with not_connected():
                await self._link.send(m.SetRoomTicker.Request(name, ''))

            return

        await ask(
            self._link,
            m.RoomTickerAdded.Response,
            m.SetRoomTicker.Request(name, text),
            key=(name, self._require_username(), text),
        )

    async def add_member(self, name: str, username: str) -> None:
        """Make a user a member of a private room"""
        await ask(
            self._link,
            m.PrivateRoomGrantMembership.Response,
            m.PrivateRoomGrantMembership.Request(name, username),
            key=(name, username),
        )

    async def remove_member(self, name: str, username: str) -> None:
        """Take the membership of a private room from a user"""
        await ask(
            self._link,
            m.PrivateRoomRevokeMembership.Response,
            m.PrivateRoomRevokeMembership.Request(name, username),
            key=(name, username),
        )

    async def add_operator(self, name: str, username: str) -> None:
        """Make a member of a private room an operator"""
        await ask(
            self._link,
            m.PrivateRoomGrantOperator.Response,
            m.PrivateRoomGrantOperator.Request(name, username),
            key=(name, username),
        )

    async def remove_operator(self, name: str, username: str) -> None:
        """Take the operator role of a private room from a user"""
        await ask(
            self._link,
            m.PrivateRoomRevokeOperator.Response,
            m.PrivateRoomRevokeOperator.Request(name, username),
            key=(name, username),
        )

    async def drop_membership(self, name: str) -> None:
        """Stop being a member of a private room"""
        await ask(
            self._link,
            m.PrivateRoomMembershipRevoked.Response,
            m.PrivateRoomDropMembership.Request(name),
            key=name,
        )

    async def drop_ownership(self, name: str) -> None:
        """Give up a private room that we own, which removes its members"""
        with not_connected():
            await self._link.send(m.PrivateRoomDropOwnership.Request(name))

    async def set_public_chat(self, enabled: bool) -> None:
        """Receive what is said in every public room, as
        ``PublicChatMessageReceived``. The setting is made again after a
        reconnect
        """
        self._public_chat = enabled
        with not_connected():
            await self._link.send(m.EnablePublicChat.Request() if enabled else m.DisablePublicChat.Request())

    async def set_private_room_invites(self, enabled: bool) -> None:
        """Whether others can make us a member of their private rooms. The
        setting is made again after a reconnect
        """
        self._invites = enabled
        await ask(
            self._link,
            m.TogglePrivateRoomInvites.Response,
            m.TogglePrivateRoomInvites.Request(enabled),
            key=enabled,
        )

    def _require_username(self) -> str:
        username = self._users.username
        if username is None:
            raise ValueError("not logged in")

        return username

    def _require_joined(self, name: str) -> _Room:
        room = self._rooms.get(name)
        if room is None or not room.joined:
            raise ValueError(f"not in room {name!r}")

        return room

    # Own membership

    def _on_joined(self, message: m.JoinRoom.Response, connection: MessageConnection) -> None:
        room = self._rooms.get(message.room)
        if room is None:
            room = self._rooms[message.room] = _Room(message.room)

        if room.joined:
            self._unfollow_members(room)

        room.joined = True
        room.members = {}
        room.tickers = {}
        if message.owner is not None:
            room.private = True
            room.owner = message.owner
            room.operators = set(message.operators or ())

        for username, status, stats, slots_free, country in zip(
            message.users,
            message.users_status,
            message.users_stats,
            message.users_slots_free,
            message.users_countries,
            strict=False,
        ):
            room.members[username] = RoomMember(country, slots_free)
            self._users.follow(username, FollowReason.ROOM)
            self._users.apply_status(username, status)
            self._users.apply_stats(username, stats)

        self._confirmed += 1
        room.joined_at = self._confirmed
        self._publish(RoomJoined(room.name))
        self._correct_unwanted(room)

    def _correct_unwanted(self, room: _Room) -> None:
        """Leave a room that the server joined after we gave up on it

        The server follows what it has seen, an answer to a join that was left
        before it was answered gets one leave, which is not repeated. A leave
        in progress does it already
        """
        if room.name in self._wanted:
            self._wanted[room.name] = room.private

        elif room.name not in self._leaves:
            logger.info("leaving room %s : joined after the request timed out", room.name)
            # In the place of the leave of a caller, so that a join of the room
            # waits for the answer instead of trusting the membership
            self._leaves.start(room.name, lambda: self._leave_unwanted(room.name))

    def _on_left(self, message: m.LeaveRoom.Response, connection: MessageConnection) -> None:
        if not self._joining(message.room):
            # The answer of an earlier leave does not undo a join that is
            # in progress, the server answers in order
            self._wanted.pop(message.room, None)

        self._forget_membership(message.room, RoomLeftReason.REQUESTED)

    def _forget_membership(self, name: str, reason: RoomLeftReason) -> None:
        room = self._rooms.get(name)
        if room is None or not room.joined:
            return

        self._unfollow_members(room)
        room.joined = False
        room.members = {}
        room.tickers = {}
        self._publish(RoomLeft(room.name, reason))

    def _on_cannot_create(self, message: m.CannotCreateRoom.Response, connection: MessageConnection) -> None:
        # The waiter of join() is woken with it
        logger.info("server refused to join room %s", message.room)
        self._wanted.pop(message.room, None)

    def _unfollow_members(self, room: _Room) -> None:
        for username in room.members:
            self._users.unfollow(username, FollowReason.ROOM)

        room.members = {}

    # Other users

    def _on_user_joined(self, message: m.UserJoinedRoom.Response, connection: MessageConnection) -> None:
        room = self._rooms.get(message.room)
        if room is None or not room.joined:
            return

        known = message.username in room.members
        room.members[message.username] = RoomMember(message.country_code, message.slots_free)
        if known:
            return

        self._users.follow(message.username, FollowReason.ROOM)
        self._users.apply_status(message.username, message.status)
        self._users.apply_stats(message.username, message.user_stats)
        self._publish(RoomUserJoined(room.name, message.username))

    def _on_user_left(self, message: m.UserLeftRoom.Response, connection: MessageConnection) -> None:
        room = self._rooms.get(message.room)
        if room is None or not room.joined or message.username not in room.members:
            return

        del room.members[message.username]
        room.tickers.pop(message.username, None)
        self._users.unfollow(message.username, FollowReason.ROOM)
        self._publish(RoomUserLeft(room.name, message.username))

    # What is said

    def _on_room_message(self, message: m.RoomChatMessage.Response, connection: MessageConnection) -> None:
        if BlockFlag.ROOMS in self._blocked().blocked.get(message.username, BlockFlag.NONE):
            return

        self._publish(RoomMessageReceived(message.room, message.username, message.message, self._now()))

    def _on_public_message(self, message: m.PublicChatMessage.Response, connection: MessageConnection) -> None:
        if BlockFlag.ROOMS in self._blocked().blocked.get(message.username, BlockFlag.NONE):
            return

        self._publish(PublicChatMessageReceived(message.room, message.username, message.message))

    def _on_tickers(self, message: m.RoomTickers.Response, connection: MessageConnection) -> None:
        room = self._rooms.get(message.room)
        if room is None or not room.joined:
            return

        room.tickers = {ticker.username: ticker.ticker for ticker in message.tickers}

    def _on_ticker_added(self, message: m.RoomTickerAdded.Response, connection: MessageConnection) -> None:
        room = self._rooms.get(message.room)
        if room is None or not room.joined:
            return

        room.tickers[message.username] = message.ticker
        self._publish(RoomTickerChanged(room.name, message.username, message.ticker))

    def _on_ticker_removed(self, message: m.RoomTickerRemoved.Response, connection: MessageConnection) -> None:
        room = self._rooms.get(message.room)
        if room is None or not room.joined:
            return

        if room.tickers.pop(message.username, None) is not None:
            self._publish(RoomTickerChanged(room.name, message.username, None))

    def _on_invites(self, message: m.TogglePrivateRoomInvites.Response, connection: MessageConnection) -> None:
        logger.debug("private room invites are %s", "on" if message.enabled else "off")

    # The list of rooms

    def _on_room_list(self, message: m.RoomList.Response, connection: MessageConnection) -> None:
        me = self._users.username
        listing = _room_list(message)
        listed: dict[str, int] = {**listing.public, **listing.private_owned, **listing.private}

        for name in list(self._rooms):
            if name not in listed and not self._rooms[name].joined:
                del self._rooms[name]

        for name, count in listed.items():
            room = self._rooms.get(name)
            if room is None:
                room = self._rooms[name] = _Room(name)

            room.user_count = count
            room.private = name not in listing.public

        for name in (*listing.private_owned, *listing.private, *listing.private_operated):
            self._private_room(name)

        if me is not None:
            self._reconcile_roles(me, set(listing.private_owned), set(listing.private), set(listing.private_operated))

        self._publish(RoomListUpdated(listing))

    def _reconcile_roles(self, me: str, owned: set[str], member: set[str], operated: set[str]) -> None:
        """What the list says about us replaces what was known, also for a room
        that it does not mention: only public rooms can be missing from it.
        What is known of others stays
        """
        for name, room in self._rooms.items():
            if name in owned:
                room.owner = me

            elif room.owner == me:
                room.owner = None

            for users, listed in ((room.private_members, member), (room.operators, operated)):
                if name in listed:
                    users.add(me)

                else:
                    users.discard(me)

    # Private rooms

    def _private_room(self, name: str) -> _Room:
        room = self._rooms.get(name)
        if room is None:
            room = self._rooms[name] = _Room(name)

        room.private = True
        return room

    def _on_private_members(self, message: m.PrivateRoomMembers.Response, connection: MessageConnection) -> None:
        self._private_room(message.room).private_members = set(message.usernames)

    def _on_private_operators(self, message: m.PrivateRoomOperators.Response, connection: MessageConnection) -> None:
        self._private_room(message.room).operators = set(message.usernames)

    def _on_grant_membership(
        self, message: m.PrivateRoomGrantMembership.Response, connection: MessageConnection
    ) -> None:
        self._set_member(message.room, message.username, True)

    def _on_revoke_membership(
        self, message: m.PrivateRoomRevokeMembership.Response, connection: MessageConnection
    ) -> None:
        self._set_member(message.room, message.username, False)

    def _on_grant_operator(self, message: m.PrivateRoomGrantOperator.Response, connection: MessageConnection) -> None:
        self._set_operator(message.room, message.username, True)

    def _on_revoke_operator(self, message: m.PrivateRoomRevokeOperator.Response, connection: MessageConnection) -> None:
        self._set_operator(message.room, message.username, False)

    def _on_membership_granted(
        self, message: m.PrivateRoomMembershipGranted.Response, connection: MessageConnection
    ) -> None:
        if (me := self._users.username) is not None:
            self._set_member(message.room, me, True)

    def _on_membership_revoked(
        self, message: m.PrivateRoomMembershipRevoked.Response, connection: MessageConnection
    ) -> None:
        if (me := self._users.username) is not None:
            self._set_member(message.room, me, False)

    def _on_operator_granted(
        self, message: m.PrivateRoomOperatorGranted.Response, connection: MessageConnection
    ) -> None:
        if (me := self._users.username) is not None:
            self._set_operator(message.room, me, True)

    def _on_operator_revoked(
        self, message: m.PrivateRoomOperatorRevoked.Response, connection: MessageConnection
    ) -> None:
        if (me := self._users.username) is not None:
            self._set_operator(message.room, me, False)

    def _set_member(self, name: str, username: str, granted: bool) -> None:
        if not granted and name not in self._rooms:
            return  # it was forgotten, this does not bring it back

        room = self._private_room(name)
        if (username in room.private_members) == granted:
            return

        if granted:
            room.private_members.add(username)

        else:
            room.private_members.discard(username)
            room.operators.discard(username)
            if username == self._users.username and not room.joined:
                del self._rooms[name]

        self._publish(RoomMembershipChanged(name, username, granted))

    def _set_operator(self, name: str, username: str, granted: bool) -> None:
        if not granted and name not in self._rooms:
            return  # it was forgotten, this does not bring it back

        room = self._private_room(name)
        if (username in room.operators) == granted:
            return

        if granted:
            room.operators.add(username)

        else:
            room.operators.discard(username)

        self._publish(RoomOperatorChanged(name, username, granted))

    def _now(self) -> datetime:
        return epoch_to_datetime(self._clock.time())


def _room_list(message: m.RoomList.Response) -> RoomList:
    public = dict(zip(message.rooms, message.rooms_user_count, strict=False))
    owned = dict(zip(message.rooms_private_owned, message.rooms_private_owned_user_count, strict=False))
    private = dict(zip(message.rooms_private, message.rooms_private_user_count, strict=False))
    counts = {**owned, **private}
    return RoomList(
        public,
        owned,
        private,
        {name: counts.get(name, 0) for name in message.rooms_private_operated},
    )
