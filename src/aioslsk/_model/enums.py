"""Enumerations that are part of the public API"""

from __future__ import annotations

import enum


class UserStatus(enum.Enum):
    """Status of a user as the server reports it. A status that is not known
    (yet) is ``None`` where it is used, there is no member for it
    """

    OFFLINE = 0
    AWAY = 1
    ONLINE = 2
