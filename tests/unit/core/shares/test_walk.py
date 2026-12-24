"""Reading a shared directory from a real disk"""

from collections.abc import Iterable
import os
from pathlib import Path
import sys

import pytest

from aioslsk._core.shares.exclude import Exclusions
from aioslsk._core.shares.walk import WalkedFolder, is_unmounted, mount_of, walk
from aioslsk._model.config import ExcludeRules, SharedDirectoryConfig
from aioslsk._store.shares_index import ScannedFile

posix_names = pytest.mark.skipif(sys.platform == 'win32', reason="the name is not possible there")
no_root = pytest.mark.skipif(
    sys.platform == 'win32' or os.geteuid() == 0, reason="the permissions do not stop this user"
)


@pytest.fixture
def share(tmp_path: Path) -> Path:
    path = tmp_path / 'music'
    path.mkdir()
    return path


def make(root: Path, *paths: str) -> None:
    for path in paths:
        file = root / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(path)


def link(path: Path, target: Path) -> None:
    try:
        path.symlink_to(target, target_is_directory=target.is_dir())

    except OSError:
        pytest.skip("this user cannot make links")


def read(
    share: Path,
    *others: Path,
    rules: ExcludeRules | None = None,
    exclude: Iterable[Path] = (),
    internal: Iterable[Path] = (),
    follow: bool = True,
) -> list[WalkedFolder]:
    directory = SharedDirectoryConfig(share, exclude=tuple(exclude))
    exclusions = Exclusions(rules or ExcludeRules(), directory, internal)
    return list(walk(share, others, exclusions, follow_symlinks=follow, stopped=lambda: False))


def files(folders: list[WalkedFolder]) -> list[str]:
    return sorted(f'{file.folder}\\{file.name}'.removeprefix('\\') for folder in folders for file in folder.files)


def issues(folders: list[WalkedFolder]) -> list[str]:
    return sorted(issue.path.name for folder in folders for issue in folder.issues)


class TestFiles:
    def test_everything_in_it(self, share: Path):
        make(share, 'root.mp3', 'b/2.mp3', 'a/1.mp3', 'a/x/3.mp3')
        os.utime(share / 'root.mp3', ns=(0, 1_234_567_891_000_000_000))

        folders = read(share)

        assert [folder.folder for folder in folders] == ['', 'a', 'a\\x', 'b']
        assert files(folders) == ['a\\1.mp3', 'a\\x\\3.mp3', 'b\\2.mp3', 'root.mp3']
        assert folders[0].files == [ScannedFile('', 'root.mp3', 8, 1_234_567_891_000_000_000)]

    def test_what_is_excluded_is_counted(self, share: Path):
        make(share, 'a.mp3', 'thumbs.db', 'Scans/1.jpg', 'Scans/2.jpg')

        folders = read(share, rules=ExcludeRules(paths=('Scans',)))

        assert files(folders) == ['a.mp3']
        assert [folder.excluded for folder in folders] == [2]

    def test_a_directory_with_its_own_entry(self, share: Path):
        make(share, 'a.mp3', 'Private/b.mp3', 'Private/Public/c.mp3')

        assert files(read(share, share / 'Private', share / 'Private' / 'Public')) == ['a.mp3']
        assert files(read(share / 'Private', share, share / 'Private' / 'Public')) == ['b.mp3']
        assert issues(read(share, share / 'Private')) == []

    def test_a_root_that_is_not_there(self, share: Path):
        with pytest.raises(OSError):
            read(share / 'gone')

        make(share, 'file')
        with pytest.raises(OSError):
            read(share / 'file')

    def test_it_stops_in_the_middle_of_a_folder(self, share: Path):
        make(share, 'a/1', 'b/2', 'b/3', 'b/4')
        left = iter([False] * 5)
        exclusions = Exclusions(ExcludeRules(), SharedDirectoryConfig(share))

        folders = walk(share, (), exclusions, follow_symlinks=True, stopped=lambda: next(left, True))

        assert [folder.folder for folder in folders] == ['', 'a']

    @no_root
    def test_a_folder_that_cannot_be_read(self, share: Path):
        make(share, 'a/1', 'b/2')
        (share / 'a').chmod(0)
        try:
            folders = read(share)

        finally:
            (share / 'a').chmod(0o700)

        assert files(folders) == ['b\\2']
        assert [folder.folder for folder in folders if not folder.readable] == ['a']
        assert issues(folders) == ['a']


@posix_names
class TestNames:
    def test_a_backslash_is_replaced(self, share: Path):
        make(share, 'a\\b/c\\d', 'a\\b/e')

        found = {file.name: file for folder in read(share) for file in folder.files}

        assert (found['c_d'].folder, found['c_d'].local_folder, found['c_d'].local_name) == ('a_b', 'a\\b', 'c\\d')
        assert (found['e'].local_folder, found['e'].local_name) == ('a\\b', None)

    def test_the_real_name_goes_first(self, share: Path):
        make(share, 'a\\b', 'a_b', 'x\\y/1', 'x_y/2')

        folders = read(share)

        assert files(folders) == ['a_b', 'x_y\\2']
        assert folders[0].files[0].local_name is None
        assert issues(folders) == ['a\\b', 'x\\y']

    @pytest.mark.skipif(sys.platform == 'darwin', reason="the disk refuses the name")
    def test_a_name_that_is_not_unicode(self, share: Path):
        make(share, 'a')
        with open(os.fsencode(share) + b'/b\xff', 'wb'):
            pass

        folders = read(share)

        assert files(folders) == ['a']
        assert len(folders[0].issues) == 1

    def test_something_that_is_not_a_file(self, share: Path):
        os.mkfifo(share / 'pipe')

        assert files(read(share)) == issues(read(share)) == []


class TestLinks:
    def test_they_are_followed(self, tmp_path: Path, share: Path):
        make(tmp_path, 'elsewhere/a/1', 'file')
        link(share / 'folder', tmp_path / 'elsewhere')
        link(share / 'song', tmp_path / 'file')

        assert files(read(share)) == ['folder\\a\\1', 'song']
        assert files(read(share, follow=False)) == []

    def test_one_that_leads_nowhere(self, tmp_path: Path, share: Path):
        link(share / 'broken', tmp_path / 'gone')

        assert issues(read(share)) == ['broken']

    def test_a_circle_ends(self, share: Path):
        make(share, 'a/1')
        link(share / 'a' / 'up', share)
        link(share / 'a' / 'same', share / 'a')

        folders = read(share)

        assert files(folders) == ['a\\1']
        assert issues(folders) == ['same', 'up']

    def test_two_links_to_one_folder(self, tmp_path: Path, share: Path):
        make(tmp_path, 'elsewhere/1')
        link(share / 'a', tmp_path / 'elsewhere')
        link(share / 'b', tmp_path / 'elsewhere')

        assert files(read(share)) == ['a\\1', 'b\\1']

    def test_nothing_of_another_share_is_followed(self, tmp_path: Path, share: Path):
        make(tmp_path, 'private/deep/1', 'around/x', 'around/inner/2')
        private, inner = tmp_path / 'private', tmp_path / 'around' / 'inner'
        link(share / 'root', private)
        link(share / 'deep', private / 'deep')
        link(share / 'file', private / 'deep' / '1')
        link(share / 'around', tmp_path / 'around')

        folders = read(share, private, inner)

        assert files(folders) == ['around\\x']
        assert issues(folders) == ['deep', 'file', 'inner', 'root']

    def test_an_entry_that_is_a_link_into_this_share(self, tmp_path: Path, share: Path):
        """The files are what the entry says, which has another access"""
        make(share, 'a', 'private/1')
        link(tmp_path / 'friends', share / 'private')

        assert files(read(share, tmp_path / 'friends')) == ['a']
        assert files(read(tmp_path / 'friends', share)) == ['1']

    def test_a_link_to_what_is_excluded(self, tmp_path: Path, share: Path):
        make(share, 'secret/deep/1', 'a')
        make(tmp_path, 'incomplete/2', 'around/incomplete/3')
        link(share / 'one', share / 'secret' / 'deep')
        link(share / 'two', tmp_path / 'incomplete')
        link(share / 'around', tmp_path / 'around')

        internal = [tmp_path / 'incomplete', tmp_path / 'around' / 'incomplete']
        folders = read(share, exclude=[share / 'secret'], internal=internal)

        assert files(folders) == ['a']
        assert issues(folders) == ['incomplete', 'one', 'two']

    def test_another_share_with_other_letters(self, share: Path):
        """The disk of macOS and Windows does not tell them apart"""
        make(share, 'a', 'Private/1')
        if not (share / 'PRIVATE').exists():
            pytest.skip("this disk tells upper and lower case apart")

        assert files(read(share, share / 'PRIVATE')) == ['a']


class TestShareBehindALink:
    """The shared directory itself is a link, and everything in it has a path
    that does not say where it is
    """

    def read(self, tmp_path: Path, to: str, *, follow: bool = True, **kwargs: Path) -> list[str]:
        link(tmp_path / 'library', tmp_path / to)
        directory = SharedDirectoryConfig(tmp_path / 'library')
        internal = [kwargs['incomplete']] if 'incomplete' in kwargs else []
        exclusions = Exclusions(ExcludeRules(), directory, internal, data_directory=kwargs.get('data'))
        folders = walk(tmp_path / 'library', (), exclusions, follow_symlinks=follow, stopped=lambda: False)
        return files(list(folders))

    @pytest.mark.parametrize('follow', [False, True])
    def test_to_the_data_directory(self, tmp_path: Path, follow: bool):
        make(tmp_path / 'data', 'aioslsk.db', 'aioslsk.db-wal', 'aioslsk.db-shm', 'lock', 'remote-shares/1.db', 'song')

        assert self.read(tmp_path, 'data', follow=follow, data=tmp_path / 'data') == ['song']

    def test_to_what_the_data_directory_is_in(self, tmp_path: Path):
        make(tmp_path / 'home', 'state/aioslsk.db', 'state/other', 'song', 'lock')

        assert self.read(tmp_path, 'home', data=tmp_path / 'home' / 'state') == ['lock', 'song']

    def test_to_what_the_incomplete_downloads_are_in(self, tmp_path: Path):
        make(tmp_path / 'home', 'unfinished/part', 'song')

        assert self.read(tmp_path, 'home', incomplete=tmp_path / 'home' / 'unfinished') == ['song']

    @pytest.mark.parametrize('to', ['unfinished', 'unfinished/folder'])
    def test_to_the_incomplete_downloads(self, tmp_path: Path, to: str):
        make(tmp_path / 'unfinished', 'part', 'folder/part')

        assert self.read(tmp_path, to, incomplete=tmp_path / 'unfinished') == []

    def test_the_data_directory_is_behind_a_link_as_well(self, tmp_path: Path):
        make(tmp_path / 'real', 'aioslsk.db', 'song')
        link(tmp_path / 'data', tmp_path / 'real')

        assert self.read(tmp_path, 'real', data=tmp_path / 'data') == ['song']

    def test_an_excluded_path_is_the_one_that_was_given(self, tmp_path: Path):
        """What the user excludes is not looked for behind the link"""
        make(tmp_path / 'music', 'a/song', 'b/song')
        link(tmp_path / 'library', tmp_path / 'music')
        rules = ExcludeRules(paths=(tmp_path / 'music' / 'a',))

        for share, expected in (('music', ['b\\song']), ('library', ['a\\song', 'b\\song'])):
            assert files(read(tmp_path / share, rules=rules)) == expected

    def test_to_something_else(self, tmp_path: Path):
        make(tmp_path / 'data', 'aioslsk.db')
        make(tmp_path / 'music', 'aioslsk.db', 'lock', 'album/song')

        assert self.read(tmp_path, 'music', data=tmp_path / 'data') == ['aioslsk.db', 'album\\song', 'lock']

    def test_no_file_is_resolved_by_itself(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        make(tmp_path / 'music', *(f'{number}/song' for number in range(20)))
        resolved: list[Path] = []
        resolve = Path.resolve

        def counted(path: Path, strict: bool = False) -> Path:
            resolved.append(path)
            return resolve(path, strict)

        monkeypatch.setattr(Path, 'resolve', counted)

        assert len(self.read(tmp_path, 'music', data=tmp_path / 'data')) == 20
        assert len(resolved) < 10


class TestMount:
    def test_a_real_one(self, tmp_path: Path):
        """Whatever this system has"""
        mount = mount_of(tmp_path)

        assert mount is not None and not is_unmounted(tmp_path, mount)
        assert tmp_path.resolve().is_relative_to(mount)
        assert is_unmounted(tmp_path, str(tmp_path.resolve()))

    def test_a_link_that_leads_to_another_place_now(self, tmp_path: Path):
        """Somebody changed it, that is not a disk that went away"""
        make(tmp_path, 'usb/music/a', 'home/music/a')
        link(tmp_path / 'link', tmp_path / 'home' / 'music')
        usb = str(tmp_path.resolve() / 'usb')

        assert is_unmounted(tmp_path / 'usb' / 'music', usb)
        assert not is_unmounted(tmp_path / 'link', usb)

    def test_the_nearest_one_behind_the_links(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        (tmp_path / 'usb' / 'music').mkdir(parents=True)
        link(tmp_path / 'link', tmp_path / 'usb' / 'music')
        mounts = {tmp_path.resolve(), tmp_path.resolve() / 'usb'}
        monkeypatch.setattr(os.path, 'ismount', lambda path: Path(path) in mounts)

        assert mount_of(tmp_path / 'link') == str(tmp_path.resolve() / 'usb')

    @pytest.mark.skipif(sys.platform != 'linux', reason="other systems have no such names")
    def test_a_path_that_is_no_text(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        odd = tmp_path / os.fsdecode(b'\xff')
        odd.mkdir()
        monkeypatch.setattr(os.path, 'ismount', lambda path: Path(path) == odd.resolve())

        assert mount_of(odd) is None
