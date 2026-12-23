"""The names of the shared directories for others"""

from collections.abc import Mapping
from pathlib import Path
import sys

import pytest

from aioslsk._core.shares.layout import plan_layout
from aioslsk._model.config import SharedDirectoryConfig
from aioslsk._model.errors import ShareError

ROOT = Path('/').absolute()


def names(
    *directories: SharedDirectoryConfig | str, chosen: Mapping[str, str] | None = None, login: str | None = 'jurgen'
) -> list[str]:
    configs = [
        directory if isinstance(directory, SharedDirectoryConfig) else SharedDirectoryConfig(directory)
        for directory in directories
    ]
    stored = {ROOT / path: name for path, name in (chosen or {}).items()}
    return [root.name for root in plan_layout(configs, stored, login)]


class TestDefaultNames:
    def test_the_name_of_the_directory(self):
        assert names('/srv/My Music') == ['My Music']

    def test_a_name_that_is_taken_gets_a_number(self):
        assert names('/a/Music', '/b/music', '/c/Music') == ['Music', 'music2', 'Music3']

    def test_a_number_that_is_taken_is_skipped(self):
        assert names(SharedDirectoryConfig('/a', alias='Music2'), '/b/Music', '/c/Music') == ['Music2', 'Music', 'Music3']

    def test_an_alias_goes_before_a_default_name(self):
        assert names('/a/Music', SharedDirectoryConfig('/b', alias='MUSIC')) == ['Music2', 'MUSIC']

    def test_the_login_name_is_not_told(self):
        assert names('/home/Jurgen') == ['Shared']
        assert names(SharedDirectoryConfig('/home/jurgen', alias='jurgen')) == ['jurgen']
        assert names('/home/jurgen', login=None) == ['jurgen']

    def test_a_directory_without_a_name(self):
        assert names('/') == ['Shared']

    @pytest.mark.skipif(sys.platform == 'win32', reason="a backslash separates there")
    def test_a_separator_in_a_name(self):
        assert names('/srv/a\\b', '/srv/a\\b/c\\d') == ['a_b', 'a_b\\c_d']


class TestChosenNames:
    def test_they_stay_when_a_directory_is_added(self):
        assert names('/new/Music', '/old/Music', chosen={'old/Music': 'Music'}) == ['Music2', 'Music']

    def test_an_alias_cannot_take_one(self):
        with pytest.raises(ShareError) as caught:
            names('/a/Music', SharedDirectoryConfig('/b', alias='music'), chosen={'a/Music': 'Music'})

        assert caught.value.path == Path(SharedDirectoryConfig('/b').path)

    def test_an_alias_can_take_one_that_is_not_in_use(self):
        """The directory has an alias of its own now, or is gone"""
        chosen = {'a': 'Music', 'gone': 'Films'}
        directories = [SharedDirectoryConfig('/a', alias='Other'), SharedDirectoryConfig('/b', alias='Music')]

        assert names(*directories, SharedDirectoryConfig('/c', alias='Films'), chosen=chosen) == [
            'Other',
            'Music',
            'Films',
        ]

    def test_two_that_became_the_same(self):
        assert names('/a', '/b', chosen={'a': 'Music', 'b': 'music'}) == ['Music', 'b']


class TestNested:
    def test_it_stays_in_its_place(self):
        assert names('/srv/Music/Private/Demos', '/srv/Music', '/srv/Music/Private') == [
            'Music\\Private\\Demos',
            'Music',
            'Music\\Private',
        ]

    def test_an_alias_gives_it_a_place_of_its_own(self):
        directories = ['/srv/Music', SharedDirectoryConfig('/srv/Music/Private', alias='Mine'), '/srv/Music/Private/x']

        assert names(*directories) == ['Music', 'Mine', 'Mine\\x']

    def test_a_directory_that_only_starts_the_same_is_not_in_it(self):
        assert names('/srv/Music', '/srv/Music2') == ['Music', 'Music2']
