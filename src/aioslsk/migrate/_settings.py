"""The settings of version 1 as a configuration"""

from __future__ import annotations

from collections.abc import Collection, Iterator, Mapping
import enum
import os
from typing import Any, TypeGuard

from .._model.config import DEFAULT_RECONNECT_MAX_DELAY, Config
from .._model.enums import BlockFlag
from .._model.paths import StrPath, to_path
from .._model.plain import to_plain
from ._names import NAMES, SETTINGS, find

__all__ = ['config_from_v1']

KNOWN: frozenset[str] = frozenset(name.old.removeprefix(SETTINGS) for name in NAMES if name.old.startswith(SETTINGS))

SAME: dict[str, str] = {
    'credentials.username': 'credentials.username',
    'credentials.password': 'credentials.password',
    'network.server.hostname': 'network.server_host',
    'network.server.port': 'network.server_port',
    'network.listening.error_mode': 'network.listen_error_mode',
    'network.peer.obfuscate': 'network.obfuscate',
    'network.peer.connect_mode': 'network.connect_mode',
    'network.upnp.enabled': 'network.upnp',
    'shares.scan_on_start': 'shares.scan_on_start',
}
"""The settings that only have another name"""

AT_LEAST: dict[str, tuple[str, int]] = {
    'network.limits.upload_speed_kbps': ('network.limits.upload_kbps', 0),
    'network.limits.download_speed_kbps': ('network.limits.download_kbps', 0),
    'transfers.limits.upload_slots': ('transfers.upload_slots', 0),
    'searches.receive.max_results': ('search.max_results', 1),
}
"""Numbers that were not checked in version 1, with the lowest that is valid"""

PORTS: dict[str, str] = {
    'network.listening.port': 'network.listening_port',
    'network.listening.obfuscated_port': 'network.obfuscated_port',
}
"""Ports for which 0 was no port, where 0 now lets the system pick one"""

GONE: dict[str, object] = {
    'network.upnp.lease_duration': 21600,
    'network.upnp.check_interval': 600,
    'network.upnp.search_timeout': 10,
    'searches.receive.store_amount': 500,
    'searches.send.store_results': True,
    'searches.send.request_timeout': 0,
    'searches.send.wishlist_request_timeout': -1,
    'debug.search_for_parent': True,
    'debug.ip_overrides': {},
    'debug.log_connection_count': False,
}
"""Settings without a successor, with the default of version 1. Only another
value is worth a warning
"""

DEFAULT_RECONNECT: bool = False
DEFAULT_RECONNECT_TIMEOUT: int = 10
DEFAULT_REPORT_INTERVAL: float = 0.25

BLOCK_PRIVATE_MESSAGES: int = 1
BLOCK_ROOM_MESSAGES: int = 2
BLOCK_SEARCHES: int = 4
BLOCK_SHARES: int = 8
BLOCK_INFO: int = 16
BLOCK_UPLOADS: int = 32
BLOCK_ALL: int = 63


def config_from_v1(settings: Mapping[str, Any], *, data_dir: StrPath | None = None) -> tuple[Config, tuple[str, ...]]:
    """The configuration for the settings of version 1

    Settings that are not there have the default of version 1 where it is
    another one now

    :param settings: what ``Settings.model_dump()`` of version 1 returns, or
        what is in a JSON file made of it
    :param data_dir: where the client keeps its data, version 1 had no setting
        for it. ``None`` keeps nothing after the client has stopped
    :return: the configuration, and a text for everything that is different
        from version 1 or could not be taken over
    :raise ValueError: a value is not valid
    """
    conversion = _Conversion(settings)
    values = conversion.run()
    if data_dir is None:
        conversion.warn("data_dir is not set, transfers and scanned shares are not kept after the client has stopped")

    else:
        values['data_dir'] = os.fspath(data_dir)

    return Config.from_dict(values), tuple(conversion.warnings)


class _Conversion:
    """One conversion, with the warnings so far"""

    def __init__(self, settings: Mapping[str, Any]) -> None:
        self.warnings: list[str] = []
        self._old: dict[str, Any] = {}
        self._new: dict[str, Any] = {}
        for name, value in _flatten(settings):
            if name in KNOWN:
                self._old[name] = value

            else:
                self.warn(f"{name} is not a setting of version 1, it was skipped")

        # An older name of the same setting, version 1 let it win
        if 'searches.max_results' in self._old:
            self._old['searches.receive.max_results'] = self._old.pop('searches.max_results')

    def warn(self, text: str) -> None:
        self.warnings.append(text)

    def run(self) -> dict[str, Any]:
        """The values for :meth:`.Config.from_dict`"""
        for old, new in SAME.items():
            if old in self._old:
                self._set(new, self._old[old])

        for old, (new, lowest) in AT_LEAST.items():
            if old in self._old:
                self._set(new, self._at_least(old, lowest))

        for old, new in PORTS.items():
            if old in self._old:
                self._set(new, None if _is_number(self._old[old]) and self._old[old] == 0 else self._old[old])

        self._reconnect()
        self._info()
        self._search()
        self._users()
        self._rooms()
        self._interests()
        self._downloads()
        self._shares()
        for name, default in GONE.items():
            if self._old.get(name, default) != default:
                replacement = find(SETTINGS + name)
                assert replacement is not None
                self.warn(f"{name} is not a setting any more : {replacement.note}")

        return self._new

    def _set(self, name: str, value: object) -> None:
        *sections, last = name.split('.')
        values = self._new
        for section in sections:
            values = values.setdefault(section, {})

        values[last] = value

    def _at_least(self, name: str, lowest: int) -> object:
        value = self._old[name]
        if _is_number(value) and value < lowest:
            self.warn(f"{name} was {value}, it is {lowest} now because that is the lowest")
            return lowest

        return value

    def _list(self, name: str) -> list[Any]:
        """The items of a list or a set, a set in the order of its text"""
        return _items(self._old.get(name, ()), name)

    def _flag(self, name: str, default: bool) -> bool:
        value = self._old.get(name, default)
        if not isinstance(value, bool):
            raise ValueError(f"{name} has to be true or false")

        return value

    def _names(self, name: str) -> list[Any]:
        """Names of users, rooms or interests, without the empty ones"""
        names = self._list(name)
        if '' in names:
            self.warn(f"{name} had an empty name, it was skipped")

        return [item for item in names if item != '']

    def _reconnect(self) -> None:
        enabled = self._old.get('network.server.reconnect.auto', DEFAULT_RECONNECT)
        self._set('network.reconnect.enabled', enabled)
        if enabled is False:
            self.warn(
                "network.server.reconnect.auto was off and network.reconnect.enabled is as well, "
                "it is on by default now"
            )

        delay = self._old.get('network.server.reconnect.timeout', DEFAULT_RECONNECT_TIMEOUT)
        if _is_number(delay):
            if delay <= 0:
                self.warn(
                    f"network.server.reconnect.timeout was {delay}, "
                    f"network.reconnect.initial_delay is {DEFAULT_RECONNECT_TIMEOUT} because it has to be above 0"
                )
                delay = DEFAULT_RECONNECT_TIMEOUT

            self._set('network.reconnect.max_delay', max(delay, DEFAULT_RECONNECT_MAX_DELAY))

        self._set('network.reconnect.initial_delay', delay)

    def _info(self) -> None:
        self._set('info.description', self._old.get('credentials.info.description') or '')
        picture = self._old.get('credentials.info.picture') or None
        # Version 1 wrote the bytes as text in JSON
        self._set('info.picture', to_plain(picture.encode('utf-8') if isinstance(picture, str) else picture))

    def _search(self) -> None:
        wishlist: dict[str, dict[str, Any]] = {}
        for index, entry in enumerate(self._list('searches.wishlist')):
            place = f"searches.wishlist[{index}]"
            query = _field(entry, 'query', place)
            if not isinstance(query, str) or not query.strip():
                self.warn(f"{place} has no query, it was skipped")

            elif query in wishlist:
                self.warn(f"{place} : {query!r} is in the list already, it was skipped")

            else:
                wishlist[query] = {'query': query, 'enabled': entry.get('enabled', True)}

        self._set('search.wishlist', list(wishlist.values()))

    def _users(self) -> None:
        self._set('users.friends', self._names('users.friends'))
        old = self._old.get('users.blocked', {})
        if not isinstance(old, Mapping):
            old = dict.fromkeys(self._names('users.blocked'), BLOCK_ALL)

        blocked: dict[str, Any] = {}
        halves: list[str] = []
        with_info: list[str] = []
        for name, value in old.items():
            if not isinstance(value, int) or isinstance(value, bool) or not 0 <= value <= BLOCK_ALL:
                raise ValueError(f"users.blocked.{name} has to be a number from 0 to {BLOCK_ALL}")

            if not name:
                self.warn("users.blocked had an empty name, it was skipped")
                continue

            blocked[name] = to_plain(_block_flags(value))
            if value & (BLOCK_SEARCHES | BLOCK_SHARES) in (BLOCK_SEARCHES, BLOCK_SHARES):
                halves.append(name)

            if value & BLOCK_INFO:
                with_info.append(name)

        self._set('users.blocked', blocked)
        if halves:
            self.warn(f"users.blocked : SEARCHES and SHARES are one flag now, both are blocked for {', '.join(halves)}")

        if with_info:
            self.warn(
                f"users.blocked : INFO does not exist any more, our information can be seen by {', '.join(with_info)}"
            )

    def _rooms(self) -> None:
        favorites = self._names('rooms.favorites')
        auto_join = self._flag('rooms.auto_join', True)
        self._set('rooms.auto_join', favorites if auto_join else [])
        if favorites and auto_join:
            self.warn(
                "rooms.auto_join was on, the rooms in rooms.favorites are joined after a login. "
                "Before 1.7.5 version 1 did the opposite of this setting and did not join them"
            )

        elif favorites:
            self.warn(
                "rooms.auto_join was off, the rooms in rooms.favorites are not joined and were not taken over. "
                "Before 1.7.5 version 1 did the opposite of this setting and joined them, put them in rooms.auto_join "
                "to keep that"
            )

        invites = self._flag('rooms.private_room_invites', True)
        self.warn(
            "rooms.private_room_invites is not a setting any more, "
            f"call client.rooms.set_private_room_invites({invites}) after the client has started"
        )

    def _interests(self) -> None:
        liked = self._names('interests.liked')
        hated = self._names('interests.hated')
        both = [name for name in hated if name in liked]
        if both:
            self.warn(f"interests : {', '.join(both)} was both liked and hated, it is only liked now")

        self._set('interests.liked', liked)
        self._set('interests.hated', [name for name in hated if name not in both])

    def _downloads(self) -> None:
        self._set('transfers.progress_interval', self._old.get('transfers.report_interval', DEFAULT_REPORT_INTERVAL))
        if 'shares.download' in self._old:
            self._set('transfers.download.directory', self._path('shares.download', self._old['shares.download']))

        else:
            self.warn("shares.download is not there, set transfers.download.directory to be able to download")

    def _shares(self) -> None:
        directories: dict[str, dict[str, Any]] = {}
        for index, entry in enumerate(self._list('shares.directories')):
            place = f"shares.directories[{index}]"
            path = self._path(f"{place}.path", _field(entry, 'path', place))
            key = os.path.normcase(path)
            if key in directories:
                self.warn(f"{place} : {path} is shared already, the last one counts")

            directories[key] = {
                'path': path,
                'access': _plain(entry.get('share_mode', 'everyone')),
                'users': _items(entry.get('users', ()), f"{place}.users"),
            }

        self._set('shares.directories', list(directories.values()))
        if not directories:
            return

        self.warn(
            "shares : hidden files are not shared any more, set shares.exclude.hidden to False to share them. "
            "Thumbs.db and desktop.ini are in shares.exclude.names"
        )
        if any(directory['access'] != 'everyone' for directory in directories.values()):
            self.warn(
                "shares : users do not see that there are directories they have no access to, "
                "set shares.reveal_locked to True to show them as locked"
            )

    def _path(self, name: str, value: object) -> str:
        """An absolute path, version 1 took it from the current directory"""
        if not isinstance(value, str):
            raise ValueError(f"{name} has to be a text")

        path = str(to_path(value, absolute=True))
        if not os.path.isabs(os.path.expanduser(value)):
            self.warn(f"{name} : {value!r} is not an absolute path, from the current directory it is {path}")

        return path


def _flatten(settings: object, prefix: str = '') -> Iterator[tuple[str, Any]]:
    """The settings with their full name, down to what is a setting"""
    if not isinstance(settings, Mapping):
        raise ValueError(f"{prefix.rstrip('.') or 'the settings'} has to be an object")

    for key, value in settings.items():
        name = f"{prefix}{key}"
        if name not in KNOWN and any(known.startswith(f"{name}.") for known in KNOWN):
            yield from _flatten(value, f"{name}.")

        else:
            yield name, _plain(value)


def _items(value: object, name: str) -> list[Any]:
    """The items of a list or a set, a set in the order of its text"""
    if isinstance(value, (str, bytes, Mapping)) or not isinstance(value, Collection):
        raise ValueError(f"{name} has to be a list")

    return sorted(value, key=str) if isinstance(value, (set, frozenset)) else list(value)


def _is_number(value: object) -> TypeGuard[int | float]:
    """Not whether something is on or off, which is a number for Python"""
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _plain(value: object) -> object:
    """Without the enums of version 1, which are there when it was not JSON"""
    if isinstance(value, enum.Enum):
        return value.value

    if isinstance(value, Mapping):
        return {key: _plain(item) for key, item in value.items()}

    return value


def _field(entry: object, name: str, place: str) -> object:
    if not isinstance(entry, Mapping) or name not in entry:
        raise ValueError(f"{place} has to be an object with a {name}")

    return entry[name]


def _block_flags(value: int) -> BlockFlag:
    flags = BlockFlag.NONE
    for old, new in (
        (BLOCK_PRIVATE_MESSAGES, BlockFlag.MESSAGES),
        (BLOCK_ROOM_MESSAGES, BlockFlag.ROOMS),
        (BLOCK_SEARCHES | BLOCK_SHARES, BlockFlag.SHARES),
        (BLOCK_UPLOADS, BlockFlag.UPLOADS),
    ):
        if value & old:
            flags |= new

    return flags
