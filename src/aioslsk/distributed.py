import asyncio
from collections import deque
from dataclasses import dataclass
from functools import partial
import logging
import time
from typing import Optional

from .base_manager import BaseManager
from .constants import (
    DEFAULT_PARENT_MIN_SPEED,
    DEFAULT_PARENT_SPEED_RATIO,
    PARENT_SEARCH_CHECK_INTERVAL,
    PARENT_SEARCH_TIMEOUT,
    POTENTIAL_PARENTS_CACHE_SIZE,
)
from .events import (
    on_message,
    build_message_map,
    ConnectionStateChangedEvent,
    EventBus,
    PeerInitializedEvent,
    MessageReceivedEvent,
    SessionDestroyedEvent,
    SessionInitializedEvent,
)
from .exceptions import InvalidSessionError
from .protocol.messages import (
    AcceptChildren,
    BranchLevel,
    BranchRoot,
    ChildDepth,
    DistributedAliveInterval,
    DistributedApplicationMessage,
    DistributedBranchLevel,
    DistributedBranchRoot,
    DistributedChildDepth,
    DistributedMessage,
    DistributedSearchRequest,
    DistributedServerSearchRequest,
    EmbeddedDistributedMessage,
    GetUserStats,
    MessageDataclass,
    MinParentsInCache,
    ParentInactivityTimeout,
    ParentMinSpeed,
    ParentSpeedRatio,
    PotentialParents,
    ResetDistributed,
    SerializedDistributedMessage,
    ToggleParentSearch,
)
from .network.connection import (
    CloseReason,
    ConnectionState,
    PeerConnection,
    PeerConnectionType,
    ServerConnection,
)
from .network.network import Network
from .session import Session
from .settings import Settings
from .tasks import BackgroundTask
from .utils import task_counter, ticket_generator


logger = logging.getLogger(__name__)


@dataclass(slots=True)
class DistributedPeer:
    """Represents a distributed peer and its values in the distributed network"""

    username: str
    connection: PeerConnection
    """Distributed connection (type=D) associated with the peer"""
    branch_level: Optional[int] = None
    branch_root: Optional[str] = None
    child_depth: Optional[int] = None

    @property
    def has_branch_values(self) -> bool:
        """Whether the peer advertised both its branch level and branch root"""
        # Explicit None checks because we can get 0 as branch level
        return self.branch_level is not None and self.branch_root is not None


class DistributedNetwork(BaseManager):
    """Class responsible for handling the distributed network"""

    def __init__(
        self,
        settings: Settings,
        event_bus: EventBus,
        network: Network,
    ):

        self._settings: Settings = settings
        self._event_bus: EventBus = event_bus
        self._network: Network = network

        self._ticket_generator = ticket_generator()
        self._session: Optional[Session] = None

        self.parent: Optional[DistributedPeer] = None
        """Distributed parent. This variable is `None` if we are looking for a
        parent
        """
        self.children: list[DistributedPeer] = []
        """Distributed children. A child with two connections is only listed once,
        with its newest connection
        """
        self._older_child_connections: dict[str, DistributedPeer] = {}
        """Older connection of the children that have two connections, by username"""
        self.potential_parents: deque[str] = deque(maxlen=POTENTIAL_PARENTS_CACHE_SIZE)
        self.distributed_peers: list[DistributedPeer] = []

        # State parameters sent by the server
        self.parent_min_speed: Optional[int] = None
        self.parent_speed_ratio: Optional[int] = None
        self.min_parents_in_cache: Optional[int] = None
        self.parent_inactivity_timeout: Optional[int] = None
        self.distributed_alive_interval: Optional[int] = None
        self._max_children: int = 5
        self._accept_children: bool = True
        """Whether we have room for more children, as last advertised to the server"""

        self._MESSAGE_MAP = build_message_map(self)

        self.register_listeners()

        self._potential_parent_tasks: dict[asyncio.Task, str] = {}
        """Pending connections to potential parents and their usernames"""
        self._advertised_branch_values: Optional[tuple[str, int]] = None
        """Branch root and level that were last sent to the server"""
        self._last_search_time: float = 0.0
        """Time of the last search request from the parent or the server"""
        self._parent_timeout_task: BackgroundTask = BackgroundTask(
            interval=PARENT_SEARCH_CHECK_INTERVAL,
            task_coro=self._parent_timeout_job,
            preempt_wait=True,
            name='distributed-parent-timeout-task',
        )

    async def start(self):
        self._parent_timeout_task.start()

    def register_listeners(self):
        self._event_bus.register(PeerInitializedEvent, self._on_peer_connection_initialized)
        self._event_bus.register(ConnectionStateChangedEvent, self._on_state_changed)
        self._event_bus.register(MessageReceivedEvent, self._on_message_received)
        self._event_bus.register(SessionInitializedEvent, self._on_session_initialized)
        self._event_bus.register(SessionDestroyedEvent, self._on_session_destroyed)

    def _get_advertised_branch_values(self) -> tuple[str, int]:
        """Returns the advertised branch values. These values are to be sent to
        the children and the server to let them know where we are in the
        distributed tree.

        If no parent:
            * level = 0
            * root = our own username

        If we are the root:
            * level = 0
            * root = our own username

        If we have a parent:
            * level = level parent advertised + 1
            * root = whatever our parent sent us initially
        """
        if self._session is None:
            raise InvalidSessionError("user is not logged in")

        username = self._session.user.name
        if self.parent:
            # We are the branch root
            if self.parent.branch_root == username:
                return username, 0
            else:
                return self.parent.branch_root, self.parent.branch_level + 1  # type: ignore

        return username, 0

    def get_distributed_peer(
        self,
        connection: PeerConnection | ServerConnection,
    ) -> Optional[DistributedPeer]:
        """Get the distributed peer object related to the given connection.

        This method will return `None` if the connection was not properly
        initialized (no username set on the connection) or if there is no peer
        object associated with the connection
        """
        # The server can send distributed messages as well
        if isinstance(connection, ServerConnection) or connection.username is None:
            return None

        for peer in self.distributed_peers:
            if peer.username == connection.username and peer.connection == connection:
                return peer

        return None

    async def reset(self):
        """Disconnects all parent and child connections"""
        await self._disconnect_children()
        await self._disconnect_parent()

    def _reset_server_values(self):
        self.parent_min_speed = None
        self.parent_speed_ratio = None
        self.distributed_alive_interval = None
        self.min_parents_in_cache = None
        self.parent_inactivity_timeout = None

    async def _set_parent(self, peer: DistributedPeer):
        """Sets the given peer to be our parent. This can be a newer connection
        of the current parent, the previous connection will be disconnected

        :param peer: Peer that should become our parent
        """
        logger.info("set parent : %s", peer)
        previous_parent = self.parent
        self.parent = peer

        await asyncio.gather(*self._cancel_potential_parent_tasks(), return_exceptions=True)

        # Disconnect all distributed connections except for the children and the
        # new parent. Newer connections from the parent are kept as well, the
        # parent could be about to replace its connection. It does not use the
        # older ones anymore
        newer_peers = self.distributed_peers[self.distributed_peers.index(peer) :]
        connections_to_keep = [
            dpeer.connection
            for dpeer in self.distributed_peers
            if self._is_child_connection(dpeer)
            or (dpeer.username == peer.username and dpeer in newer_peers and dpeer != previous_parent)
        ]

        disconnect_tasks = [
            connection.disconnect(reason=CloseReason.REQUESTED)
            for connection in self._network.peer_connections
            if connection.connection_type == PeerConnectionType.DISTRIBUTED and connection not in connections_to_keep
        ]
        await asyncio.gather(*disconnect_tasks, return_exceptions=True)

        await self._notify_server_of_parent()
        await self._notify_children_of_branch_values()

    async def _check_if_new_parent(self, peer: DistributedPeer):
        """Called when a peer sends a search request while we don't have a
        parent. The first potential parent that sends a search request becomes
        our parent, peers that only send their branch values could be unable to
        provide us with search requests

        The search request is not enough if we don't know the branch values yet
        because we need to pass them on to the server and our children
        """
        if not self._is_potential_parent(peer):
            logger.debug("not setting parent, peer is a child or its branch values are not known yet : %s", peer)
            return

        self._last_search_time = time.monotonic()
        await self._set_parent(peer)

    def _is_potential_parent(self, peer: DistributedPeer) -> bool:
        """Whether the peer could become our parent if we don't have one"""
        return not self._is_child_connection(peer) and peer.has_branch_values

    async def _on_branch_values_received(self, peer: DistributedPeer):
        """Called after BranchRoot or BranchLevel is received. Until we have a
        parent the values are only stored, afterwards other peers that send them
        are disconnected

        When both the direct and indirect connection to the parent succeed the
        parent can continue on the last connection and close the first one
        """
        if peer == self.parent:
            await self._notify_of_changed_branch_values()
            return

        if not self.parent or not peer.has_branch_values:
            return

        if peer.username == self.parent.username:
            await self._set_parent(peer)
        else:
            await peer.connection.disconnect(reason=CloseReason.REQUESTED)

    async def _disconnect_children(self):
        await asyncio.gather(
            *[self._disconnect_child(child) for child in self._get_child_connections()], return_exceptions=True
        )

    async def _disconnect_child(self, peer: DistributedPeer):
        await peer.connection.disconnect(CloseReason.REQUESTED)

    async def _disconnect_parent(self):
        if self.parent:
            await self.parent.connection.disconnect(CloseReason.REQUESTED)

    async def _parent_timeout_job(self):
        """Disconnects the parent if it stopped sending search requests. It could
        have lost its own parent, other messages do not keep it as our parent
        """
        if self.parent and time.monotonic() - self._last_search_time > PARENT_SEARCH_TIMEOUT:
            logger.info("no search requests received, disconnecting parent : %s", self.parent)
            await self.parent.connection.disconnect(CloseReason.TIMEOUT)

    async def _unset_parent(self):
        logger.info("unset parent : %s", self.parent)

        self.parent = None

        if not self._session:
            logger.warning("not advertising branch levels : session is destroyed")
            return

        # The children stay connected
        await self._notify_server_of_parent()
        await self._notify_children_of_branch_values()

    async def _notify_server_of_parent(self):
        """Notifies the server of our parent or if we don't have any, notify the
        server that we are looking for one
        """
        if not self._session:
            logger.debug("skipping notifying server of parent, not connected to server")
            return

        root, level = self._get_advertised_branch_values()
        self._advertised_branch_values = (root, level)
        logger.info("notifying server of our parent : level=%d root=%s", level, root)

        search_for_parent = False if self.parent else True

        if not self._settings.debug.search_for_parent:
            search_for_parent = False

        await self._network.send_server_messages(
            *[BranchLevel.Request(level), BranchRoot.Request(root), ToggleParentSearch.Request(search_for_parent)]
        )

    async def _notify_children_of_branch_values(self):
        if not self._session:
            logger.debug("skipping notifying children of parent, not connected to server")
            return

        root, level = self._get_advertised_branch_values()
        await self.send_messages_to_children(DistributedBranchLevel.Request(level), DistributedBranchRoot.Request(root))

    async def _notify_of_changed_branch_values(self):
        """Notifies the server and children after our parent advertised new
        values. Nothing is sent if this didn't change our own values
        """
        if not self._session:
            logger.debug("skipping notifying of branch values, not connected to server")
            return

        root, level = self._get_advertised_branch_values()
        previous_root, previous_level = self._advertised_branch_values or (None, None)
        self._advertised_branch_values = (root, level)

        messages: list[MessageDataclass] = []
        if level != previous_level:
            messages.append(BranchLevel.Request(level))

        if root != previous_root:
            messages.append(BranchRoot.Request(root))

        if messages:
            logger.info("parent advertised new branch values : level=%d root=%s", level, root)
            await self._network.send_server_messages(*messages)
            await self._notify_children_of_branch_values()

    def _get_advertised_child_depth(self) -> int:
        """Returns the depth of the tree below us: one more than the highest depth
        advertised by our children or 0 if none of them advertised a depth
        """
        return max((child.child_depth + 1 for child in self.children if child.child_depth is not None), default=0)

    async def _advertise_child_depth(self):
        """Advertises the child depth to our parent or to the server if we don't
        have a parent. Not essential but might be needed for backward
        compatibility
        """
        depth = self._get_advertised_child_depth()

        if self.parent and self.parent.connection:
            await self.parent.connection.send_message(DistributedChildDepth.Request(depth))

        elif self._session:
            await self._network.send_server_messages(ChildDepth.Request(depth))

        else:
            logger.debug("not advertising child depth : session is destroyed")

    def _get_child_connections(self) -> list[DistributedPeer]:
        """Returns all connections of the children, including the older ones"""
        return [*self._older_child_connections.values(), *self.children]

    def _is_child_connection(self, peer: DistributedPeer) -> bool:
        return peer in self._get_child_connections()

    def _has_room_for_children(self) -> bool:
        return len(self.children) < self._max_children

    async def _advertise_accept_children(self):
        """Advertises to the server whether we have room for more children"""
        self._accept_children = self._has_room_for_children()

        if not self._session:
            logger.debug("not advertising accept children : session is destroyed")
            return

        await self._network.send_server_messages(AcceptChildren.Request(self._accept_children))

    async def _check_if_new_child(self, peer: DistributedPeer):
        """Potentially adds a distributed connection to our list of children. If
        the peer is already our child then the new connection is kept next to the
        previous one
        """
        for child in self.children:
            if child.username == peer.username:
                await self._add_child_connection(child, peer)
                return

        if peer.username in self.potential_parents:
            return

        if not self._has_room_for_children():
            logger.debug(
                "maximum amount of children reached (%d / %d), rejecting peer as child : %s",
                len(self.children),
                self._max_children,
                peer,
            )
            await peer.connection.disconnect(CloseReason.REQUESTED)
            return

        await self._add_child(peer)

    async def _add_child(self, peer: DistributedPeer):
        if not peer.connection:
            return

        self.children.append(peer)
        await self._send_branch_values(peer)

        logger.debug(
            "added distributed connection as child (%d / %d children) : %s",
            len(self.children),
            self._max_children,
            peer,
        )

        if self._has_room_for_children() != self._accept_children:
            await self._advertise_accept_children()

    async def _add_child_connection(self, child: DistributedPeer, peer: DistributedPeer):
        """Adds another connection of a child. This happens when both the direct
        and indirect connection of the child succeed

        The child closes the connection it does not use, which one differs
        between clients. We can't choose for it: Nicotine+ rejects the new
        connection while it still has the previous one, closing the previous
        connection as well would make it lose its parent

        :param child: current child, its connection is kept
        :param peer: new connection of the same child
        """
        logger.debug("adding another connection of child : %s", peer)
        # The child only sends its depth again when it changes
        peer.child_depth = child.child_depth
        oldest = self._older_child_connections.get(child.username)
        self._older_child_connections[child.username] = child
        self.children[self.children.index(child)] = peer

        # Only two connections are expected, the child could have lost the oldest
        # without us knowing
        if oldest:
            await self._disconnect_child(oldest)

        await self._send_branch_values(peer)

    def _continue_on_older_connection(self, peer: DistributedPeer, older_peer: DistributedPeer):
        """Called when a child closed the newest of its two connections"""
        logger.debug("child continues on its older connection : %s", older_peer)
        self.children[self.children.index(peer)] = older_peer

        # New values were only sent on the connection that is now closed
        if self._session:
            root, level = self._get_advertised_branch_values()
            older_peer.connection.queue_messages(
                DistributedBranchLevel.Request(level), DistributedBranchRoot.Request(root)
            )

    async def _send_branch_values(self, peer: DistributedPeer):
        """Lets a child know where we are in the distributed tree"""
        root, level = self._get_advertised_branch_values()

        # Always send the branch root, even if we are the root ourselves.
        # SoulSeekQt does not derive it from the branch level and would report an
        # empty branch root to the server
        await peer.connection.send_message(DistributedBranchLevel.Request(level))
        await peer.connection.send_message(DistributedBranchRoot.Request(root))

    def _remove_child(self, peer: DistributedPeer):
        logger.info("removing child : %r", peer)
        self.children.remove(peer)

        logger.debug(
            "removed distributed connection as child (%d / %d children) : %s",
            len(self.children),
            self._max_children,
            peer,
        )

    def _potential_parent_task_callback(
        self,
        username: str,
        task: asyncio.Task,
    ):
        """Callback for potential parent handling task. This callback simply
        logs the results and removes the task from the list
        """
        try:
            task.result()

        except asyncio.CancelledError:
            logger.debug("request for potential parent cancelled (username=%s)", username)
        except Exception as exc:
            logger.warning("request for potential parent failed : %r (username=%s)", exc, username)
        else:
            logger.info("request for potential parent successful (username=%s)", username)
        finally:
            del self._potential_parent_tasks[task]

    # Server messages

    @on_message(ParentMinSpeed.Response)
    async def _on_parent_min_speed(
        self,
        message: ParentMinSpeed.Response,
        connection: ServerConnection,
    ):

        self.parent_min_speed = message.speed
        await self._request_user_stats()

    @on_message(ParentSpeedRatio.Response)
    async def _on_parent_speed_ratio(
        self,
        message: ParentSpeedRatio.Response,
        connection: ServerConnection,
    ):

        self.parent_speed_ratio = message.ratio
        await self._request_user_stats()

    @on_message(MinParentsInCache.Response)
    async def _on_min_parents_in_cache(
        self,
        message: MinParentsInCache.Response,
        connection: ServerConnection,
    ):

        self.min_parents_in_cache = message.amount

    @on_message(DistributedAliveInterval.Response)
    async def _on_ditributed_alive_interval(
        self,
        message: DistributedAliveInterval.Response,
        connection: ServerConnection,
    ):

        self.distributed_alive_interval = message.interval

    @on_message(ParentInactivityTimeout.Response)
    async def _on_parent_inactivity_timeout(
        self,
        message: ParentInactivityTimeout.Response,
        connection: ServerConnection,
    ):

        self.parent_inactivity_timeout = message.timeout

    @on_message(PotentialParents.Response)
    async def _on_potential_parents(
        self,
        message: PotentialParents.Response,
        connection: ServerConnection,
    ):

        if not self._settings.debug.search_for_parent:
            logger.debug("ignoring PotentialParents message : searching for parent is disabled")
            return

        if self.parent:
            logger.debug("ignoring PotentialParents message : already have a parent")
            return

        # The server keeps sending potential parents until one of them has sent a
        # search request
        connected_users = {peer.username for peer in self.distributed_peers}
        connected_users.update(self._potential_parent_tasks.values())

        for entry in message.entries:
            if entry.username in connected_users:
                continue

            connected_users.add(entry.username)
            self.potential_parents.append(entry.username)
            task = asyncio.create_task(
                self._network.create_peer_connection(
                    entry.username, PeerConnectionType.DISTRIBUTED, ip=entry.ip, port=entry.port
                ),
                name=f'potential-parent-{task_counter()}',
            )
            task.add_done_callback(partial(self._potential_parent_task_callback, entry.username))
            self._potential_parent_tasks[task] = entry.username

    @on_message(EmbeddedDistributedMessage.Response)
    async def _on_embedded_distributed_message(
        self,
        message: EmbeddedDistributedMessage.Response,
        connection: ServerConnection,
    ):
        """Passes on the message to the children as-is, including the messages
        we don't know and the searches we made ourselves. Afterwards the message
        is emitted as if it was received by itself
        """
        if not message.distrib_message:
            logger.warning("ignoring empty embedded distributed message")
            return

        distributed_data = message.to_distributed_message()
        await self.send_messages_to_children(distributed_data)

        try:
            distributed_message = DistributedMessage.deserialize_request(distributed_data)

        except Exception as exc:
            logger.warning("failed to deserialize embedded distributed message : %r", exc)
            return

        logger.debug(
            "embedded distributed message : %s",
            distributed_message,
            extra={'message_type': distributed_message.__class__},
        )
        await self._event_bus.emit(MessageReceivedEvent(distributed_message, connection))

    @on_message(ResetDistributed.Response)
    async def _on_reset_distributed(
        self,
        message: ResetDistributed.Response,
        connection: ServerConnection,
    ):

        await self.reset()

    # Distributed messages

    @on_message(DistributedBranchLevel.Request)
    async def _on_distributed_branch_level(
        self,
        message: DistributedBranchLevel.Request,
        connection: PeerConnection,
    ):

        logger.info("branch level %r : %r", message.level, connection)

        peer = self.get_distributed_peer(connection)
        if not peer:
            logger.warning("distributed peer object not found for connection: %s : %s", connection, message)
            return

        peer.branch_level = message.level

        # Branch root is not always sent in case the peer advertises branch
        # level 0 because he himself is the root
        if message.level == 0:
            peer.branch_root = peer.username

        await self._on_branch_values_received(peer)

    @on_message(DistributedBranchRoot.Request)
    async def _on_distributed_branch_root(
        self,
        message: DistributedBranchRoot.Request,
        connection: PeerConnection,
    ):

        logger.info(f"branch root {message.username!r}: {connection!r}")

        peer = self.get_distributed_peer(connection)
        if not peer:
            logger.warning("distributed peer object not found for connection: %s : %s", connection, message)
            return

        # When we receive branch level 0 we automatically assume the root is the
        # peer who sent the sender
        # Don't do anything if the branch root is what we expected it to be
        if peer.branch_root == message.username:
            return

        peer.branch_root = message.username
        await self._on_branch_values_received(peer)

    @on_message(DistributedChildDepth.Request)
    async def _on_distributed_child_depth(
        self,
        message: DistributedChildDepth.Request,
        connection: PeerConnection,
    ):

        peer = self.get_distributed_peer(connection)
        if not peer:
            logger.warning("distributed peer object not found for connection: %s : %s", connection, message)
            return

        if not self._is_child_connection(peer):
            return

        for child in self._get_child_connections():
            if child.username == peer.username:
                child.child_depth = message.depth

        await self._advertise_child_depth()

    @on_message(GetUserStats.Response)
    async def _on_get_user_stats(
        self,
        message: GetUserStats.Response,
        connection: ServerConnection,
    ):

        if self._session and message.username == self._session.user.name:
            speed = message.user_stats.avg_speed

            if self.parent_min_speed is None:
                logger.debug("using default parent_min_speed: %d", DEFAULT_PARENT_MIN_SPEED)
                parent_min_speed = DEFAULT_PARENT_MIN_SPEED
            else:
                parent_min_speed = self.parent_min_speed

            if self.parent_speed_ratio is None:
                logger.debug("using default parent_speed_ratio: %d", DEFAULT_PARENT_SPEED_RATIO)
                parent_speed_ratio = DEFAULT_PARENT_SPEED_RATIO
            else:
                parent_speed_ratio = self.parent_speed_ratio

            if speed < parent_min_speed * 1024:
                self._max_children = 0

            else:
                self._max_children = self._calculate_max_children(speed, parent_speed_ratio)

            logger.debug(
                "adjusting distributed child values: children=%d, max_children=%d",
                len(self.children),
                self._max_children,
            )
            await self._advertise_accept_children()

    def _has_parent_speed_values(self) -> bool:
        """Returns ``True`` if :class:`.ParentMinSpeed` and
        :class:`.ParentSpeedRatio` have been received from the server
        """
        return self.parent_min_speed is not None and self.parent_speed_ratio is not None

    async def _request_user_stats(self):
        """Requests the user stats for the currently logged on user a valid
        session is available and parent speed values have been received
        """
        if self._session is None:
            return

        if self._has_parent_speed_values():
            await self._network.send_server_messages(GetUserStats.Request(self._session.user.name))

    def _calculate_max_children(
        self,
        upload_speed: int,
        parent_speed_ratio: int,
    ) -> int:
        """Calculates the maximum number of children based on the given upload
        speed
        """
        divider = (parent_speed_ratio / 10) * 1024
        return int(upload_speed / divider)

    async def _on_peer_connection_initialized(
        self,
        event: PeerInitializedEvent,
    ):

        if event.connection.connection_type == PeerConnectionType.DISTRIBUTED:
            peer = DistributedPeer(event.connection.username, event.connection)  # type: ignore
            self.distributed_peers.append(peer)

            # Only check if the peer is a potential child if the connection
            # was not requested by us
            if not event.requested:
                await self._check_if_new_child(peer)

            elif self.parent and peer.username != self.parent.username:
                logger.debug("already have a parent, disconnecting potential parent : %s", peer)
                await peer.connection.disconnect(reason=CloseReason.REQUESTED)

    async def _on_message_received(self, event: MessageReceivedEvent):
        message = event.message
        if message.__class__ in self._MESSAGE_MAP:
            await self._MESSAGE_MAP[message.__class__](message, event.connection)

        elif isinstance(message, (DistributedSearchRequest.Request, DistributedServerSearchRequest.Request)):
            await self._on_search_request(message, event.connection, event.raw_message)  # type: ignore

        elif isinstance(message, DistributedApplicationMessage.Request):
            await self._on_application_message(message, event.connection, event.raw_message)  # type: ignore

    async def _on_search_request(
        self,
        message: DistributedSearchRequest.Request | DistributedServerSearchRequest.Request,
        connection: PeerConnection | ServerConnection,
        raw_message: Optional[bytes],
    ):
        """Handles a search request from the server or a distributed peer. If we
        don't have a parent yet the peer can become our parent. Only searches
        from our parent are passed on to the children
        """
        if isinstance(message, DistributedServerSearchRequest.Request):
            if message.distributed_code != DistributedSearchRequest.Request.MESSAGE_ID:
                logger.warning("no handling for server search request with code : %d", message.distributed_code)
                return

        if isinstance(connection, ServerConnection):
            # Already passed on to the children
            self._last_search_time = time.monotonic()
            return

        peer = self.get_distributed_peer(connection)
        if peer and not self.parent:
            await self._check_if_new_parent(peer)

        if peer and peer == self.parent:
            self._last_search_time = time.monotonic()
            await self._pass_on_message(message, raw_message)

    async def _on_application_message(
        self,
        message: DistributedApplicationMessage.Request,
        connection: PeerConnection | ServerConnection,
        raw_message: Optional[bytes],
    ):
        """Passes on a message that we don't know to the children. It is not a
        search request: it does not make the peer our parent and does not show
        that our parent still sends searches

        Without a parent, the message is accepted from the peers that would
        become our parent if they send a search request
        """
        if isinstance(connection, ServerConnection):
            # Already passed on to the children
            return

        peer = self.get_distributed_peer(connection)
        if not peer:
            return

        if peer == self.parent or (not self.parent and self._is_potential_parent(peer)):
            await self._pass_on_message(message, raw_message)

    async def _pass_on_message(
        self,
        message: DistributedSearchRequest.Request
        | DistributedServerSearchRequest.Request
        | DistributedApplicationMessage.Request,
        raw_message: Optional[bytes],
    ):
        """Passes on a message to the children as-is"""
        raw_message = raw_message or message.serialize()

        if raw_message[4] == DistributedServerSearchRequest.Request.MESSAGE_ID:
            # Same contents as the message from the server
            embedded_message = EmbeddedDistributedMessage.Response.deserialize(0, raw_message)
            await self.send_messages_to_children(embedded_message.to_distributed_message())

        else:
            await self.send_messages_to_children(SerializedDistributedMessage(raw_message))

    async def _on_session_initialized(self, event: SessionInitializedEvent):
        self._session = event.session
        await self._notify_server_of_parent()

    async def _on_session_destroyed(self, event: SessionDestroyedEvent):
        self._session = None

    async def _on_state_changed(self, event: ConnectionStateChangedEvent):
        connection = event.connection
        if isinstance(connection, PeerConnection):
            if connection.connection_type != PeerConnectionType.DISTRIBUTED:
                return

            if event.state == ConnectionState.CLOSED:
                peer = self.get_distributed_peer(connection)
                # Check if there is a distributed peer registered for this
                # connection. A distributed peer is only registered once the
                # full connection initialization has been complete. When the
                # connection fails before this completion this situation could
                # occur
                if not peer:
                    logger.warning("connection was not registered with the distributed network : %r", connection)
                    return

                # Check if it was the parent or child that was disconnected
                if self.parent and peer == self.parent:
                    await self._unset_parent()

                previous_depth = self._get_advertised_child_depth()
                if peer in self.children:
                    older_peer = self._older_child_connections.pop(peer.username, None)
                    if older_peer:
                        self._continue_on_older_connection(peer, older_peer)

                    else:
                        self._remove_child(peer)

                elif self._older_child_connections.get(peer.username) == peer:
                    del self._older_child_connections[peer.username]

                # Remove from the distributed connections
                self.distributed_peers.remove(peer)

                if self._has_room_for_children() != self._accept_children:
                    await self._advertise_accept_children()

                if self._get_advertised_child_depth() != previous_depth:
                    await self._advertise_child_depth()

        elif isinstance(connection, ServerConnection):
            self._reset_server_values()

    async def send_messages_to_children(
        self,
        *messages: MessageDataclass | bytes,
    ):
        """Sends messages to all children. Only the newest connection of each
        child is used: it would receive searches twice, and aioslsk 1.7.6 closes
        both connections if it receives new branch values on both
        """
        for child in self.children:
            child.connection.queue_messages(*messages)

    async def stop(self) -> list[asyncio.Task]:
        """Cancels all pending tasks

        :return: a list of tasks that have been cancelled so that they can be
            awaited
        """
        cancelled_tasks = self._cancel_potential_parent_tasks()
        if task := self._parent_timeout_task.cancel():
            cancelled_tasks.append(task)

        return cancelled_tasks

    def _cancel_potential_parent_tasks(self) -> list[asyncio.Task]:
        cancelled_tasks = []

        for task in self._potential_parent_tasks:
            task.cancel()
            cancelled_tasks.append(task)

        return cancelled_tasks
