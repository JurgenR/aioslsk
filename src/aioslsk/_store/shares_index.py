"""The files that are shared, and finding them

A file is stored under the path that others see inside its share: the name of
the share itself is not part of it, so a share can be renamed without touching
its files. The search looks at that path too

Changes come in chunks. A chunk says for which generation of the share it was
made, and it is dropped when the share has changed since: a file that was
excluded in the meantime does not come back

The terms are made again when the layout or the tokenizer is another than the
ones they were made with. That goes in chunks as well, from the first file to
the last, and the place where it is is stored with every chunk. Files after
that place are not in the terms, so whatever is added meanwhile is found when
the rebuilding gets there
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Generator, Iterable, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from functools import partial
import logging
from pathlib import Path
import sqlite3
from typing import TypeVar

from .db import Database, store_error
from .postings import (
    LAYOUT_VERSION,
    LAYOUTS,
    Postings,
    Scope,
    add_terms,
    best_layout,
    create_vocabulary,
    remove_unused_terms,
)
from .search_query import SearchQuery, matcher, plan
from .tokenizer import fingerprint, tokenize

__all__ = [
    'ChunkResult',
    'FileAttributes',
    'ScannedFile',
    'ShareCounts',
    'SharesIndex',
    'StoredFile',
    'StoredShare',
]

logger = logging.getLogger(__name__)

T = TypeVar('T')

REMOTE_SEPARATOR: str = '\\'
CHUNK_FILES: int = 500
"""Files in one transaction where the index decides itself"""
FILE_COLUMNS: str = (
    "f.id, d.share_id, d.remote_path, d.local_path, f.name, f.local_name, f.size, f.modified, f.attributes"
)
FOLDERS_PER_ROW: int = 5000
"""Names of folders that are read as one row. Taking a row apart holds up the
event loop"""
JOIN: str = '/'
"""Between values that are read as one row, no system allows it in a name

Python lets other threads go first at every row that it reads. While they are
busy each row can take milliseconds, so a list of many files is not read by row
"""
ListedFile = tuple[int, str, int, bytes]
"""What others are told of a file: the position of its folder in what was asked
for, the name, the size and the attributes. See :class:`StoredFile`"""
META_LAYOUT: str = 'search_layout'
META_FINGERPRINT: str = 'search_fingerprint'
META_POSITION: str = 'search_position'
"""The last file that is in the terms, only there while they are rebuilt"""
META_REMOVED: str = 'search_removed'
"""Files that were removed since the vocabulary was tidied"""
META_EXTRACTOR: str = 'extractor_version'
TIDY_SHARE: int = 10
"""The vocabulary is tidied when one file was removed for this many that are
there
"""
MAX_SEARCH_STEPS: int = 5_000_000
"""Instructions of SQLite that one search may take. The budget only counts the
candidates that are found, and not the work of finding them. This many take
about 110 ms, a normal search takes a few thousand
"""
STEPS_PER_CHECK: int = 1000


@dataclass(frozen=True, slots=True)
class ScannedFile:
    """A file as a scan found it

    :param folder: the folder inside the share as others see it, empty for the
        share itself
    :param local_folder: the folder on disk relative to the share, as a path of
        this system, when it is not ``folder`` with other separators
    :param local_name: the name on disk, when it is not ``name``
    :param modified: nanoseconds since the epoch
    """

    folder: str
    name: str
    size: int
    modified: int
    local_folder: str | None = None
    local_name: str | None = None


@dataclass(frozen=True, slots=True)
class FileAttributes:
    """The attributes that were read from a file, as they go to a peer. The
    other fields say which file was read, see :class:`ScannedFile`

    :param attributes: a file that has none, or that cannot be read, has an
        empty value: it was tried and is not tried again until it changes
    """

    file_id: int
    size: int
    modified: int
    attributes: bytes
    local_folder: str | None = None
    local_name: str | None = None


@dataclass(frozen=True, slots=True)
class StoredFile:
    """A file of the index, see :class:`ScannedFile`"""

    id: int
    share_id: int
    folder: str
    local_folder: str | None
    name: str
    local_name: str | None
    size: int
    modified: int
    attributes: bytes | None
    """``None`` while they were not read, empty when there are none"""

    @property
    def path(self) -> str:
        """The path inside the share as others see it"""
        return _join(self.folder, self.name)


@dataclass(frozen=True, slots=True)
class StoredShare:
    id: int
    path: str
    default_name: str | None
    """The name that was chosen for it, which stays the same"""
    scanned_at: float | None = None
    """When the last scan got to the end of it"""
    scanned_with: str | None = None
    """The rules that it was scanned with"""


@dataclass(frozen=True, slots=True)
class ShareCounts:
    folders: int
    files: int
    size: int


@dataclass(frozen=True, slots=True)
class ChunkResult:
    """What a chunk changed

    :param to_read: the files whose attributes were not read, which can be
        unchanged ones when an earlier scan did not get to them
    """

    added: int
    updated: int
    unchanged: int
    to_read: tuple[int, ...]


class SharesIndex:
    """The shared files in the database

    :param layout: how the terms are stored, the best one that SQLite has when
        it is not given
    """

    def __init__(self, database: Database, *, layout: Postings | None = None) -> None:
        self._database: Database = database
        self._postings: Postings = best_layout() if layout is None else layout

    @property
    def layout(self) -> str:
        return self._postings.name

    @property
    def data_directory(self) -> Path:
        """Where the database is"""
        return self._database.path.parent

    @property
    def install_id(self) -> str:
        """See :attr:`.Database.install_id`"""
        return self._database.install_id

    # The terms

    async def open(self) -> bool:
        """Bring the tables of the terms in order, to be called before anything
        else. The files can be used after it, also when it returns ``False``

        :return: whether the terms are complete. If not, searches miss files
            until :meth:`rebuild` is done
        """
        return await self._write(self._prepare)

    async def rebuild(self) -> None:
        """Make the terms that are missing. It can be stopped at any time and
        goes on where it was
        """
        while not await self._write(self._rebuild_chunk):
            pass

    def _prepare(self, connection: sqlite3.Connection) -> bool:
        wanted = {META_LAYOUT: f'{self._postings.name}:{LAYOUT_VERSION}', META_FINGERPRINT: fingerprint()}
        if all(_get_meta(connection, key) == value for key, value in wanted.items()):
            return _get_meta(connection, META_POSITION) is None

        for layout in LAYOUTS:
            try:
                layout.drop(connection)

            except sqlite3.OperationalError as exc:
                # Made by a SQLite that could do more than this one. It is
                # dropped when the layout is used again
                logger.debug("the terms in the layout %s stay : %s", layout.name, exc)

        create_vocabulary(connection)
        self._postings.create(connection)
        for key, value in wanted.items():
            _set_meta(connection, key, value)

        _delete_meta(connection, META_REMOVED)
        _set_meta(connection, META_POSITION, '0')
        if connection.execute("SELECT 1 FROM files LIMIT 1").fetchone() is not None:
            logger.info("the search terms are made again, with the layout %s", self._postings.name)
            return False

        _delete_meta(connection, META_POSITION)
        return True

    def _rebuild_chunk(self, connection: sqlite3.Connection) -> bool:
        position = _get_meta(connection, META_POSITION)
        if position is None:
            return True

        rows = connection.execute(
            """
            SELECT f.id, d.share_id, d.remote_path, f.name FROM files f CROSS JOIN folders d ON d.id = f.folder_id
            WHERE f.id > ? ORDER BY f.id LIMIT ?
            """,
            (int(position), CHUNK_FILES),
        ).fetchall()
        self._add_terms(connection, rows)
        if len(rows) < CHUNK_FILES:
            _delete_meta(connection, META_POSITION)
            logger.info("the search terms are complete")
            return True

        _set_meta(connection, META_POSITION, str(rows[-1][0]))
        return False

    async def tidy(self) -> bool:
        """Take the terms that no file has any more out of the vocabulary, when
        enough files were removed for that. Meant for after a scan, searches go
        on during it

        :return: whether there was enough to do
        """

        def find_removed(connection: sqlite3.Connection) -> int:
            removed = _removed(connection)
            files = connection.execute("SELECT total(files) FROM shares").fetchone()[0]
            return removed if removed * TIDY_SHARE >= files else 0

        removed = await self._read(find_removed)
        if not removed:
            return False

        def tidy(connection: sqlite3.Connection, after: int) -> int | None:
            following = remove_unused_terms(connection, self._postings, after, CHUNK_FILES)
            if following is None:
                # What was removed in the meantime counts for the next time
                _set_meta(connection, META_REMOVED, str(_removed(connection) - removed))

            return following

        position: int | None = 0
        while position is not None:
            position = await self._write(partial(tidy, after=position))

        return True

    def _add_terms(self, connection: sqlite3.Connection, files: Iterable[tuple[int, int, str, str]]) -> None:
        """:param files: the id, share, folder and name of each"""
        rows = [
            (file_id, share_id, frozenset(tokenize(_join(folder, name)))) for file_id, share_id, folder, name in files
        ]
        if not rows:
            return

        add_terms(connection, frozenset().union(*(terms for _, _, terms in rows)))
        self._postings.add(connection, rows)

    # The shares

    async def shares(self) -> tuple[StoredShare, ...]:
        def read(connection: sqlite3.Connection) -> tuple[StoredShare, ...]:
            rows = connection.execute("SELECT id, path, default_name, scanned_at, scanned_with FROM shares ORDER BY id")
            return tuple(StoredShare(*row) for row in rows)

        return await self._read(read)

    async def set_scanned(self, share_id: int, moment: float, rules: str) -> None:
        """Remember when a scan got to the end of a share, and with which rules"""

        def store(connection: sqlite3.Connection) -> None:
            connection.execute(
                "UPDATE shares SET scanned_at = ?, scanned_with = ? WHERE id = ?", (moment, rules, share_id)
            )

        await self._write(store)

    async def forget_rules(self, share_id: int) -> None:
        """A share was not scanned with any rules yet, its files are known"""

        def store(connection: sqlite3.Connection) -> None:
            connection.execute("UPDATE shares SET scanned_with = NULL WHERE id = ?", (share_id,))

        await self._write(store)

    async def mount(self, share_id: int) -> str | None:
        """Where the disk was mounted that the files of a share were found on"""

        def read(connection: sqlite3.Connection) -> str | None:
            row = connection.execute("SELECT mount FROM shares WHERE id = ?", (share_id,)).fetchone()
            return None if row is None or row[0] is None else str(row[0])

        return await self._read(read)

    async def set_mount(self, share_id: int, mount: str | None) -> None:
        """Remember where the disk is mounted that a share is on, ``None`` to
        forget it
        """

        def store(connection: sqlite3.Connection) -> None:
            connection.execute("UPDATE shares SET mount = ? WHERE id = ?", (mount, share_id))

        await self._write(store)

    async def set_default_names(self, names: Mapping[int, str]) -> None:
        """Remember the names that were chosen, by the id of the share"""

        def store(connection: sqlite3.Connection) -> None:
            connection.executemany(
                "UPDATE shares SET default_name = ? WHERE id = ?",
                [(name, share_id) for share_id, name in names.items()],
            )

        await self._write(store)

    async def add_share(self, path: str, rules: str | None = None) -> int:
        """Add a share, or find the one that exists with this path

        :param rules: what a new one is said to be scanned with
        :return: its id, which is never given to another share
        """

        def add(connection: sqlite3.Connection) -> int:
            connection.execute("INSERT OR IGNORE INTO shares (path, scanned_with) VALUES (?, ?)", (path, rules))
            return int(connection.execute("SELECT id FROM shares WHERE path = ?", (path,)).fetchone()[0])

        return await self._write(add)

    async def remove_share(self, share_id: int) -> None:
        """Forget a share and its files, a part at a time. The chunks that were
        made for it before are dropped. It goes on where it was when it is
        asked again
        """
        await self.next_generation(share_id)

        def remove(connection: sqlite3.Connection) -> bool:
            rows = connection.execute(
                """
                SELECT f.id, d.id, f.size FROM folders d CROSS JOIN files f ON f.folder_id = d.id
                WHERE d.share_id = ? LIMIT ?
                """,
                (share_id, CHUNK_FILES),
            ).fetchall()
            self._delete_files(connection, share_id, rows)
            if len(rows) == CHUNK_FILES:
                return False

            connection.execute("DELETE FROM folders WHERE share_id = ?", (share_id,))
            connection.execute("DELETE FROM shares WHERE id = ?", (share_id,))
            return True

        while not await self._write(remove):
            pass

    async def next_generation(self, share_id: int) -> int | None:
        """Start a new generation: what was made for the ones before is dropped

        :return: the generation, ``None`` when there is no such share
        """

        def increase(connection: sqlite3.Connection) -> int | None:
            connection.execute("UPDATE shares SET generation = generation + 1 WHERE id = ?", (share_id,))
            return _generation(connection, share_id)

        return await self._write(increase)

    async def counts(self) -> dict[int, ShareCounts]:
        """What there is in each share that has files"""

        def count(connection: sqlite3.Connection) -> dict[int, ShareCounts]:
            rows = connection.execute("SELECT id, folders, files, size FROM shares WHERE files > 0")
            return {share_id: ShareCounts(folders, files, size) for share_id, folders, files, size in rows}

        return await self._read(count)

    # Changing the files

    async def store_files(self, share_id: int, generation: int, files: Sequence[ScannedFile]) -> ChunkResult | None:
        """Store what a scan found, in one transaction

        A file with the size and the time that are known is left as it is. One
        that changed, or that is another file on disk, loses its attributes

        :return: ``None`` when the share is of another generation, then nothing
            was stored
        """

        def store(connection: sqlite3.Connection) -> ChunkResult | None:
            if _generation(connection, share_id) != generation:
                return None

            return self._store_files(connection, share_id, files)

        return await self._write(store)

    def _store_files(self, connection: sqlite3.Connection, share_id: int, files: Sequence[ScannedFile]) -> ChunkResult:
        folders: dict[str, int] = {}
        added: list[tuple[int, int, str, str]] = []
        to_read: list[int] = []
        updated = 0
        unchanged = 0
        new_folders = 0
        size = 0
        for file in files:
            folder_id = folders.get(file.folder)
            if folder_id is None:
                folder_id, is_new = _folder_id(connection, share_id, file)
                folders[file.folder] = folder_id
                new_folders += is_new

            row = connection.execute(
                "SELECT id, attributes IS NULL, size, modified, local_name FROM files WHERE folder_id = ? AND name = ?",
                (folder_id, file.name),
            ).fetchone()
            if row is None:
                cursor = connection.execute(
                    "INSERT INTO files (folder_id, name, local_name, size, modified) VALUES (?, ?, ?, ?, ?)",
                    (folder_id, file.name, file.local_name, file.size, file.modified),
                )
                assert cursor.lastrowid is not None
                added.append((cursor.lastrowid, share_id, file.folder, file.name))
                to_read.append(cursor.lastrowid)
                size += file.size

            elif tuple(row[2:]) == (file.size, file.modified, file.local_name):
                unchanged += 1
                if row[1]:
                    to_read.append(int(row[0]))

            else:
                connection.execute(
                    "UPDATE files SET size = ?, modified = ?, local_name = ?, attributes = NULL WHERE id = ?",
                    (file.size, file.modified, file.local_name, row[0]),
                )
                updated += 1
                to_read.append(int(row[0]))
                size += file.size - row[2]

        # While the terms are rebuilt, what is new comes after the place where
        # that is
        if _get_meta(connection, META_POSITION) is None:
            self._add_terms(connection, added)

        _add_to_counts(connection, share_id, new_folders, len(added), size)
        return ChunkResult(len(added), updated, unchanged, tuple(to_read))

    async def remove_files(self, share_id: int, generation: int | None, file_ids: Collection[int]) -> int | None:
        """Forget files of a share, in one transaction

        :param generation: the one that they were found in, ``None`` when they
            have to go whatever it is now
        :return: how many there were, ``None`` when the share is of another
            generation
        """

        def remove(connection: sqlite3.Connection) -> int | None:
            if generation is not None and _generation(connection, share_id) != generation:
                return None

            owned = [
                row
                for file_id in set(file_ids)
                if (
                    row := connection.execute(
                        "SELECT f.id, d.id, f.size FROM files f JOIN folders d ON d.id = f.folder_id "
                        "WHERE f.id = ? AND d.share_id = ?",
                        (file_id, share_id),
                    ).fetchone()
                )
            ]
            self._delete_files(connection, share_id, owned)
            return len(owned)

        return await self._write(remove)

    async def remove_folder(self, share_id: int, folder: str) -> None:
        """Forget everything in a folder of a share, a part at a time. What was
        made for the share before is dropped
        """
        await self.next_generation(share_id)

        def remove(connection: sqlite3.Connection) -> bool:
            rows = connection.execute(
                """
                SELECT f.id, d.id, f.size FROM folders d CROSS JOIN files f ON f.folder_id = d.id
                WHERE d.share_id = ?1 AND d.remote_path = ?2
                UNION ALL
                SELECT f.id, d.id, f.size FROM folders d CROSS JOIN files f ON f.folder_id = d.id
                WHERE d.share_id = ?1 AND d.remote_path >= ?3 AND d.remote_path < ?4
                LIMIT ?5
                """,
                (share_id, folder, *_below(folder), CHUNK_FILES),
            ).fetchall()
            self._delete_files(connection, share_id, rows)
            return len(rows) < CHUNK_FILES

        while not await self._write(remove):
            pass

    def _delete_files(
        self, connection: sqlite3.Connection, share_id: int, files: Collection[tuple[int, int, int]]
    ) -> None:
        """Delete files of a share, given with their folder and size, and the
        folders that have no files after it
        """
        if not files:
            return

        self._postings.delete(connection, [file_id for file_id, _, _ in files])
        connection.executemany("DELETE FROM files WHERE id = ?", ((file_id,) for file_id, _, _ in files))
        emptied = connection.executemany(
            "DELETE FROM folders WHERE id = ?1 AND NOT EXISTS (SELECT 1 FROM files WHERE folder_id = ?1)",
            ((folder_id,) for folder_id in {folder_id for _, folder_id, _ in files}),
        ).rowcount
        _add_to_counts(connection, share_id, -emptied, -len(files), -sum(size for _, _, size in files))
        _set_meta(connection, META_REMOVED, str(_removed(connection) + len(files)))

    # The attributes

    async def store_attributes(
        self, share_id: int, generation: int, attributes: Sequence[FileAttributes]
    ) -> int | None:
        """Store attributes that were read, except for the files that are gone
        or that changed since in the index. Whether a file changed on disk while
        it was read is for the caller to check

        :return: how many were stored, ``None`` when the share is of another
            generation
        """

        def store(connection: sqlite3.Connection) -> int | None:
            if _generation(connection, share_id) != generation:
                return None

            return sum(
                connection.execute(
                    """
                    UPDATE files SET attributes = ?
                    WHERE id = ? AND size = ? AND modified = ? AND local_name IS ? AND EXISTS (
                        SELECT 1 FROM folders d
                        WHERE d.id = files.folder_id AND d.share_id = ? AND d.local_path IS ?
                    )
                    """,
                    (
                        entry.attributes,
                        entry.file_id,
                        entry.size,
                        entry.modified,
                        entry.local_name,
                        share_id,
                        entry.local_folder,
                    ),
                ).rowcount
                for entry in attributes
            )

        return await self._write(store)

    async def forget_attributes(self, share_id: int) -> int | None:
        """Forget the attributes of a share, a part at a time, so the next scan
        reads all of them. What is still being read for it is dropped

        :return: the new generation, ``None`` when there is no such share
        """
        generation = await self.next_generation(share_id)

        def forget(connection: sqlite3.Connection, folder: str, name: str) -> tuple[str, str] | None:
            rows = connection.execute(
                """
                SELECT f.id, d.remote_path, f.name FROM folders d CROSS JOIN files f ON f.folder_id = d.id
                WHERE d.share_id = ? AND d.remote_path >= ? AND (d.remote_path > ? OR f.name > ?)
                ORDER BY d.remote_path, f.name LIMIT ?
                """,
                (share_id, folder, folder, name, CHUNK_FILES),
            ).fetchall()
            connection.executemany("UPDATE files SET attributes = NULL WHERE id = ?", ((row[0],) for row in rows))
            return (str(rows[-1][1]), str(rows[-1][2])) if len(rows) == CHUNK_FILES else None

        position: tuple[str, str] | None = ('', '')
        while position is not None:
            position = await self._write(partial(forget, folder=position[0], name=position[1]))

        return generation

    async def extractor_version(self) -> str | None:
        """Which version read the attributes, see :meth:`use_extractor`"""
        return await self._read(lambda connection: _get_meta(connection, META_EXTRACTOR))

    async def use_extractor(self, version: str) -> bool:
        """Say which version reads the attributes. When it is another than the
        last one, all attributes are forgotten. To be called before a scan

        The version is stored after that is done, so when it is stopped it
        starts again the next time

        :return: whether it is another version
        """
        if await self.extractor_version() == version:
            return False

        for share in await self.shares():
            await self.forget_attributes(share.id)

        await self._write(lambda connection: _set_meta(connection, META_EXTRACTOR, version))
        return True

    # Finding files

    def find(self, share_id: int, path: str) -> StoredFile | None:
        """The file with this path inside a share, compared exactly. This is a
        read on the event loop
        """
        folder, _, name = path.rpartition(REMOTE_SEPARATOR)
        row = self._database.connection.execute(
            f"""
            SELECT {FILE_COLUMNS} FROM folders d JOIN files f ON f.folder_id = d.id
            WHERE d.share_id = ? AND d.remote_path = ? AND f.name = ?
            """,
            (share_id, folder, name),
        ).fetchone()
        return None if row is None else StoredFile(*row)

    async def folders(self, share_id: int) -> list[str]:
        """The folders of a share that have files, ordered by their path"""

        def read(connection: sqlite3.Connection) -> list[str]:
            folders: list[str] = []
            while True:
                # The share itself is a folder without a name
                after, last = ('>', folders[-1]) if folders else ('>=', '')
                (joined,) = connection.execute(
                    f"""
                    SELECT group_concat(remote_path, ?) FROM (
                        SELECT remote_path FROM folders WHERE share_id = ? AND remote_path {after} ?
                        ORDER BY remote_path LIMIT ?
                    )
                    """,
                    (JOIN, share_id, last, FOLDERS_PER_ROW),
                ).fetchone()
                if joined is None:
                    return folders

                folders += str(joined).split(JOIN)

        return await self._read(read)

    async def encode_folders(
        self, folders: Sequence[tuple[int, str]], encode: Callable[[Iterable[ListedFile]], T]
    ) -> T:
        """Give the files of folders to a function, in the thread that reads
        them. A folder that is not there any more has no files

        :param folders: the id of the share and the folder in it, some
            hundreds at most
        :param encode: gets the files in the order of the folders, and by name
            inside a folder. They can be gone through once
        """
        wanted = ', '.join(['(?, ?, ?)'] * len(folders))
        sql = f"""
            WITH wanted (position, share_id, folder) AS (VALUES {wanted})
            SELECT group_concat(position || '{JOIN}' || name || '{JOIN}' || size || '{JOIN}' || attributes, '{JOIN}')
            FROM (
                SELECT w.position, f.name, f.size, hex(coalesce(f.attributes, '')) AS attributes
                FROM wanted w CROSS JOIN folders d ON d.share_id = w.share_id AND d.remote_path = w.folder
                CROSS JOIN files f ON f.folder_id = d.id
                ORDER BY w.position, f.name
            )
        """
        values = [value for position, folder in enumerate(folders) for value in (position, *folder)]

        def read(connection: sqlite3.Connection) -> T:
            joined = connection.execute(sql, values).fetchone()[0] if folders else None
            fields = iter(() if joined is None else str(joined).split(JOIN))
            # Each takes the next field in turn. This is a loop over all files,
            # and it has no Python code for every file
            return encode(zip(map(int, fields), fields, map(int, fields), map(bytes.fromhex, fields), strict=True))

        return await self._read(read)

    async def files_in(self, share_id: int, folders: Sequence[str]) -> dict[str, dict[str, int]]:
        """The ids of the files directly in each folder, by name"""

        def read(connection: sqlite3.Connection) -> dict[str, dict[str, int]]:
            return {
                folder: {
                    str(name): int(file_id)
                    for name, file_id in connection.execute(
                        """
                        SELECT f.name, f.id FROM folders d CROSS JOIN files f ON f.folder_id = d.id
                        WHERE d.share_id = ? AND d.remote_path = ?
                        """,
                        (share_id, folder),
                    )
                }
                for folder in folders
            }

        return await self._read(read)

    async def files(self, share_id: int, *, after: int, limit: int) -> list[StoredFile]:
        """A page of the files of a share, in the order of their ids

        :param after: the last id of the page before it, 0 for the first page
        """

        def read(connection: sqlite3.Connection) -> list[StoredFile]:
            rows = connection.execute(
                f"""
                SELECT {FILE_COLUMNS} FROM files f CROSS JOIN folders d ON d.id = f.folder_id
                WHERE f.id > ? AND d.share_id = ? ORDER BY f.id LIMIT ?
                """,
                (after, share_id, limit),
            )
            return [StoredFile(*row) for row in rows]

        return await self._read(read)

    async def unread_files(self, share_id: int, *, after: StoredFile | None, limit: int) -> list[StoredFile]:
        """A page of the files of a share whose attributes were not read, a
        folder at a time

        :param after: the last file of the page before it
        """
        folder, name = ('', '') if after is None else (after.folder, after.name)

        def read(connection: sqlite3.Connection) -> list[StoredFile]:
            rows = connection.execute(
                f"""
                SELECT {FILE_COLUMNS} FROM folders d CROSS JOIN files f ON f.folder_id = d.id
                WHERE d.share_id = ?1 AND d.remote_path >= ?2 AND f.attributes IS NULL
                AND (d.remote_path > ?2 OR f.name > ?3)
                ORDER BY d.remote_path, f.name LIMIT ?4
                """,
                (share_id, folder, name, limit),
            )
            return [StoredFile(*row) for row in rows]

        return await self._read(read)

    async def files_by_id(self, file_ids: Sequence[int]) -> list[StoredFile]:
        """The files with these ids that are still there"""

        def read(connection: sqlite3.Connection) -> list[StoredFile]:
            sql = f"SELECT {FILE_COLUMNS} FROM files f JOIN folders d ON d.id = f.folder_id WHERE f.id = ?"
            rows = (connection.execute(sql, (file_id,)).fetchone() for file_id in file_ids)
            return [StoredFile(*row) for row in rows if row is not None]

        return await self._read(read)

    async def list_folder(self, share_id: int, folder: str) -> tuple[StoredFile, ...] | None:
        """The files in a folder of a share, by name

        :return: ``None`` when there is no such folder. One that only has other
            folders has no files
        """

        def read(connection: sqlite3.Connection) -> tuple[StoredFile, ...] | None:
            rows = connection.execute(
                f"""
                SELECT {FILE_COLUMNS} FROM folders d JOIN files f ON f.folder_id = d.id
                WHERE d.share_id = ? AND d.remote_path = ? ORDER BY f.name
                """,
                (share_id, folder),
            ).fetchall()
            if rows:
                return tuple(StoredFile(*row) for row in rows)

            below = "SELECT 1 FROM folders WHERE share_id = ? AND remote_path >= ? AND remote_path < ? LIMIT 1"
            return () if connection.execute(below, (share_id, *_below(folder))).fetchone() else None

        return await self._read(read)

    async def search(
        self,
        query: SearchQuery,
        *,
        shares: Collection[int],
        limit: int,
        budget: int,
        accept: Callable[[StoredFile], bool] | None = None,
    ) -> list[StoredFile]:
        """The files that match a query

        :param shares: the shares to look in
        :param limit: how many files to return at most
        :param budget: how many candidates in those shares to compare with the
            query. With more candidates than this there may be files that match
            and are not returned, and the same goes for a search that takes
            more than :data:`MAX_SEARCH_STEPS`
        :param accept: the last check on a file that matches, called in the
            thread of the search
        """
        asked = plan(query)
        if not query.asks or asked.impossible or not shares or limit <= 0 or budget <= 0:
            return []

        def run(connection: sqlite3.Connection) -> list[StoredFile]:
            found: list[StoredFile] = []
            with _one_view(connection), _limited(connection, MAX_SEARCH_STEPS):
                candidates = self._postings.candidates(connection, asked, _scope(connection, shares))
                if candidates is None:
                    return found

                sql, parameters = candidates
                matches = matcher(query)
                # The shares are part of the query, so files that somebody may
                # not see do not use up the budget
                cursor = connection.execute(
                    f"""
                    SELECT {FILE_COLUMNS} FROM ({sql}) c
                    CROSS JOIN files f ON f.id = c.id CROSS JOIN folders d ON d.id = f.folder_id
                    WHERE d.share_id IN ({', '.join('?' * len(shares))}) LIMIT ?
                    """,
                    [*parameters, *shares, budget],
                )
                try:
                    for row in cursor:
                        file = StoredFile(*row)
                        if matches(file.path) and (accept is None or accept(file)):
                            found.append(file)
                            if len(found) == limit:
                                break

                finally:
                    cursor.close()

            return found

        try:
            return await self._database.read_search(run)

        except sqlite3.Error as exc:
            raise store_error(exc) from exc

    # The database

    async def _write(self, fn: Callable[[sqlite3.Connection], T]) -> T:
        return await self._database.write(fn, bulk=True)

    async def _read(self, fn: Callable[[sqlite3.Connection], T]) -> T:
        try:
            return await self._database.read_listing(fn)

        except sqlite3.Error as exc:
            raise store_error(exc) from exc


def _add_to_counts(connection: sqlite3.Connection, share_id: int, folders: int, files: int, size: int) -> None:
    if folders or files or size:
        connection.execute(
            "UPDATE shares SET folders = folders + ?, files = files + ?, size = size + ? WHERE id = ?",
            (folders, files, size, share_id),
        )


def _scope(connection: sqlite3.Connection, shares: Collection[int]) -> Scope:
    files: dict[int, int] = dict(connection.execute("SELECT id, files FROM shares"))
    others = tuple(share_id for share_id in files if share_id not in shares)
    seen = sum(files.get(share_id, 0) for share_id in shares)
    return Scope(tuple(shares), others, seen >= sum(files.get(share_id, 0) for share_id in others))


def _below(folder: str) -> tuple[str, str]:
    """The first path of the folders in a folder, and the first one after them"""
    # The separator is followed by ] in the order of the characters
    return (folder + REMOTE_SEPARATOR, folder + ']') if folder else ('', '\U0010ffff')


def _join(folder: str, name: str) -> str:
    return f'{folder}{REMOTE_SEPARATOR}{name}' if folder else name


@contextmanager
def _one_view(connection: sqlite3.Connection) -> Generator[None]:
    """Read everything from the same moment, whatever is written meanwhile"""
    connection.execute("BEGIN")
    try:
        yield

    finally:
        connection.execute("ROLLBACK")


@contextmanager
def _limited(connection: sqlite3.Connection, steps: int) -> Generator[None]:
    """End the block quietly when its queries take more steps than this. SQLite
    counts roughly, and what FTS5 does inside is not counted
    """
    left = steps

    def check() -> bool:
        nonlocal left
        left -= STEPS_PER_CHECK
        return left < 0

    connection.set_progress_handler(check, STEPS_PER_CHECK)
    try:
        yield

    except sqlite3.OperationalError:
        if left >= 0:
            raise

        logger.debug("a search was ended after %d steps", steps)

    finally:
        connection.set_progress_handler(None, 0)


def _folder_id(connection: sqlite3.Connection, share_id: int, file: ScannedFile) -> tuple[int, bool]:
    """The folder of a file, and whether it was made for it"""
    row = connection.execute(
        "SELECT id, local_path FROM folders WHERE share_id = ? AND remote_path = ?", (share_id, file.folder)
    ).fetchone()
    if row is None:
        cursor = connection.execute(
            "INSERT INTO folders (share_id, remote_path, local_path) VALUES (?, ?, ?)",
            (share_id, file.folder, file.local_folder),
        )
        assert cursor.lastrowid is not None
        return cursor.lastrowid, True

    folder_id = int(row[0])
    if row[1] != file.local_folder:
        # Another folder on disk, so all of its files are other files
        connection.execute("UPDATE folders SET local_path = ? WHERE id = ?", (file.local_folder, folder_id))
        connection.execute("UPDATE files SET attributes = NULL WHERE folder_id = ?", (folder_id,))

    return folder_id, False


def _removed(connection: sqlite3.Connection) -> int:
    return int(_get_meta(connection, META_REMOVED) or 0)


def _generation(connection: sqlite3.Connection, share_id: int) -> int | None:
    row = connection.execute("SELECT generation FROM shares WHERE id = ?", (share_id,)).fetchone()
    return None if row is None else int(row[0])


def _get_meta(connection: sqlite3.Connection, key: str) -> str | None:
    row = connection.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    return None if row is None else str(row[0])


def _set_meta(connection: sqlite3.Connection, key: str, value: str) -> None:
    connection.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)", (key, value))


def _delete_meta(connection: sqlite3.Connection, key: str) -> None:
    connection.execute("DELETE FROM meta WHERE key = ?", (key,))
