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


class ListenErrorMode(enum.Enum):
    """When failing to open a listening port stops the client from starting"""

    ALL = 'all'
    """Only if none of the configured ports could be opened"""
    ANY = 'any'
    """If any of the configured ports could not be opened"""
    CLEAR = 'clear'
    """If the plain (not obfuscated) port could not be opened"""


class PeerConnectMode(enum.Enum):
    """How a connection to a peer is made"""

    FALLBACK = 'fallback'
    """Connect directly first and ask the server to relay if that fails"""
    RACE = 'race'
    """Try both at once, the first one to connect is used"""
