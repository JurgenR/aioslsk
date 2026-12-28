"""The users that are followed, and what is known about them

A user is followed for as long as there is a reason to, and the server tells
us when the status of a followed user changes. Everything that is known about
a followed user is kept here, so one place has the data for the users facade,
the members of a room and the peers of transfers
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
import logging

from ..._model.config import Config, UsersConfig
from ..._model.enums import BlockFlag, UserStatus
from ..._model.events import Event, UserStatsUpdated, UserStatusChanged, UserUnwatched, UserWatched
from ..._model.users import UserSnapshot, UserStats
from ..._transport.connection import MessageConnection
from ..._transport.router import Router
from ..._util.clock import Clock, SystemClock, epoch_to_datetime
from ..._util.config_view import ConfigView
from ...protocol import messages as m
from ...protocol import primitives
from ..session import SessionInfo
from .follow import FollowReason
from .tracker import Tracker

__all__ = [
    'FollowReason',
    'UserRegistry',
    'parse_status',
]

logger = logging.getLogger(__name__)


SERVER_REASONS: frozenset[FollowReason] = frozenset(
    {FollowReason.SELF, FollowReason.FRIEND, FollowReason.WATCH, FollowReason.TRANSFER}
)
"""The reasons that need the server to be asked to tell about the user"""


def parse_status(value: int, username: str) -> UserStatus | None:
    """The status that the server means, ``None`` when it is not one we know

    A value that we do not know is a status that we have no word for, so what
    is known of the user stays as it is. An answer to a question has to say
    something, it says the user is offline
    """
    try:
        return UserStatus(value)

    except ValueError:
        logger.warning("unknown status %d for user %s", value, username)
        return None


@dataclass(slots=True)
class _Entry:
    reasons: Counter[FollowReason] = field(default_factory=Counter)
    status: UserStatus | None = None
    status_updated_at: datetime | None = None
    stats: UserStats | None = None

    def needs_server(self) -> bool:
        return any(self.reasons[reason] > 0 for reason in SERVER_REASONS)


class UserRegistry:
    """Followed users and what the server told us about each

    :param tracker: asks the server to tell about the users that need it
    :param config: the part of the configuration with the friends and the
        blocked users
    :param publish: gives an event to the public event bus
    """

    def __init__(
        self,
        tracker: Tracker,
        config: ConfigView[UsersConfig],
        publish: Callable[[Event], None],
        clock: Clock | None = None,
    ) -> None:
        self._tracker: Tracker = tracker
        self._config: ConfigView[UsersConfig] = config
        self._publish: Callable[[Event], None] = publish
        self._clock: Clock = clock if clock is not None else SystemClock()
        self._entries: dict[str, _Entry] = {}
        self._privileged: set[str] = set()
        self._friends: set[str] = set()
        """The friends that are followed, which lags behind the configuration
        until the next change of it or the next session
        """
        self._online: bool = False
        self._username: str | None = None
        self._on_status_changed: Callable[[str, UserStatus | None, UserStatus | None], None] | None = None
        self._on_speed: Callable[[str, int], None] | None = None

    def __len__(self) -> int:
        return len(self._entries)

    def set_status_listener(self, listener: Callable[[str, UserStatus | None, UserStatus | None], None]) -> None:
        """Call ``listener(username, status, previous)`` when the status of a
        followed user changes. ``None`` is a status that is not known, which
        it is when the session is over. The listener updates state or starts
        a task and does not raise
        """
        self._on_status_changed = listener

    def set_speed_listener(self, listener: Callable[[str, int], None]) -> None:
        """Call ``listener(username, speed)`` when the server tells the average
        upload speed of a user, followed or not. The listener does not raise
        """
        self._on_speed = listener

    @property
    def privileged(self) -> frozenset[str]:
        """The users with privileges, empty while there is no session"""
        return frozenset(self._privileged)

    def own_status_changed(self, status: UserStatus) -> None:
        """We told the server another status, which it does not always repeat"""
        if self._username is not None:
            self.apply_status(self._username, status)

    def own_privileges_told(self, privileged: bool) -> None:
        """The server told whether we have privileges"""
        if self._username is not None:
            self._set_privileged(self._username, privileged)

    @property
    def username(self) -> str | None:
        """Our own name, while there is a session"""
        return self._username

    def register_handlers(self, router: Router) -> None:
        router.register(m.AddUser.Response, self._on_add_user, owner='users')
        router.register(m.GetUserStatus.Response, self._on_user_status, owner='users')
        router.register(m.GetUserStats.Response, self._on_user_stats, owner='users')
        router.register(m.PrivilegedUsers.Response, self._on_privileged_users, owner='users')
        router.register(m.AddPrivilegedUser.Response, self._on_add_privileged_user, owner='users')

    # What is known

    def status(self, username: str) -> UserStatus | None:
        """The status of a followed user, ``None`` when it is not known"""
        entry = self._entries.get(username)
        return None if entry is None else entry.status

    def is_followed(self, username: str) -> bool:
        return username in self._entries

    def is_privileged(self, username: str) -> bool:
        return username in self._privileged

    def snapshot(self, username: str) -> UserSnapshot | None:
        """What is known about a followed user. After the session ended
        nothing is, as the server no longer sends updates
        """
        entry = self._entries.get(username)
        if entry is None or not self._online:
            return None

        return self.describe(username)

    def describe(self, username: str) -> UserSnapshot:
        """What is known about any user. Of one that is not followed the server
        does not tell the status and the statistics
        """
        entry = self._entries.get(username) or _Entry()
        config = self._config()
        return UserSnapshot(
            username,
            entry.status,
            entry.status_updated_at,
            username in self._privileged,
            entry.stats,
            username in config.friends,
            config.blocked.get(username, BlockFlag.NONE),
            entry.reasons[FollowReason.WATCH] > 0,
        )

    # Following

    def follow(self, username: str, reason: FollowReason, *, announce: bool = True) -> None:
        """Follow a user, once more for ``reason``

        :param announce: publish ``UserWatched`` for the first watch. A watch
            that is followed again in a new run was announced already
        """
        entry = self._entries.get(username)
        if entry is None:
            entry = self._entries[username] = _Entry()

        needed = entry.needs_server()
        entry.reasons[reason] += 1
        if not needed and entry.needs_server():
            self._tracker.watch(username)

        if announce and reason is FollowReason.WATCH and entry.reasons[reason] == 1:
            self._publish(UserWatched(username))

    def unfollow(self, username: str, reason: FollowReason) -> None:
        """Give up one reason to follow a user, the user is not followed when
        none is left
        """
        entry = self._entries.get(username)
        if entry is None or entry.reasons[reason] <= 0:
            logger.warning("user %s is not tracked for reason %s", username, reason.name)
            return

        needed = entry.needs_server()
        entry.reasons[reason] -= 1
        if entry.reasons[reason] == 0:
            del entry.reasons[reason]
            if reason is FollowReason.WATCH:
                self._publish(UserUnwatched(username))

        if needed and not entry.needs_server():
            self._tracker.unwatch(username)

        if not entry.reasons:
            del self._entries[username]

    def config_changed(self, old: Config, new: Config) -> None:
        """The configuration changed: the friends are followed"""
        self._sync_friends()

    def _sync_friends(self) -> None:
        wanted = set(self._config().friends)
        for username in sorted(wanted - self._friends):
            self._friends.add(username)
            self.follow(username, FollowReason.FRIEND)

        for username in sorted(self._friends - wanted):
            self._friends.discard(username)
            self.unfollow(username, FollowReason.FRIEND)

    # The session

    def session_started(self, info: SessionInfo) -> None:
        self._online = True
        self._username = info.username
        if info.privileged is True:
            self._privileged.add(info.username)

        # Whoever is followed already is asked for again, then who is followed
        # for a reason that comes with the session
        self._tracker.session_started()
        self.follow(info.username, FollowReason.SELF)
        self.apply_status(info.username, info.status)
        self._sync_friends()

    def session_ended(self) -> None:
        self._online = False
        self._tracker.session_ended()
        if self._username is not None:
            self.unfollow(self._username, FollowReason.SELF)
            self._username = None

        self._privileged.clear()
        for username, entry in list(self._entries.items()):
            previous = entry.status
            entry.status = None
            entry.status_updated_at = None
            entry.stats = None
            if previous is not None:
                self._status_changed(username, None, previous)

    # What the server sends

    def apply_status(self, username: str, status: UserStatus | int, privileged: bool | None = None) -> None:
        """Take over the status of a user, nothing happens for a user that is
        not followed
        """
        if privileged is not None:
            self._set_privileged(username, privileged)

        entry = self._entries.get(username)
        if entry is None:
            return

        if not isinstance(status, UserStatus):
            parsed = parse_status(status, username)
            if parsed is None:
                return

            status = parsed

        previous = entry.status
        if previous is status:
            return

        entry.status = status
        entry.status_updated_at = self._now()
        self._status_changed(username, status, previous)
        self._publish(UserStatusChanged(username, previous))

    def apply_stats(self, username: str, stats: primitives.UserStats) -> None:
        """Take over the stats of a user, of one that is not followed only the
        speed is told to the listener
        """
        entry = self._entries.get(username)
        if entry is not None:
            entry.stats = UserStats(
                stats.avg_speed, stats.uploads, stats.shared_file_count, stats.shared_folder_count, self._now()
            )
            self._publish(UserStatsUpdated(username))

        if self._on_speed is not None:
            self._on_speed(username, stats.avg_speed)

    def _on_add_user(self, message: m.AddUser.Response, connection: MessageConnection) -> None:
        if message.username not in self._entries:
            return

        if not message.exists:
            self.apply_status(message.username, UserStatus.OFFLINE)

        else:
            if message.status is not None:
                self.apply_status(message.username, message.status)
            if message.user_stats is not None:
                self.apply_stats(message.username, message.user_stats)

    def _on_user_status(self, message: m.GetUserStatus.Response, connection: MessageConnection) -> None:
        self.apply_status(message.username, message.status, message.privileged)

    def _on_user_stats(self, message: m.GetUserStats.Response, connection: MessageConnection) -> None:
        self.apply_stats(message.username, message.user_stats)

    def _on_privileged_users(self, message: m.PrivilegedUsers.Response, connection: MessageConnection) -> None:
        users = set(message.users)
        for username in sorted(self._privileged - users):
            self._set_privileged(username, False)

        for username in sorted(users - self._privileged):
            self._set_privileged(username, True)

    def _on_add_privileged_user(self, message: m.AddPrivilegedUser.Response, connection: MessageConnection) -> None:
        self._set_privileged(message.username, True)

    def _set_privileged(self, username: str, privileged: bool) -> None:
        if (username in self._privileged) == privileged:
            return

        if privileged:
            self._privileged.add(username)

        else:
            self._privileged.discard(username)

    def _status_changed(self, username: str, status: UserStatus | None, previous: UserStatus | None) -> None:
        if self._on_status_changed is not None:
            self._on_status_changed(username, status, previous)

    def _now(self) -> datetime:
        return epoch_to_datetime(self._clock.time())
