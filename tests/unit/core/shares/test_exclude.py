"""What is not shared"""

from pathlib import Path
import sys

import pytest

from aioslsk._core.shares.exclude import Exclusions
from aioslsk._model.config import ExcludeRules, SharedDirectoryConfig

SHARE = '/srv/music'


def excluded(
    path: str, *, names: tuple[str, ...] = (), paths: tuple[str, ...] = (), exclude: tuple[str, ...] = ()
) -> bool:
    rules = ExcludeRules(hidden=False, names=names, paths=paths)
    exclusions = Exclusions(rules, SharedDirectoryConfig(SHARE, exclude=exclude), [Path('/srv/music/dl').absolute()])
    return exclusions.why(path.split('/')) is not None


@pytest.mark.parametrize(
    'pattern, path, expected',
    [
        ('Thumbs.db', 'a/thumbs.DB', True),
        ('*.nfo', 'a/b.NFO', True),
        ('*.nfo', 'a.nfo/b.mp3', True),
        ('*.nfo', 'a.nfo.mp3', False),
        ('?.mp3', 'ab.mp3', False),
        ('[ab].mp3', 'b.mp3', True),
        ('[!ab].mp3', 'b.mp3', False),
        ('[a-c]x', 'Bx', True),
        ('[z-a]', '[z-a]', True),
        ('a[', 'a[', True),
        ('[]', '[]', True),
        ('a.b', 'axb', False),
        ('caf\u00e9', 'CAF\u00c9', True),
    ],
)
def test_names(pattern: str, path: str, expected: bool):
    assert excluded(path, names=(pattern,)) is expected


@pytest.mark.parametrize(
    'pattern, path, expected',
    [
        ('*/Scans', 'Album/scans/1.jpg', True),
        ('*/Scans', 'Artist/Album/Scans/1.jpg', False),
        ('*/Scans', 'Scans/1.jpg', False),
        ('**/Scans', 'Artist/Album/Scans/1.jpg', True),
        ('**/Scans', 'Scans/1.jpg', True),
        ('**/Scans', 'MyScans/1.jpg', False),
        ('*/Artwork/*.png', 'Album/Artwork/a.png', True),
        ('*/Artwork/*.png', 'Album/Artwork/a.jpg', False),
        ('a/**', 'a/b/c', True),
        ('[!x]', '/', False),
        ('/srv/music/Unsorted', 'unsorted/a.mp3', True),
        ('/srv/music/Unsorted', 'Unsorted2/a.mp3', False),
        ('/srv', 'anything', True),
    ],
)
def test_paths(pattern: str, path: str, expected: bool):
    if path == '/':
        assert not Exclusions(ExcludeRules(paths=(pattern,)), SharedDirectoryConfig(SHARE)).why([])
        return

    assert excluded(path, paths=(pattern,)) is expected


def test_the_directories_of_the_share():
    assert excluded('Personal/a', exclude=('/srv/music/Personal',))
    assert not excluded('Personality/a', exclude=('/srv/music/Personal',))


def test_the_files_of_the_library_itself():
    assert excluded('dl/a')
    assert excluded('a/.ab12cd-7.tmp')
    assert not excluded('a/.ab12cd-x.tmp')


@pytest.mark.parametrize(
    'path, expected',
    [
        ('old/ab12cd-7-song.mp3', True),
        ('AB12CD-7-song.mp3', True),
        ('ab12cd-7-', True),
        ('ab12ce-7-song.mp3', False),
        ('ab12cd-song.mp3', False),
        ('ab12cd-x-song.mp3', False),
        ('my ab12cd-7-song.mp3', False),
    ],
)
def test_our_own_partial_downloads(path: str, expected: bool):
    exclusions = Exclusions(ExcludeRules(), SharedDirectoryConfig(SHARE), install_id='ab12cd')

    assert (exclusions.why(path.split('/')) is not None) is expected
    # What a link leads to has its own name
    assert (exclusions.why_place(Path('/elsewhere') / path) is not None) is expected
    assert Exclusions(ExcludeRules(), SharedDirectoryConfig(SHARE)).why(path.split('/')) is None


@pytest.mark.parametrize(
    'data, path, expected',
    [
        ('/srv/music/state', 'state/aioslsk.db', True),
        ('/srv/music/state', 'state/anything', True),
        ('/srv/music/state', 'state2/a.mp3', False),
        ('/srv/music', 'a.mp3', False),
        ('/srv/music', 'remote-shares/1.db', True),
        ('/srv/music', 'album/lock', False),
        ('/srv', 'a.mp3', False),
        ('/srv', 'lock', False),
        ('/other', 'a.mp3', False),
        *(('/srv/music', name, True) for name in ('aioslsk.db', 'aioslsk.db-wal', 'aioslsk.db-shm', 'lock')),
    ],
)
def test_the_data_directory(data: str, path: str, expected: bool):
    for follow in (False, True):
        exclusions = Exclusions(
            ExcludeRules(), SharedDirectoryConfig(SHARE), data_directory=Path(data).absolute(), follow=follow
        )

        assert (exclusions.why(path.split('/')) is not None) is expected


def link(path: Path, to: Path) -> None:
    try:
        path.symlink_to(to, target_is_directory=True)

    except OSError:
        if sys.platform != 'win32':
            raise

        pytest.skip("this user cannot make links")


def test_links_and_the_data_directory(tmp_path: Path):
    """The share and the data directory can be the same place by another path"""
    data = tmp_path / 'data'
    (data / 'music').mkdir(parents=True)
    link(tmp_path / 'share', data / 'music')
    link(tmp_path / 'state', data)
    share = SharedDirectoryConfig(tmp_path / 'share')

    inside = Exclusions(ExcludeRules(), share, data_directory=data)
    assert inside.why_place(data / 'music' / 'a.mp3') is None
    assert inside.why_place(data / 'aioslsk.db') is not None

    around = Exclusions(ExcludeRules(), SharedDirectoryConfig(tmp_path), data_directory=tmp_path / 'state')
    assert around.why(['data', 'aioslsk.db']) is not None
    assert around.why(['state', 'aioslsk.db']) is not None


@pytest.mark.skipif(sys.platform == 'win32', reason="a dot does not hide there")
def test_hidden_files():
    directory = SharedDirectoryConfig(SHARE)

    assert Exclusions(ExcludeRules(), directory).why(['.git', 'config']) == "it is hidden"
    assert Exclusions(ExcludeRules(hidden=False), directory).why(['.git', 'config']) is None


def test_the_hidden_attribute():
    directory = SharedDirectoryConfig(SHARE)

    assert Exclusions(ExcludeRules(), directory).why_entry(['a'], Path('/a'), hidden=True) is not None
    assert Exclusions(ExcludeRules(hidden=False), directory).why_entry(['a'], Path('/a'), hidden=True) is None


class TestConfig:
    def test_an_absolute_path_is_a_path(self):
        rules = ExcludeRules(paths=('/a/../b', '*/x', Path('/c')))

        assert rules.paths == (Path('/b').absolute(), '*/x', Path('/c').absolute())

    @pytest.mark.parametrize('fields', [{'names': 'a'}, {'names': ('a/b',)}, {'names': ('',)}, {'paths': '/a'}])
    def test_what_is_refused(self, fields: dict[str, object]):
        with pytest.raises(ValueError):
            ExcludeRules(**fields)  # type: ignore[arg-type]

    @pytest.mark.parametrize('path', ['/srv', '/srv/music', '/srv/music2'])
    def test_an_excluded_directory_outside_the_share(self, path: str):
        with pytest.raises(ValueError):
            SharedDirectoryConfig(SHARE, exclude=(path,))
