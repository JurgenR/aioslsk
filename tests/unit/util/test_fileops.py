"""The calls that depend on the system"""

import os
from pathlib import Path
import sys

import pytest

from aioslsk._util import fileops
from aioslsk._util.fileops import LONG_PATH_LIMIT, FileOps, long_path, volume_type

LONG = Path('x' * 30).joinpath(*['folder-name-of-some-length'] * 10)
"""Longer than the limit that Windows has for a path"""


class TestLongPath:
    def test_a_short_path_is_as_it_is(self, tmp_path: Path):
        assert long_path(tmp_path / 'a') == str(tmp_path / 'a')

    @pytest.mark.skipif(sys.platform == 'win32', reason="the prefix is for Windows")
    def test_nothing_is_added_on_other_systems(self, tmp_path: Path):
        path = tmp_path.joinpath(*['x' * 50] * 8)

        assert len(str(path)) > LONG_PATH_LIMIT
        assert long_path(path) == str(path)

    @pytest.mark.skipif(sys.platform != 'win32', reason="Windows only")
    def test_a_long_path_gets_the_prefix(self, tmp_path: Path):
        path = tmp_path.joinpath(*['x' * 50] * 8)

        assert len(str(path)) > LONG_PATH_LIMIT
        assert long_path(path) == '\\\\?\\' + os.path.abspath(path)

    @pytest.mark.skipif(sys.platform != 'win32', reason="Windows only")
    def test_a_prefixed_path_is_left_alone(self):
        assert long_path(Path('\\\\?\\C:\\' + 'x' * 300)).count('?') == 1

    @pytest.mark.skipif(sys.platform != 'win32', reason="Windows only")
    def test_a_file_can_be_made_and_written_below_the_old_limit(self, tmp_path: Path):
        ops = FileOps()
        folder = tmp_path.joinpath(*['x' * 50] * 8)
        ops.makedirs(folder)
        path = folder / 'track.flac'
        assert len(str(path)) > LONG_PATH_LIMIT

        fd = ops.open_new(path)
        ops.write(fd, b'data')
        ops.close(fd)

        assert ops.stat_size(path) == 4


class TestHide:
    @pytest.mark.skipif(sys.platform == 'win32', reason="a dot is enough elsewhere")
    def test_nothing_happens_on_other_systems(self, tmp_path: Path):
        FileOps().hide(tmp_path)

    @pytest.mark.skipif(sys.platform != 'win32', reason="Windows only")
    def test_the_hidden_attribute_is_set(self, tmp_path: Path):
        import ctypes

        FileOps().hide(tmp_path)

        attributes = ctypes.windll.kernel32.GetFileAttributesW(str(tmp_path))  # type: ignore[attr-defined]
        assert attributes & fileops.FILE_ATTRIBUTE_HIDDEN

    @pytest.mark.skipif(sys.platform != 'win32', reason="Windows only")
    def test_a_folder_that_is_not_there_is_not_an_error(self, tmp_path: Path):
        FileOps().hide(tmp_path / 'nothing')


class TestDirectorySync:
    @pytest.mark.skipif(sys.platform != 'win32', reason="Windows only")
    def test_syncing_a_folder_does_nothing_on_windows(self, tmp_path: Path):
        FileOps().fsync_dir(tmp_path)

    @pytest.mark.skipif(sys.platform == 'win32', reason="Windows has no such call")
    def test_syncing_a_folder_works_elsewhere(self, tmp_path: Path):
        FileOps().fsync_dir(tmp_path)


class TestRename:
    @pytest.mark.skipif(sys.platform != 'win32', reason="Windows only")
    def test_a_name_that_is_taken_is_never_replaced(self, tmp_path: Path):
        (tmp_path / 'a').write_bytes(b'a')
        (tmp_path / 'b').write_bytes(b'b')

        with pytest.raises(FileExistsError):
            FileOps().rename(tmp_path / 'a', tmp_path / 'b')

        assert (tmp_path / 'b').read_bytes() == b'b'

    def test_a_free_name_is_taken(self, tmp_path: Path):
        (tmp_path / 'a').write_bytes(b'a')

        FileOps().rename(tmp_path / 'a', tmp_path / 'b')

        assert (tmp_path / 'b').read_bytes() == b'a'


class TestFsync:
    def test_a_closed_file_can_be_synced(self, tmp_path: Path):
        # On Windows only a file that is open for writing can be flushed
        path = tmp_path / 'a'
        path.write_bytes(b'data')

        FileOps().fsync_path(path)

    def test_a_file_that_is_not_there_is_an_error(self, tmp_path: Path):
        with pytest.raises(FileNotFoundError):
            FileOps().fsync_path(tmp_path / 'nothing')


class TestVolume:
    @pytest.mark.skipif(sys.platform != 'win32', reason="only Windows is asked")
    def test_windows_tells_what_it_is(self, tmp_path: Path):
        assert volume_type(tmp_path) in ('NTFS', 'REFS')

    @pytest.mark.parametrize(
        ('name', 'renumbers'), [('FAT', True), ('FAT32', True), ('EXFAT', True), ('NTFS', False), ('', False)]
    )
    def test_where_a_moved_file_gets_another_number(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str, renumbers: bool
    ):
        monkeypatch.setattr(fileops, 'volume_type', lambda path: name)

        assert FileOps().renumbers(tmp_path) is renumbers
