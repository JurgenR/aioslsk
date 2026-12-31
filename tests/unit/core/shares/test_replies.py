"""The replies with our shares, compared with what the protocol reads"""

import asyncio
from dataclasses import replace
import gc

from hypothesis import example, given, strategies as st
import pytest

from aioslsk._core.shares import replies
from aioslsk._core.shares.metadata import encode_attributes
from aioslsk._core.shares.replies import MAX_REPLY_AGE, Moment, ReplyCache
from aioslsk._model.config import UsersConfig
from aioslsk._model.enums import BlockFlag, ShareAccess
from aioslsk._model.shares import AudioAttributes
from aioslsk._store.shares_index import FileAttributes, StoredFile
from aioslsk._util.clock import ManualClock
from aioslsk.protocol import messages as m
from aioslsk.protocol.primitives import Attribute, DirectoryData, FileData

from .test_shares import FRIEND, STRANGER, Harness, database, h, shared  # ruff: ignore[unused-import]

BLOCKED = 'eve'


def data(name: str, extension: str = '', attributes: list[Attribute] | None = None) -> FileData:
    return FileData(1, name, 10, extension, attributes or [])


async def browse(h: Harness, username: str) -> m.PeerSharesReply.Request:
    reply = await h.queries.shares_reply(username)
    assert reply is not None
    return m.PeerSharesReply.Request.deserialize(0, reply.data)


async def folder(h: Harness, username: str, directory: str) -> m.PeerDirectoryContentsReply.Request:
    reply = await h.queries.directory_reply(username, 7, directory)
    assert reply is not None
    return m.PeerDirectoryContentsReply.Request.deserialize(0, reply.data)


class TestShares:
    async def test_the_directories_with_their_files(self, h: Harness, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setattr(replies, 'FOLDERS_PER_READ', 2)
        await h.open(shared('/Music'), shared('/Photos'))
        await h.add('/Music', 'a\\b\\ünë.MP3', 'a\\b\\2', 'root')
        await h.add('/Photos', 'x\\1.jpg')

        message = await browse(h, STRANGER)

        assert message.directories == [
            DirectoryData('Music', [data('root')]),
            DirectoryData('Music\\a', []),
            DirectoryData('Music\\a\\b', [data('2'), data('ünë.MP3', 'mp3')]),
            DirectoryData('Photos', []),
            DirectoryData('Photos\\x', [data('1.jpg', 'jpg')]),
        ]
        assert message.locked_directories == []
        # The same bytes as the messages make, apart from the compression
        assert m.PeerSharesReply.Request.deserialize(0, message.serialize()) == message

    async def test_nothing_is_shared(self, h: Harness):
        await h.open()

        assert (await browse(h, STRANGER)).directories == []

    async def test_the_attributes(self, h: Harness):
        await h.open(shared('/Music'))
        await h.add('/Music', 'song.mp3')
        share_id = await h.id_of('/Music')
        file = (await h.index.files(share_id, after=0, limit=1))[0]
        generation = await h.index.next_generation(share_id)
        assert generation is not None
        attributes = encode_attributes(AudioAttributes(bitrate=320, duration=100))
        await h.index.store_attributes(share_id, generation, [FileAttributes(file.id, 10, 1, attributes)])
        await h.shares.refresh_counts()

        found = (await browse(h, STRANGER)).directories[0].files[0].attributes

        assert found == [Attribute(0, 320), Attribute(1, 100)]

    async def test_who_sees_what(self, h: Harness):
        await h.open(shared('/Music'), shared('/Music/Private', access=ShareAccess.FRIENDS))
        await h.add('/Music', 'open')
        await h.add('/Music/Private', 'secret')
        public = DirectoryData('Music', [data('open')])
        private = DirectoryData('Music\\Private', [data('secret')])

        assert (await browse(h, FRIEND)).directories == [public, private]
        hidden = await browse(h, STRANGER)
        assert (hidden.directories, hidden.locked_directories) == ([public], [])

        h.apply(replace(h.config, shares=replace(h.config.shares, reveal_locked=True)))
        await h.settle()
        locked = await browse(h, STRANGER)
        assert locked.directories == [public]
        assert locked.locked_directories == [DirectoryData('Music', []), private]

    async def test_a_blocked_user_is_not_answered(self, h: Harness):
        await h.open(shared('/Music'))
        h.apply(replace(h.config, users=UsersConfig(blocked={BLOCKED: BlockFlag.SHARES})))

        assert await h.queries.shares_reply(BLOCKED) is None
        assert await h.queries.directory_reply(BLOCKED, 1, 'Music') is None

    async def test_a_reply_is_used_again_until_something_changes(self, h: Harness):
        await h.open(shared('/Music'))
        await h.add('/Music', 'a')

        together = await asyncio.gather(*[h.queries.shares_reply(name) for name in ('x', 'y', 'z')])
        first, second, third = [reply.data for reply in together if reply is not None]
        assert first is second is third
        again = await h.queries.shares_reply(STRANGER)
        assert again is not None and again.data is first

        await h.add('/Music', 'b')
        assert len((await browse(h, STRANGER)).directories[0].files) == 2

    @pytest.mark.parametrize('blocked', [False, True])
    async def test_access_that_is_taken_while_it_is_made(
        self, h: Harness, monkeypatch: pytest.MonkeyPatch, blocked: bool
    ):
        await h.open(shared('/Music', access=ShareAccess.FRIENDS))
        await h.add('/Music', 'secret')
        read = h.index.encode_folders
        users = UsersConfig(blocked={FRIEND: BlockFlag.SHARES}) if blocked else UsersConfig()

        async def change(*args):
            result = await read(*args)
            h.apply(replace(h.config, users=users))
            return result

        monkeypatch.setattr(h.index, 'encode_folders', change)
        reply = await h.queries.shares_reply(FRIEND)

        if blocked:
            assert reply is None

        else:
            assert reply is not None
            assert m.PeerSharesReply.Request.deserialize(0, reply.data).directories == []


class TestEncoding:
    @given(
        st.lists(st.lists(st.tuples(st.text('.aB é', min_size=1), st.integers(0, 2**64 - 1), st.binary(max_size=9))))
    )
    @example(
        [[('.mp3', 1, b''), ('..mp3', 1, b''), ('a.', 1, b''), ('.a.MP3', 1, b''), ('mp3', 1, b''), ('a.b.c', 1, b'')]]
    )
    def test_a_list_has_the_same_bytes_as_its_directories(self, contents: list[list[tuple[str, int, bytes]]]):
        paths = [f'Müsic\\{number}' for number in range(len(contents))]
        listed = [(position, *file) for position, files in enumerate(contents) for file in files]
        directories = [
            [StoredFile(1, 1, '', None, name, None, size, 1, attributes) for name, size, attributes in files]
            for files in contents
        ]

        assert replies._listed(paths, listed) == b''.join(map(replies._directory, paths, directories))

    def test_the_directories_are_nothing_for_the_garbage_collector(self):
        """It holds up the event loop for as long as it looks at them"""
        directories = replies._with_parents({1: 'Müsic\\', 2: 'b\\'}, [(1, ['', 'a\\b', 'c']), (2, ['d'])])

        assert directories == {'Müsic': 1, 'Müsic\\a': 0, 'Müsic\\a\\b': 1, 'Müsic\\c': 1, 'b': 0, 'b\\d': 2}
        assert not any(gc.is_tracked(item) for pair in directories.items() for item in pair)

    def test_the_event_loop_gets_a_turn_while_they_are_listed(self, monkeypatch: pytest.MonkeyPatch):
        turns: list[None] = []
        monkeypatch.setattr(replies, 'give_way', lambda: turns.append(None))

        replies._with_parents({1: 'Music\\'}, [(1, [str(number) for number in range(1000)])])

        assert len(turns) == 1000 // replies.FOLDERS_AT_ONCE


class TestDirectories:
    async def test_the_files_in_it(self, h: Harness):
        await h.open(shared('/Music'))
        await h.add('/Music', 'a\\1.mp3', 'a\\b\\2')

        message = await folder(h, STRANGER, 'Music\\a')

        assert (message.ticket, message.directory) == (7, 'Music\\a')
        assert message.directories == [DirectoryData('Music\\a', [data('1.mp3', 'mp3')])]
        assert (await folder(h, STRANGER, 'Music')).directories == [DirectoryData('Music', [])]
        assert (await folder(h, STRANGER, 'Music\\missing')).directories == []

    async def test_a_locked_one_looks_like_one_that_does_not_exist(self, h: Harness):
        await h.open(shared('/Music', access=ShareAccess.FRIENDS), reveal_locked=True)
        await h.add('/Music', 'secret')

        assert (await folder(h, STRANGER, 'Music')).directories == []
        assert (await folder(h, FRIEND, 'Music')).directories == [DirectoryData('Music', [data('secret')])]


class TestAge:
    """How long a reply with all shares is used while there are more files"""

    async def test_more_files_are_seen_after_a_while(self, h: Harness, clock: ManualClock):
        await h.open(shared('/Music'))
        await h.add('/Music', 'a')
        first = await h.queries.shares_reply(STRANGER)
        await clock.advance(MAX_REPLY_AGE - 1)

        await h.add('/Music', 'b', may_wait=True)
        h.shares.attributes_changed()
        same = await h.queries.shares_reply(STRANGER)
        assert first is not None and same is not None and same.data is first.data
        # A listing of one directory is always made again
        assert len((await folder(h, STRANGER, 'Music')).directories[0].files) == 2

        await clock.advance(1)
        assert len((await browse(h, STRANGER)).directories[0].files) == 2

    async def test_it_does_not_age_without_a_change(self, h: Harness, clock: ManualClock):
        await h.open(shared('/Music'))
        await h.add('/Music', 'a')
        first = await h.queries.shares_reply(STRANGER)

        await clock.advance(MAX_REPLY_AGE * 5)

        same = await h.queries.shares_reply(STRANGER)
        assert first is not None and same is not None and same.data is first.data

    async def test_a_change_that_cannot_wait_after_one_that_can(self, h: Harness):
        await h.open(shared('/Music'))
        await h.add('/Music', 'a')
        await browse(h, STRANGER)
        await h.add('/Music', 'b', may_wait=True)
        share_id = await h.id_of('/Music')
        file = h.index.find(share_id, 'a')
        assert file is not None

        await h.index.remove_files(share_id, None, [file.id])
        await h.shares.refresh_counts()

        assert (await browse(h, STRANGER)).directories == [DirectoryData('Music', [data('b')])]

    async def test_what_is_excluded_is_gone_at_once(self, h: Harness):
        await h.open(shared('/Music'))
        await h.add('/Music', 'a', 'x\\b')
        assert len((await browse(h, STRANGER)).directories) == 2

        h.change(shared('/Music', exclude=('/Music/x',)))
        await h.shares.updated()

        assert (await browse(h, STRANGER)).directories == [DirectoryData('Music', [data('a')])]

    @pytest.mark.parametrize('may_wait', [True, False])
    async def test_a_change_while_it_is_made(self, h: Harness, monkeypatch: pytest.MonkeyPatch, may_wait: bool):
        await h.open(shared('/Music'))
        await h.add('/Music', 'a')
        read = h.index.encode_folders

        async def change(*args):
            monkeypatch.setattr(h.index, 'encode_folders', read)
            result = await read(*args)
            await h.add('/Music', 'b', may_wait=may_wait)
            return result

        monkeypatch.setattr(h.index, 'encode_folders', change)
        assert len((await browse(h, STRANGER)).directories[0].files) == 1

        assert len((await browse(h, STRANGER)).directories[0].files) == (1 if may_wait else 2)


class TestCache:
    def test_the_one_that_was_not_used_goes_first(self):
        cache, now = ReplyCache(10), Moment(1, 1, 0)
        cache.put('a', now, b'x' * 4)
        cache.put('b', now, b'x' * 4)
        assert cache.get('a', now) is not None

        cache.put('c', now, b'x' * 4)

        assert cache.get('b', now) is None
        assert cache.get('a', now) is not None
        assert (cache.size, len(cache), cache.hits, cache.misses, cache.evictions) == (8, 2, 2, 1, 1)

    def test_one_that_is_too_large_is_not_kept(self):
        cache = ReplyCache(3)
        cache.put('a', Moment(1, 1, 0), b'xxxx')

        assert (len(cache), cache.size, cache.evictions) == (0, 0, 0)

    def test_one_that_was_replaced_does_not_count(self):
        cache, old, new = ReplyCache(), Moment(1, 1, 0), Moment(2, 1, 0)
        cache.put('a', old, b'old')
        assert cache.get('a', new) is None

        cache.put('a', new, b'new')
        cache.put('b', old, b'old')

        assert cache.get('a', new) == b'new'
        assert (len(cache), cache.size) == (1, 3)

    def test_a_newer_one_takes_the_place(self):
        cache, later = ReplyCache(), Moment(1, 2, MAX_REPLY_AGE)
        cache.put('a', Moment(1, 1, 0), b'old')
        assert cache.get('a', later) is None

        cache.put('a', later, b'newer')

        assert cache.get('a', later) == b'newer'
        assert (len(cache), cache.size) == (1, 5)
