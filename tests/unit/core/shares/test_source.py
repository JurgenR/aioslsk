"""Opening a shared file: what is on its place now has to be shared as well"""

import os
from pathlib import Path
import stat
import sys

import pytest

from aioslsk._core.shares import source
from aioslsk._core.shares.scanner import ScanTarget
from aioslsk._core.shares.source import NotSharedError, open_shared, why_excluded
from aioslsk._core.shares.walk import walk
from aioslsk._model.config import ExcludeRules

DATA = b'the contents'


@pytest.fixture
def share(tmp_path: Path) -> Path:
    directory = tmp_path / 'share'
    (directory / 'folder').mkdir(parents=True)
    (directory / 'folder' / 'song').write_bytes(DATA)
    (tmp_path / 'secret').write_bytes(DATA)
    return directory


def read(directory: Path, *parts: str, follow: bool = True, others: tuple[Path, ...] = (), **rules: object) -> bytes:
    exclude = rules.pop('exclude', ())
    """Read a file as an upload does. What the application is told about it has
    to be the same
    """
    target = ScanTarget(1, directory, exclude, ExcludeRules(**rules), follow, frozenset(others), None)  # type: ignore[arg-type]
    path = directory.joinpath(*parts)
    reason = why_excluded(target, path)
    try:
        with open_shared(target, path) as file:
            data = file.read()

    except NotSharedError as exc:
        assert reason is None or reason in str(exc)
        if reason is None:
            # Not because of a rule
            assert 'not a file' in str(exc) or 'replaced' in str(exc)

        raise

    assert reason is None
    return data


def link(path: Path, to: Path) -> None:
    try:
        path.symlink_to(to, target_is_directory=to.is_dir())

    except OSError as exc:
        if sys.platform != 'win32':
            raise

        pytest.skip(f"no links here : {exc}")


@pytest.mark.parametrize('follow', [True, False])
def test_a_file(share: Path, follow: bool):
    assert read(share, 'folder', 'song', follow=follow) == DATA


def test_a_directory_that_is_behind_a_link_itself(share: Path, tmp_path: Path):
    link(tmp_path / 'other', share)

    assert read(tmp_path / 'other', 'folder', 'song', follow=False) == DATA


@pytest.mark.parametrize('kind', ['file', 'folder'])
def test_a_link(share: Path, tmp_path: Path, kind: str):
    parts = ('link',) if kind == 'file' else ('link', 'secret')
    link(share / 'link', tmp_path / 'secret' if kind == 'file' else tmp_path)

    assert read(share, *parts) == DATA
    with pytest.raises(NotSharedError, match='behind a link'):
        read(share, *parts, follow=False)


def test_a_link_to_what_is_excluded(share: Path, tmp_path: Path):
    link(share / 'link', tmp_path / 'secret')

    with pytest.raises(NotSharedError, match='excluded'):
        read(share, 'link', paths=(tmp_path / 'secret',))


def test_a_link_into_another_share(share: Path, tmp_path: Path):
    other = tmp_path / 'other'
    other.mkdir()
    (other / 'private').write_bytes(DATA)
    link(share / 'link', other / 'private')

    with pytest.raises(NotSharedError, match='shared itself'):
        read(share, 'link', others=(other, tmp_path / 'gone'))


def test_a_link_inside_the_share(share: Path, tmp_path: Path):
    link(share / 'link', share / 'folder' / 'song')

    assert read(share, 'link', others=(tmp_path,)) == DATA


@pytest.mark.parametrize('rules', [{'names': ('song',)}, {'names': ('folder',)}, {'paths': ('folder/song',)}])
def test_what_the_rules_exclude(share: Path, rules: dict[str, tuple[str, ...]]):
    with pytest.raises(NotSharedError):
        read(share, 'folder', 'song', **rules)


def test_what_is_not_there(share: Path):
    with pytest.raises(FileNotFoundError):
        read(share, 'gone')


@pytest.mark.skipif(sys.platform == 'win32', reason="there are none")
def test_a_pipe(share: Path):
    os.mkfifo(share / 'pipe')

    with pytest.raises(NotSharedError, match='not a file'):
        read(share, 'pipe')


@pytest.mark.skipif(sys.platform == 'win32', reason="a directory cannot be opened there")
def test_a_directory_is_closed_again(share: Path, monkeypatch: pytest.MonkeyPatch):
    opened: list[int] = []
    system_open = os.open

    def recorded(path: Path, flags: int) -> int:
        opened.append(system_open(path, flags))
        return opened[-1]

    monkeypatch.setattr(os, 'open', recorded)

    with pytest.raises(NotSharedError, match='not a file'):
        read(share, 'folder')

    with pytest.raises(OSError):
        os.fstat(opened[0])


@pytest.mark.parametrize('name', ['folder', 'folder/song'])
def test_what_the_system_hides(share: Path, monkeypatch: pytest.MonkeyPatch, name: str):
    hidden = share / name
    if sys.platform == 'win32':
        import ctypes  # ruff: ignore[import-outside-top-level]

        assert ctypes.windll.kernel32.SetFileAttributesW(str(hidden), stat.FILE_ATTRIBUTE_HIDDEN)

    else:
        monkeypatch.setattr(source, 'is_hidden', lambda info: os.path.samestat(info, hidden.lstat()))

    with pytest.raises(NotSharedError, match='hidden'):
        read(share, 'folder', 'song')

    assert read(share, 'folder', 'song', hidden=False) == DATA


def test_a_file_that_is_replaced_while_it_opens(share: Path, monkeypatch: pytest.MonkeyPatch):
    # The other one is on the place when it is looked at
    opened = os.open(share / 'folder' / 'song', os.O_RDONLY)
    (share / 'other').write_bytes(DATA)
    monkeypatch.setattr(os, 'open', lambda path, flags: opened)

    with pytest.raises(NotSharedError, match='replaced'):
        read(share, 'other')


def test_a_folder_that_is_gone_after_the_file_is_opened(share: Path, monkeypatch: pytest.MonkeyPatch):
    # Whether it was a link is not known then
    lstat = Path.lstat

    def gone(path: Path) -> os.stat_result:
        if path == share / 'folder':
            raise FileNotFoundError(path)

        return lstat(path)

    monkeypatch.setattr(Path, 'lstat', gone)
    target = ScanTarget(1, share, (), ExcludeRules(), True, frozenset(), None)

    with pytest.raises(FileNotFoundError):
        open_shared(target, share / 'folder' / 'song')

    assert why_excluded(target, share / 'folder' / 'song') is None


@pytest.mark.parametrize('kind', ['excluded', 'shared', 'neither'])
def test_a_link_behind_another_one(share: Path, tmp_path: Path, kind: str):
    """A scan, an upload and what the application is told have to agree on
    what is between the two links
    """
    between, other = tmp_path / 'between', tmp_path / 'other'
    between.mkdir()
    other.mkdir()
    (other / 'song').write_bytes(DATA)
    link(between / 'second', other)
    link(share / 'first', between)
    target = ScanTarget(
        1,
        share,
        (),
        ExcludeRules(paths=(between,) if kind == 'excluded' else ()),
        True,
        frozenset({between} if kind == 'shared' else ()),
        None,
    )
    path = share / 'first' / 'second' / 'song'

    folders = walk(share, target.others, target.exclusions(), follow_symlinks=True, stopped=lambda: False)
    scanned = {file.name for folder in folders for file in folder.files if folder.folder.startswith('first')}

    if kind == 'neither':
        assert scanned == {'song'}
        assert why_excluded(target, path) is None
        open_shared(target, path).close()
        return

    assert scanned == set()
    assert why_excluded(target, path) is not None
    with pytest.raises(NotSharedError):
        open_shared(target, path)


class TestWhyExcluded:
    def why(self, path: Path, share: Path, *, follow: bool = True, others: tuple[Path, ...] = ()) -> str | None:
        return why_excluded(ScanTarget(1, share, (), ExcludeRules(), follow, frozenset(others), None), path)

    def test_what_is_not_there(self, share: Path):
        assert self.why(share / 'gone' / 'song', share) is None
        assert self.why(share / 'gone' / 'Thumbs.db', share) is not None

    def test_the_share_itself(self, share: Path):
        assert self.why(share, share) is None

    def test_a_link_to_another_share(self, share: Path, tmp_path: Path):
        other = tmp_path / 'other'
        other.mkdir()
        link(share / 'link', other)

        for path in (share / 'link', share / 'link' / 'gone'):
            assert 'shared itself' in (self.why(path, share, others=(other,)) or '')
            assert self.why(path, share) is None
            assert 'behind a link' in (self.why(path, share, follow=False) or '')

    def test_links_that_lead_to_each_other(self, share: Path):
        (share / 'gone').mkdir()
        link(share / 'one', share / 'two')
        link(share / 'two', share / 'one')

        # What it says differs between versions of Python
        self.why(share / 'one', share)


@pytest.mark.parametrize('name', ['aioslsk.db', 'aioslsk.db-wal', 'lock'])
@pytest.mark.parametrize('follow', [True, False])
def test_our_own_files_behind_a_shared_link(tmp_path: Path, name: str, follow: bool):
    data = tmp_path / 'data'
    data.mkdir()
    for file in (name, 'song'):
        (data / file).write_bytes(DATA)

    library = tmp_path / 'library'
    link(library, data)
    target = ScanTarget(1, library, (), ExcludeRules(), follow, frozenset(), None, data)

    with pytest.raises(NotSharedError, match='its own data'):
        open_shared(target, library / name)

    assert 'its own data' in (why_excluded(target, library / name) or '')
    assert why_excluded(target, library / 'song') is None
    with open_shared(target, library / 'song') as file:
        assert file.read() == DATA
