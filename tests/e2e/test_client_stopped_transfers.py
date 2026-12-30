"""A file that is on its way between two real clients, and what stops it"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import replace
import os
from pathlib import Path
import sys

import pytest

from aioslsk import BlockFlag, Client, ShareAccess, Transfer, TransferFailure, TransferState
from aioslsk.config import LimitsConfig
from aioslsk.errors import TransferRemovedError
from tests.e2e.test_client_downloads import (
    DATA,
    World,
    digest,
    finished,
    mock_server,
    world,
)
from tests.e2e.test_client_uploads import SONG, limited, sharer, uploads
from tests.waiting import eventually

S = TransferState
LARGE = DATA * 20


class Sending:
    """Alice sends a file to bob and is not done yet"""

    def __init__(self, root: Path, alice: Client, bob: Client, download: Transfer) -> None:
        self.root = root
        self.alice = alice
        self.bob = bob
        self.download = download

    @property
    def upload(self) -> Transfer:
        [upload] = self.alice.transfers.list()
        return upload

    @property
    def unfinished(self) -> list[Path]:
        directory = self.root / 'downloads' / '.incomplete'
        return list(directory.iterdir()) if directory.exists() else []

    async def is_complete(self) -> None:
        """The rest comes as fast as it can, and the file is whole"""
        await self.alice.update_config(limited(self.alice, LimitsConfig()))
        assert (await finished(self.download.wait())).state is S.COMPLETE  # type: ignore[attr-defined]
        assert digest((self.root / 'downloads' / 'song.flac').read_bytes()) == digest(LARGE)
        await eventually(lambda: self.upload.state is S.COMPLETE)


@pytest.fixture
def send(world: World) -> Callable[[], Awaitable[Sending]]:
    async def start() -> Sending:
        alice = await sharer(world, {'song.flac': LARGE})
        await alice.update_config(limited(alice, LimitsConfig(upload_kbps=500)))
        bob = await world.start('bob')
        download = await bob.transfers.download('alice', SONG)
        sending = Sending(world.root, alice, bob, download)
        await eventually(lambda: download.snapshot().bytes_transferred > 0)
        assert sending.upload.state is S.TRANSFERRING
        assert sending.unfinished
        return sending

    return start


async def test_a_download_that_is_aborted(send: Callable[[], Awaitable[Sending]]):
    sending = await send()

    await sending.download.abort()

    assert sending.download.state is S.ABORTED
    assert sending.unfinished == []
    await eventually(lambda: sending.upload.state is not S.TRANSFERRING)
    assert uploads(sending.alice)[0].bytes_transferred < len(LARGE)

    await sending.download.restart()
    await sending.is_complete()


async def test_a_download_that_is_removed(send: Callable[[], Awaitable[Sending]]):
    sending = await send()

    await sending.download.remove()

    assert sending.bob.transfers.list() == []
    with pytest.raises(TransferRemovedError):
        sending.download.snapshot()

    assert sending.unfinished == []
    assert not (sending.root / 'downloads' / 'song.flac').exists()
    await eventually(lambda: sending.upload.state is not S.TRANSFERRING)
    assert (sending.root / 'Music' / 'song.flac').read_bytes() == LARGE


@pytest.mark.parametrize('stop', [Transfer.abort, Transfer.pause], ids=['aborted', 'paused'])
async def test_an_upload_that_we_stop(
    send: Callable[[], Awaitable[Sending]], stop: Callable[[Transfer], Awaitable[None]]
):
    """The user is told, and gets the rest after the upload is removed"""
    sending = await send()

    await stop(sending.upload)

    snapshot = await finished(sending.download.wait())
    assert snapshot.state is S.FAILED  # type: ignore[attr-defined]
    assert snapshot.failure.remote_reason == 'Cancelled'  # type: ignore[attr-defined]
    assert sending.unfinished, "what was received is kept"

    await sending.upload.remove()
    await sending.download.resume()
    await sending.is_complete()


async def test_an_upload_that_we_remove(send: Callable[[], Awaitable[Sending]]):
    """The user does not ask again by themselves, and can do so"""
    sending = await send()

    await sending.upload.remove()

    snapshot = await finished(sending.download.wait())
    assert snapshot.state is S.FAILED  # type: ignore[attr-defined]
    assert snapshot.failure.remote_reason == 'Cancelled'  # type: ignore[attr-defined]
    assert sending.alice.transfers.list() == []

    await sending.download.resume()
    await sending.is_complete()


async def test_a_user_who_is_blocked_and_unblocked(send: Callable[[], Awaitable[Sending]]):
    sending = await send()

    await sending.alice.users.block('bob', BlockFlag.UPLOADS)

    snapshot = await finished(sending.download.wait())
    assert snapshot.state is S.FAILED  # type: ignore[attr-defined]
    assert sending.upload.snapshot().failure.reason is TransferFailure.BLOCKED  # type: ignore[union-attr]

    await sending.alice.users.unblock('bob')
    await sending.download.resume()
    await sending.is_complete()


async def test_a_file_that_is_not_shared_any_more_and_shared_again(send: Callable[[], Awaitable[Sending]]):
    sending = await send()
    music = sending.root / 'Music'

    await sending.alice.shares.update_directory(music, access=ShareAccess.USERS)

    snapshot = await finished(sending.download.wait())
    assert snapshot.state is S.FAILED  # type: ignore[attr-defined]
    assert sending.upload.snapshot().failure.reason is TransferFailure.FILE_NOT_SHARED  # type: ignore[union-attr]

    await sending.alice.shares.update_directory(music, access=ShareAccess.EVERYONE)
    await sending.download.resume()
    await sending.is_complete()


async def test_a_user_who_goes_and_comes_back(world: World):
    """They do not know any more what waited, so it is asked for again"""
    alice = await sharer(world, {'song.flac': DATA})
    await alice.update_config(replace(alice.config, transfers=replace(alice.config.transfers, upload_slots=0)))
    bob = await world.start('bob')
    download = await bob.transfers.download('alice', SONG)
    await eventually(lambda: uploads(alice))
    await alice.stop()
    assert download.state is S.QUEUED

    transfers = replace(alice.config.transfers, upload_slots=1)
    await alice.update_config(replace(alice.config, transfers=transfers, data_dir=world.root / 'empty'))
    await alice.start()

    assert (await finished(download.wait())).state is S.COMPLETE  # type: ignore[attr-defined]
    assert digest((world.root / 'downloads' / 'song.flac').read_bytes()) == digest(DATA)


@pytest.mark.skipif(sys.platform != 'linux', reason="needs a file system that takes any name")
async def test_a_name_that_is_not_text_is_not_shared(world: World):
    alice = await sharer(world, {'song.flac': DATA})
    name = os.fsencode(world.root / 'Music') + b'/bad\xff name.flac'
    os.close(os.open(name, os.O_CREAT | os.O_WRONLY))
    await alice.shares.scan()
    bob = await world.start('bob')

    listing = await finished(bob.users.browse('alice'))

    assert [file.remote_path for folder in listing.directories for file in folder.files] == [SONG]  # type: ignore[attr-defined]
