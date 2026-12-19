"""Configuration: frozen values, validated when they are built

Only the parts the library uses so far exist, the other sections are added
together with the services that read them
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .enums import ListenErrorMode, PeerConnectMode

__all__ = [
    'Config',
    'Credentials',
    'LimitsConfig',
    'NetworkConfig',
]

DEFAULT_SERVER_HOST: str = 'server.slsknet.org'
DEFAULT_SERVER_PORT: int = 2416
DEFAULT_LISTENING_PORT: int = 60000
DEFAULT_OBFUSCATED_PORT: int = 60001
MAX_PORT: int = 65535


def _check_port(name: str, port: int | None) -> None:
    if port is not None and not 0 <= port <= MAX_PORT:
        raise ValueError(f"{name} must be between 0 and {MAX_PORT}, got {port}")


@dataclass(frozen=True, slots=True)
class Credentials:
    """The account to log in with"""

    username: str
    password: str = field(repr=False)


@dataclass(frozen=True, slots=True)
class LimitsConfig:
    """Speed limits in KiB/s, 0 means unlimited"""

    upload_kbps: int = 0
    download_kbps: int = 0

    def __post_init__(self) -> None:
        if self.upload_kbps < 0 or self.download_kbps < 0:
            raise ValueError("speed limits cannot be negative")


@dataclass(frozen=True, slots=True)
class NetworkConfig:
    """Connections to the server and to peers"""

    server_host: str = DEFAULT_SERVER_HOST
    server_port: int = DEFAULT_SERVER_PORT
    listening_port: int | None = DEFAULT_LISTENING_PORT
    """Port for incoming peer connections, ``None`` to not listen on one and 0
    to let the operating system pick
    """
    obfuscated_port: int | None = DEFAULT_OBFUSCATED_PORT
    """Port for incoming obfuscated peer connections, with the same values"""
    listen_error_mode: ListenErrorMode = ListenErrorMode.CLEAR
    upnp: bool = True
    """Ask the router to forward the listening ports"""
    connect_mode: PeerConnectMode = PeerConnectMode.RACE
    obfuscate: bool = False
    """Prefer the obfuscated port of a peer that has both"""
    limits: LimitsConfig = field(default_factory=LimitsConfig)

    def __post_init__(self) -> None:
        _check_port('server_port', self.server_port)
        _check_port('listening_port', self.listening_port)
        _check_port('obfuscated_port', self.obfuscated_port)


@dataclass(frozen=True, slots=True)
class Config:
    """Everything a user would see as a setting"""

    credentials: Credentials
    network: NetworkConfig = field(default_factory=NetworkConfig)
