"""The users that are followed, and their status

A user is followed for as long as there is a reason to, and the server tells
us when the status of a followed user changes. Only what the transfers need is
here for now: following a peer for each of its unfinished transfers
"""

from __future__ import annotations

from collections import Counter
import enum
import logging
from typing import Protocol

from ..._model.enums import UserStatus
from ..._transport.connection import MessageConnection
from ..._transport.errors import ConnectionLost
from ..._transport.router import Router
from ..._util.signal import Signal
from ...protocol import messages as m
from ...protocol.primitives import MessageDataclass
from ..session import SessionInfo

__all__ = [
    'FollowReason',
    'ServerSender',
    'UserRegistry',
]

logger = logging.getLogger(__name__)


class FollowReason(enum.Enum):
    """Why a user is followed, a user is followed while there is a reason"""

    TRANSFER = 'transfer'
    """An unfinished transfer with the user, counted for each transfer"""


class ServerSender(Protocol):
    def send_nowait(self, *messages: MessageDataclass) -> None: ...


class UserRegistry:
    """Followed users and the last status the server told us for each

    :param link: where the requests to the server go
    :param strict: raise what is only logged otherwise
    """

    def __init__(self, link: ServerSender, *, strict: bool = False) -> None:
        self._link: ServerSender = link
        self._reasons: dict[str, Counter[FollowReason]] = {}
        self._statuses: dict[str, UserStatus | None] = {}
        self._online: bool = False
        self.status_changed: Signal[[str, UserStatus | None, UserStatus | None]] = Signal(
            'users.status_changed', strict=strict
        )
        """``(username, status, previous)``. ``None`` is a status that is not
        known, which it is when the session is over
        """

    def __len__(self) -> int:
        return len(self._reasons)

    def register_handlers(self, router: Router) -> None:
        router.register(m.AddUser.Response, self._on_add_user, owner='users')
        router.register(m.GetUserStatus.Response, self._on_user_status, owner='users')

    def status(self, username: str) -> UserStatus | None:
        """The status of a followed user, ``None`` when it is not known"""
        return self._statuses.get(username)

    def is_followed(self, username: str) -> bool:
        return username in self._reasons

    def follow(self, username: str, reason: FollowReason) -> None:
        """Follow a user, once more for ``reason``"""
        reasons = self._reasons.get(username)
        if reasons is None:
            reasons = self._reasons[username] = Counter()
            self._statuses[username] = None
            self._add(username)

        reasons[reason] += 1

    def unfollow(self, username: str, reason: FollowReason) -> None:
        """Give up one reason to follow a user, the user is not followed when
        none is left
        """
        reasons = self._reasons.get(username)
        if reasons is None or reasons[reason] <= 0:
            logger.warning("%s is not followed for %s", username, reason.name)
            return

        reasons[reason] -= 1
        if reasons[reason] == 0:
            del reasons[reason]

        if not reasons:
            del self._reasons[username]
            del self._statuses[username]
            self._remove(username)

    # The session

    def session_started(self, info: SessionInfo) -> None:
        self._online = True
        for username in self._reasons:
            self._add(username)

    def session_ended(self) -> None:
        self._online = False
        for username, previous in list(self._statuses.items()):
            if previous is not None:
                self._statuses[username] = None
                self.status_changed.emit(username, None, previous)

    # What the server sends

    def _on_add_user(self, message: m.AddUser.Response, connection: MessageConnection) -> None:
        if message.username not in self._reasons:
            return

        if not message.exists:
            self._set(message.username, UserStatus.OFFLINE)
        elif message.status is not None:
            self._set_value(message.username, message.status)

    def _on_user_status(self, message: m.GetUserStatus.Response, connection: MessageConnection) -> None:
        if message.username in self._reasons:
            self._set_value(message.username, message.status)

    def _set_value(self, username: str, value: int) -> None:
        try:
            status = UserStatus(value)
        except ValueError:
            logger.warning("unknown status %d for %s", value, username)
            return

        self._set(username, status)

    def _set(self, username: str, status: UserStatus) -> None:
        previous = self._statuses[username]
        if previous is status:
            return

        self._statuses[username] = status
        self.status_changed.emit(username, status, previous)

    # What goes to the server

    def _add(self, username: str) -> None:
        self._send(m.AddUser.Request(username))

    def _remove(self, username: str) -> None:
        self._send(m.RemoveUser.Request(username))

    def _send(self, message: MessageDataclass) -> None:
        if not self._online:
            return

        try:
            self._link.send_nowait(message)
        except ConnectionLost:
            # The server connection went and the session is about to end, the
            # next session adds every followed user again
            logger.debug("%s not sent, the server connection is gone", type(message).__qualname__)
