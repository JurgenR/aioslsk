"""Lists of shares in a temporary database"""

from __future__ import annotations

from collections import namedtuple
from collections.abc import AsyncIterator, Iterator
import os
from pathlib import Path
import random

import pytest

from aioslsk._model.errors import StoreError
from aioslsk._store import remote_shares
from aioslsk._store.remote_shares import RemoteShareFile, RemoteShareFiles
from aioslsk.protocol.errors import MalformedMessageError
from aioslsk.protocol.messages import PeerSharesReply
from aioslsk.protocol.primitives import Attribute, DirectoryData, FileData
from aioslsk.protocol.share_list import DirectoryPart, ShareListReader

Usage = namedtuple('Usage', 'total used free')


@pytest.fixture
async def files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[RemoteShareFiles]:
    monkeypatch.setattr(remote_shares.shutil, 'disk_usage', lambda path: Usage(0, 0, 10**12))
    files = RemoteShareFiles()
    await files.start(tmp_path)
    yield files
    for file in list(files._sizes):
        await file.close()

    await files.stop()
    assert os.listdir(tmp_path) == []


@pytest.fixture
async def file(files: RemoteShareFiles) -> RemoteShareFile:
    return await files.create()


def data(name: str) -> FileData:
    return FileData(1, name, 10, 'mp3', [Attribute(0, 320)])


def part(path: str, *names: str, number: int = 0, last: bool = True, locked: bool = False) -> DirectoryPart:
    return DirectoryPart(path, locked, number, last, len(names), b''.join(data(name).serialize() for name in names))


async def names(file: RemoteShareFile, directory: str, *, locked: bool = False) -> list[str]:
    found: list[str] = []
    for stored in await file.parts(directory, locked=locked):
        found.extend(f'{stored.path}/{entry.filename}' for entry in (await file.read([stored]))[0].files())

    return found


async def tree(file: RemoteShareFile, parent: str = '') -> dict[str, tuple[int, int, bool]]:
    found = {}
    for child in await file.directories(parent, None, None):
        path = f'{parent}\\{child.name}' if parent else child.name
        found[path] = child.files, child.locked_files, child.sent
        found.update(await tree(file, path))

    return found


class TestDirectories:
    async def test_directories_in_between_are_added(self, file: RemoteShareFile):
        added = await file.add(iter([[part('Music\\a\\b', '1', '2'), part('Other')]]))
        assert (added.directories, added.files, added.more, added.error) == (2, 2, False, None)
        assert await tree(file) == {
            'Music': (0, 0, False),
            'Music\\a': (0, 0, False),
            'Music\\a\\b': (2, 0, True),
            'Other': (0, 0, True),
        }

        await file.add(iter([[part('Music', '3')]]))
        assert (await tree(file))['Music'] == (1, 0, True)

    async def test_open_and_locked_files_of_one_directory(self, file: RemoteShareFile):
        await file.add(iter([[part('a', '1'), part('a', '2', '3', locked=True)]]))

        assert await tree(file) == {'a': (1, 2, True)}
        assert await names(file, 'a') == ['a/1']
        assert await names(file, 'a', locked=True) == ['a/2', 'a/3']

    async def test_ways_to_write_a_path(self, file: RemoteShareFile):
        """Separators too many are not in the tree, but they are in the path
        that a file is asked for with
        """
        await file.add(iter([[part('\\a\\\\b\\', '1'), part('a\\b', '2'), part('', '3')]]))

        assert await tree(file) == {'a': (0, 0, False), 'a\\b': (2, 0, True)}
        assert await names(file, 'a\\b\\') == ['\\a\\\\b\\/1', 'a\\b/2']
        assert await names(file, '') == ['/3']

    async def test_in_pages(self, file: RemoteShareFile):
        await file.add(iter([[part(f'a\\{name}') for name in 'dBéac']]))

        first = await file.directories('a', None, 2)
        rest = await file.directories('a', first[-1].name, None)
        assert [child.name for child in first + rest] == sorted('dBéac')
        assert await file.directories('a', None, 0) == []

    async def test_what_is_not_there(self, file: RemoteShareFile):
        await file.add(iter([[part('a\\b')]]))

        for path in ('b', 'a\\c', 'a\\b\\c', 'A'):
            assert await file.directories(path, None, None) == []
            assert await file.parts(path, locked=False) == []

    async def test_everything_below_one(self, file: RemoteShareFile):
        """In the order that it came, without what is locked"""
        await file.add(
            iter(
                [
                    [part('m\\a\\2', '1'), part('m\\ab', '2'), part('m\\a', '3', last=False)],
                    [part('m\\a', '4', number=1), part('m\\a\\2', '5', locked=True), part('m\\a\\1\\x\\', '6')],
                ]
            )
        )

        for path in ('m\\a', '\\m\\\\a\\'):
            parts = await file.parts_below(path)
            assert [stored.path for stored in parts] == ['m\\a\\2', 'm\\a', 'm\\a', 'm\\a\\1\\x\\']
            found = await file.read(parts)
            assert [entry.filename for read in found for entry in read.files()] == ['1', '3', '4', '6']

        assert await file.parts_below('m\\b') == []

    async def test_a_very_deep_path(self, file: RemoteShareFile):
        depth = 20_000
        await file.add(iter([[part('a\\' * depth + 'b', '1')]]))

        assert await names(file, 'a\\' * depth + 'b') == ['a\\' * depth + 'b/1']
        assert len(await file.parts_below('a')) == 1

    async def test_names_that_are_forgotten_are_found_again(
        self, file: RemoteShareFile, monkeypatch: pytest.MonkeyPatch
    ):
        monkeypatch.setattr(remote_shares, 'MAX_KNOWN', 3)
        paths = [f'{a}\\{b}\\{c}' for b in 'xyz' for a in 'abc' for c in '12']
        await file.add(iter([[part(path, 'f') for path in paths]]))

        assert {path for path, (_, _, sent) in (await tree(file)).items() if sent} == set(paths)
        assert len(await tree(file)) == 3 + 9 + 18


class TestParts:
    async def test_a_directory_is_there_when_all_of_it_is(self, file: RemoteShareFile):
        added = await file.add(iter([[part('a', '1', last=False)], [part('a', '2', number=1, last=False)]]))
        assert (added.directories, added.files) == (0, 0)
        assert await tree(file) == {}

        added = await file.add(iter([[part('a', '3', number=2), part('b', '4')]]))
        assert (added.directories, added.files) == (2, 4)
        assert await names(file, 'a') == ['a/1', 'a/2', 'a/3']
        assert await names(file, 'b') == ['b/4']

    async def test_a_batch_ends(self, file: RemoteShareFile):
        found = iter([[part(str(number))] for number in range(remote_shares.BATCH + 1)])

        assert (await file.add(found)).more
        assert len(await tree(file)) == remote_shares.BATCH
        assert not (await file.add(found)).more
        assert len(await tree(file)) == remote_shares.BATCH + 1

    async def test_what_came_before_damage_is_kept(self, file: RemoteShareFile):
        def found() -> Iterator[list[DirectoryPart]]:
            yield [part('a', '1')]
            raise MalformedMessageError("damaged")

        added = await file.add(found())

        assert isinstance(added.error, MalformedMessageError)
        assert (added.directories, added.more) == (1, False)
        assert await names(file, 'a') == ['a/1']

    async def test_the_same_as_the_whole_message(self, files: RemoteShareFiles):
        rng = random.Random(1)
        for _ in range(30):
            file = await files.create()
            sent = {
                locked: {
                    '\\'.join(rng.choices('abcd', k=rng.randint(1, 4))): [
                        data(f'{index}') for index in range(rng.randint(0, 30))
                    ]
                    for _ in range(rng.randint(0, 20))
                }
                for locked in (False, True)
            }
            open_, locked = ([DirectoryData(path, found) for path, found in sent[way].items()] for way in (False, True))
            payload = PeerSharesReply.Request(open_, locked_directories=locked).serialize()[8:]
            reader = ShareListReader(part_size=rng.choice([100, 1000, 100_000]))
            found = reader.feed(payload)
            while (await file.add(found)).more:
                pass

            for way in (False, True):
                for path, expected in sent[way].items():
                    assert await names(file, path, locked=way) == [f'{path}/{entry.filename}' for entry in expected]

            assert {path for path, (_, _, was_sent) in (await tree(file)).items() if was_sent} == {
                *sent[False],
                *sent[True],
            }
            await file.close()


class TestSpace:
    async def test_one_list(self, file: RemoteShareFile, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setattr(remote_shares, 'MAX_FILE_SIZE', 100_000)
        await file.add(iter([[part('a', '1')]]))

        found = iter([[part('b', 'x' * 60_000, 'y' * 60_000)]] * 9)
        added = await file.add(found)

        assert isinstance(added.error, StoreError) and '100000 bytes on disk' in str(added.error)
        assert (added.directories, added.files, added.more) == (remote_shares.BATCH, 2 * remote_shares.BATCH, False)
        assert len(await names(file, 'b')) == added.files

    async def test_all_lists_together(self, files: RemoteShareFiles, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setattr(remote_shares, 'MAX_TOTAL_SIZE', 200_000)
        big = part('b', 'x' * 60_000, 'y' * 60_000)
        one, two = await files.create(), await files.create()
        await one.add(iter([[big]]))
        assert 'the open lists' in str((await two.add(iter([[big]]))).error)

        await one.close()
        assert (await two.add(iter([[part('c')]]))).error is None

    async def test_an_empty_list_takes_space(self, files: RemoteShareFiles, file: RemoteShareFile):
        size = files._sizes[file]
        assert size > 0
        assert (await file.add(iter([[]]))).size == size

    async def test_a_file_that_could_not_be_deleted_still_takes_space(
        self, files: RemoteShareFiles, file: RemoteShareFile, monkeypatch: pytest.MonkeyPatch
    ):
        def refuse(path: Path, missing_ok: bool = False) -> None:
            raise PermissionError("in use")

        with monkeypatch.context() as patch:
            patch.setattr(Path, 'unlink', refuse)
            await file.close()

        assert file in files._sizes
        await file.close()
        assert file not in files._sizes

    async def test_the_disk(self, file: RemoteShareFile, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setattr(remote_shares.shutil, 'disk_usage', lambda path: Usage(0, 0, 10**9))

        assert 'free' in str((await file.add(iter([[part('a')]]))).error)

    async def test_a_disk_that_does_not_tell_how_full_it_is(
        self, file: RemoteShareFile, monkeypatch: pytest.MonkeyPatch
    ):
        """What was added is there and is counted, nothing more is added"""

        def fail(path: Path) -> Usage:
            raise OSError(5, 'the disk')

        monkeypatch.setattr(remote_shares.shutil, 'disk_usage', fail)

        added = await file.add(iter([[part('a', '1', '2')]]))

        assert (added.directories, added.files, added.more) == (1, 2, False)
        assert isinstance(added.error, StoreError) and 'the disk' in str(added.error)
        assert await tree(file) == {'a': (2, 0, True)}

    async def test_a_failure_of_the_database_undoes_the_batch(self, file: RemoteShareFile):
        await file.add(iter([[part('a', '1')]]))
        assert file._connection is not None
        pages = file._connection.execute("PRAGMA page_count").fetchone()[0]
        file._connection.execute(f"PRAGMA max_page_count = {pages + 2}")

        with pytest.raises(StoreError, match='full'):
            await file.add(iter([[part('b', '2'), part('c', 'x' * 60_000)]]))

        assert await tree(file) == {'a': (1, 0, True)}
        assert await names(file, 'a') == ['a/1']


class TestFiles:
    async def test_nothing_is_remembered_when_it_is_finished(self, file: RemoteShareFile):
        await file.add(iter([[part('a\\b')]]))
        assert file._known

        file.finish()

        assert not file._known
        assert await tree(file) == {'a': (0, 0, False), 'a\\b': (0, 0, True)}

    async def test_closing_deletes_the_file(self, file: RemoteShareFile, tmp_path: Path):
        directory = tmp_path / remote_shares.DIRECTORY_NAME
        await file.add(iter([[part('a')]]))
        assert len(list(directory.iterdir())) == 1

        await file.close()
        await file.close()

        assert list(directory.iterdir()) == []
        with pytest.raises(StoreError):
            await file.directories('', None, None)

    async def test_what_a_crash_left_is_deleted(self, tmp_path: Path):
        directory = tmp_path / remote_shares.DIRECTORY_NAME
        directory.mkdir()
        (directory / '1.db').write_text('')

        await RemoteShareFiles().start(tmp_path)

        assert not directory.exists()

    async def test_no_place_for_it(self, tmp_path: Path):
        files = RemoteShareFiles()
        await files.start(tmp_path)
        (tmp_path / remote_shares.DIRECTORY_NAME).write_text('in the way')

        with pytest.raises(StoreError):
            await files.create()
