"""The settings of version 1 as a configuration

The two files were written by version 1.7.4, one with its defaults and one
where every setting has another value
"""

from __future__ import annotations

from collections.abc import Iterator
import enum
import json
from pathlib import Path
from typing import Any

import pytest

from aioslsk.config import (
    BlockFlag,
    Config,
    Credentials,
    DownloadConfig,
    InterestsConfig,
    LimitsConfig,
    ListenErrorMode,
    NetworkConfig,
    PeerConnectMode,
    Reconnect,
    RoomsConfig,
    SearchConfig,
    ShareAccess,
    SharedDirectoryConfig,
    SharesConfig,
    TransferConfig,
    UserInfoConfig,
    UsersConfig,
    WishlistEntry,
)
from aioslsk.migrate import config_from_v1
from aioslsk.migrate._settings import (
    DEFAULT_RECONNECT,
    DEFAULT_RECONNECT_TIMEOUT,
    DEFAULT_REPORT_INTERVAL,
    GONE,
    KNOWN,
)

FILES = Path(__file__).parent / 'files'
SURFACE = json.loads((Path(__file__).parents[1] / 'snapshots' / 'v1_surface.json').read_text())
CREDENTIALS = {'username': 'alice', 'password': 's3cret'}


class OldEnum(enum.Enum):
    """How the values are in what ``model_dump()`` returns"""

    ANY = 'any'
    FRIENDS = 'friends'


class OldFlag(enum.Flag):
    UPLOADS = 32


def read(name: str, root: Path) -> dict[str, Any]:
    """The settings, with paths that are absolute on this system"""
    settings = json.loads((FILES / name).read_text(encoding='utf-8'))
    shares = settings['shares']
    shares['download'] = str(root / shares['download'][1:])
    for directory in shares['directories']:
        directory['path'] = str(root / directory['path'][1:])

    return settings


def convert(settings: dict[str, Any], **arguments: Any) -> tuple[Config, tuple[str, ...]]:
    return config_from_v1({'credentials': CREDENTIALS, **settings}, **arguments)


def about(warnings: tuple[str, ...], name: str) -> list[str]:
    return [warning for warning in warnings if warning.startswith(name)]


def test_the_defaults_of_version_1(tmp_path: Path):
    config, warnings = config_from_v1(read('v1_settings_default.json', tmp_path), data_dir=tmp_path / 'data')

    assert config == Config(
        Credentials('TestUser', 'Pass0'),
        network=NetworkConfig(reconnect=Reconnect(enabled=False)),
        data_dir=tmp_path / 'data',
        transfers=TransferConfig(download=DownloadConfig(directory=tmp_path / 'downloads'), progress_interval=0.25),
    )
    assert warnings == (
        "network.server.reconnect.auto was off and network.reconnect.enabled is as well, it is on by default now",
        "rooms.private_room_invites is not a setting any more, "
        "call client.rooms.set_private_room_invites(True) after the client has started",
    )


def test_every_setting_of_version_1(tmp_path: Path):
    config, warnings = config_from_v1(read('v1_settings_full.json', tmp_path), data_dir=str(tmp_path / 'data'))

    assert config == Config(
        Credentials('alice', 's3cret'),
        network=NetworkConfig(
            server_host='example.test',
            server_port=2242,
            listening_port=None,
            obfuscated_port=60010,
            listen_error_mode=ListenErrorMode.ANY,
            upnp=False,
            connect_mode=PeerConnectMode.FALLBACK,
            obfuscate=True,
            limits=LimitsConfig(upload_kbps=100, download_kbps=200),
            reconnect=Reconnect(enabled=True, initial_delay=900, max_delay=900),
        ),
        data_dir=tmp_path / 'data',
        transfers=TransferConfig(
            download=DownloadConfig(directory=tmp_path / 'downloads'), progress_interval=0.5, upload_slots=5
        ),
        info=UserInfoConfig('hello \u00e9', b'GIF89a'),
        users=UsersConfig(
            friends=frozenset({'bob', 'carol'}),
            blocked={
                'mallory': BlockFlag.ALL,
                'trudy': BlockFlag.MESSAGES | BlockFlag.ROOMS,
                'eve': BlockFlag.SHARES,
                'oscar': BlockFlag.UPLOADS,
            },
        ),
        rooms=RoomsConfig(auto_join=config.rooms.auto_join),
        interests=InterestsConfig(liked=frozenset({'jazz', 'rock'}), hated=frozenset({'noise'})),
        shares=SharesConfig(
            directories=(
                SharedDirectoryConfig(tmp_path / 'music'),
                SharedDirectoryConfig(
                    tmp_path / 'private', access=ShareAccess.USERS, users=frozenset({'bob', 'carol'})
                ),
                SharedDirectoryConfig(tmp_path / 'friends', access=ShareAccess.FRIENDS),
            ),
            scan_on_start=False,
        ),
        search=SearchConfig(
            max_results=50, wishlist=(WishlistEntry('rare song', enabled=False), WishlistEntry('other song'))
        ),
    )
    # A set has no order
    assert sorted(config.rooms.auto_join) == ['blues', 'jazz']
    assert sorted(warning.split(' ')[0] for warning in warnings) == sorted(
        [
            *GONE,
            'interests',
            'rooms.auto_join',
            'rooms.private_room_invites',
            'searches.wishlist[2]',
            'searches.wishlist[3]',
            'shares',
            'shares',
            'users.blocked',
            'users.blocked',
        ]
    )
    assert about(warnings, 'users.blocked') == [
        "users.blocked : SEARCHES and SHARES are one flag now, both are blocked for eve",
        "users.blocked : INFO does not exist any more, our information can be seen by mallory, peggy",
    ]


def leaves(settings: dict[str, Any], prefix: str = '') -> Iterator[tuple[str, Any]]:
    for key, value in settings.items():
        if f"{prefix}{key}" not in KNOWN and isinstance(value, dict):
            yield from leaves(value, f"{prefix}{key}.")

        else:
            yield f"{prefix}{key}", value


def test_the_full_file_has_no_defaults(tmp_path: Path):
    full = dict(leaves(read('v1_settings_full.json', tmp_path)))
    default = dict(leaves(read('v1_settings_default.json', tmp_path)))

    assert set(full) == set(default) == KNOWN - {'searches.max_results'}
    # The default of the one is what version 1 has as the default of joining
    assert {name for name in full if full[name] == default[name]} == {'rooms.auto_join', 'shares.download'}


@pytest.mark.parametrize('name', sorted(KNOWN - {'searches.max_results'}))
def test_every_setting_makes_a_difference(name: str, tmp_path: Path):
    """Nothing of version 1 is dropped without a word"""
    settings = read('v1_settings_default.json', tmp_path)
    before = config_from_v1(settings)
    *sections, last = name.split('.')
    section, other = settings, read('v1_settings_full.json', tmp_path)
    for part in sections:
        section, other = section[part], other[part]

    section[last] = other[last]
    if name == 'rooms.auto_join':
        settings['rooms']['favorites'] = ['jazz']
        before = config_from_v1(settings)
        section[last] = False

    elif name == 'shares.download':
        section[last] = str(tmp_path / 'elsewhere')

    assert config_from_v1(settings) != before


def test_the_known_defaults_are_those_of_version_1():
    defaults = {
        **GONE,
        'network.server.reconnect.auto': DEFAULT_RECONNECT,
        'network.server.reconnect.timeout': DEFAULT_RECONNECT_TIMEOUT,
        'transfers.report_interval': DEFAULT_REPORT_INTERVAL,
    }

    assert {name: SURFACE['settings'][name] for name in defaults} == defaults


def test_what_is_not_there_has_the_default_of_version_1():
    config, _ = convert({})

    assert config.network.reconnect == Reconnect(enabled=False)
    assert config.transfers == TransferConfig(progress_interval=0.25)


def test_values_as_version_1_has_them_in_memory(tmp_path: Path):
    """What ``model_dump()`` returns: with enums, sets and bytes"""
    config, _ = convert(
        {
            'credentials': {**CREDENTIALS, 'info': {'description': None, 'picture': b'\xff\xd8'}},
            'network': {'listening': {'error_mode': OldEnum.ANY}},
            'shares': {'directories': [{'path': str(tmp_path), 'share_mode': OldEnum.FRIENDS, 'users': []}]},
            'users': {'friends': {'bob'}, 'blocked': {'eve': OldFlag.UPLOADS}},
            'rooms': {'favorites': {'jazz', 'blues'}},
        }
    )

    assert config.info == UserInfoConfig('', b'\xff\xd8')
    assert config.network.listen_error_mode is ListenErrorMode.ANY
    assert config.shares.directories == (SharedDirectoryConfig(tmp_path, access=ShareAccess.FRIENDS),)
    assert config.users == UsersConfig(frozenset({'bob'}), {'eve': BlockFlag.UPLOADS})
    assert config.rooms.auto_join == ('blues', 'jazz')


def test_blocked_users_as_a_list():
    config, _ = convert({'users': {'blocked': ['eve', '']}})

    assert config.users.blocked == {'eve': BlockFlag.ALL}


def test_without_data_dir_there_is_a_warning(tmp_path: Path):
    config, warnings = convert({})

    assert config.data_dir is None
    assert len(about(warnings, 'data_dir is not set')) == 1
    assert about(convert({}, data_dir=tmp_path)[1], 'data_dir') == []


def test_rooms_are_joined_as_the_setting_says():
    joined, warnings = convert({'rooms': {'auto_join': True, 'favorites': ['jazz']}})
    assert joined.rooms.auto_join == ('jazz',)
    assert 'was on' in about(warnings, 'rooms.auto_join')[0]

    not_joined, warnings = convert({'rooms': {'auto_join': False, 'favorites': ['jazz']}})
    assert not_joined.rooms.auto_join == ()
    assert 'was off' in about(warnings, 'rooms.auto_join')[0]


def test_shares_that_everybody_has_access_to_say_nothing_about_locked(tmp_path: Path):
    _, warnings = convert({'shares': {'directories': [{'path': str(tmp_path)}]}})

    assert ['hidden' in warning for warning in about(warnings, 'shares :')] == [True]


def test_a_directory_that_is_there_twice_counts_once(tmp_path: Path):
    entries = [{'path': str(tmp_path)}, {'path': str(tmp_path / '.'), 'share_mode': 'friends'}]
    config, warnings = convert({'shares': {'directories': entries}})

    assert config.shares.directories == (SharedDirectoryConfig(tmp_path, access=ShareAccess.FRIENDS),)
    assert len(about(warnings, 'shares.directories[1] :')) == 1


def test_a_relative_path_is_told(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.chdir(tmp_path)
    config, warnings = convert({'shares': {'download': 'music'}})

    assert config.transfers.download.directory == Path.cwd() / 'music'
    assert 'is not an absolute path' in about(warnings, 'shares.download')[0]


@pytest.mark.parametrize(
    'settings, value, name',
    [
        ({'network': {'server': {'reconnect': {'timeout': 0}}}}, 10, 'network.server.reconnect.timeout'),
        ({'network': {'limits': {'upload_speed_kbps': -1}}}, 0, 'network.limits.upload_speed_kbps'),
        ({'transfers': {'limits': {'upload_slots': -1}}}, 0, 'transfers.limits.upload_slots'),
        ({'searches': {'receive': {'max_results': 0}}}, 1, 'searches.receive.max_results'),
    ],
)
def test_a_number_that_is_too_low_now(settings: dict[str, Any], value: int, name: str):
    config, warnings = convert(settings)
    found = {
        'network.server.reconnect.timeout': config.network.reconnect.initial_delay,
        'network.limits.upload_speed_kbps': config.network.limits.upload_kbps,
        'transfers.limits.upload_slots': config.transfers.upload_slots,
        'searches.receive.max_results': config.search.max_results,
    }

    assert found[name] == value
    assert len(about(warnings, name)) == 1


def test_the_older_name_of_max_results():
    config, _ = convert({'searches': {'max_results': 7, 'receive': {'max_results': 100}}})

    assert config.search.max_results == 7


def test_a_setting_that_never_existed_is_told():
    _, warnings = convert({'network': {'speed': 5}, 'theme': {'color': 'red'}})

    assert about(warnings, 'network.speed is not a setting of version 1')
    assert about(warnings, 'theme is not a setting of version 1')


def test_the_settings_are_not_changed(tmp_path: Path):
    settings = read('v1_settings_full.json', tmp_path)
    before = json.dumps(settings)
    config_from_v1(settings)

    assert json.dumps(settings) == before


@pytest.mark.parametrize(
    'settings, error',
    [
        ({'network': 5}, r'^network has to be an object$'),
        ({'network': {'server': {'port': 'x'}}}, r'^network\.server_port has to be a whole number$'),
        ({'network': {'server': {'reconnect': {'timeout': 'x'}}}}, r'^network\.reconnect\.initial_delay has to be'),
        ({'users': {'friends': 'bob'}}, r'^users\.friends has to be a list$'),
        ({'users': {'blocked': {'bob': 'all'}}}, r'^users\.blocked\.bob has to be a number from 0 to 63$'),
        ({'users': {'blocked': {'bob': True}}}, r'^users\.blocked\.bob has to be a number from 0 to 63$'),
        (
            {'shares': {'directories': [{'path': '/music', 'share_mode': 'users', 'users': 'bob'}]}},
            r'^shares\.directories\[0\]\.users has to be a list$',
        ),
        (
            {'shares': {'directories': [{'path': '/music', 'users': {'bob': 1}}]}},
            r'^shares\.directories\[0\]\.users has to be a list$',
        ),
        ({'shares': {'directories': [{'path': '/music', 'users': [5]}]}}, r'^shares\.directories\[0\]\.users\[0\] has'),
        (
            {'shares': {'directories': [{'path': '/music', 'share_mode': 'all'}]}},
            r'^shares\.directories\[0\]\.access has',
        ),
        ({'rooms': {'auto_join': 'false'}}, r'^rooms\.auto_join has to be true or false$'),
        ({'rooms': {'private_room_invites': 'false'}}, r'^rooms\.private_room_invites has to be true or false$'),
        ({'network': {'listening': {'port': False}}}, r'^network\.listening_port has to be a whole number$'),
        ({'network': {'upnp': {'enabled': 'false'}}}, r'^network\.upnp has to be true or false$'),
        ({'transfers': {'limits': {'upload_slots': False}}}, r'^transfers\.upload_slots has to be a whole number$'),
        ({'searches': {'receive': {'max_results': False}}}, r'^search\.max_results has to be a whole number$'),
        ({'network': {'server': {'reconnect': {'timeout': False}}}}, r'^network\.reconnect\.initial_delay has to be'),
        ({'network': {'server': {'reconnect': {'timeout': float('nan')}}}}, r'^network\.reconnect : initial_delay'),
        ({'shares': {'directories': [{}]}}, r'^shares\.directories\[0\] has to be an object with a path$'),
        ({'shares': {'download': 5}}, r'^shares\.download has to be a text$'),
        ({'searches': {'wishlist': ['song']}}, r'^searches\.wishlist\[0\] has to be an object with a query$'),
    ],
)
def test_a_value_that_is_not_valid(settings: dict[str, Any], error: str):
    with pytest.raises(ValueError, match=error):
        convert(settings)


def test_the_account_has_to_be_there():
    with pytest.raises(ValueError, match=r'^credentials is missing$'):
        config_from_v1({})
