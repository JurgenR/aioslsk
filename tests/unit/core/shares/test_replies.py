"""The replies with our shares, compared with what the protocol reads"""

import asyncio
from dataclasses import replace

import pytest

from aioslsk._core.shares import replies
from aioslsk._core.shares.metadata import encode_attributes
from aioslsk._core.shares.replies import ReplyCache
from aioslsk._model.config import UsersConfig
from aioslsk._model.enums import BlockFlag, ShareAccess
from aioslsk._model.shares import AudioAttributes
from aioslsk._store.shares_index import FileAttributes
from aioslsk.protocol import messages as m
from aioslsk.protocol.primitives import Attribute, DirectoryData, FileData

from .test_shares import FRIEND, STRANGER, Harness, database, h, shared  # ruff: ignore[unused-import]

BLOCKED = 'eve'


def data(name: str, extension: str = '', attributes: list[Attribute] | None = None) -> FileData:
    return FileData(1, name, 10, extension, attributes or [])


async def browse(h: Harness, username: str) -> m.PeerSharesReply.Request:
    reply = await h.shares.shares_reply(username)
    assert reply is not None
    return m.PeerSharesReply.Request.deserialize(0, reply.data)


async def folder(h: Harness, username: str, directory: str) -> m.PeerDirectoryContentsReply.Request:
    reply = await h.shares.directory_reply(username, 7, directory)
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

        assert await h.shares.shares_reply(BLOCKED) is None
        assert await h.shares.directory_reply(BLOCKED, 1, 'Music') is None

    async def test_a_reply_is_used_again_until_something_changes(self, h: Harness):
        await h.open(shared('/Music'))
        await h.add('/Music', 'a')

        together = await asyncio.gather(*[h.shares.shares_reply(name) for name in ('x', 'y', 'z')])
        first, second, third = [reply.data for reply in together if reply is not None]
        assert first is second is third
        again = await h.shares.shares_reply(STRANGER)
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
        reply = await h.shares.shares_reply(FRIEND)

        if blocked:
            assert reply is None

        else:
            assert reply is not None
            assert m.PeerSharesReply.Request.deserialize(0, reply.data).directories == []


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


class TestCache:
    def test_the_one_that_was_not_used_goes_first(self):
        cache = ReplyCache(10)
        cache.put('a', 1, b'x' * 4)
        cache.put('b', 1, b'x' * 4)
        assert cache.get('a', 1) is not None

        cache.put('c', 1, b'x' * 4)

        assert cache.get('b', 1) is None
        assert cache.get('a', 1) is not None
        assert (cache.size, len(cache), cache.hits, cache.misses, cache.evictions) == (8, 2, 2, 1, 1)

    def test_one_that_is_too_large_is_not_kept(self):
        cache = ReplyCache(3)
        cache.put('a', 1, b'xxxx')

        assert (len(cache), cache.size, cache.evictions) == (0, 0, 0)

    def test_an_older_revision_does_not_count(self):
        cache = ReplyCache()
        cache.put('a', 1, b'old')
        assert cache.get('a', 2) is None

        cache.put('a', 2, b'new')
        cache.put('b', 1, b'old')

        assert cache.get('a', 2) == b'new'
        assert (len(cache), cache.size) == (1, 3)
