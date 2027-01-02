"""Our place in the distributed network, which passes searches on

The server gives a search to a few users, the roots. Each of them passes it on
to its children, who do the same. We look for a parent to get the searches from
and have children of our own, as many as our upload speed allows. Without a
parent we are a root ourselves

Searches are only taken from the parent and from the server. A user whose
branch starts with us is never taken as parent: it is below us, and searches
would go round for ever

The first user that gives us a search becomes the parent, telling its place is
not enough. A parent that gives none for a while is left

The parent and the children stay when the session ends, they do not need the
server
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import enum
from typing import Protocol

from .._model.distributed import DistributedSnapshot
from .._model.errors import PeerError
from .._transport.connection import MessageConnection
from .._transport.connector import IncomingPeer, PeerConnection
from .._transport.errors import ConnectionLost, ConnectionOverloaded
from .._transport.router import Router
from .._transport.types import CloseReason, Endpoint, PeerKind
from .._util.clock import Clock, TimerHandle
from .._util.log import FieldLogger
from .._util.tasks import ScopeClosedError, TaskScope
from ..protocol import messages as m
from ..protocol.codec import peek_application_code
from ..protocol.distributed import SEARCH_APPLICATION_CODE
from ..protocol.errors import ProtocolError
from ..protocol.primitives import MessageDataclass
from .ask import ServerSender, send_if_connected
from .search.responder import IncomingSearch, SearchSource
from .session import SessionInfo

__all__ = ['Distributed', 'ParentParameters', 'Position']

logger = FieldLogger(__name__)

DEFAULT_MIN_SPEED: int = 1
"""Used until the server tells, in KiB per second"""
DEFAULT_SPEED_RATIO: int = 50
DEFAULT_MAX_CHILDREN: int = 5
"""Used until the server tells our upload speed"""
MAX_CHILDREN: int = 100
"""However fast we are"""
MAX_TRIES: int = 20
"""Users that are tried as a parent at the same time"""
CANDIDATE_TIMEOUT: float = 60
"""Seconds that a user has to tell its place and give a search, after connecting
to it. The server names it again when it is not too late
"""
PARENT_SEARCH_TIMEOUT: float = 60
"""Seconds without a search after which the parent is left"""
MAX_CONNECTIONS: int = 2
"""Connections that a child can have, the oldest is closed for a newer one. A
child that connects in two ways at once closes the one that it does not use:
some do so when we tell our place, others when they get a search. We do not
choose for it, it would lose us when we close the one that it uses
"""
MAX_LEVEL: int = 10_000
"""No branch is this long, whoever says so is not a parent"""
MAX_DEPTH: int = 2**32 - 1
MAX_SEARCH_SIZE: int = 16 * 1024
"""Bytes of a search that is passed on. The server can send more than a child
accepts, and a query of a user is nowhere near it
"""
APPLICATION_MESSAGE_CODE: int = int(m.DistributedSearchRequest.Request.MESSAGE_ID)
"""The only message that is known to be embedded in one of the server"""
PACKED_MESSAGE_CODE: int = int(m.DistributedServerSearchRequest.Request.MESSAGE_ID)
"""The message of the server, as older clients pass it on"""
CODE_OFFSET: int = 4
"""Where the code of a message is, after the length"""


class _Role(enum.Enum):
    CANDIDATE = 'candidate'
    """We connected to it, it did not give a search yet"""
    PARENT = 'parent'
    CHILD = 'child'
    GONE = 'gone'
    """The connection is being closed"""


@dataclass(slots=True, eq=False)
class _Peer:
    username: str
    connection: MessageConnection
    role: _Role
    level: int | None = None
    root: str | None = None
    depth: int | None = None
    """How deep it goes below a child, ``None`` when it did not say"""
    timer: TimerHandle | None = None
    frame: bytes = b''
    """The message that is being handled, as it was received"""


def _can_be_parent(peer: _Peer) -> bool:
    """Whether a search would make it our parent"""
    return peer.role is _Role.CANDIDATE and peer.level is not None and peer.root is not None


def _unpack(frame: bytes) -> bytes:
    """The distributed message, when it is packed in the one of the server"""
    if frame[CODE_OFFSET] != PACKED_MESSAGE_CODE:
        return frame

    return m.EmbeddedDistributedMessage.Response.deserialize(0, frame).to_distributed_message()


class DistributedConnector(Protocol):
    async def connect(self, username: str, kind: PeerKind, *, address: Endpoint | None = None) -> PeerConnection: ...


class Responder(Protocol):
    def handle(self, search: IncomingSearch) -> None: ...


@dataclass(frozen=True, slots=True)
class Position:
    """A place in the network

    :param root: the user that the branch starts with
    :param level: how far it is from the root
    """

    root: str
    level: int


@dataclass(slots=True)
class ParentParameters:
    """What the server told in this session, ``None`` when it did not"""

    min_speed: int | None = None
    speed_ratio: int | None = None
    min_in_cache: int | None = None
    inactivity_timeout: int | None = None
    alive_interval: int | None = None


class Distributed:
    """The parent, the children and the searches that go from one to the other

    :param responder: answers the searches, after they are passed on
    """

    def __init__(
        self,
        link: ServerSender,
        connector: DistributedConnector,
        responder: Responder,
        router: Router,
        scope: TaskScope,
        clock: Clock,
    ) -> None:
        self._link: ServerSender = link
        self._connector: DistributedConnector = connector
        self._responder: Responder = responder
        self._router: Router = router
        self._scope: TaskScope = scope
        self._clock: Clock = clock

        self.parameters: ParentParameters = ParentParameters()
        self._name: str | None = None
        """Our name in this session or the last one"""
        self._online: bool = False
        self._closing: bool = False
        self._peers: dict[MessageConnection, _Peer] = {}
        """Everybody that is being read from"""
        self._parent: _Peer | None = None
        self._children: dict[MessageConnection, _Peer] = {}
        self._tries: dict[str, asyncio.Task[None]] = {}
        """The connects to users that can be a parent"""
        self._max_children: int = DEFAULT_MAX_CHILDREN
        self._last_search: float = 0.0
        """When the last search of the parent or the server came"""
        self._told_server: Position | None = None
        self._told_looking: bool | None = None
        self._told_children: Position | None = None
        self._told_accepting: bool = True
        """Whether the server thinks that we accept more children, which it
        does until it is told
        """

    @property
    def parent(self) -> str | None:
        """The user that we get searches from, ``None`` while we look for one"""
        return None if self._parent is None else self._parent.username

    @property
    def children(self) -> tuple[str, ...]:
        """The users that we pass searches on to"""
        return tuple(dict.fromkeys(peer.username for peer in self._children.values()))

    @property
    def max_children(self) -> int:
        return self._max_children

    @property
    def position(self) -> Position | None:
        """Our own place, ``None`` before the first session"""
        parent = self._parent
        if parent is not None and parent.root is not None and parent.level is not None:
            return Position(parent.root, parent.level + 1)

        return None if self._name is None else Position(self._name, 0)

    def snapshot(self) -> DistributedSnapshot:
        """What an application sees, empty before the first session and from the
        moment that everything is closed
        """
        position = self.position
        if self._closing or position is None:
            return DistributedSnapshot()

        return DistributedSnapshot(self.parent, self.children, self._max_children, position.root, position.level)

    def __len__(self) -> int:
        """Connections and connects in progress, which is empty when idle"""
        return len(self._peers) + len(self._tries)

    def register_handlers(self, router: Router) -> None:
        owner = 'distributed'
        router.register(m.ParentMinSpeed.Response, self._on_min_speed, owner=owner)
        router.register(m.ParentSpeedRatio.Response, self._on_speed_ratio, owner=owner)
        router.register(m.MinParentsInCache.Response, self._on_min_in_cache, owner=owner)
        router.register(m.ParentInactivityTimeout.Response, self._on_inactivity_timeout, owner=owner)
        router.register(m.DistributedAliveInterval.Response, self._on_alive_interval, owner=owner)
        router.register(m.PotentialParents.Response, self._on_potential_parents, owner=owner)
        router.register(m.ResetDistributed.Response, self._on_reset, owner=owner)
        router.register(m.EmbeddedDistributedMessage.Response, self._on_embedded_message, owner=owner)
        router.register(m.DistributedBranchLevel.Request, self._on_branch_level, owner=owner)
        router.register(m.DistributedBranchRoot.Request, self._on_branch_root, owner=owner)
        router.register(m.DistributedChildDepth.Request, self._on_child_depth, owner=owner)
        router.register(m.DistributedSearchRequest.Request, self._on_search, owner=owner)
        router.register(m.DistributedServerSearchRequest.Request, self._on_packed_search, owner=owner)
        router.register(m.DistributedApplicationMessage.Request, self._on_application_message, owner=owner)

    # The session

    def session_started(self, info: SessionInfo) -> None:
        self._name = info.username
        self._online = True
        self._told_server = self._told_looking = None
        self._told_accepting = True
        self._tell_position()
        if not self._accepts_children():
            self._tell_accepting()

    def session_ended(self) -> None:
        self._online = False
        self.parameters = ParentParameters()
        self._stop_looking()

    async def close(self) -> None:
        """Stop looking for a parent and close every connection. One that comes
        in later is closed
        """
        self._closing = True
        tries = list(self._tries.values())
        self._stop_looking()
        if tries:
            await asyncio.wait(tries)

        connections = list(self._peers)
        for connection in connections:
            connection.abort()

        await asyncio.gather(*[connection.close() for connection in connections])

    # How many children

    def _on_min_speed(self, message: m.ParentMinSpeed.Response, connection: MessageConnection) -> None:
        self.parameters.min_speed = message.speed
        self._ask_speed()

    def _on_speed_ratio(self, message: m.ParentSpeedRatio.Response, connection: MessageConnection) -> None:
        self.parameters.speed_ratio = message.ratio
        self._ask_speed()

    def _on_min_in_cache(self, message: m.MinParentsInCache.Response, connection: MessageConnection) -> None:
        self.parameters.min_in_cache = message.amount

    def _on_inactivity_timeout(
        self, message: m.ParentInactivityTimeout.Response, connection: MessageConnection
    ) -> None:
        self.parameters.inactivity_timeout = message.timeout

    def _on_alive_interval(self, message: m.DistributedAliveInterval.Response, connection: MessageConnection) -> None:
        self.parameters.alive_interval = message.interval

    def _ask_speed(self) -> None:
        """The users get the answer and tell :meth:`speed_changed`"""
        known = self.parameters.min_speed is not None and self.parameters.speed_ratio is not None
        if known and self._name is not None:
            send_if_connected(self._link, m.GetUserStats.Request(self._name), what="upload speed request")

    def speed_changed(self, username: str, speed: int) -> None:
        """The server told the upload speed of a user, in bytes per second. Our
        own decides how many children we have. Those that are there stay when
        it is less
        """
        if not self._online or username != self._name:
            return

        min_speed, ratio = self.parameters.min_speed, self.parameters.speed_ratio
        slowest = (DEFAULT_MIN_SPEED if min_speed is None else min_speed) * 1024
        # What a child takes of our speed
        share = (ratio or DEFAULT_SPEED_RATIO) * 1024 / 10
        self._max_children = min(int(speed / share), MAX_CHILDREN) if speed >= slowest else 0
        logger.debug("upload speed is %d bytes/s, accepting up to %d distributed children", speed, self._max_children)
        self._tell_accepting()

    def _accepts_children(self) -> bool:
        return len(self.children) < self._max_children

    def _tell_accepting(self) -> None:
        """Tell the server whether we accept more children"""
        accepting = self._accepts_children()
        if send_if_connected(self._link, m.AcceptChildren.Request(accepting), what="accept children flag"):
            self._told_accepting = accepting

    # Looking for a parent

    def _on_potential_parents(self, message: m.PotentialParents.Response, connection: MessageConnection) -> None:
        if self._parent is not None or not self._online or self._closing:
            return

        names = ', '.join(entry.username for entry in message.entries[:MAX_TRIES])
        logger.debug("received %d potential distributed parents : %s", len(message.entries), names)
        candidates, children = self._candidates(), self.children
        for entry in message.entries:
            username = entry.username
            if username == self._name or username in children or username in candidates:
                continue

            if len(candidates) >= MAX_TRIES:
                return

            try:
                task = self._scope.spawn(
                    self._try(username, Endpoint(entry.ip, entry.port)), name=f'potential-parent-{username}'
                )

            except ScopeClosedError:
                return

            candidates.add(username)
            self._tries[username] = task
            # Also when it is cancelled before it began
            task.add_done_callback(lambda task, username=username: self._tried(username, task))

    def _candidates(self) -> set[str]:
        """The users that are being tried"""
        return {*self._tries, *(peer.username for peer in self._peers.values() if peer.role is _Role.CANDIDATE)}

    def _tried(self, username: str, task: asyncio.Task[None] | None) -> None:
        if self._tries.get(username) is task:
            del self._tries[username]

    async def _try(self, username: str, address: Endpoint) -> None:
        """Connect to a user and read what it sends, for as long as it is the
        parent or can be
        """
        try:
            connection = await self._connector.connect(username, PeerKind.DISTRIBUTED, address=address)

        except PeerError as exc:
            logger.debug("failed to connect to potential parent %s : %s", username, exc, extra={'username': username})
            return

        assert isinstance(connection, MessageConnection)
        self._tried(username, asyncio.current_task())
        if self._parent is not None or not self._online or self._closing:
            connection.abort()
            return

        peer = self._add(username, connection, _Role.CANDIDATE)
        peer.timer = self._clock.call_later(CANDIDATE_TIMEOUT, self._give_up, peer)
        await self._read(peer)

    def _give_up(self, peer: _Peer) -> None:
        """A user that can be a parent did not give a search in time"""
        logger.debug(
            "rejected distributed parent %s : no search after %d seconds",
            peer.username,
            CANDIDATE_TIMEOUT,
            extra={'username': peer.username},
        )
        self._drop(peer, CloseReason.TIMEOUT)

    def _stop_looking(self) -> None:
        for task in self._tries.values():
            task.cancel()

        # Not when they are over: the same users can be offered again before
        self._tries.clear()

        for peer in list(self._peers.values()):
            if peer.role is _Role.CANDIDATE:
                self._drop(peer)

    def _on_branch_level(self, message: m.DistributedBranchLevel.Request, connection: MessageConnection) -> None:
        peer = self._peers.get(connection)
        if peer is None or peer.role not in (_Role.CANDIDATE, _Role.PARENT):
            return

        peer.level = message.level
        if message.level == 0:
            # A root does not always say that it is
            peer.root = peer.username

        self._place_changed(peer)

    def _on_branch_root(self, message: m.DistributedBranchRoot.Request, connection: MessageConnection) -> None:
        peer = self._peers.get(connection)
        if peer is None or peer.role not in (_Role.CANDIDATE, _Role.PARENT):
            return

        peer.root = message.username
        self._place_changed(peer)

    def _place_changed(self, peer: _Peer) -> None:
        if peer.level is None or peer.root is None:
            return

        if peer.root == self._name or peer.level >= MAX_LEVEL:
            logger.debug(
                "rejected distributed parent %s (root=%s, level=%d)",
                peer.username,
                peer.root,
                peer.level,
                extra={'username': peer.username},
            )
            self._drop(peer)
            return

        if peer is self._parent:
            self._tell_position()

    def _adopt(self, peer: _Peer) -> None:
        """Make a candidate our parent"""
        logger.info(
            "distributed parent connected : %s (root=%s, level=%d)",
            peer.username,
            peer.root,
            peer.level,
            extra={'username': peer.username},
        )
        peer.role = _Role.PARENT
        self._cancel_timer(peer)
        self._parent = peer
        peer.timer = self._clock.call_later(PARENT_SEARCH_TIMEOUT, self._check_searches, peer)
        self._stop_looking()
        self._tell_position()

    def _check_searches(self, peer: _Peer) -> None:
        """Leave a parent that gives no searches, whatever else it sends"""
        remaining = self._last_search + PARENT_SEARCH_TIMEOUT - self._clock.monotonic()
        if remaining > 0:
            peer.timer = self._clock.call_later(remaining, self._check_searches, peer)
            return

        logger.debug(
            "distributed parent %s gave no search for %d seconds",
            peer.username,
            PARENT_SEARCH_TIMEOUT,
            extra={'username': peer.username},
        )
        self._drop(peer, CloseReason.TIMEOUT)

    # Our place

    def _tell_position(self) -> None:
        """Tell the server and the children what they do not know yet

        The level and the root of the parent come one after the other. Only
        what changed is told: with the new level, the root that is known here
        can be one that is gone
        """
        position = self.position
        if position is None or self._closing:
            return

        looking = self._parent is None
        if self._online:
            known = self._told_server
            news: list[MessageDataclass] = []
            if known is None or known.level != position.level:
                news.append(m.BranchLevel.Request(position.level))

            if known is None or known.root != position.root:
                news.append(m.BranchRoot.Request(position.root))

            if self._told_looking is not looking:
                news.append(m.ToggleParentSearch.Request(looking))

            if send_if_connected(self._link, *news, what="branch position"):
                self._told_server, self._told_looking = position, looking

        known, self._told_children = self._told_children, position
        if known != position:
            logger.info("distributed branch position changed : root=%s, level=%d", position.root, position.level)

        updates: list[MessageDataclass] = []
        if known is None or known.level != position.level:
            updates.append(m.DistributedBranchLevel.Request(position.level))

        if known is None or known.root != position.root:
            updates.append(m.DistributedBranchRoot.Request(position.root))

        if updates:
            self._send_to_children(*updates)

    def _on_reset(self, message: m.ResetDistributed.Response, connection: MessageConnection) -> None:
        logger.info("distributed network reset requested by the server")
        self._stop_looking()
        # All children at once and the parent before the depth is told: it is
        # not for the parent that is left, and not told for each child
        depth, children = self._depth(), list(self._children.values())
        self._children.clear()
        for peer in children:
            self._drop(peer)

        if self._parent is not None:
            self._drop(self._parent)

        if depth:
            self._tell_depth()

    # The children

    def accept(self, incoming: IncomingPeer) -> None:
        """Take over a connection that a peer made, the acceptor of ``D``"""
        connection, username = incoming.connection, incoming.username
        if not isinstance(connection, MessageConnection):
            raise ValueError("a distributed connection carries messages")

        position = self.position
        if self._closing or not self._online or position is None:
            connection.abort()
            return

        if username in (self._name, self.parent) or username in self._candidates():
            logger.debug(
                "rejected distributed child %s : current or potential parent", username, extra={'username': username}
            )
            connection.abort()
            return

        others = [peer for peer in self._children.values() if peer.username == username]
        children = self.children
        if not others and len(children) >= self._max_children:
            logger.debug(
                "rejected distributed child %s : limit reached (%d connected)",
                username,
                len(children),
                extra={'username': username},
            )
            connection.abort()
            return

        peer = self._add(username, connection, _Role.CHILD)
        try:
            self._scope.spawn(self._read(peer), name=f'child-reader-{username}')

        except ScopeClosedError:
            self._drop(peer)
            del self._peers[connection]
            return

        self._children[connection] = peer
        if others:
            # It only tells its depth again when that changes
            peer.depth = others[-1].depth

        else:
            logger.info(
                "distributed child connected : %s (%d/%d)",
                username,
                len(children) + 1,
                self._max_children,
                extra={'username': username},
            )

        self._told_children = position
        # Also the root when that is us: some clients do not derive it from the
        # level and tell the server that they have none
        self._send(
            peer, m.DistributedBranchLevel.Request(position.level), m.DistributedBranchRoot.Request(position.root)
        )
        if len(others) >= MAX_CONNECTIONS:
            self._drop(others[0])

        self._children_changed()

    def _children_changed(self) -> None:
        """A child came or went: tell the server when that changes whether we
        accept more children
        """
        if self._online and not self._closing and self._accepts_children() is not self._told_accepting:
            self._tell_accepting()

    def _on_child_depth(self, message: m.DistributedChildDepth.Request, connection: MessageConnection) -> None:
        peer = self._peers.get(connection)
        if peer is None or peer.role is not _Role.CHILD:
            return

        for child in self._children.values():
            if child.username == peer.username:
                child.depth = message.depth

        self._tell_depth()

    def _depth(self) -> int:
        """How deep it goes below us, 0 when no child said anything"""
        depths = [peer.depth + 1 for peer in self._children.values() if peer.depth is not None]
        return min(max(depths, default=0), MAX_DEPTH)

    def _tell_depth(self) -> None:
        """Tell who is above us how deep it goes, only older clients use it"""
        if self._closing:
            return

        depth = self._depth()
        if self._parent is not None:
            self._send(self._parent, m.DistributedChildDepth.Request(depth))

        elif self._online:
            send_if_connected(self._link, m.ChildDepth.Request(depth), what="branch depth")

    # The searches

    def _on_embedded_message(
        self, message: m.EmbeddedDistributedMessage.Response, connection: MessageConnection
    ) -> None:
        """The children get everything, also what we do not know"""
        if not message.distrib_message:
            logger.debug("ignored embedded message without contents")
            return

        frame = message.to_distributed_message()
        self._pass_on(frame)

        code = frame[CODE_OFFSET]
        if code != APPLICATION_MESSAGE_CODE:
            logger.debug("ignored embedded message with unsupported code %d", code)
            return

        try:
            application_code = peek_application_code(frame)
            if application_code != SEARCH_APPLICATION_CODE:
                logger.debug("ignored embedded message with unsupported application code %d", application_code)
                return

            search = m.DistributedSearchRequest.Request.deserialize(0, frame)

        except ProtocolError as exc:
            logger.debug("failed to decode embedded search : %s", exc)
            return

        self._last_search = self._clock.monotonic()
        self._answer(search, SearchSource.SERVER)

    def _on_packed_search(
        self, message: m.DistributedServerSearchRequest.Request, connection: MessageConnection
    ) -> None:
        """Older clients pass on the whole message of the server"""
        if message.distributed_code != APPLICATION_MESSAGE_CODE:
            logger.debug("ignored embedded message with unsupported code %d", message.distributed_code)
            return

        parent = self._searching_parent(connection)
        if parent is None:
            return

        self._pass_on(_unpack(parent.frame))
        self._answer(message, SearchSource.DISTRIBUTED)

    def _on_search(self, message: m.DistributedSearchRequest.Request, connection: MessageConnection) -> None:
        parent = self._searching_parent(connection)
        if parent is not None:
            self._pass_on(parent.frame)
            self._answer(message, SearchSource.DISTRIBUTED)

    def _on_application_message(
        self, message: m.DistributedApplicationMessage.Request, connection: MessageConnection
    ) -> None:
        """Something else than a search is for the children. It does not make a
        parent, and does not show that the parent still gives searches

        Without a parent it is taken from the users whose search we would take
        """
        peer = self._peers.get(connection)
        if peer is None:
            return

        if peer is self._parent or (self._parent is None and _can_be_parent(peer)):
            self._pass_on(_unpack(peer.frame))

    def _searching_parent(self, connection: MessageConnection) -> _Peer | None:
        """The parent, when a search came over its connection

        The first candidate that gives a search becomes the parent: one that
        only tells its place can be without searches itself. Its place has to
        be known, otherwise we wait for its next search
        """
        peer = self._peers.get(connection)
        if peer is None:
            return None

        if _can_be_parent(peer):
            self._adopt(peer)

        if peer is not self._parent:
            return None

        self._last_search = self._clock.monotonic()
        return peer

    def _pass_on(self, frame: bytes) -> None:
        """Give a message to the children as it was received. The text in it is
        not always UTF-8, so it can be different after decoding and encoding it
        """
        if not self._children:
            return

        if len(frame) > MAX_SEARCH_SIZE:
            logger.debug("distributed message not forwarded : too large (%d bytes)", len(frame))
            return

        self._send_to_children(frame)

    def _answer(
        self,
        message: m.DistributedSearchRequest.Request | m.DistributedServerSearchRequest.Request,
        source: SearchSource,
    ) -> None:
        # After the children, what we do ourselves does not hold them up
        self._responder.handle(IncomingSearch(message.username, message.ticket, message.query, source))

    # The connections

    def _newest_connections(self) -> dict[str, _Peer]:
        """The newest connection of each child, by username"""
        return {peer.username: peer for peer in self._children.values()}

    def _send_to_children(self, *messages: MessageDataclass | bytes) -> None:
        """Only over the newest connection of each child. It would get a search
        twice, and version 1.7.6 can close both when it gets our place on both
        """
        for peer in self._newest_connections().values():
            self._send(peer, *messages)

    def _send(self, peer: _Peer, *messages: MessageDataclass | bytes) -> None:
        """Send without waiting. Who does not read is dropped, and finds
        another parent
        """
        try:
            peer.connection.send_nowait(*messages)

        except ConnectionOverloaded:
            logger.debug("%s send buffer full, closing", peer.connection)
            self._drop(peer, CloseReason.OVERLOADED)

        except ConnectionLost:
            # Its reader finds out as well
            pass

    def _add(self, username: str, connection: MessageConnection, role: _Role) -> _Peer:
        peer = self._peers[connection] = _Peer(username, connection, role)
        return peer

    async def _read(self, peer: _Peer) -> None:
        connection = peer.connection
        try:
            async for message, frame in connection.frames():
                peer.frame = frame
                await self._router.dispatch(message, connection)

        except ConnectionLost as exc:
            logger.debug("%s %s", connection, exc)

        finally:
            # Whatever ended it, also a failure of ours: another parent is
            # looked for before the connection is closed
            self._drop(peer)
            try:
                await connection.close()

            finally:
                del self._peers[connection]

    def _drop(self, peer: _Peer, reason: CloseReason = CloseReason.REQUESTED) -> None:
        """A user is not our parent or child any more. The reader ends when the
        connection is closed
        """
        role, peer.role = peer.role, _Role.GONE
        self._cancel_timer(peer)
        peer.connection.abort(reason)
        if role is _Role.CHILD:
            depth = self._depth()
            was_newest = self._newest_connections().get(peer.username) is peer
            self._children.pop(peer.connection, None)
            children = self.children
            other = self._newest_connections().get(peer.username)
            position = self._told_children
            if was_newest and other is not None and position is not None:
                # Our place can have changed since it was told there
                self._send(
                    other,
                    m.DistributedBranchLevel.Request(position.level),
                    m.DistributedBranchRoot.Request(position.root),
                )

            if peer.username not in children:
                logger.info(
                    "distributed child disconnected : %s (%d/%d)",
                    peer.username,
                    len(children),
                    self._max_children,
                    extra={'username': peer.username},
                )

            self._children_changed()
            if self._depth() != depth:
                self._tell_depth()

        if self._parent is peer:
            logger.info("distributed parent disconnected : %s", peer.username, extra={'username': peer.username})
            self._parent = None
            self._tell_position()

    @staticmethod
    def _cancel_timer(peer: _Peer) -> None:
        timer, peer.timer = peer.timer, None
        if timer is not None:
            timer.cancel()
