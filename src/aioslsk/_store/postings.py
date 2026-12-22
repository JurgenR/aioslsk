"""Which files have a term, in the two layouts that SQLite can hold

FTS5 is used when it can delete a row without being given its text, which it
can since SQLite 3.43. Everywhere else a plain table does the same. The
vocabulary is a table that both share. It holds the terms in reverse, so the
terms that end with something are a range of its index

The layouts are asked for candidates in SQL, which the index reads only as far
as it needs. They know the share of each file, so a search does not go through
the files that somebody may not see
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
import sqlite3
from typing import Protocol

from .search_query import SearchPlan

__all__ = [
    'LAYOUTS',
    'Candidates',
    'FtsPostings',
    'PlainPostings',
    'Postings',
    'Scope',
    'TermRow',
    'add_terms',
    'best_layout',
    'create_vocabulary',
    'remove_unused_terms',
]

LAYOUT_VERSION: int = 2
"""Goes up when a layout holds something else, it is made again then"""
SHARE_MARK: str = '\ue000'
"""Starts the term that says in which share a file is. No word has it, it is not
a letter
"""
MAX_EXPANSION: int = 256
"""Terms that a wildcard stands for. One that stands for more does not select
candidates, the check of the results still looks at it
"""
RARITY_SAMPLE: int = 1000
"""Files up to which the plain layout counts how rare a term is"""
LAST_CHARACTER: str = '\U0010ffff'
MAX_LOOKUPS: int = 4
"""Terms that the plain layout looks up for a file one by one. With more it goes
through the terms of the file, which are few
"""

Candidates = tuple[str, list[object]]
"""A query that gives the ids of files, and its parameters"""

ALL_FILES: Candidates = ('SELECT id FROM files', [])

TermRow = tuple[int, int, frozenset[str]]
"""The id of a file, the id of its share and its terms"""


@dataclass(frozen=True, slots=True)
class Scope:
    """The shares that a search looks in

    :param shares: at least one
    :param others: the shares that it does not look in
    :param is_most: the shares have more files than the others. It only
        matters for how fast a search is
    """

    shares: tuple[int, ...]
    others: tuple[int, ...] = ()
    is_most: bool = False


class Postings(Protocol):
    """A layout: which files have a term"""

    name: str

    def supported(self) -> bool:
        """Whether this SQLite has what the layout needs"""

    def create(self, connection: sqlite3.Connection) -> None: ...
    def drop(self, connection: sqlite3.Connection) -> None: ...
    def add(self, connection: sqlite3.Connection, rows: Sequence[TermRow]) -> None:
        """Add files that are not there, with their terms. The vocabulary has
        the terms already
        """

    def delete(self, connection: sqlite3.Connection, file_ids: Iterable[int]) -> None:
        """Forget files, also ones that were never added"""

    def uses(self, connection: sqlite3.Connection, term_id: int, term: str) -> bool:
        """Whether there is a file with a term of the vocabulary"""

    def candidates(self, connection: sqlite3.Connection, plan: SearchPlan, scope: Scope) -> Candidates | None:
        """The files that may match, ``None`` when there are none"""


class FtsPostings:
    """A table of FTS5 without the text"""

    name: str = 'fts5'

    def supported(self) -> bool:
        connection = sqlite3.connect(':memory:')
        try:
            self.create(connection)

        except sqlite3.Error:
            return False

        else:
            return True

        finally:
            connection.close()

    def create(self, connection: sqlite3.Connection) -> None:
        # The terms are split already and ascii only splits on the spaces: the
        # other tokenizers have tables of Unicode of their own
        connection.execute(
            """
            CREATE VIRTUAL TABLE search_fts USING fts5(
                terms, content='', contentless_delete=1, detail=none, tokenize='ascii'
            )
            """
        )

    def drop(self, connection: sqlite3.Connection) -> None:
        connection.execute("DROP TABLE IF EXISTS search_fts")

    def add(self, connection: sqlite3.Connection, rows: Sequence[TermRow]) -> None:
        connection.executemany(
            "INSERT INTO search_fts (rowid, terms) VALUES (?, ?)",
            ((file_id, ' '.join([*sorted(terms), _mark(share_id)])) for file_id, share_id, terms in rows),
        )

    def delete(self, connection: sqlite3.Connection, file_ids: Iterable[int]) -> None:
        connection.executemany("DELETE FROM search_fts WHERE rowid = ?", ((file_id,) for file_id in file_ids))

    def uses(self, connection: sqlite3.Connection, term_id: int, term: str) -> bool:
        sql = "SELECT 1 FROM search_fts WHERE search_fts MATCH ? LIMIT 1"
        return connection.execute(sql, (f'"{term}"',)).fetchone() is not None

    def candidates(self, connection: sqlite3.Connection, plan: SearchPlan, scope: Scope) -> Candidates | None:
        groups = _expand(connection, plan.suffixes)
        if groups is None:
            return None

        # The terms are letters and digits only, there is nothing to escape
        clauses = [f'"{term}"' for term in plan.exact]
        clauses += [_any(term for _, term in group) for group in groups]
        if not clauses and not scope.others:
            return ALL_FILES

        excluded = list(plan.excluded)
        # Both give the same files. It has to go through the files of a share
        # that it looks for, one that it leaves out costs next to nothing
        if scope.is_most and clauses:
            excluded += map(_mark, scope.others)

        elif scope.others:
            clauses.append(_any(map(_mark, scope.shares)))

        expression = f"({' AND '.join(clauses)})"
        if excluded:
            expression += f" NOT {_any(excluded)}"

        return "SELECT rowid AS id FROM search_fts WHERE search_fts MATCH ?", [expression]


class PlainPostings:
    """A table with a row for each term of each file, by share"""

    name: str = 'plain'

    def supported(self) -> bool:
        return True

    def create(self, connection: sqlite3.Connection) -> None:
        connection.execute(
            """
            CREATE TABLE search_postings (
                term_id INTEGER NOT NULL,
                share_id INTEGER NOT NULL,
                file_id INTEGER NOT NULL,
                PRIMARY KEY (term_id, share_id, file_id)
            ) WITHOUT ROWID
            """
        )
        connection.execute("CREATE INDEX search_postings_file ON search_postings (file_id)")

    def drop(self, connection: sqlite3.Connection) -> None:
        connection.execute("DROP TABLE IF EXISTS search_postings")

    def add(self, connection: sqlite3.Connection, rows: Sequence[TermRow]) -> None:
        ids = {term: _term_id(connection, term) for term in frozenset().union(*(terms for _, _, terms in rows))}
        connection.executemany(
            "INSERT INTO search_postings (term_id, share_id, file_id) VALUES (?, ?, ?)",
            sorted((ids[term], share_id, file_id) for file_id, share_id, terms in rows for term in terms),
        )

    def delete(self, connection: sqlite3.Connection, file_ids: Iterable[int]) -> None:
        connection.executemany("DELETE FROM search_postings WHERE file_id = ?", ((file_id,) for file_id in file_ids))

    def uses(self, connection: sqlite3.Connection, term_id: int, term: str) -> bool:
        sql = "SELECT 1 FROM search_postings WHERE term_id = ? LIMIT 1"
        return connection.execute(sql, (term_id,)).fetchone() is not None

    def candidates(self, connection: sqlite3.Connection, plan: SearchPlan, scope: Scope) -> Candidates | None:
        groups = _expand(connection, plan.suffixes)
        if groups is None:
            return None

        wanted: list[list[int]] = []
        for term in plan.exact:
            term_id = _term_id(connection, term)
            if term_id is None:
                return None

            wanted.append([term_id])

        wanted += [[term_id for term_id, _ in group] for group in groups]
        if not wanted:
            return _files_of(scope.shares) if scope.others else ALL_FILES

        # Goes through the files of what is rarest and looks the others up
        wanted.sort(key=lambda ids: _rarity(connection, ids, scope.shares))
        first, *others = wanted
        # A file can have more than one of the terms of a wildcard
        distinct = 'DISTINCT ' if len(first) > 1 else ''
        sql = f"""
            SELECT {distinct}p.file_id AS id FROM search_postings p
            WHERE p.term_id IN ({_marks(first)}) AND p.share_id IN ({_marks(scope.shares)})
        """
        parameters: list[object] = [*first, *scope.shares]
        for ids in others:
            sql += f" AND EXISTS ({_has_term(ids)})"
            parameters += ids

        excluded = [term_id for term in plan.excluded if (term_id := _term_id(connection, term)) is not None]
        if excluded:
            sql += f" AND NOT EXISTS ({_has_term(excluded)})"
            parameters += excluded

        return sql, parameters


LAYOUTS: tuple[Postings, ...] = (FtsPostings(), PlainPostings())
"""The layouts, the best one first. The last one works everywhere"""


def best_layout() -> Postings:
    """The layout for the SQLite that is running"""
    return next(layout for layout in LAYOUTS if layout.supported())


def create_vocabulary(connection: sqlite3.Connection) -> None:
    """Make the table of the terms again, without any"""
    connection.execute("DROP TABLE IF EXISTS search_terms")
    connection.execute("CREATE TABLE search_terms (id INTEGER PRIMARY KEY, reversed TEXT NOT NULL UNIQUE)")


def add_terms(connection: sqlite3.Connection, terms: Iterable[str]) -> None:
    """Add terms to the vocabulary. They stay when their last file goes, until
    :func:`remove_unused_terms` gets to them
    """
    connection.executemany(
        "INSERT OR IGNORE INTO search_terms (reversed) VALUES (?)", ((term[::-1],) for term in sorted(terms))
    )


def remove_unused_terms(connection: sqlite3.Connection, postings: Postings, after: int, limit: int) -> int | None:
    """Take terms that no file has out of the vocabulary. They find nothing, but
    they do count for how many terms a wildcard stands for

    :param after: the id of the term after which to start
    :param limit: how many terms to look at
    :return: where to go on, ``None`` when it was the last part
    """
    rows = connection.execute(
        "SELECT id, reversed FROM search_terms WHERE id > ? ORDER BY id LIMIT ?", (after, limit)
    ).fetchall()
    unused = [(term_id,) for term_id, backwards in rows if not postings.uses(connection, term_id, backwards[::-1])]
    connection.executemany("DELETE FROM search_terms WHERE id = ?", unused)
    return int(rows[-1][0]) if len(rows) == limit else None


def _term_id(connection: sqlite3.Connection, term: str) -> int | None:
    row = connection.execute("SELECT id FROM search_terms WHERE reversed = ?", (term[::-1],)).fetchone()
    return None if row is None else int(row[0])


def _expand(connection: sqlite3.Connection, suffixes: Iterable[str]) -> list[list[tuple[int, str]]] | None:
    """The terms that end with each of the suffixes, without the suffixes that
    too many terms end with. ``None`` when no term ends with one of them
    """
    groups: list[list[tuple[int, str]]] = []
    for suffix in suffixes:
        start = suffix[::-1]
        rows = connection.execute(
            "SELECT id, reversed FROM search_terms WHERE reversed >= ? AND reversed < ? LIMIT ?",
            (start, start + LAST_CHARACTER, MAX_EXPANSION + 1),
        ).fetchall()
        if not rows:
            return None

        if len(rows) <= MAX_EXPANSION:
            groups.append([(int(term_id), str(backwards)[::-1]) for term_id, backwards in rows])

    return groups


def _rarity(connection: sqlite3.Connection, term_ids: Sequence[int], shares: Sequence[int]) -> int:
    """The files in the shares that have one of the terms, counted up to where
    it does not matter
    """
    row = connection.execute(
        f"""
        SELECT count(*) FROM (
            SELECT 1 FROM search_postings WHERE term_id IN ({_marks(term_ids)}) AND share_id IN ({_marks(shares)})
            LIMIT ?
        )
        """,
        [*term_ids, *shares, RARITY_SAMPLE],
    ).fetchone()
    return int(row[0])


def _has_term(ids: Sequence[int]) -> str:
    """The query for whether the file of ``p`` has one of the terms"""
    # The plus keeps SQLite from using the index for the terms, which it would
    # search once for each of them
    column = 'o.term_id' if len(ids) <= MAX_LOOKUPS else '+o.term_id'
    return f"""
        SELECT 1 FROM search_postings o
        WHERE o.file_id = p.file_id AND o.share_id = p.share_id AND {column} IN ({_marks(ids)})
    """


def _files_of(shares: Sequence[int]) -> Candidates:
    # The cross join keeps SQLite from starting with all files
    sql = f"""
        SELECT a.id FROM folders b CROSS JOIN files a ON a.folder_id = b.id
        WHERE b.share_id IN ({_marks(shares)})
    """
    return sql, [*shares]


def _mark(share_id: int) -> str:
    return f'{SHARE_MARK}{share_id}'


def _any(terms: Iterable[str]) -> str:
    quoted = ' OR '.join(f'"{term}"' for term in terms)
    return f"({quoted})"


def _marks(values: Sequence[object]) -> str:
    return ', '.join('?' * len(values))
