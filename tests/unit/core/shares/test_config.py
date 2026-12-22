"""The part of the configuration with the shares"""

from datetime import timedelta
from pathlib import Path
import sys

import pytest

from aioslsk._model.config import Config, Credentials, DownloadConfig, SharedDirectoryConfig, SharesConfig, TransferConfig
from aioslsk._model.enums import ShareAccess


def test_the_values_are_normalised():
    directory = SharedDirectoryConfig('music', alias=' My music ', access='users', users={'alice'})  # type: ignore[arg-type]

    assert directory.path == Path('music').absolute()
    assert directory.alias == 'My music'
    assert directory.access is ShareAccess.USERS
    assert directory.users == frozenset({'alice'})
    assert SharesConfig([directory]).directories == (directory,)  # type: ignore[arg-type]


@pytest.mark.parametrize('alias', ['', ' ', '.', '..', 'a/b', 'a\\b', '\udc80'])
def test_an_alias_that_cannot_be_used(alias: str):
    with pytest.raises(ValueError):
        SharedDirectoryConfig('/a', alias=alias)


@pytest.mark.skipif(sys.platform == 'win32', reason="paths are unicode there")
def test_a_path_that_is_not_unicode():
    with pytest.raises(ValueError):
        SharedDirectoryConfig('/a\udc80')


def test_a_directory_that_is_shared_twice():
    with pytest.raises(ValueError):
        SharesConfig((SharedDirectoryConfig('/a'), SharedDirectoryConfig('/b/../a')))


def test_an_alias_that_is_used_twice():
    with pytest.raises(ValueError):
        SharesConfig((SharedDirectoryConfig('/a', alias='Music'), SharedDirectoryConfig('/b', alias='music')))


@pytest.mark.parametrize(
    'download, path, allowed',
    [
        (DownloadConfig('/dl'), '/dl', True),
        (DownloadConfig('/dl'), '/dl/.incomplete', False),
        (DownloadConfig('/dl'), '/dl/.incomplete/a', False),
        (DownloadConfig('/dl', incomplete_directory='/part'), '/dl/.incomplete', True),
        (DownloadConfig('/dl', incomplete_directory='/part'), '/part/a', False),
        (DownloadConfig(), '/part', True),
    ],
)
def test_a_share_in_the_incomplete_directory(download: DownloadConfig, path: str, allowed: bool):
    def build() -> Config:
        shares = SharesConfig((SharedDirectoryConfig(path),))
        return Config(Credentials('me', 'x'), transfers=TransferConfig(download), shares=shares)

    if allowed:
        build()

    else:
        with pytest.raises(ValueError):
            build()


def test_an_interval_of_nothing():
    with pytest.raises(ValueError, match='rescan_interval'):
        SharesConfig(rescan_interval=timedelta())
