"""The configuration as plain values, for an application that keeps it in a
file
"""

from __future__ import annotations

import dataclasses
from datetime import timedelta
import json
import math
from pathlib import Path
from typing import Any, Literal

import pytest

from aioslsk.config import (
    BlockFlag,
    Config,
    Credentials,
    DownloadConfig,
    ExcludeRules,
    InterestsConfig,
    LimitsConfig,
    ListenErrorMode,
    NetworkConfig,
    OnExists,
    PeerConnectMode,
    Reconnect,
    RetryPolicy,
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
from aioslsk._model.plain import from_plain

CREDENTIALS = {'username': 'alice', 'password': 's3cret'}


def full_config(root: Path) -> Config:
    """Nothing in it has its default"""
    return Config(
        credentials=Credentials('alice', 's3cret'),
        network=NetworkConfig(
            server_host='example.test',
            server_port=2242,
            listening_port=None,
            obfuscated_port=0,
            listen_error_mode=ListenErrorMode.ANY,
            upnp=False,
            connect_mode=PeerConnectMode.FALLBACK,
            obfuscate=True,
            limits=LimitsConfig(upload_kbps=10, download_kbps=20),
            reconnect=Reconnect(enabled=False, initial_delay=2.5, max_delay=30),
        ),
        data_dir=root / 'data',
        transfers=TransferConfig(
            download=DownloadConfig(
                directory=root / 'music',
                layout='{username}/{parent}',
                incomplete_directory=root / 'unfinished',
                on_exists=OnExists.OVERWRITE,
                skip_existing=True,
                portable_filenames=False,
                min_free_space=5,
            ),
            retry=RetryPolicy(3, timedelta(seconds=1.5), timedelta(hours=1)),
            progress_interval=0.25,
            upload_slots=7,
            max_queued_files_per_user=8,
            max_queued_bytes_per_user=9,
        ),
        info=UserInfoConfig('hello \u00e9', b'\x89PNG\x00\xff'),
        users=UsersConfig(
            friends=frozenset({'bob', 'carol'}),
            blocked={'mallory': BlockFlag.ALL, 'trudy': BlockFlag.ROOMS | BlockFlag.MESSAGES},
        ),
        rooms=RoomsConfig(auto_join=('jazz', 'blues'), rejoin_on_reconnect=False),
        interests=InterestsConfig(liked=frozenset({'jazz'}), hated=frozenset({'noise'})),
        shares=SharesConfig(
            directories=(
                SharedDirectoryConfig(
                    root / 'shared', 'mine', ShareAccess.USERS, frozenset({'bob'}), (root / 'shared' / 'private',)
                ),
                SharedDirectoryConfig(root / 'other'),
            ),
            reveal_locked=True,
            exclude=ExcludeRules(hidden=False, names=('*.tmp',), paths=('a/**/b', root / 'shared' / 'x')),
            follow_symlinks=False,
            scan_on_start=False,
            rescan_interval=timedelta(minutes=30),
        ),
        search=SearchConfig(
            max_results=1,
            candidate_budget=2,
            wishlist=(WishlistEntry('rare song', enabled=False),),
            max_kept_results=3,
        ),
    )


def leaves(value: object, path: str = '') -> dict[str, object]:
    if not dataclasses.is_dataclass(value):
        return {path: value}

    found: dict[str, object] = {}
    for field in dataclasses.fields(value):
        found |= leaves(getattr(value, field.name), f'{path}.{field.name}')

    return found


def test_the_full_configuration_has_no_defaults(tmp_path: Path):
    """A setting that is added has to be added to the test as well"""
    defaults = leaves(Config(Credentials('', '')))
    full = leaves(full_config(tmp_path))

    assert [name for name, value in full.items() if defaults[name] == value] == []


@pytest.mark.parametrize('make', [full_config, lambda root: Config(Credentials('alice', 's3cret'))])
def test_a_configuration_comes_back_from_json_as_it_was(make: Any, tmp_path: Path):
    config = make(tmp_path)

    assert Config.from_dict(json.loads(json.dumps(config.to_dict(), allow_nan=False))) == config
    assert Config.from_dict(config.to_dict()) == config


def test_the_values_are_readable(tmp_path: Path):
    values = full_config(tmp_path).to_dict()

    assert values['credentials'] == CREDENTIALS
    assert values['data_dir'] == str(tmp_path / 'data')
    assert values['network']['listen_error_mode'] == 'any'
    assert values['transfers']['retry']['max_backoff'] == 3600
    assert values['users']['friends'] == ['bob', 'carol']
    assert values['users']['blocked'] == {
        'mallory': ['messages', 'shares', 'uploads', 'rooms'],
        'trudy': ['messages', 'rooms'],
    }
    assert values['info']['picture'] == 'iVBORwD/'
    assert values['shares']['directories'][1]['access'] == 'everyone'


def test_what_is_not_there_has_its_default():
    assert Config.from_dict({'credentials': CREDENTIALS}) == Config(Credentials('alice', 's3cret'))
    assert Config.from_dict({'credentials': CREDENTIALS, 'network': {'upnp': False}}).network == NetworkConfig(
        upnp=False
    )


@pytest.mark.parametrize(
    'values, error',
    [
        ({'network': {'listen_port': 5}}, r'^network\.listen_port does not exist, there is : server_host, '),
        ({'sharing': {}}, r'^sharing does not exist, there is : credentials, '),
        ({'network': {'server_port': '2416'}}, r'^network\.server_port has to be a whole number$'),
        ({'network': {'server_port': True}}, r'^network\.server_port has to be a whole number$'),
        ({'network': {'server_port': 2.5}}, r'^network\.server_port has to be a whole number$'),
        ({'network': {'server_port': None}}, r'^network\.server_port has to be a whole number$'),
        ({'network': {'server_port': 70000}}, r'^network : server_port must be between 0 and 65535'),
        ({'network': {'upnp': 1}}, r'^network\.upnp has to be true or false$'),
        ({'network': {'connect_mode': 'both'}}, r'^network\.connect_mode has to be one of fallback, race$'),
        ({'network': {'connect_mode': []}}, r'^network\.connect_mode has to be one of fallback, race$'),
        ({'network': {'reconnect': {'max_delay': '1'}}}, r'^network\.reconnect\.max_delay has to be a number$'),
        ({'network': []}, r'^network has to be an object with fields$'),
        ({'data_dir': 5}, r'^data_dir has to be a text$'),
        ({'info': {'picture': 'not base64!'}}, r'^info\.picture has to be a text in base64$'),
        ({'info': {'picture': 5}}, r'^info\.picture has to be a text in base64$'),
        ({'rooms': {'auto_join': 'jazz'}}, r'^rooms\.auto_join has to be a list$'),
        ({'rooms': {'auto_join': ['jazz', 5]}}, r'^rooms\.auto_join\[1\] has to be a text$'),
        ({'users': {'blocked': ['bob']}}, r'^users\.blocked has to be an object$'),
        ({'users': {'blocked': {'bob': ['all']}}}, r'^users\.blocked\.bob has to be a list with any of messages, '),
        ({'users': {'blocked': {'bob': 'uploads'}}}, r'^users\.blocked\.bob has to be a list with any of messages, '),
        ({'shares': {'rescan_interval': '5m'}}, r'^shares\.rescan_interval has to be a number of seconds$'),
        ({'shares': {'rescan_interval': 1e300}}, r'^shares\.rescan_interval has to be a number of seconds that is'),
        ({'shares': {'rescan_interval': 0}}, r'^shares : rescan_interval must be more than 0$'),
        ({'shares': {'directories': [{'alias': 'a'}]}}, r'^shares\.directories\[0\]\.path is missing$'),
        ({'search': {'wishlist': [{'query': 'a'}, {'query': ' '}]}}, r"^search\.wishlist\[1\] : ' ' is not a query"),
    ],
)
def test_the_error_has_the_place(values: dict[str, Any], error: str):
    with pytest.raises(ValueError, match=error):
        Config.from_dict({'credentials': CREDENTIALS, **values})


@pytest.mark.parametrize('values', [{}, {'credentials': {'username': 'alice'}}])
def test_the_account_has_to_be_there(values: dict[str, Any]):
    with pytest.raises(ValueError, match=r'^credentials(\.password)? is missing$'):
        Config.from_dict(values)


def test_the_password_is_not_in_an_error():
    with pytest.raises(ValueError) as caught:
        Config.from_dict({'credentials': {'username': 'alice', 'password': ['s3cret']}})

    assert str(caught.value) == 'credentials.password has to be a text'


def test_paths_can_be_pathlib(tmp_path: Path):
    """The values do not have to come from JSON"""
    config = Config.from_dict({'credentials': CREDENTIALS, 'data_dir': tmp_path})

    assert config.data_dir == tmp_path


@pytest.mark.parametrize('value', [math.nan, math.inf, -math.inf, 10**400])
@pytest.mark.parametrize(
    ('path', 'error'),
    [
        ('network.reconnect.initial_delay', r'^network\.reconnect : initial_delay must be a number'),
        ('network.reconnect.max_delay', r'^network\.reconnect : max_delay must be a number'),
        ('transfers.progress_interval', r'^transfers : progress_interval must be a number'),
    ],
)
def test_a_number_that_json_does_not_have(value: float, path: str, error: str):
    values: dict[str, Any] = {'credentials': {'username': 'me', 'password': 'secret'}}
    *sections, last = path.split('.')
    inside = values
    for section in sections:
        inside = inside.setdefault(section, {})

    inside[last] = value

    with pytest.raises(ValueError, match=error):
        Config.from_dict(values)


@pytest.mark.parametrize('hint', [complex, int | complex, list[int], Literal['a'], Any])
def test_an_annotation_that_is_not_known(hint: Any):
    """A setting of another kind is not let through unchecked"""
    kind = dataclasses.make_dataclass('Kind', [('field', hint)])

    with pytest.raises(TypeError, match='field has an annotation'):
        from_plain(kind, {'field': 'x'})
