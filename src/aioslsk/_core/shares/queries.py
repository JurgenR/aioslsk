"""What is found in the shares, for who may see it: lists, searches and the
messages with those for others
"""

from __future__ import annotations

from collections.abc import Collection, Mapping
from functools import partial

from ..._model.config import SearchConfig
from ..._model.shares import DirectoryListing, RemoteFile, SearchMatches
from ..._store.search_query import SearchQuery
from ..._store.shares_index import SharesIndex, StoredFile
from ..._util.clock import Clock
from ..._util.coalescer import Coalescer
from ..._util.config_view import ConfigView
from ..._util.tasks import TaskScope, run_uninterruptible
from ..remote_files import extension_of
from .catalog import Catalog, VisibleShares
from .layout import SEPARATOR, SharedRoot
from .metadata import decode_attributes
from .replies import (
    FoundFile,
    FoundFiles,
    Moment,
    Reply,
    ReplyCache,
    UploadLoad,
    encode_directory_reply,
    encode_search_reply,
    encode_shares_reply,
)

__all__ = ['ShareQueries']


class ShareQueries:
    """Lists and searches in the shares

    A message with all shares is made once for everybody who sees the same.
    Whether a user still does is looked at again before it is sent

    :param search: the part of the configuration about searching
    """

    def __init__(
        self, catalog: Catalog, index: SharesIndex, search: ConfigView[SearchConfig], scope: TaskScope, clock: Clock
    ) -> None:
        self._catalog: Catalog = catalog
        self._index: SharesIndex = index
        self._search: ConfigView[SearchConfig] = search
        self._clock: Clock = clock
        self.replies: ReplyCache = ReplyCache()
        self._making: Coalescer[tuple[VisibleShares, int], bytes] = Coalescer(scope)

    def view_for(self, username: str) -> VisibleShares:
        """The shares that a user sees"""
        return self._catalog.view_for(username)

    async def list_directory(self, remote_directory: str, visible: VisibleShares) -> DirectoryListing:
        """The files directly in a directory

        :param visible: what whoever asks may see. A locked share is not
            listed: a listing cannot say that its files are locked
        """
        directory = remote_directory.rstrip(SEPARATOR)
        root, files = await self._files_in(directory, visible)
        if root is None or files is None:
            return DirectoryListing(directory, ())

        return DirectoryListing(directory, tuple(_remote_file(root.prefix, file) for file in files))

    async def _files_in(
        self, directory: str, visible: VisibleShares
    ) -> tuple[SharedRoot | None, tuple[StoredFile, ...] | None]:
        """The share that a directory is in and the files in it, ``None`` when
        there is no such directory for whoever asks
        """
        root = self._catalog.plan.remote_root(directory + SEPARATOR)
        share_id = None if root is None else self._catalog.plan.ids.get(root.path)
        if root is None or share_id is None or share_id not in visible.open:
            return None, None

        return root, await self._index.list_folder(share_id, directory[len(root.prefix) :])

    # What peers are answered

    async def shares_reply(self, username: str) -> Reply | None:
        """The message with everything that a user sees, ``None`` when they are
        blocked

        :raise StoreError: the database failed
        """
        while not self._catalog.is_blocked(username):
            rules, visible = self._catalog.rules, self.view_for(username)
            now = Moment(self._catalog.replaced, self._catalog.revision, self._clock.monotonic())
            data = self.replies.get(visible, now)
            if data is None:
                prefixes = self._catalog.plan.prefixes
                make = partial(self._make_reply, prefixes, visible, now)
                data = await self._making.run((visible, now.replaced), make)

            # Files that came or went while it was made do not matter
            reply = self._reply(username, data, rules, visible)
            if reply.is_current():
                return reply

        return None

    async def _make_reply(self, prefixes: Mapping[int, str], visible: VisibleShares, now: Moment) -> bytes:
        reply = await encode_shares_reply(self._index, prefixes, visible.open, visible.locked)
        self.replies.put(visible, now, reply)
        return reply

    async def directory_reply(self, username: str, ticket: int, directory: str) -> Reply | None:
        """The message with the files in a directory, ``None`` when the user is
        blocked

        :raise StoreError: the database failed
        """
        while not self._catalog.is_blocked(username):
            rules, visible = self._catalog.rules, self.view_for(username)
            _, files = await self._files_in(directory.rstrip(SEPARATOR), visible)
            data = await run_uninterruptible(None, encode_directory_reply, ticket, directory, files)
            reply = self._reply(username, data, rules, visible)
            if reply.is_current():
                return reply

        return None

    def _reply(self, username: str, data: bytes, rules: int, visible: VisibleShares) -> Reply:
        """A message that was made for what a user saw"""

        def is_current() -> bool:
            return (
                self._catalog.rules == rules
                and self.view_for(username) == visible
                and not self._catalog.is_blocked(username)
            )

        return Reply(data, is_current)

    async def search(self, query: str, visible: VisibleShares, limit: int) -> SearchMatches:
        """The files that match a query

        :param visible: what whoever asks may see
        :param limit: how many files to give at most, with the locked ones
        """
        found = (await self.find_files(SearchQuery.parse(query), visible, limit)).files
        return SearchMatches(
            tuple(_remote_file(item.prefix, item.file) for item in found if item.file.share_id in visible.open),
            tuple(_remote_file(item.prefix, item.file) for item in found if item.file.share_id in visible.locked),
        )

    async def find_files(
        self, query: SearchQuery, visible: VisibleShares, limit: int, phrases: Collection[str] = ()
    ) -> FoundFiles:
        """The files that match a query, in no order

        :param phrases: a file with one of these in its path is left out,
            whatever its upper and lower case
        :raise StoreError: the database failed
        """
        # Taken before the search, another configuration can move them
        rules = self._catalog.rules
        prefixes = self._catalog.plan.prefixes
        unwanted = [phrase.casefold() for phrase in phrases if phrase]

        def accept(file: StoredFile) -> bool:
            path = (prefixes[file.share_id] + file.path).casefold()
            return not any(phrase in path for phrase in unwanted)

        found = await self._index.search(
            query,
            shares=visible.open | visible.locked,
            limit=limit,
            budget=self._search().candidate_budget,
            accept=accept if unwanted else None,
        )
        return FoundFiles(tuple(FoundFile(prefixes[file.share_id], file) for file in found), rules)

    def is_current(self, found: FoundFiles) -> bool:
        """Whether the shares are still the ones of when a search was done. If
        not, a file can have another place, another share with its own access,
        or not be shared any more
        """
        return found.rules == self._catalog.rules

    async def search_reply(
        self, username: str, found: FoundFiles, own_name: str, ticket: int, load: UploadLoad
    ) -> Reply | None:
        """The message with what a search found, as far as the user may see it
        now. ``None`` when nothing is left

        :param found: has to be current
        """
        visible = self.view_for(username)
        files = [item for item in found.files if item.file.share_id in visible.open]
        locked = [item for item in found.files if item.file.share_id in visible.locked]
        if not files and not locked:
            return None

        data = await run_uninterruptible(None, encode_search_reply, own_name, ticket, load, files, locked)
        return self._reply(username, data, found.rules, visible)


def _remote_file(prefix: str, file: StoredFile) -> RemoteFile:
    return RemoteFile(prefix + file.path, file.size, extension_of(file.name), decode_attributes(file.attributes))
