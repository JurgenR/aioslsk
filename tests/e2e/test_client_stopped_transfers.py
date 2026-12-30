"""A file that is on its way between two real clients, and what stops it"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from contextlib import closing
from dataclasses import replace
from datetime import UTC
import os
from pathlib import Path
import sqlite3
import sys
from typing import Any

from dirty_equals import IsFloat, IsInstance, IsInt, IsNow, IsPositiveInt
import pytest

from aioslsk import (
    AttemptStep,
    BlockFlag,
    Client,
    FailureInfo,
    QueueInfo,
    QueueLocation,
    QueueWait,
    RetryInfo,
    ShareAccess,
    Transfer,
    TransferDirection,
    TransferFailure,
    TransferSnapshot,
    TransferState,
)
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


def forget_transfers(client: Client) -> int:
    """Remove the transfers of a client that is stopped. What it shares stays
    in its database, so it can answer for that as soon as it is logged in

    :return: how many there were
    """
    with closing(sqlite3.connect(client.config.data_dir / 'aioslsk.db')) as database, database:
        return database.execute('DELETE FROM transfers').rowcount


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

    async def without_a_limit(self) -> None:
        await self.alice.update_config(limited(self.alice, LimitsConfig()))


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
    assert sending.download.snapshot() == TransferSnapshot(
        id=IsPositiveInt,
        direction=TransferDirection.DOWNLOAD,
        username='alice',
        remote_path=SONG,
        state=TransferState.TRANSFERRING,
        size=len(LARGE),
        bytes_transferred=IsInt(gt=0, lt=len(LARGE)),
        speed=IsFloat(ge=0),
        destination=sending.root / 'downloads' / 'song.flac',
        incomplete_path=IsInstance(Path),
        local_path=None,
        queue=None,
        retry=RetryInfo(attempts=0, next_attempt_at=None, last_failure=None),
        failure=None,
        created_at=IsNow(tz=UTC, delta=60),
        started_at=IsNow(tz=UTC, delta=60),
        finished_at=None,
        connecting_step=AttemptStep.TRANSFERRING,
    )
    assert sending.upload.snapshot() == TransferSnapshot(
        id=IsPositiveInt,
        direction=TransferDirection.UPLOAD,
        username='bob',
        remote_path=SONG,
        state=TransferState.TRANSFERRING,
        size=len(LARGE),
        bytes_transferred=IsInt(gt=0, lt=len(LARGE)),
        speed=IsFloat(ge=0),
        destination=None,
        incomplete_path=None,
        local_path=sending.root / 'Music' / 'song.flac',
        queue=None,
        retry=RetryInfo(attempts=0, next_attempt_at=None, last_failure=None),
        failure=None,
        created_at=IsNow(tz=UTC, delta=60),
        started_at=IsNow(tz=UTC, delta=60),
        finished_at=None,
        connecting_step=AttemptStep.TRANSFERRING,
    )

    await sending.download.abort()

    assert sending.download.snapshot() == TransferSnapshot(
        id=IsPositiveInt,
        direction=TransferDirection.DOWNLOAD,
        username='alice',
        remote_path=SONG,
        state=TransferState.ABORTED,
        size=len(LARGE),
        bytes_transferred=0,
        speed=0.0,
        destination=sending.root / 'downloads' / 'song.flac',
        incomplete_path=None,
        local_path=None,
        queue=None,
        retry=RetryInfo(attempts=0, next_attempt_at=None, last_failure=None),
        failure=None,
        created_at=IsNow(tz=UTC, delta=60),
        started_at=IsNow(tz=UTC, delta=60),
        finished_at=IsNow(tz=UTC, delta=60),
        connecting_step=None,
    )
    assert sending.unfinished == []
    await eventually(lambda: sending.upload.state in (S.FAILED, S.ABORTED))
    assert sending.upload.snapshot() == TransferSnapshot(
        id=IsPositiveInt,
        direction=TransferDirection.UPLOAD,
        username='bob',
        remote_path=SONG,
        state=TransferState.FAILED,
        size=len(LARGE),
        bytes_transferred=IsInt(gt=0, lt=len(LARGE)),
        speed=0.0,
        destination=None,
        incomplete_path=None,
        local_path=sending.root / 'Music' / 'song.flac',
        queue=None,
        retry=RetryInfo(attempts=0, next_attempt_at=None, last_failure=TransferFailure.INTERRUPTED),
        failure=FailureInfo(
            TransferFailure.REMOTE_REJECTED, remote_reason='Cancelled', message='the user refused : Cancelled'
        ),
        created_at=IsNow(tz=UTC, delta=60),
        started_at=IsNow(tz=UTC, delta=60),
        finished_at=IsNow(tz=UTC, delta=60),
        connecting_step=None,
    )

    await sending.download.restart()
    await sending.without_a_limit()
    snapshot = await finished(sending.download.wait())
    assert snapshot == TransferSnapshot(
        id=IsPositiveInt,
        direction=TransferDirection.DOWNLOAD,
        username='alice',
        remote_path=SONG,
        state=TransferState.COMPLETE,
        size=len(LARGE),
        bytes_transferred=len(LARGE),
        speed=0.0,
        destination=sending.root / 'downloads' / 'song.flac',
        incomplete_path=None,
        local_path=sending.root / 'downloads' / 'song.flac',
        queue=None,
        retry=RetryInfo(attempts=0, next_attempt_at=None, last_failure=None),
        failure=None,
        created_at=IsNow(tz=UTC, delta=60),
        started_at=IsNow(tz=UTC, delta=60),
        finished_at=IsNow(tz=UTC, delta=60),
        connecting_step=None,
    )
    assert digest((sending.root / 'downloads' / 'song.flac').read_bytes()) == digest(LARGE)
    await eventually(lambda: sending.upload.state is S.COMPLETE)
    assert sending.upload.snapshot() == TransferSnapshot(
        id=IsPositiveInt,
        direction=TransferDirection.UPLOAD,
        username='bob',
        remote_path=SONG,
        state=TransferState.COMPLETE,
        size=len(LARGE),
        bytes_transferred=len(LARGE),
        speed=0.0,
        destination=None,
        incomplete_path=None,
        local_path=sending.root / 'Music' / 'song.flac',
        queue=None,
        retry=RetryInfo(attempts=0, next_attempt_at=None, last_failure=None),
        failure=None,
        created_at=IsNow(tz=UTC, delta=60),
        started_at=IsNow(tz=UTC, delta=60),
        finished_at=IsNow(tz=UTC, delta=60),
        connecting_step=None,
    )


async def test_a_download_that_is_removed(send: Callable[[], Awaitable[Sending]]):
    sending = await send()

    await sending.download.remove()

    assert sending.bob.transfers.list() == []
    with pytest.raises(TransferRemovedError):
        sending.download.snapshot()

    assert sending.unfinished == []
    assert not (sending.root / 'downloads' / 'song.flac').exists()
    await eventually(lambda: sending.upload.state in (S.FAILED, S.ABORTED))
    assert sending.upload.snapshot() == TransferSnapshot(
        id=IsPositiveInt,
        direction=TransferDirection.UPLOAD,
        username='bob',
        remote_path=SONG,
        state=TransferState.FAILED,
        size=len(LARGE),
        bytes_transferred=IsInt(gt=0, lt=len(LARGE)),
        speed=0.0,
        destination=None,
        incomplete_path=None,
        local_path=sending.root / 'Music' / 'song.flac',
        queue=None,
        retry=RetryInfo(attempts=0, next_attempt_at=None, last_failure=TransferFailure.INTERRUPTED),
        failure=FailureInfo(
            TransferFailure.REMOTE_REJECTED, remote_reason='Cancelled', message='the user refused : Cancelled'
        ),
        created_at=IsNow(tz=UTC, delta=60),
        started_at=IsNow(tz=UTC, delta=60),
        finished_at=IsNow(tz=UTC, delta=60),
        connecting_step=None,
    )
    assert (sending.root / 'Music' / 'song.flac').read_bytes() == LARGE


@pytest.mark.parametrize(
    ('stop', 'state', 'finished_at'),
    [(Transfer.abort, S.ABORTED, IsNow(tz=UTC, delta=60)), (Transfer.pause, S.PAUSED, None)],
    ids=['aborted', 'paused'],
)
async def test_an_upload_that_we_stop(
    send: Callable[[], Awaitable[Sending]],
    stop: Callable[[Transfer], Awaitable[None]],
    state: TransferState,
    finished_at: Any,
):
    """The user is told, and gets the rest after the upload is removed"""
    sending = await send()

    await stop(sending.upload)

    assert sending.upload.snapshot() == TransferSnapshot(
        id=IsPositiveInt,
        direction=TransferDirection.UPLOAD,
        username='bob',
        remote_path=SONG,
        state=state,
        size=len(LARGE),
        bytes_transferred=IsInt(gt=0, lt=len(LARGE)),
        speed=0.0,
        destination=None,
        incomplete_path=None,
        local_path=sending.root / 'Music' / 'song.flac',
        queue=None,
        retry=RetryInfo(attempts=0, next_attempt_at=None, last_failure=None),
        failure=None,
        created_at=IsNow(tz=UTC, delta=60),
        started_at=IsNow(tz=UTC, delta=60),
        finished_at=finished_at,
        connecting_step=None,
    )
    snapshot = await finished(sending.download.wait())
    assert snapshot == TransferSnapshot(
        id=IsPositiveInt,
        direction=TransferDirection.DOWNLOAD,
        username='alice',
        remote_path=SONG,
        state=TransferState.FAILED,
        size=len(LARGE),
        bytes_transferred=IsInt(gt=0, lt=len(LARGE)),
        speed=0.0,
        destination=sending.root / 'downloads' / 'song.flac',
        incomplete_path=IsInstance(Path),
        local_path=None,
        queue=None,
        retry=RetryInfo(attempts=0, next_attempt_at=None, last_failure=None),
        failure=FailureInfo(
            TransferFailure.REMOTE_REJECTED, remote_reason='Cancelled', message='the peer refused : Cancelled'
        ),
        created_at=IsNow(tz=UTC, delta=60),
        started_at=IsNow(tz=UTC, delta=60),
        finished_at=IsNow(tz=UTC, delta=60),
        connecting_step=None,
    )
    assert sending.unfinished, "what was received is kept"

    await sending.upload.remove()
    await sending.download.resume()
    await sending.without_a_limit()
    snapshot = await finished(sending.download.wait())
    assert snapshot == TransferSnapshot(
        id=IsPositiveInt,
        direction=TransferDirection.DOWNLOAD,
        username='alice',
        remote_path=SONG,
        state=TransferState.COMPLETE,
        size=len(LARGE),
        bytes_transferred=len(LARGE),
        speed=0.0,
        destination=sending.root / 'downloads' / 'song.flac',
        incomplete_path=None,
        local_path=sending.root / 'downloads' / 'song.flac',
        queue=None,
        retry=RetryInfo(attempts=0, next_attempt_at=None, last_failure=None),
        failure=None,
        created_at=IsNow(tz=UTC, delta=60),
        started_at=IsNow(tz=UTC, delta=60),
        finished_at=IsNow(tz=UTC, delta=60),
        connecting_step=None,
    )
    assert digest((sending.root / 'downloads' / 'song.flac').read_bytes()) == digest(LARGE)
    await eventually(lambda: sending.upload.state is S.COMPLETE)
    assert sending.upload.snapshot() == TransferSnapshot(
        id=IsPositiveInt,
        direction=TransferDirection.UPLOAD,
        username='bob',
        remote_path=SONG,
        state=TransferState.COMPLETE,
        size=len(LARGE),
        bytes_transferred=len(LARGE),
        speed=0.0,
        destination=None,
        incomplete_path=None,
        local_path=sending.root / 'Music' / 'song.flac',
        queue=None,
        retry=RetryInfo(attempts=0, next_attempt_at=None, last_failure=None),
        failure=None,
        created_at=IsNow(tz=UTC, delta=60),
        started_at=IsNow(tz=UTC, delta=60),
        finished_at=IsNow(tz=UTC, delta=60),
        connecting_step=None,
    )


async def test_an_upload_that_we_remove(send: Callable[[], Awaitable[Sending]]):
    """The user does not ask again by themselves, and can do so"""
    sending = await send()

    await sending.upload.remove()

    snapshot = await finished(sending.download.wait())
    assert snapshot == TransferSnapshot(
        id=IsPositiveInt,
        direction=TransferDirection.DOWNLOAD,
        username='alice',
        remote_path=SONG,
        state=TransferState.FAILED,
        size=len(LARGE),
        bytes_transferred=IsInt(gt=0, lt=len(LARGE)),
        speed=0.0,
        destination=sending.root / 'downloads' / 'song.flac',
        incomplete_path=IsInstance(Path),
        local_path=None,
        queue=None,
        retry=RetryInfo(attempts=0, next_attempt_at=None, last_failure=None),
        failure=FailureInfo(
            TransferFailure.REMOTE_REJECTED, remote_reason='Cancelled', message='the peer refused : Cancelled'
        ),
        created_at=IsNow(tz=UTC, delta=60),
        started_at=IsNow(tz=UTC, delta=60),
        finished_at=IsNow(tz=UTC, delta=60),
        connecting_step=None,
    )
    assert sending.alice.transfers.list() == []

    await sending.download.resume()
    await sending.without_a_limit()
    snapshot = await finished(sending.download.wait())
    assert snapshot == TransferSnapshot(
        id=IsPositiveInt,
        direction=TransferDirection.DOWNLOAD,
        username='alice',
        remote_path=SONG,
        state=TransferState.COMPLETE,
        size=len(LARGE),
        bytes_transferred=len(LARGE),
        speed=0.0,
        destination=sending.root / 'downloads' / 'song.flac',
        incomplete_path=None,
        local_path=sending.root / 'downloads' / 'song.flac',
        queue=None,
        retry=RetryInfo(attempts=0, next_attempt_at=None, last_failure=None),
        failure=None,
        created_at=IsNow(tz=UTC, delta=60),
        started_at=IsNow(tz=UTC, delta=60),
        finished_at=IsNow(tz=UTC, delta=60),
        connecting_step=None,
    )
    assert digest((sending.root / 'downloads' / 'song.flac').read_bytes()) == digest(LARGE)
    await eventually(lambda: sending.upload.state is S.COMPLETE)
    assert sending.upload.snapshot() == TransferSnapshot(
        id=IsPositiveInt,
        direction=TransferDirection.UPLOAD,
        username='bob',
        remote_path=SONG,
        state=TransferState.COMPLETE,
        size=len(LARGE),
        bytes_transferred=len(LARGE),
        speed=0.0,
        destination=None,
        incomplete_path=None,
        local_path=sending.root / 'Music' / 'song.flac',
        queue=None,
        retry=RetryInfo(attempts=0, next_attempt_at=None, last_failure=None),
        failure=None,
        created_at=IsNow(tz=UTC, delta=60),
        started_at=IsNow(tz=UTC, delta=60),
        finished_at=IsNow(tz=UTC, delta=60),
        connecting_step=None,
    )


async def test_a_user_who_is_blocked_and_unblocked(send: Callable[[], Awaitable[Sending]]):
    sending = await send()

    await sending.alice.users.block('bob', BlockFlag.UPLOADS)

    snapshot = await finished(sending.download.wait())
    assert snapshot == TransferSnapshot(
        id=IsPositiveInt,
        direction=TransferDirection.DOWNLOAD,
        username='alice',
        remote_path=SONG,
        state=TransferState.FAILED,
        size=len(LARGE),
        bytes_transferred=IsInt(gt=0, lt=len(LARGE)),
        speed=0.0,
        destination=sending.root / 'downloads' / 'song.flac',
        incomplete_path=IsInstance(Path),
        local_path=None,
        queue=None,
        retry=RetryInfo(attempts=0, next_attempt_at=None, last_failure=None),
        failure=FailureInfo(
            TransferFailure.FILE_NOT_SHARED,
            remote_reason='File not shared.',
            message='the peer refused : File not shared.',
        ),
        created_at=IsNow(tz=UTC, delta=60),
        started_at=IsNow(tz=UTC, delta=60),
        finished_at=IsNow(tz=UTC, delta=60),
        connecting_step=None,
    )
    assert sending.upload.snapshot() == TransferSnapshot(
        id=IsPositiveInt,
        direction=TransferDirection.UPLOAD,
        username='bob',
        remote_path=SONG,
        state=TransferState.FAILED,
        size=len(LARGE),
        bytes_transferred=IsInt(gt=0, lt=len(LARGE)),
        speed=0.0,
        destination=None,
        incomplete_path=None,
        local_path=sending.root / 'Music' / 'song.flac',
        queue=None,
        retry=RetryInfo(attempts=0, next_attempt_at=None, last_failure=None),
        failure=FailureInfo(TransferFailure.BLOCKED, remote_reason=None, message='the user is blocked'),
        created_at=IsNow(tz=UTC, delta=60),
        started_at=IsNow(tz=UTC, delta=60),
        finished_at=IsNow(tz=UTC, delta=60),
        connecting_step=None,
    )

    await sending.alice.users.unblock('bob')
    await sending.download.resume()
    await sending.without_a_limit()
    snapshot = await finished(sending.download.wait())
    assert snapshot == TransferSnapshot(
        id=IsPositiveInt,
        direction=TransferDirection.DOWNLOAD,
        username='alice',
        remote_path=SONG,
        state=TransferState.COMPLETE,
        size=len(LARGE),
        bytes_transferred=len(LARGE),
        speed=0.0,
        destination=sending.root / 'downloads' / 'song.flac',
        incomplete_path=None,
        local_path=sending.root / 'downloads' / 'song.flac',
        queue=None,
        retry=RetryInfo(attempts=0, next_attempt_at=None, last_failure=None),
        failure=None,
        created_at=IsNow(tz=UTC, delta=60),
        started_at=IsNow(tz=UTC, delta=60),
        finished_at=IsNow(tz=UTC, delta=60),
        connecting_step=None,
    )
    assert digest((sending.root / 'downloads' / 'song.flac').read_bytes()) == digest(LARGE)
    await eventually(lambda: sending.upload.state is S.COMPLETE)
    assert sending.upload.snapshot() == TransferSnapshot(
        id=IsPositiveInt,
        direction=TransferDirection.UPLOAD,
        username='bob',
        remote_path=SONG,
        state=TransferState.COMPLETE,
        size=len(LARGE),
        bytes_transferred=len(LARGE),
        speed=0.0,
        destination=None,
        incomplete_path=None,
        local_path=sending.root / 'Music' / 'song.flac',
        queue=None,
        retry=RetryInfo(attempts=0, next_attempt_at=None, last_failure=None),
        failure=None,
        created_at=IsNow(tz=UTC, delta=60),
        started_at=IsNow(tz=UTC, delta=60),
        finished_at=IsNow(tz=UTC, delta=60),
        connecting_step=None,
    )


async def test_a_file_that_is_not_shared_any_more_and_shared_again(send: Callable[[], Awaitable[Sending]]):
    sending = await send()
    music = sending.root / 'Music'

    await sending.alice.shares.update_directory(music, access=ShareAccess.USERS)

    snapshot = await finished(sending.download.wait())
    assert snapshot == TransferSnapshot(
        id=IsPositiveInt,
        direction=TransferDirection.DOWNLOAD,
        username='alice',
        remote_path=SONG,
        state=TransferState.FAILED,
        size=len(LARGE),
        bytes_transferred=IsInt(gt=0, lt=len(LARGE)),
        speed=0.0,
        destination=sending.root / 'downloads' / 'song.flac',
        incomplete_path=IsInstance(Path),
        local_path=None,
        queue=None,
        retry=RetryInfo(attempts=0, next_attempt_at=None, last_failure=None),
        failure=FailureInfo(
            TransferFailure.FILE_NOT_SHARED,
            remote_reason='File not shared.',
            message='the peer refused : File not shared.',
        ),
        created_at=IsNow(tz=UTC, delta=60),
        started_at=IsNow(tz=UTC, delta=60),
        finished_at=IsNow(tz=UTC, delta=60),
        connecting_step=None,
    )
    assert sending.upload.snapshot() == TransferSnapshot(
        id=IsPositiveInt,
        direction=TransferDirection.UPLOAD,
        username='bob',
        remote_path=SONG,
        state=TransferState.FAILED,
        size=len(LARGE),
        bytes_transferred=IsInt(gt=0, lt=len(LARGE)),
        speed=0.0,
        destination=None,
        incomplete_path=None,
        local_path=sending.root / 'Music' / 'song.flac',
        queue=None,
        retry=RetryInfo(attempts=0, next_attempt_at=None, last_failure=None),
        failure=FailureInfo(TransferFailure.FILE_NOT_SHARED, remote_reason=None, message='refused : File not shared.'),
        created_at=IsNow(tz=UTC, delta=60),
        started_at=IsNow(tz=UTC, delta=60),
        finished_at=IsNow(tz=UTC, delta=60),
        connecting_step=None,
    )

    await sending.alice.shares.update_directory(music, access=ShareAccess.EVERYONE)
    await sending.download.resume()
    await sending.without_a_limit()
    snapshot = await finished(sending.download.wait())
    assert snapshot == TransferSnapshot(
        id=IsPositiveInt,
        direction=TransferDirection.DOWNLOAD,
        username='alice',
        remote_path=SONG,
        state=TransferState.COMPLETE,
        size=len(LARGE),
        bytes_transferred=len(LARGE),
        speed=0.0,
        destination=sending.root / 'downloads' / 'song.flac',
        incomplete_path=None,
        local_path=sending.root / 'downloads' / 'song.flac',
        queue=None,
        retry=RetryInfo(attempts=0, next_attempt_at=None, last_failure=None),
        failure=None,
        created_at=IsNow(tz=UTC, delta=60),
        started_at=IsNow(tz=UTC, delta=60),
        finished_at=IsNow(tz=UTC, delta=60),
        connecting_step=None,
    )
    assert digest((sending.root / 'downloads' / 'song.flac').read_bytes()) == digest(LARGE)
    await eventually(lambda: sending.upload.state is S.COMPLETE)
    assert sending.upload.snapshot() == TransferSnapshot(
        id=IsPositiveInt,
        direction=TransferDirection.UPLOAD,
        username='bob',
        remote_path=SONG,
        state=TransferState.COMPLETE,
        size=len(LARGE),
        bytes_transferred=len(LARGE),
        speed=0.0,
        destination=None,
        incomplete_path=None,
        local_path=sending.root / 'Music' / 'song.flac',
        queue=None,
        retry=RetryInfo(attempts=0, next_attempt_at=None, last_failure=None),
        failure=None,
        created_at=IsNow(tz=UTC, delta=60),
        started_at=IsNow(tz=UTC, delta=60),
        finished_at=IsNow(tz=UTC, delta=60),
        connecting_step=None,
    )


async def test_a_user_who_goes_and_comes_back(world: World):
    """They do not know any more what waited, so it is asked for again"""
    alice = await sharer(world, {'song.flac': DATA})
    await alice.update_config(replace(alice.config, transfers=replace(alice.config.transfers, upload_slots=0)))
    bob = await world.start('bob')
    download = await bob.transfers.download('alice', SONG)
    await eventually(lambda: uploads(alice))
    await alice.stop()
    await eventually(lambda: download.snapshot().queue.waiting_for is not None)
    assert download.snapshot() == TransferSnapshot(
        id=IsPositiveInt,
        direction=TransferDirection.DOWNLOAD,
        username='alice',
        remote_path=SONG,
        state=TransferState.QUEUED,
        size=None,
        bytes_transferred=0,
        speed=0.0,
        destination=world.root / 'downloads' / 'song.flac',
        incomplete_path=None,
        local_path=None,
        queue=QueueInfo(QueueLocation.LOCAL, position=None, waiting_for=QueueWait.PEER_ONLINE, remote_reason=None),
        retry=RetryInfo(attempts=0, next_attempt_at=None, last_failure=None),
        failure=None,
        created_at=IsNow(tz=UTC, delta=60),
        started_at=None,
        finished_at=None,
        connecting_step=None,
    )

    assert forget_transfers(alice) == 1
    await alice.update_config(replace(alice.config, transfers=replace(alice.config.transfers, upload_slots=1)))
    await alice.start()

    snapshot = await finished(download.wait())
    assert snapshot == TransferSnapshot(
        id=IsPositiveInt,
        direction=TransferDirection.DOWNLOAD,
        username='alice',
        remote_path=SONG,
        state=TransferState.COMPLETE,
        size=len(DATA),
        bytes_transferred=len(DATA),
        speed=0.0,
        destination=world.root / 'downloads' / 'song.flac',
        incomplete_path=None,
        local_path=world.root / 'downloads' / 'song.flac',
        queue=None,
        retry=RetryInfo(attempts=0, next_attempt_at=None, last_failure=None),
        failure=None,
        created_at=IsNow(tz=UTC, delta=60),
        started_at=IsNow(tz=UTC, delta=60),
        finished_at=IsNow(tz=UTC, delta=60),
        connecting_step=None,
    )
    assert digest((world.root / 'downloads' / 'song.flac').read_bytes()) == digest(DATA)


async def test_a_client_that_stops_while_it_receives(send: Callable[[], Awaitable[Sending]]):
    sending = await send()

    await sending.bob.stop()

    stopped = sending.download.snapshot()
    assert stopped == TransferSnapshot(
        id=IsPositiveInt,
        direction=TransferDirection.DOWNLOAD,
        username='alice',
        remote_path=SONG,
        state=TransferState.QUEUED,
        size=len(LARGE),
        bytes_transferred=IsInt(gt=0, lt=len(LARGE)),
        speed=0.0,
        destination=sending.root / 'downloads' / 'song.flac',
        incomplete_path=IsInstance(Path),
        local_path=None,
        queue=QueueInfo(QueueLocation.LOCAL, position=None, waiting_for=None, remote_reason=None),
        retry=RetryInfo(attempts=0, next_attempt_at=None, last_failure=None),
        failure=None,
        created_at=IsNow(tz=UTC, delta=60),
        started_at=IsNow(tz=UTC, delta=60),
        finished_at=None,
        connecting_step=None,
    )
    # The last part can be written and not be counted yet
    assert stopped.incomplete_path.stat().st_size >= stopped.bytes_transferred

    await sending.bob.start()
    await sending.without_a_limit()
    snapshot = await finished(sending.download.wait())
    assert snapshot == TransferSnapshot(
        id=IsPositiveInt,
        direction=TransferDirection.DOWNLOAD,
        username='alice',
        remote_path=SONG,
        state=TransferState.COMPLETE,
        size=len(LARGE),
        bytes_transferred=len(LARGE),
        speed=0.0,
        destination=sending.root / 'downloads' / 'song.flac',
        incomplete_path=None,
        local_path=sending.root / 'downloads' / 'song.flac',
        queue=None,
        retry=RetryInfo(attempts=0, next_attempt_at=None, last_failure=None),
        failure=None,
        created_at=IsNow(tz=UTC, delta=60),
        started_at=IsNow(tz=UTC, delta=60),
        finished_at=IsNow(tz=UTC, delta=60),
        connecting_step=None,
    )
    assert digest((sending.root / 'downloads' / 'song.flac').read_bytes()) == digest(LARGE)
    await eventually(lambda: sending.upload.state is S.COMPLETE)
    assert sending.upload.snapshot() == TransferSnapshot(
        id=IsPositiveInt,
        direction=TransferDirection.UPLOAD,
        username='bob',
        remote_path=SONG,
        state=TransferState.COMPLETE,
        size=len(LARGE),
        bytes_transferred=len(LARGE),
        speed=0.0,
        destination=None,
        incomplete_path=None,
        local_path=sending.root / 'Music' / 'song.flac',
        queue=None,
        retry=RetryInfo(attempts=0, next_attempt_at=None, last_failure=None),
        failure=None,
        created_at=IsNow(tz=UTC, delta=60),
        started_at=IsNow(tz=UTC, delta=60),
        finished_at=IsNow(tz=UTC, delta=60),
        connecting_step=None,
    )


@pytest.mark.skipif(sys.platform != 'linux', reason="needs a file system that takes any name")
async def test_a_name_that_is_not_text_is_not_shared(world: World):
    alice = await sharer(world, {'song.flac': DATA})
    name = os.fsencode(world.root / 'Music') + b'/bad\xff name.flac'
    os.close(os.open(name, os.O_CREAT | os.O_WRONLY))
    await alice.shares.scan()
    bob = await world.start('bob')

    listing = await finished(bob.users.browse('alice'))

    assert [file.remote_path for folder in listing.directories for file in folder.files] == [SONG]  # type: ignore[attr-defined]
