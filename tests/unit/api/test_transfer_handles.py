"""``client.transfers`` and the handles, against the transfers of the core"""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace

import pytest
import pytest_asyncio

from aioslsk._api.run import RunAccess
from aioslsk._api.transfers import Transfers as TransfersApi
from aioslsk._core.transfers.component import Transfers
from aioslsk._model.config import DownloadConfig, TransferConfig
from aioslsk._model.enums import TransferDirection, TransferFailure, TransferState
from aioslsk._model.errors import (
    ClientStoppedError,
    InvalidTransferOperation,
    TransferFailedError,
    TransferRemovedError,
)
from aioslsk._model.transfers import FailureInfo
from aioslsk._transport.requests import RequestRegistry
from aioslsk._util.clock import ManualClock
from aioslsk._util.config_view import ConfigView
from aioslsk._util.tasks import TaskScope
from tests.unit.core.transfers.helpers import FakeUsers, MemoryStore, make_ports
from tests.unit.core.transfers.test_component import INSTALL, FakePeers

S = TransferState
FILE = '@@m\\Artist\\track.flac'


class Rig:
    def __init__(self, root: Path, clock: ManualClock, scope: TaskScope) -> None:
        from aioslsk._core.storage.filesystem import FileSystemDownloadStorage

        config = TransferConfig(download=DownloadConfig(directory=root / 'downloads', min_free_space=0))
        self.storage = FileSystemDownloadStorage(ConfigView.fixed(config.download), INSTALL, platform='linux')
        self.transfers = Transfers(
            MemoryStore(),  # type: ignore[arg-type]
            lambda event: None,
            clock,
            scope,
            ConfigView.fixed(config),
            FakeUsers(),
            FakePeers(),
            RequestRegistry(strict=True),
            make_ports(),
            self.storage,
        )
        self.running = True
        self.store_id = 'store-1'
        self.api = TransfersApi(RunAccess(lambda: self, lambda: self.running))

    @property
    def opened_transfers(self) -> tuple[Transfers, str]:
        return self.transfers, self.store_id


@pytest_asyncio.fixture
async def rig(tmp_path: Path, clock: ManualClock, scope: TaskScope) -> AsyncIterator[Rig]:
    rig = Rig(tmp_path, clock, scope)
    yield rig
    await rig.transfers.stop()
    await rig.storage.close()


class TestHandle:
    async def test_it_knows_what_it_is_for(self, rig: Rig):
        transfer = await rig.api.download('alice', FILE)

        assert (transfer.direction, transfer.username, transfer.remote_path) == (
            TransferDirection.DOWNLOAD,
            'alice',
            FILE,
        )
        assert transfer.state is S.QUEUED
        assert transfer.snapshot().id == transfer.id

    async def test_handles_of_one_transfer_are_equal_and_hash_alike(self, rig: Rig):
        first = await rig.api.download('alice', FILE)
        other = await rig.api.download('alice', 'other')

        again = rig.api.get(first.id)

        assert again == first and hash(again) == hash(first)
        assert first != other
        assert len({first, again, other}) == 2
        assert first != 'transfer'

    async def test_the_same_id_in_another_database_is_another_transfer(self, rig: Rig):
        transfer = await rig.api.download('alice', FILE)
        rig.store_id = 'store-2'

        with pytest.raises(TransferRemovedError):
            transfer.snapshot()
        with pytest.raises(TransferRemovedError):
            await transfer.pause()

    async def test_a_removed_transfer_raises_on_every_use(self, rig: Rig):
        transfer = await rig.api.download('alice', FILE)

        await transfer.remove()

        for use in (
            transfer.pause,
            transfer.resume,
            transfer.restart,
            transfer.set_destination,
            transfer.abort,
            transfer.wait,
            transfer.request_place_in_queue,
        ):
            with pytest.raises(TransferRemovedError):
                await use()
        with pytest.raises(TransferRemovedError):
            _ = transfer.state
        await transfer.remove()  # removing what is gone is fine
        assert (transfer.username, transfer.remote_path) == ('alice', FILE)  # what it was for stays

    async def test_a_stopped_client_refuses_but_the_handle_reads(self, rig: Rig):
        transfer = await rig.api.download('alice', FILE)
        rig.running = False

        assert transfer.state is S.QUEUED
        for use in (transfer.pause, transfer.resume, transfer.abort, transfer.remove, transfer.wait):
            with pytest.raises(ClientStoppedError):
                await use()

    async def test_the_wrong_state_is_an_invalid_operation(self, rig: Rig):
        transfer = await rig.api.download('alice', FILE)
        await transfer.abort()

        with pytest.raises(InvalidTransferOperation) as caught:
            await transfer.resume()
        with pytest.raises(InvalidTransferOperation):
            await transfer.pause()

        assert caught.value.transfer_id == transfer.id

    async def test_a_restart_and_a_destination(self, rig: Rig):
        transfer = await rig.api.download('alice', FILE)
        with pytest.raises(InvalidTransferOperation):
            await transfer.restart()
        await transfer.abort()

        await transfer.restart()
        await transfer.set_destination(directory='albums', filename='x.flac')

        assert transfer.state is S.QUEUED
        destination = transfer.snapshot().destination
        assert destination is not None and destination.parts[-2:] == ('albums', 'x.flac')

    async def test_an_upload_does_neither(self, rig: Rig):
        record = await rig.transfers.service.add_upload('alice', FILE, Path('/shared/track.flac'), 10)
        upload = rig.api.get(record.id)
        assert upload is not None

        with pytest.raises(InvalidTransferOperation, match='only a download'):
            await upload.restart()
        with pytest.raises(InvalidTransferOperation, match='only a download'):
            await upload.set_destination(directory='albums')

    async def test_the_place_in_queue_needs_a_download_that_waits(self, rig: Rig):
        transfer = await rig.api.download('alice', FILE, paused=True)

        with pytest.raises(InvalidTransferOperation):
            await transfer.request_place_in_queue()

    async def test_wait_returns_the_snapshot_it_ended_with(self, rig: Rig):
        transfer = await rig.api.download('alice', FILE)
        await transfer.abort()

        snapshot = await transfer.wait()

        assert snapshot.state is S.ABORTED

    async def test_wait_can_raise_for_a_failure(self, rig: Rig):
        transfer = await rig.api.download('alice', FILE)
        record = rig.transfers.service.get(transfer.id)
        assert record is not None
        rig.transfers.service.move(record, S.FAILED, FailureInfo(TransferFailure.FILE_NOT_SHARED, 'nope', 'refused'))

        assert (await transfer.wait()).state is S.FAILED
        with pytest.raises(TransferFailedError) as caught:
            await transfer.wait(raise_on_failure=True)

        assert caught.value.failure.remote_reason == 'nope'
        assert 'refused' in str(caught.value)

    async def test_wait_does_not_raise_for_an_abort_when_asked_to_raise_on_failure(self, rig: Rig):
        transfer = await rig.api.download('alice', FILE)
        await transfer.abort()

        assert (await transfer.wait(raise_on_failure=True)).state is S.ABORTED


class TestApi:
    async def test_download_gives_a_handle_for_a_download_that_exists(self, rig: Rig):
        first = await rig.api.download('alice', FILE)

        assert await rig.api.download('alice', FILE) == first

    async def test_get_and_find(self, rig: Rig):
        transfer = await rig.api.download('alice', FILE)

        assert rig.api.get(transfer.id) == transfer
        assert rig.api.get(999) is None
        assert rig.api.find('alice', FILE, TransferDirection.DOWNLOAD) == transfer
        assert rig.api.find('alice', FILE, TransferDirection.UPLOAD) is None

    async def test_list_filters(self, rig: Rig):
        a = await rig.api.download('alice', 'a')
        b = await rig.api.download('bob', 'b', paused=True)

        assert rig.api.list() == [a, b]
        assert rig.api.list(username='bob') == [b]
        assert rig.api.list(states={S.PAUSED}) == [b]
        assert rig.api.list(direction=TransferDirection.UPLOAD) == []

    async def test_clear_removes_what_is_in_the_states(self, rig: Rig):
        a = await rig.api.download('alice', 'a')
        b = await rig.api.download('bob', 'b')
        await a.abort()

        await rig.api.clear({S.ABORTED})

        assert rig.api.list() == [b]

    async def test_clear_defaults_to_the_completed(self, rig: Rig):
        a = await rig.api.download('alice', 'a')
        await a.abort()

        await rig.api.clear()

        assert rig.api.list() == [a]

    async def test_a_stopped_client_refuses(self, rig: Rig):
        rig.running = False

        with pytest.raises(ClientStoppedError):
            await rig.api.download('alice', FILE)
        for call in (lambda: rig.api.get(1), lambda: rig.api.find('a', 'b', TransferDirection.DOWNLOAD), rig.api.list):
            with pytest.raises(ClientStoppedError):
                call()

    async def test_before_the_first_start(self):
        api = TransfersApi(RunAccess(lambda: SimpleNamespace(opened_transfers=None), lambda: True))

        with pytest.raises(ClientStoppedError):
            await api.download('alice', FILE)
