"""Downloads that are kept in memory"""

from pathlib import Path

import pytest

from aioslsk._core.storage.memory import MemoryDownloadStorage
from aioslsk._core.transfers.record import snapshot_of
from aioslsk._model.enums import OnExists
from aioslsk._model.storage import RecoveryKind
from tests.unit.core.transfers.helpers import FakeLog, make_record


def snapshot(transfer_id: int = 1):
    return snapshot_of(make_record(transfer_id))


class TestWriting:
    async def test_what_is_written_is_kept(self):
        storage = MemoryDownloadStorage()

        writer = await storage.open_partial(snapshot(), 10, resume=False)
        await writer.write(b'hello')
        await writer.write(b'world')
        await writer.flush()
        await writer.close()

        assert storage.data(1) == b'helloworld'
        assert writer.offset == 0
        assert writer.incomplete_path is None

    async def test_a_resume_goes_on_after_what_is_there(self):
        storage = MemoryDownloadStorage()
        first = await storage.open_partial(snapshot(), 10, resume=False)
        await first.write(b'hello')
        await first.close()

        second = await storage.open_partial(snapshot(), 10, resume=True)
        await second.write(b'world')

        assert second.offset == 5
        assert storage.data(1) == b'helloworld'

    async def test_without_the_permission_it_starts_over(self):
        storage = MemoryDownloadStorage()
        first = await storage.open_partial(snapshot(), 10, resume=False)
        await first.write(b'hello')

        second = await storage.open_partial(snapshot(), 10, resume=False)

        assert second.offset == 0
        assert storage.data(1) == b''

    async def test_transfers_do_not_share_data(self):
        storage = MemoryDownloadStorage()
        one = await storage.open_partial(snapshot(1), 3, resume=False)
        two = await storage.open_partial(snapshot(2), 3, resume=False)
        await one.write(b'one')
        await two.write(b'two')

        assert (storage.data(1), storage.data(2)) == (b'one', b'two')
        assert len(storage) == 2


class TestRead:
    async def test_what_was_written_is_there_at_once(self):
        storage = MemoryDownloadStorage()
        writer = await storage.open_partial(snapshot(), 10, resume=False)
        await writer.write(b'hello')

        assert await storage.stored_size(snapshot()) == 5
        data = await storage.read_at(snapshot(), 1, 3)
        await writer.write(b'world')  # what was given does not hold on to the buffer

        assert data.data == b'ell'
        assert (await storage.read_at(snapshot(), 8, 100)).data == b'ld'

    async def test_nothing_there(self):
        storage = MemoryDownloadStorage()

        assert await storage.stored_size(snapshot()) == 0
        with pytest.raises(FileNotFoundError):
            await storage.read_at(snapshot(), 0, 10)


class TestFinalise:
    async def test_a_full_download_is_committed_without_a_path(self, tmp_path):
        storage = MemoryDownloadStorage()
        writer = await storage.open_partial(snapshot(), 5, resume=False)
        await writer.write(b'hello')
        log = FakeLog()

        path = await storage.finalise(snapshot(), 5, tmp_path / 'x', OnExists.RENAME, log)

        assert path is None
        assert log.committed == [None]
        assert not (tmp_path / 'x').exists()

    async def test_a_download_of_another_size_is_refused(self, tmp_path):
        storage = MemoryDownloadStorage()
        writer = await storage.open_partial(snapshot(), 5, resume=False)
        await writer.write(b'hell')
        log = FakeLog()

        with pytest.raises(OSError):
            await storage.finalise(snapshot(), 5, tmp_path / 'x', OnExists.RENAME, log)

        assert log.committed == []


class TestRecoverAndDiscard:
    async def test_there_is_nothing_to_recover_after_a_restart(self):
        storage = MemoryDownloadStorage()

        verdict = await storage.recover(snapshot(), 5, FakeLog())

        assert verdict.kind is RecoveryKind.NOTHING

    async def test_discard_forgets_the_data(self):
        storage = MemoryDownloadStorage()
        writer = await storage.open_partial(snapshot(), 5, resume=False)
        await writer.write(b'hello')

        await storage.discard(snapshot(), FakeLog())

        assert len(storage) == 0

    async def test_cleanup_forgets_what_is_not_live(self):
        storage = MemoryDownloadStorage()
        for number in (1, 2, 3):
            writer = await storage.open_partial(snapshot(number), 1, resume=False)
            await writer.write(b'x')

        await storage.cleanup({2}, [])

        assert len(storage) == 1
        assert storage.data(2) == b'x'

    def test_it_says_what_it_can_do(self):
        assert MemoryDownloadStorage.resumable is True
        assert MemoryDownloadStorage.persistent is False


async def test_there_is_no_file_to_find_and_nothing_to_take_back():
    storage = MemoryDownloadStorage()
    writer = await storage.open_partial(snapshot_of(make_record()), 3, resume=False)
    await writer.write(b'abc')
    await writer.close()

    transfer, log = snapshot_of(make_record()), FakeLog()
    assert await storage.undo_finalise(transfer, log) is True
    assert await storage.adopt_existing(transfer, 3, Path('/downloads/track.flac'), log) is False
    assert log.committed == []
    assert storage.data(1) == b'abc'
