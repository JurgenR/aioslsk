"""The index of the shared files, with each layout of the search terms"""

from collections.abc import AsyncIterator, Collection
import itertools
from pathlib import Path
import re
import sqlite3

from hypothesis import HealthCheck, given, settings, strategies as st
import pytest
import pytest_asyncio

from aioslsk._model.errors import StoreError
from aioslsk._store import postings, shares_index
from aioslsk._store.db import Database
from aioslsk._store.postings import LAYOUTS, Postings
from aioslsk._store.search_query import SearchQuery
from aioslsk._store.shares_index import (
    ChunkResult,
    FileAttributes,
    ListedFile,
    ScannedFile,
    ShareCounts,
    SharesIndex,
    StoredShare,
)
from aioslsk._util.config_view import ConfigView

PLAIN = LAYOUTS[-1]
BUDGET = 10_000


@pytest.fixture(params=LAYOUTS, ids=lambda layout: layout.name)
def layout(request: pytest.FixtureRequest) -> Postings:
    if not request.param.supported():
        pytest.skip(f"this SQLite does not have {request.param.name}")

    return request.param


@pytest_asyncio.fixture
async def database(tmp_path: Path) -> AsyncIterator[Database]:
    database = Database(ConfigView.fixed(tmp_path / 'data'))
    await database.open()
    yield database
    await database.close()


@pytest_asyncio.fixture
async def index(database: Database, layout: Postings) -> AsyncIterator[SharesIndex]:
    index = SharesIndex(database, layout=layout)
    assert await index.open()
    yield index
    if database.is_open:
        # Whatever a test did, the totals are the ones of the files
        assert await index.counts() == await counted(database)


@pytest_asyncio.fixture
async def share(index: SharesIndex) -> int:
    return await index.add_share('/music')


def scanned(path: str, *, size: int = 10, modified: int = 1, **fields) -> ScannedFile:
    folder, _, name = path.rpartition('\\')
    return ScannedFile(folder, name, size, modified, **fields)


async def store(index: SharesIndex, share: int, *paths: str, generation: int = 1) -> dict[str, int]:
    """Store files, gives their ids"""
    assert await index.store_files(share, generation, [scanned(path) for path in paths]) is not None
    return {path: found.id for path in paths if (found := index.find(share, path)) is not None}


async def search(
    index: SharesIndex, query: str, shares: Collection[int], *, limit: int = 1000, budget: int = BUDGET
) -> list[str]:
    found = await index.search(SearchQuery.parse(query), shares=shares, limit=limit, budget=budget)
    return sorted(file.path for file in found)


async def counted(database: Database) -> dict[int, ShareCounts]:
    """What there is in each share, by looking at every file"""

    def read(connection: sqlite3.Connection) -> dict[int, ShareCounts]:
        assert connection.execute("SELECT count(*) FROM shares WHERE files = 0 AND (folders OR size)").fetchone() == (
            0,
        )
        rows = connection.execute(
            "SELECT share_id, count(DISTINCT d.id), count(f.id), sum(f.size) "
            "FROM folders d LEFT JOIN files f ON f.folder_id = d.id GROUP BY share_id"
        )
        return {row[0]: ShareCounts(*row[1:]) for row in rows}

    return await database.read_listing(read)


async def terms_of(database: Database, layout: Postings, term: str) -> set[int]:
    """The files that the layout itself has for a term"""
    query = postings.SearchPlan((term,), (), ())

    def read(connection: sqlite3.Connection) -> set[int]:
        shares = tuple(row[0] for row in connection.execute("SELECT id FROM shares"))
        candidates = layout.candidates(connection, query, postings.Scope(shares))
        return set() if candidates is None else {row[0] for row in connection.execute(*candidates)}

    return await database.read_search(read)


class TestShares:
    async def test_a_share_is_found_by_its_path(self, index: SharesIndex):
        first = await index.add_share('/music')
        second = await index.add_share('/video')

        assert await index.add_share('/music') == first
        assert await index.shares() == (StoredShare(first, '/music', None), StoredShare(second, '/video', None))

    async def test_a_name_that_was_chosen(self, index: SharesIndex, share: int):
        await index.set_default_names({share: 'Music'})

        assert await index.shares() == (StoredShare(share, '/music', 'Music'),)

    async def test_a_folder_that_is_removed(self, index: SharesIndex, share: int, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setattr(shares_index, 'CHUNK_FILES', 2)
        await store(index, share, 'a\\1', 'a\\2', 'a\\b\\3', 'a\\b\\4', 'a\\b\\5', 'ab\\6', 'A\\7', '8')

        await index.remove_folder(share, 'a')

        assert await search(index, '3', {share}) == []
        assert (await index.counts())[share].files == 3
        assert await index.list_folder(share, 'a') is None
        assert await index.store_files(share, 1, [scanned('a\\1')]) is None

    async def test_a_removed_share_takes_only_its_own_files(
        self, index: SharesIndex, share: int, monkeypatch: pytest.MonkeyPatch
    ):
        monkeypatch.setattr(shares_index, 'CHUNK_FILES', 2)
        other = await index.add_share('/video')
        await store(index, share, *(f'a\\song {n}' for n in range(5)))
        await store(index, other, 'a\\song')

        await index.remove_share(share)

        assert [stored.id for stored in await index.shares()] == [other]
        assert await index.counts() == {other: ShareCounts(1, 1, 10)}
        assert await search(index, 'song', {share, other}) == ['a\\song']

    async def test_a_share_that_comes_back_has_another_id(self, index: SharesIndex, share: int):
        await index.remove_share(share)

        assert await index.add_share('/music') != share
        assert await index.store_files(share, 1, [scanned('a')]) is None

    async def test_counts(self, index: SharesIndex, share: int):
        await index.store_files(share, 1, [scanned('a\\x', size=1), scanned('a\\y', size=2), scanned('z', size=4)])

        assert await index.counts() == {share: ShareCounts(folders=2, files=3, size=7)}

    async def test_counts_after_changes(self, index: SharesIndex, share: int):
        other = await index.add_share('/video')
        await store(index, other, 'a\\x')
        ids = await store(index, share, 'a\\x', 'a\\y', 'a\\b\\z', 'c')

        await index.store_files(share, 1, [scanned('a\\x', size=3), scanned('a\\y'), scanned('new\\x', size=0)])
        assert (await index.counts())[share] == ShareCounts(folders=4, files=5, size=33)

        # Some are gone already, or are asked for twice
        await index.remove_files(share, 1, [ids['a\\x'], ids['a\\x'], ids['c']])
        await index.remove_files(share, 1, [ids['a\\x']])
        assert (await index.counts())[share] == ShareCounts(folders=3, files=3, size=20)

        await index.remove_folder(share, 'a')
        assert await index.counts() == {share: ShareCounts(1, 1, 0), other: ShareCounts(1, 1, 10)}

    async def test_counts_of_a_chunk_that_failed(
        self, index: SharesIndex, share: int, layout: Postings, monkeypatch: pytest.MonkeyPatch
    ):
        await store(index, share, 'a')

        def fail(*args: object) -> None:
            raise sqlite3.OperationalError("disk full")

        with monkeypatch.context() as patch:
            patch.setattr(layout, 'add', fail)
            with pytest.raises(StoreError):
                await index.store_files(share, 1, [scanned('b'), scanned('c')])

        assert (await index.counts())[share].files == 1


class TestStoring:
    async def test_what_a_chunk_changed(self, index: SharesIndex, share: int):
        ids = await store(index, share, 'a\\same', 'a\\bigger', 'a\\newer')
        await index.store_attributes(share, 1, [FileAttributes(file_id, 10, 1, b'abc') for file_id in ids.values()])

        result = await index.store_files(
            share,
            1,
            [scanned('a\\same'), scanned('a\\bigger', size=11), scanned('a\\newer', modified=2), scanned('a\\new')],
        )

        assert result is not None
        assert (result.added, result.updated, result.unchanged) == (1, 2, 1)
        new = index.find(share, 'a\\new')
        assert new is not None
        assert set(result.to_read) == {new.id, ids['a\\bigger'], ids['a\\newer']}

    async def test_a_chunk_of_an_old_generation_is_dropped(self, index: SharesIndex, share: int):
        ids = await store(index, share, 'kept')

        assert await index.next_generation(share) == 2

        assert await index.store_files(share, 1, [scanned('late')]) is None
        assert await index.remove_files(share, 1, ids.values()) is None
        assert index.find(share, 'late') is None
        assert index.find(share, 'kept') is not None
        assert await search(index, 'late', {share}) == []

    async def test_the_generation_of_no_share(self, index: SharesIndex):
        assert await index.next_generation(99) is None

    async def test_removed_files_are_not_found(self, index: SharesIndex, share: int):
        ids = await store(index, share, 'a\\song', 'b\\song')

        assert await index.remove_files(share, 1, [ids['a\\song'], 999]) == 1

        assert await search(index, 'song', {share}) == ['b\\song']
        assert await index.list_folder(share, 'a') is None

    async def test_files_of_another_share_are_not_removed(self, index: SharesIndex, share: int):
        other = await index.add_share('/video')
        ids = await store(index, share, 'song')

        assert await index.remove_files(other, 1, ids.values()) == 0
        assert index.find(share, 'song') is not None

    async def test_names_on_disk(self, index: SharesIndex, share: int):
        await index.store_files(share, 1, [scanned('a_b\\c_d', local_folder='a\\b', local_name='c\\d')])

        found = index.find(share, 'a_b\\c_d')

        assert found is not None
        assert (found.local_folder, found.local_name) == ('a\\b', 'c\\d')


class TestAttributes:
    async def test_they_are_kept_until_the_file_changes(self, index: SharesIndex, share: int):
        ids = await store(index, share, 'song')
        assert await index.store_attributes(share, 1, [FileAttributes(ids['song'], 10, 1, b'abc')]) == 1

        await store(index, share, 'song')
        kept = index.find(share, 'song')
        await index.store_files(share, 1, [scanned('song', size=11)])
        changed = index.find(share, 'song')

        assert kept is not None and kept.attributes == b'abc'
        assert changed is not None and changed.attributes is None

    @pytest.mark.parametrize('size, modified', [(11, 1), (10, 2)])
    async def test_they_are_not_stored_for_a_file_that_changed(
        self, index: SharesIndex, share: int, size: int, modified: int
    ):
        ids = await store(index, share, 'song')

        assert await index.store_attributes(share, 1, [FileAttributes(ids['song'], size, modified, b'abc')]) == 0

    async def test_they_do_not_bring_a_file_back(self, index: SharesIndex, share: int):
        ids = await store(index, share, 'song')
        await index.remove_files(share, 1, ids.values())

        assert await index.store_attributes(share, 1, [FileAttributes(ids['song'], 10, 1, b'abc')]) == 0
        assert index.find(share, 'song') is None

    async def test_a_scan_that_was_stopped_is_finished_by_the_next(
        self, tmp_path: Path, database: Database, index: SharesIndex, share: int, layout: Postings
    ):
        """The files are stored before their attributes are read"""
        ids = await store(index, share, 'new', 'read', 'without')
        done = [FileAttributes(ids['read'], 10, 1, b'abc'), FileAttributes(ids['without'], 10, 1, b'')]
        await index.store_attributes(share, 1, done)
        await database.close()

        database = Database(ConfigView.fixed(tmp_path / 'data'))
        await database.open()
        try:
            index = SharesIndex(database, layout=layout)
            await index.open()
            files = [scanned(path) for path in ids]
            again = await index.store_files(share, 1, files)
            await index.store_attributes(share, 1, [FileAttributes(ids['new'], 10, 1, b'def')])
            finished = await index.store_files(share, 1, files)

        finally:
            await database.close()

        assert again == ChunkResult(added=0, updated=0, unchanged=3, to_read=(ids['new'],))
        assert finished == ChunkResult(added=0, updated=0, unchanged=3, to_read=())

    async def test_they_are_dropped_for_an_old_generation(self, index: SharesIndex, share: int):
        ids = await store(index, share, 'song')
        await index.next_generation(share)
        read = [FileAttributes(ids['song'], 10, 1, b'abc')]

        assert await index.store_attributes(share, 1, read) is None
        assert await index.store_attributes(share, 2, read) == 1

    async def test_they_are_dropped_for_a_file_of_another_share(self, index: SharesIndex, share: int):
        other = await index.add_share('/video')
        ids = await store(index, share, 'song')

        assert await index.store_attributes(other, 1, [FileAttributes(ids['song'], 10, 1, b'abc')]) == 0

    @pytest.mark.parametrize('before, after', [({}, {'local_name': 'b'}), ({}, {'local_folder': 'b'})])
    async def test_another_file_on_disk_with_the_same_name(
        self, index: SharesIndex, share: int, before: dict[str, str], after: dict[str, str]
    ):
        await index.store_files(share, 1, [scanned('a\\song', **before)])
        found = index.find(share, 'a\\song')
        assert found is not None
        old = FileAttributes(found.id, 10, 1, b'old', **before)
        assert await index.store_attributes(share, 1, [old]) == 1

        replaced = await index.store_files(share, 1, [scanned('a\\song', **after)])

        assert replaced is not None and replaced.to_read == (found.id,)
        assert await index.store_attributes(share, 1, [old]) == 0
        assert await index.store_attributes(share, 1, [FileAttributes(found.id, 10, 1, b'new', **after)]) == 1

    async def test_another_extractor_reads_everything_again(
        self, index: SharesIndex, share: int, monkeypatch: pytest.MonkeyPatch
    ):
        monkeypatch.setattr(shares_index, 'CHUNK_FILES', 2)
        paths = ['a', 'b', 'x\\a', 'x\\b', 'x\\c', 'y\\a', 'z\\a']
        ids = await store(index, share, *paths)
        read = [FileAttributes(file_id, 10, 1, b'abc') for file_id in ids.values()]

        assert await index.use_extractor('1')
        assert await index.store_attributes(share, 2, read) == len(paths)
        assert not await index.use_extractor('1')
        assert await index.use_extractor('2')

        assert await index.store_attributes(share, 2, read) is None
        again = await index.store_files(share, 3, [scanned(path) for path in paths])
        assert again is not None and set(again.to_read) == set(ids.values())

    async def test_a_change_of_extractor_that_was_stopped(
        self, index: SharesIndex, share: int, monkeypatch: pytest.MonkeyPatch
    ):
        other = await index.add_share('/video')
        await index.use_extractor('1')
        for each in (share, other):
            ids = await store(index, each, 'song', generation=2)
            await index.store_attributes(each, 2, [FileAttributes(ids['song'], 10, 1, b'abc')])

        with monkeypatch.context() as patch:
            forget = index.forget_attributes

            async def fail_for_the_other(share_id: int) -> int | None:
                if share_id == other:
                    raise StoreError("stopped")

                return await forget(share_id)

            patch.setattr(index, 'forget_attributes', fail_for_the_other)
            with pytest.raises(StoreError):
                await index.use_extractor('2')

        assert await index.use_extractor('2')
        left = [index.find(each, 'song') for each in (share, other)]
        assert [file.attributes for file in left if file] == [None, None]


class TestFolders:
    async def test_the_files_of_a_folder(self, index: SharesIndex, share: int):
        await store(index, share, 'a\\2', 'a\\1', 'a\\b\\3', 'root')

        async def names(folder: str) -> list[str] | None:
            files = await index.list_folder(share, folder)
            return None if files is None else [file.name for file in files]

        assert await names('a') == ['1', '2']
        assert await names('') == ['root']
        assert await names('A') is None

    async def test_a_folder_with_only_folders(self, index: SharesIndex, share: int):
        await store(index, share, 'a\\b\\1', 'ab\\1')

        assert await index.list_folder(share, 'a') == ()
        assert await index.list_folder(share, '') == ()
        assert await index.list_folder(share, 'a\\b\\c') is None


class TestListing:
    """Folders and their files as they go in a list of all shares"""

    async def test_the_files_of_many_folders(self, index: SharesIndex, share: int):
        other = await index.add_share('/other')
        ids = await store(index, share, 'b\\2', 'b\\10', 'b\\1', 'a\\é, "x" | 1', 'root')
        await store(index, other, 'b\\other')
        await index.store_attributes(share, 1, [FileAttributes(ids['b\\2'], 10, 1, b'\x00/\xff')])

        listed = await index.encode_folders(
            [(share, 'b'), (share, 'gone'), (other, 'b'), (share, ''), (share, 'a')], list
        )

        assert listed == [
            [ListedFile('1', 10, b''), ListedFile('10', 10, b''), ListedFile('2', 10, b'\x00/\xff')],
            [],
            [ListedFile('other', 10, b'')],
            [ListedFile('root', 10, b'')],
            [ListedFile('é, "x" | 1', 10, b'')],
        ]
        assert await index.encode_folders([], list) == []

    async def test_the_folders(self, index: SharesIndex, share: int):
        assert await index.folders(share) == []

        await store(index, share, 'root')
        assert await index.folders(share) == ['']

        await store(index, share, 'b\\2', 'a\\b\\3', 'a\\1')
        assert await index.folders(share) == ['', 'a', 'a\\b', 'b']

    @pytest.mark.parametrize('per_row', [1, 2, 4, 5])
    async def test_the_folders_are_read_in_parts(
        self, index: SharesIndex, share: int, monkeypatch: pytest.MonkeyPatch, per_row: int
    ):
        monkeypatch.setattr(shares_index, 'FOLDERS_PER_ROW', per_row)
        other = await index.add_share('/other')
        await store(index, share, 'root', 'b\\2', 'a\\b\\3', 'a\\1')
        await store(index, other, 'c\\1')

        assert await index.folders(share) == ['', 'a', 'a\\b', 'b']

    async def test_it_is_not_read_by_row(self, index: SharesIndex, share: int, monkeypatch: pytest.MonkeyPatch):
        """Every row can take milliseconds while other threads are busy"""
        await store(index, share, *[f'{folder}\\{name}' for folder in range(20) for name in range(20)])
        rows = 0

        def count(cursor: sqlite3.Cursor, row: tuple) -> tuple:
            nonlocal rows
            rows += 1
            return row

        read = index._read

        async def counted_read(job):
            def run(connection: sqlite3.Connection):
                connection.row_factory = count
                try:
                    return job(connection)

                finally:
                    connection.row_factory = None

            return await read(run)

        monkeypatch.setattr(index, '_read', counted_read)
        folders = [(share, folder) for folder in await index.folders(share)]
        listed = await index.encode_folders(folders, list)

        assert [len(files) for files in listed] == [20] * 20
        # One more to see that there are no more folders
        assert rows == 3


class TestSearch:
    async def test_only_the_shares_that_are_asked_for(self, index: SharesIndex, share: int):
        other = await index.add_share('/video')
        await store(index, share, 'song a')
        await store(index, other, 'song b')

        assert await search(index, 'song', {other}) == ['song b']
        assert await search(index, 'song', set()) == []

    async def test_the_folders_are_searched_too(self, index: SharesIndex, share: int):
        await store(index, share, 'Artist\\Album\\song', 'Other\\song')

        assert await search(index, 'song artist', {share}) == ['Artist\\Album\\song']

    async def test_a_wildcard_needs_one_of_its_words(self, index: SharesIndex, share: int):
        await store(index, share, 'tester', 'faster', 'tester faster', 'test')

        assert await search(index, '*ster', {share}) == ['faster', 'tester', 'tester faster']

    async def test_an_exclusion_with_a_sign_keeps_the_word(self, index: SharesIndex, share: int):
        await store(index, share, 'live foo', 'live foo! bar', 'live')

        assert await search(index, 'live -foo!', {share}) == ['live', 'live foo']
        assert await search(index, 'live -foo', {share}) == ['live']

    async def test_words_of_the_query_language_are_only_words(self, index: SharesIndex, share: int):
        await store(index, share, 'and or not near', 'and')

        assert await search(index, 'NOT AND -xor', {share}) == ['and or not near']
        assert await search(index, '"and" near(', {share}) == []

    async def test_the_limit(self, index: SharesIndex, share: int):
        await store(index, share, *(f'song {n}' for n in range(20)))

        assert len(await search(index, 'song', {share}, limit=7)) == 7

    async def test_the_budget_counts_what_is_looked_at(self, index: SharesIndex, share: int):
        await store(index, share, *(f'a b {n}' for n in range(20)), 'a/b')

        assert await search(index, 'a/b', {share}) == ['a/b']
        assert await search(index, 'a/b', {share}, budget=20) == []

    async def test_no_budget(self, index: SharesIndex, share: int):
        await store(index, share, 'song')

        assert await search(index, 'song', {share}, budget=0) == []
        assert await search(index, 'song', {share}, budget=-1) == []

    async def test_files_of_other_shares_do_not_use_the_budget(self, index: SharesIndex, share: int):
        public = await index.add_share('/public')
        await store(index, share, *(f'song {n}' for n in range(20)))
        await store(index, public, 'song')

        assert await search(index, 'song', {public}, budget=1) == ['song']
        assert await search(index, '*ong', {public}, budget=1) == ['song']

    async def test_a_search_that_takes_too_long_gives_what_it_found(
        self, database: Database, index: SharesIndex, share: int, monkeypatch: pytest.MonkeyPatch
    ):
        await store(index, share, *(f'song {n}' for n in range(2000)))
        with monkeypatch.context() as patch:
            patch.setattr(shares_index, 'MAX_SEARCH_STEPS', 20_000)
            found = await search(index, 'song', {share}, limit=5000)

        assert 0 < len(found) < 2000
        # The next one is not limited by what this one took
        assert len(await search(index, 'song', {share}, limit=5000)) == 2000

    async def test_the_plain_layout_does_not_look_for_ever_without_finding(
        self, database: Database, monkeypatch: pytest.MonkeyPatch
    ):
        """No candidates come out of it, so the budget does not end it"""
        index = SharesIndex(database, layout=PLAIN)
        await index.open()
        share = await index.add_share('/music')
        await store(index, share, *(f'alpha {n}' for n in range(2000)), *(f'beta {n}' for n in range(2000)))
        await store(index, share, 'alpha beta')
        assert await search(index, 'alpha beta', {share}, budget=1) == ['alpha beta']

        monkeypatch.setattr(shares_index, 'MAX_SEARCH_STEPS', 10_000)

        assert await search(index, 'alpha beta', {share}, budget=1) == []

    async def test_a_file_is_found_once(self, index: SharesIndex, share: int):
        await store(index, share, 'one xa ya za', 'two xa')

        found = await index.search(SearchQuery.parse('*a'), shares={share}, limit=10, budget=2)

        assert len({file.id for file in found}) == len(found) == 2

    async def test_a_wildcard_for_too_many_words(self, index: SharesIndex, share: int, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setattr(postings, 'MAX_EXPANSION', 3)
        await store(index, share, *(f'{n}a' for n in range(10)), 'b')

        assert len(await search(index, '*a', {share})) == 10
        assert await search(index, '*a b', {share}) == []

    async def test_the_largest_query(self, index: SharesIndex, share: int):
        """As many wildcards with as many words as the plan lets through"""
        letters = 'abcdefghijklmnopqrstuvwxyzäöüßçñ'
        names = [' '.join(f'{n}{letter}' for letter in letters) for n in range(postings.MAX_EXPANSION)]
        await store(index, share, *names, 'other')

        query = ' '.join([*(f'*{letter}' for letter in letters), *(f'-x{n}' for n in range(500))])

        assert await search(index, query, {share}) == sorted(names)


CHARACTERS = 'aAbBiIıİsSſßéÉµμσςΣ1_-!. '
NAMES = st.lists(st.text(CHARACTERS + '\\', min_size=1, max_size=14), min_size=1, max_size=8, unique=True)
QUERIES = st.lists(
    st.builds(str.__add__, st.sampled_from(['', '', '*', '-']), st.text(CHARACTERS.strip(), min_size=1, max_size=5)),
    min_size=1,
    max_size=4,
).map(' '.join)


def is_word(char: str) -> bool:
    return char.isalnum()


def expected_match(query: str, path: str) -> bool:
    """The meaning of a query written out, character by character"""

    def has(term: str, wildcard: bool) -> bool:
        for start in range(len(path) - len(term) + 1):
            end = start + len(term)
            if (
                all(re.fullmatch(re.escape(a), b, re.IGNORECASE) for a, b in zip(term, path[start:end], strict=True))
                and (wildcard or start == 0 or not is_word(path[start - 1]))
                and (end == len(path) or not is_word(path[end]))
            ):
                return True

        return False

    asked = False
    for term in query.split():
        if not any(map(is_word, term)):
            continue

        if term[0] == '-':
            if has(term[1:], False):
                return False

            continue

        asked = True
        if not (has(term[1:], True) if term[0] == '*' else has(term, False)):
            return False

    return asked


@settings(deadline=None, max_examples=150, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(names=NAMES, queries=st.lists(QUERIES, min_size=1, max_size=8))
async def test_a_search_finds_what_the_query_means(index: SharesIndex, names: list[str], queries: list[str]):
    share = await index.add_share('/fuzz')
    try:
        await store(index, share, *names)
        for query in queries:
            expected = sorted(path for path in set(map(_stored, names)) if expected_match(query, path))
            assert await search(index, query, {share}) == expected, query

    finally:
        await index.remove_share(share)


def _stored(name: str) -> str:
    """A name that starts with the separator has the share as its folder"""
    folder, _, file = name.rpartition('\\')
    return f'{folder}\\{file}' if folder else file


class TestUnreadFiles:
    @staticmethod
    async def pages(index: SharesIndex, share: int, limit: int) -> list[list[str]]:
        pages = []
        after = None
        while files := await index.unread_files(share, after=after, limit=limit):
            pages.append([file.path for file in files])
            after = files[-1]

        return pages

    async def test_a_page_at_a_time(self, index: SharesIndex, share: int):
        other = await index.add_share('/other')
        await store(index, other, 'a\\1', 'z')
        ids = await store(index, share, 'b\\2', 'root', 'a\\1', 'b\\1', 'a\\c\\1', 'a\\2')
        read = [FileAttributes(ids['a\\2'], 10, 1, b'')]
        assert await index.store_attributes(share, 1, read) is not None

        everything = ['root', 'a\\1', 'a\\c\\1', 'b\\1', 'b\\2']
        for limit in (1, 2, 100):
            pages = await self.pages(index, share, limit)
            assert [path for page in pages for path in page] == everything
            assert all(len(page) <= limit for page in pages)

    async def test_it_goes_on_when_what_it_gave_is_read_or_gone(self, index: SharesIndex, share: int):
        ids = await store(index, share, 'a\\1', 'a\\2', 'b\\1')
        (first,) = await index.unread_files(share, after=None, limit=1)
        await index.remove_files(share, 1, [ids['a\\1']])

        following = await index.unread_files(share, after=first, limit=5)

        assert [file.path for file in following] == ['a\\2', 'b\\1']

    async def test_only_the_share_is_looked_at(self, database: Database, index: SharesIndex, share: int):
        """Neither the files of others nor the ones that were read, and nothing
        is sorted
        """
        plans: list[str] = []

        original = database.read_listing

        async def traced(fn):
            def run(connection: sqlite3.Connection):
                statements: list[str] = []
                connection.set_trace_callback(statements.append)
                try:
                    result = fn(connection)

                finally:
                    connection.set_trace_callback(None)

                for statement in statements:
                    plans.extend(row[3] for row in connection.execute(f"EXPLAIN QUERY PLAN {statement}"))

                return result

            return await original(run)

        database.read_listing = traced  # type: ignore[method-assign]
        try:
            await index.unread_files(share, after=None, limit=5)

        finally:
            database.read_listing = original  # type: ignore[method-assign]

        assert len(plans) == 2, plans
        assert 'share_id=?' in plans[0]
        assert 'files_unread' in plans[1]


class TestSharesOfASearch:
    """Which files are looked at depends on the shares"""

    @pytest.mark.parametrize('query', ['song', 'song x', 'song -y', '*g', '*g x', 'song *y'])
    async def test_every_choice_of_shares(self, index: SharesIndex, monkeypatch: pytest.MonkeyPatch, query: str):
        # The wildcards stand for too many words, or not
        monkeypatch.setattr(postings, 'MAX_EXPANSION', 2)
        shares = [await index.add_share(f'/{n}') for n in range(3)]
        for share, files in zip(shares, (1, 3, 9), strict=True):
            names = [f'{share}\\{n} song {letter} {n}g' for n in range(files) for letter in 'xy']
            await store(index, share, *names)

        everything = await search(index, query, shares)
        assert everything
        for size in (1, 2):
            for some in itertools.combinations(shares, size):
                expected = [path for path in everything if int(path.partition('\\')[0]) in some]
                assert await search(index, query, some) == expected, some

    @pytest.mark.parametrize('query', ['song', 'song mp3', '*g', '*g mp3', 'song -other', '*x', '*x -other'])
    @pytest.mark.parametrize('place', ['before', 'after'])
    async def test_files_of_other_shares_are_not_gone_through(
        self, index: SharesIndex, monkeypatch: pytest.MonkeyPatch, query: str, place: str
    ):
        shares = [await index.add_share('/a'), await index.add_share('/b')]
        small, large = shares if place == 'after' else reversed(shares)
        for share, files in sorted([(small, 5), (large, 5000)]):
            await store(index, share, *(f'{n // 100}\\{n}x song.mp3' for n in range(files)))

        # One of the wildcards stands for too many words
        monkeypatch.setattr(postings, 'MAX_EXPANSION', 3)
        # Far too few to look at each of the files
        monkeypatch.setattr(shares_index, 'MAX_SEARCH_STEPS', 2000)

        assert len(await search(index, query, {small})) == 5


class TestTidying:
    async def test_terms_without_files_do_not_count_for_a_wildcard(
        self, database: Database, index: SharesIndex, share: int, monkeypatch: pytest.MonkeyPatch
    ):
        monkeypatch.setattr(postings, 'MAX_EXPANSION', 3)
        monkeypatch.setattr(shares_index, 'CHUNK_FILES', 4)
        await store(index, share, *(f'other {n}' for n in range(5)))
        for cycle in range(4):
            ids = await store(index, share, *(f'{cycle}x{n}a' for n in range(5)))
            await index.remove_files(share, 1, ids.values())

        await store(index, share, 'zza')
        # The wildcard stands for too many terms, so everything is a candidate
        assert await search(index, '*a', {share}, budget=5) == []

        assert await index.tidy()

        assert await search(index, '*a', {share}, budget=5) == ['zza']
        assert await search(index, 'other', {share}) == [f'other {n}' for n in range(5)]
        terms = await database.read_listing(
            lambda connection: {row[0] for row in connection.execute("SELECT reversed FROM search_terms")}
        )
        assert terms == {'rehto', '0', '1', '2', '3', '4', 'azz'}
        assert not await index.tidy()

    async def test_a_few_removed_files_are_not_worth_it(self, index: SharesIndex, share: int):
        ids = await store(index, share, *(f'song {n}' for n in range(30)))
        await index.remove_files(share, 1, [ids['song 1'], ids['song 2']])
        assert not await index.tidy()

        await index.remove_files(share, 1, [ids['song 3']])
        assert await index.tidy()

    async def test_a_term_that_comes_back(self, index: SharesIndex, share: int):
        ids = await store(index, share, 'song', 'other')
        await index.remove_files(share, 1, [ids['song']])
        await index.tidy()

        await store(index, share, 'song')

        assert await search(index, 'song', {share}) == ['song']


class TestRebuilding:
    async def test_the_terms_stay_when_nothing_changed(self, database: Database, index: SharesIndex, layout: Postings):
        assert await SharesIndex(database, layout=layout).open()

    async def test_another_tokenizer(
        self, database: Database, index: SharesIndex, share: int, layout: Postings, monkeypatch: pytest.MonkeyPatch
    ):
        monkeypatch.setattr(shares_index, 'CHUNK_FILES', 3)
        ids = await store(index, share, *(f'song {n}' for n in range(9)))
        monkeypatch.setattr(shares_index, 'fingerprint', lambda: 'another')
        again = SharesIndex(database, layout=layout)

        assert not await again.open()
        assert await search(again, 'song', {share}) == []
        await again.rebuild()

        assert await search(again, 'song', {share}) == sorted(ids)
        assert await SharesIndex(database, layout=layout).open()

    async def test_another_version_of_the_layout(
        self, database: Database, index: SharesIndex, share: int, layout: Postings, monkeypatch: pytest.MonkeyPatch
    ):
        await store(index, share, 'song')
        monkeypatch.setattr(shares_index, 'LAYOUT_VERSION', 99)
        again = SharesIndex(database, layout=layout)

        assert not await again.open()
        await again.rebuild()

        assert await search(again, 'song', {share}) == ['song']

    async def test_it_goes_on_where_it_was_while_files_change(
        self, database: Database, index: SharesIndex, share: int, layout: Postings, monkeypatch: pytest.MonkeyPatch
    ):
        monkeypatch.setattr(shares_index, 'CHUNK_FILES', 3)
        ids = await store(index, share, *(f'song {n}' for n in range(8)))
        monkeypatch.setattr(shares_index, 'fingerprint', lambda: 'another')
        stopped = SharesIndex(database, layout=layout)
        await stopped.open()
        assert not await database.write(stopped._rebuild_chunk)

        await stopped.remove_files(share, 1, [ids['song 0'], ids['song 7']])
        await store(stopped, share, 'song new')
        again = SharesIndex(database, layout=layout)
        assert not await again.open()
        await again.rebuild()

        left = {path for path in ids if path not in ('song 0', 'song 7')} | {'song new'}
        assert await search(again, 'song', {share}) == sorted(left)
        new = again.find(share, 'song new')
        assert new is not None
        assert await terms_of(database, layout, 'song') == {ids[path] for path in left if path in ids} | {new.id}

    async def test_another_layout(self, database: Database):
        for layout in [*LAYOUTS, *reversed(LAYOUTS)]:
            if not layout.supported():
                continue

            index = SharesIndex(database, layout=layout)
            if not await index.open():
                await index.rebuild()

            share = await index.add_share('/music')
            await store(index, share, 'a song')

            assert index.layout == layout.name
            assert await search(index, 'song', {share}) == ['a song']


async def test_terms_of_removed_files_are_gone_from_the_layout(
    database: Database, index: SharesIndex, share: int, layout: Postings
):
    ids = await store(index, share, 'song a', 'song b')
    await index.remove_files(share, 1, [ids['song a']])

    assert await terms_of(database, layout, 'song') == {ids['song b']}


async def test_a_failure_of_the_database(database: Database):
    index = SharesIndex(database, layout=PLAIN)

    with pytest.raises(StoreError):
        # The tables of the terms are only there after it is opened
        await index.search(SearchQuery.parse('song'), shares={1}, limit=1, budget=1)


def test_the_best_layout_is_the_first_that_works():
    assert postings.best_layout() == next(layout for layout in LAYOUTS if layout.supported())
    assert PLAIN.supported()
