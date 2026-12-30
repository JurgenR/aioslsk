"""Tests with Nicotine+, both clients are connected to the mock server

They are skipped unless the environment variable has the directory in which
Nicotine+ is installed::

    uv pip install --no-deps --target build/nicotine -r tests/interop/requirements.txt
    NICOTINE_PATH=build/nicotine uv run pytest tests/interop

The other client runs on the real clock, so these wait with real sleeps
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from dataclasses import replace
import filecmp
import os
from pathlib import Path
import re
import shutil

import pytest
import pytest_asyncio

from aioslsk import QueueWait, Transfer, TransferDirection, TransferFailure, TransferState
from aioslsk.config import LimitsConfig, PeerConnectMode, SharedDirectoryConfig, SharesConfig, UserInfoConfig
from aioslsk.events import SearchRequestReceived, TransferStateChanged
from tests.e2e.mock.model import Settings
from tests.e2e.mock.server import MockServer
from tests.e2e.test_client_downloads import StrictClient, World, finished
from tests.e2e.test_mock_server import free_port
from tests.interop.nicotine import (
    DESCRIPTION,
    FILE_SHARES,
    NICOTINE_PATH_VARIABLE,
    SHARE_NAME,
    UNUSED_PORT,
    UPLOAD_SLOTS,
    USERNAME,
    Nicotine,
)

NICOTINE_PATH = os.environ.get(NICOTINE_PATH_VARIABLE)
LOCALHOST = '127.0.0.1'
CLIENT = 'user0'
OTHER_CLIENT = 'user1'
ALBUM_FILE = f'{SHARE_NAME}\\Cool_Test_Album\\Strange_Drone_Impact.mp3'
SMALL_FILE = f'{SHARE_NAME}\\Hot_Test_Album\\CD01\\01-Hot_Artist-Hot_Test_Song.mp3'
LARGE_FILE = f'{SHARE_NAME}\\Kevin_MacLeod-Galway.flac'
SPEED_LIMIT = 100
"""Slow enough in kB/s to stop the large file while it is on its way"""
UPLOAD_SPEED = 10_000
"""Fast enough to be allowed to have children"""
WISHLIST_INTERVAL = 1
PICTURE = bytes(range(256))
TIMEOUT = 15
POLL_INTERVAL = 0.05
INDIRECT = 'indirect'
"""Nicotine+ cannot be reached and has to connect to us"""
CONNECTED = re.compile(rf'\[.*\|P\|{USERNAME}\] connected \((.*?)(?:, obfuscated)?\)')
OFFSET_SENT = re.compile(r"OUT: <F - FileOffset> .*'offset': (\d+)")

StartClient = Callable[..., Awaitable[StrictClient]]

pytestmark = pytest.mark.skipif(not NICOTINE_PATH, reason=f"{NICOTINE_PATH_VARIABLE} is not set")


@pytest_asyncio.fixture
async def server(request: pytest.FixtureRequest) -> AsyncIterator[MockServer]:
    settings = getattr(request, 'param', None) or Settings()
    server = MockServer(hostname=LOCALHOST, ports={free_port()}, settings=settings)
    await server.connect(start_serving=True)
    yield server
    await server.disconnect()


@pytest_asyncio.fixture
async def start_client(tmp_path: Path, server: MockServer) -> AsyncIterator[StartClient]:
    """Starts a client that shares the same files as Nicotine+"""
    world = World(tmp_path, next(iter(server.ports)))

    async def start(name: str = CLIENT, connect_mode: PeerConnectMode = PeerConnectMode.RACE) -> StrictClient:
        shared = tmp_path / name / 'shared'
        shutil.copytree(FILE_SHARES, shared)
        config = world.config(name)
        download = replace(config.transfers.download, directory=tmp_path / name / 'downloads')
        client = StrictClient(
            replace(
                config,
                network=replace(config.network, connect_mode=connect_mode),
                shares=SharesConfig((SharedDirectoryConfig(shared),), scan_on_start=False),
                transfers=replace(config.transfers, download=download),
            )
        )
        world.clients.append(client)
        await client.start()
        await client.shares.scan()
        user = server.find_user_by_name(name)
        await wait_until(lambda: user.port and user.shared_file_count)
        return client

    yield start

    for client in world.clients:
        await client.stop()


@pytest_asyncio.fixture
async def stopped_nicotine(tmp_path: Path, server: MockServer) -> AsyncIterator[Nicotine]:
    # Needs the server to be stopped before it, that waits for its connections
    directory = tmp_path / 'nicotine'
    directory.mkdir()
    nicotine = Nicotine(Path(NICOTINE_PATH or '').resolve(), directory)
    try:
        yield nicotine

    finally:
        await nicotine.stop()
        # Shown when the test fails
        if nicotine.log_path.exists():
            print(nicotine.read_log())


@pytest_asyncio.fixture
async def nicotine(stopped_nicotine: Nicotine, server: MockServer) -> Nicotine:
    await stopped_nicotine.start(server)
    return stopped_nicotine


@pytest.fixture
def connections(caplog: pytest.LogCaptureFixture) -> Callable[[], set[str]]:
    """Returns how the connections for messages with Nicotine+ were made"""
    caplog.set_level('DEBUG', 'aioslsk')

    def made() -> set[str]:
        # It is also used after the test, which has log records of its own
        records = caplog.get_records('setup') + caplog.get_records('call')
        matches = (CONNECTED.match(record.getMessage()) for record in records)
        return {match[1] for match in matches if match}

    return made


@pytest.fixture(params=[PeerConnectMode.RACE.value, PeerConnectMode.FALLBACK.value, INDIRECT])
def mode(
    request: pytest.FixtureRequest, server: MockServer, nicotine: Nicotine, connections: Callable[[], set[str]]
) -> Iterator[PeerConnectMode]:
    """Connects in every way, and checks that it was that one"""
    if request.param == INDIRECT:
        server.find_user_by_name(USERNAME).port = UNUSED_PORT
        yield PeerConnectMode.FALLBACK
        assert connections() == {'incoming, indirect'}

    elif request.param == PeerConnectMode.FALLBACK.value:
        yield PeerConnectMode.FALLBACK
        assert connections() == {'outgoing'}

    else:
        yield PeerConnectMode.RACE
        assert connections()


@pytest_asyncio.fixture(params=[True, False], ids=['direct', 'indirect'])
async def reached_client(
    request: pytest.FixtureRequest,
    server: MockServer,
    start_client: StartClient,
    connections: Callable[[], set[str]],
) -> AsyncIterator[StrictClient]:
    """A client that Nicotine+ connects to. When it cannot, the client is asked
    to make the connection
    """
    client = await start_client()
    if not request.param:
        user = server.find_user_by_name(CLIENT)
        user.port = UNUSED_PORT
        user.obfuscated_port = 0

    yield client

    # Nicotine+ tries both at once when it can reach us
    assert connections() if request.param else connections() == {'outgoing, indirect'}


async def wait_until(condition: Callable[[], object], timeout: float = TIMEOUT) -> None:
    async with asyncio.timeout(timeout):
        while not condition():
            await asyncio.sleep(POLL_INTERVAL)


async def wait_for_log(nicotine: Nicotine, *values: str) -> None:
    """Waits for a line with all the values in the log of Nicotine+"""
    await wait_until(
        lambda: any(all(value in line for value in values) for line in nicotine.read_log().splitlines()),
    )


async def set_limits(client: StrictClient, **limits: int) -> None:
    """Sets the speed limits, without any there are none"""
    network = replace(client.config.network, limits=LimitsConfig(**limits))
    await client.update_config(replace(client.config, network=network))


def shared_file(client: StrictClient, remote_path: str) -> str:
    """The path that others see of the file that Nicotine+ shares as well"""
    directory = client.config.shares.directories[0].path
    [path] = Path(directory).rglob(remote_path.rpartition('\\')[2])
    return '\\'.join(('shared', *path.relative_to(directory).parts))


def uploads(client: StrictClient) -> list[Transfer]:
    return [transfer for transfer in client.transfers.list() if transfer.direction is TransferDirection.UPLOAD]


async def assert_downloaded(nicotine: Nicotine, transfer: Transfer) -> None:
    snapshot = await finished(transfer.wait())
    assert snapshot.state is TransferState.COMPLETE, snapshot
    assert filecmp.cmp(snapshot.local_path, nicotine.get_shared_files()[transfer.remote_path], shallow=False)


async def assert_uploaded(nicotine: Nicotine, transfer: Transfer) -> None:
    await wait_until(lambda: transfer.state is TransferState.COMPLETE)
    await nicotine.wait_for_status('download_status', CLIENT, transfer.remote_path, 'Finished')
    local_path = transfer.snapshot().local_path
    assert filecmp.cmp(nicotine.download_dir / local_path.name, local_path, shallow=False)


async def start_download(nicotine: Nicotine, client: StrictClient) -> Transfer:
    """Starts a slow download and waits until a part of it is received"""
    await nicotine.run_command('limit_uploads', SPEED_LIMIT)
    transfer = await client.transfers.download(USERNAME, LARGE_FILE)
    await wait_until(lambda: transfer.snapshot().bytes_transferred)
    return transfer


def record_offsets(client: StrictClient) -> list[int]:
    """Returns a list that gets the offset of every transfer that starts"""
    offsets: list[int] = []

    def on_state_changed(event: TransferStateChanged) -> None:
        if event.snapshot.state is TransferState.TRANSFERRING:
            offsets.append(event.snapshot.bytes_transferred)

    client.events.on(TransferStateChanged, on_state_changed)
    return offsets


async def start_upload(nicotine: Nicotine, client: StrictClient) -> Transfer:
    """Starts a slow upload and waits until a part of it is sent"""
    await set_limits(client, upload_kbps=SPEED_LIMIT)
    await nicotine.run_command('download', CLIENT, shared_file(client, LARGE_FILE))
    await wait_until(lambda: uploads(client) and uploads(client)[0].snapshot().bytes_transferred)
    return uploads(client)[0]


async def wait_for_branch(server: MockServer, username: str, level: int, root: str) -> None:
    def branch() -> tuple[int, str]:
        peer = server.distributed_tree[username]
        return peer.level, peer.root

    await wait_until(lambda: branch() == (level, root))


class TestRequests:
    async def test_browse(self, nicotine: Nicotine, start_client: StartClient, mode: PeerConnectMode):
        client = await start_client(connect_mode=mode)

        shares = await client.users.browse(USERNAME)

        files = {file.remote_path: file.size for directory in shares.directories for file in directory.files}
        assert files == {name: path.stat().st_size for name, path in nicotine.get_shared_files().items()}

    async def test_open_shares(self, nicotine: Nicotine, start_client: StartClient):
        client = await start_client()

        async with await client.users.open_shares(USERNAME) as shares:
            await shares.wait()
            assert shares.file_count == len(nicotine.get_shared_files())

    async def test_directory_contents(self, nicotine: Nicotine, start_client: StartClient):
        client = await start_client()

        directory = await client.users.get_directory(USERNAME, ALBUM_FILE.rpartition('\\')[0])

        assert [file.remote_path for file in directory.files] == [ALBUM_FILE]

    async def test_user_info(self, nicotine: Nicotine, start_client: StartClient):
        client = await start_client()

        info = await client.users.get_info(USERNAME)

        assert info.description == DESCRIPTION
        assert (info.upload_slots, info.has_slots_free, info.queue_size) == (UPLOAD_SLOTS, True, 0)

    async def test_search(self, nicotine: Nicotine, start_client: StartClient):
        client = await start_client()

        async with (
            await client.search.start('Strange Galway') as nothing,
            await client.search.start('Strange Drone') as search,
        ):
            async with asyncio.timeout(TIMEOUT):
                [result] = await search.collect(1)

            assert nothing.results == ()

        assert (result.username, result.has_free_slots) == (USERNAME, True)
        assert [file.remote_path for file in result.files] == [ALBUM_FILE]

    @pytest.mark.parametrize('server', [Settings(wishlist_interval=WISHLIST_INTERVAL)], indirect=True)
    async def test_search_received(self, server: MockServer, start_client: StartClient, stopped_nicotine: Nicotine):
        client = await start_client()
        searches: list[SearchRequestReceived] = []
        client.events.on(SearchRequestReceived, searches.append)

        await stopped_nicotine.start(server, wishlist=['Strange Drone'])

        await wait_for_log(stopped_nicotine, 'IN: <P - FileSearchResponse>', "'freeulslots': True")
        assert (searches[0].username, searches[0].query) == (USERNAME, 'Strange Drone')

    async def test_browse_received(self, nicotine: Nicotine, reached_client: StrictClient):
        reply = await nicotine.run_command('browse', CLIENT)

        expected = {
            shared_file(reached_client, name): path.stat().st_size for name, path in nicotine.get_shared_files().items()
        }
        assert reply == {'username': CLIENT, 'files': expected, 'locked_files': {}}

    async def test_user_info_received(self, nicotine: Nicotine, reached_client: StrictClient):
        await reached_client.update_config(replace(reached_client.config, info=UserInfoConfig(DESCRIPTION, PICTURE)))

        reply = await nicotine.run_command('user_info', CLIENT)

        assert reply == {
            'username': CLIENT,
            'description': DESCRIPTION,
            'picture': PICTURE.hex(),
            'upload_slots': reached_client.config.transfers.upload_slots,
            'queue_size': 0,
            'has_slots_free': True,
        }


class TestTransfers:
    async def test_download(self, nicotine: Nicotine, start_client: StartClient, mode: PeerConnectMode):
        client = await start_client(connect_mode=mode)

        await assert_downloaded(nicotine, await client.transfers.download(USERNAME, ALBUM_FILE))

    async def test_download_multiple(self, nicotine: Nicotine, start_client: StartClient, mode: PeerConnectMode):
        """Downloads files at the same time while there is no connection yet.
        Nicotine+ only keeps one connection for messages for each user
        """
        client = await start_client(connect_mode=mode)

        transfers = [await client.transfers.download(USERNAME, name) for name in (LARGE_FILE, SMALL_FILE, ALBUM_FILE)]

        for transfer in transfers:
            await assert_downloaded(nicotine, transfer)

    async def test_download_file_not_shared(self, nicotine: Nicotine, start_client: StartClient):
        client = await start_client()

        transfer = await client.transfers.download(USERNAME, f'{SHARE_NAME}\\missing.mp3')

        snapshot = await finished(transfer.wait())
        assert snapshot.failure.reason is TransferFailure.FILE_NOT_SHARED

    async def test_download_refused_for_now(
        self, server: MockServer, start_client: StartClient, stopped_nicotine: Nicotine
    ):
        """Nicotine+ only accepts a few files at a time, the others are
        requested again
        """
        await stopped_nicotine.start(server, file_limit=2)
        await stopped_nicotine.run_command('limit_uploads', SPEED_LIMIT)
        client = await start_client()
        names = sorted(stopped_nicotine.get_shared_files(), key=lambda name: name != LARGE_FILE)

        transfers = [await client.transfers.download(USERNAME, name) for name in names]

        def refused() -> list[str | None]:
            queues = [transfer.snapshot().queue for transfer in transfers]
            return [
                queue.remote_reason
                for queue in queues
                if queue is not None and queue.waiting_for is QueueWait.TEMPORARILY_REFUSED
            ]

        await wait_until(refused)
        assert set(refused()) == {'Too many files'}

        await stopped_nicotine.run_command('limit_uploads', 0)
        for transfer in transfers:
            await assert_downloaded(stopped_nicotine, transfer)

    async def test_upload(self, server: MockServer, reached_client: StrictClient, stopped_nicotine: Nicotine):
        """Nicotine+ downloads multiple files from us"""
        names = [shared_file(reached_client, name) for name in (LARGE_FILE, SMALL_FILE, ALBUM_FILE)]

        await stopped_nicotine.start(server, downloads=[(CLIENT, name) for name in names])

        await wait_until(lambda: len(uploads(reached_client)) == len(names))
        for transfer in uploads(reached_client):
            await assert_uploaded(stopped_nicotine, transfer)


class TestStopTransfer:
    """Stopping and continuing transfers from both sides"""

    async def test_download_pause(self, nicotine: Nicotine, start_client: StartClient):
        client = await start_client()
        transfer = await start_download(nicotine, client)

        await transfer.pause()

        received = transfer.snapshot().bytes_transferred
        assert 0 < received < transfer.snapshot().size

        offsets = record_offsets(client)
        await nicotine.run_command('limit_uploads', 0)
        await transfer.resume()

        await assert_downloaded(nicotine, transfer)
        assert offsets == [received]

    async def test_download_abort(self, nicotine: Nicotine, start_client: StartClient):
        client = await start_client()
        transfer = await start_download(nicotine, client)
        partial_path = transfer.snapshot().incomplete_path

        await transfer.abort()

        assert transfer.state is TransferState.ABORTED
        assert not partial_path.exists()
        await nicotine.wait_for_status('upload_status', CLIENT, LARGE_FILE, 'Cancelled')

        await nicotine.run_command('limit_uploads', 0)
        await transfer.restart()

        await assert_downloaded(nicotine, transfer)
        await nicotine.wait_for_status('upload_status', CLIENT, LARGE_FILE, 'Finished')

    async def test_download_aborted_by_nicotine(self, nicotine: Nicotine, start_client: StartClient):
        """The connection is closed without a reason, so we ask for the file
        again and go on from what was received
        """
        client = await start_client()
        transfer = await start_download(nicotine, client)
        offsets = record_offsets(client)

        await nicotine.run_command('abort_upload', CLIENT, LARGE_FILE)

        await wait_until(lambda: nicotine.read_log().count('IN: <P - QueueUpload>') == 2)
        await nicotine.run_command('limit_uploads', 0)

        await assert_downloaded(nicotine, transfer)
        [offset] = offsets
        assert 0 < offset < transfer.snapshot().size

    async def test_download_queued_aborted_by_nicotine(self, nicotine: Nicotine, start_client: StartClient):
        """Nicotine+ aborts an upload that is waiting for another upload"""
        client = await start_client()
        active = await start_download(nicotine, client)
        transfer = await client.transfers.download(USERNAME, SMALL_FILE)
        await nicotine.wait_for_status('upload_status', CLIENT, SMALL_FILE, 'Queued')

        await nicotine.run_command('abort_upload', CLIENT, SMALL_FILE)

        snapshot = await finished(transfer.wait())
        assert snapshot.failure.remote_reason == 'Cancelled'
        assert active.state is TransferState.TRANSFERRING

    async def test_upload_paused_by_nicotine(self, nicotine: Nicotine, start_client: StartClient):
        client = await start_client()
        transfer = await start_upload(nicotine, client)

        await nicotine.run_command('pause_download', CLIENT, transfer.remote_path)

        await wait_until(lambda: transfer.state is TransferState.FAILED)
        await nicotine.wait_for_status('download_status', CLIENT, transfer.remote_path, 'Paused')

        await set_limits(client)
        await nicotine.run_command('retry_download', CLIENT, transfer.remote_path)

        await assert_uploaded(nicotine, transfer)
        # Continued from the partial file
        first, last = (int(offset) for offset in OFFSET_SENT.findall(nicotine.read_log()))
        assert first == 0
        assert 0 < last < transfer.snapshot().size

    @pytest.mark.parametrize('stop', [Transfer.abort, Transfer.pause], ids=['abort', 'pause'])
    async def test_upload_stop(
        self, nicotine: Nicotine, start_client: StartClient, stop: Callable[[Transfer], Awaitable[None]]
    ):
        """The file is refused until the upload is removed"""
        client = await start_client()
        transfer = await start_upload(nicotine, client)
        remote_path = transfer.remote_path

        await stop(transfer)

        await nicotine.wait_for_status('download_status', CLIENT, remote_path, 'Cancelled')

        await set_limits(client)
        await nicotine.run_command('retry_download', CLIENT, remote_path)
        await wait_until(lambda: nicotine.read_log().count('IN: <P - UploadDenied>') == 2)
        await nicotine.wait_for_status('download_status', CLIENT, remote_path, 'Cancelled')

        await transfer.remove()
        await nicotine.run_command('retry_download', CLIENT, remote_path)

        await wait_until(lambda: uploads(client))
        await assert_uploaded(nicotine, uploads(client)[0])


class TestDistributed:
    """The mock server is the start of the network, the branch root gets the
    searches from it
    """

    async def test_parent(self, server: MockServer, nicotine: Nicotine, start_client: StartClient):
        client = await start_client()
        searches: list[SearchRequestReceived] = []
        client.events.on(SearchRequestReceived, searches.append)
        await server.set_upload_speed(USERNAME, uploads=10, speed=UPLOAD_SPEED)
        # Nicotine+ is a branch root after the first search from the server
        await server.send_search_request(USERNAME, sender='searcher', query='first', ticket=1)
        await nicotine.wait_for_reply('distributed_search')

        await server.send_potential_parents(CLIENT, [USERNAME])

        await wait_until(lambda: client.session.distributed.parent == USERNAME)
        distributed = client.session.distributed
        assert (distributed.branch_level, distributed.branch_root) == (1, USERNAME)
        await wait_for_branch(server, CLIENT, 1, USERNAME)

        await server.send_search_request(USERNAME, sender='searcher', query='second', ticket=2)
        await wait_until(lambda: [(search.username, search.query) for search in searches] == [('searcher', 'second')])

        await nicotine.stop()
        await wait_until(lambda: client.session.distributed.parent is None)

    async def test_child(self, server: MockServer, nicotine: Nicotine, start_client: StartClient):
        client = await start_client()
        await server.set_upload_speed(CLIENT, uploads=10, speed=UPLOAD_SPEED)

        await server.send_potential_parents(USERNAME, [CLIENT])

        await wait_for_branch(server, USERNAME, 1, CLIENT)
        assert client.session.distributed.children == (USERNAME,)

        await server.send_search_request(CLIENT, sender='searcher', query='test', ticket=3)
        reply = await nicotine.wait_for_reply('distributed_search')
        assert reply == {'username': 'searcher', 'query': 'test', 'ticket': 3}

        await nicotine.stop()
        await wait_until(lambda: not client.session.distributed.children)

    async def test_parent_and_child(self, server: MockServer, nicotine: Nicotine, start_client: StartClient):
        """Nicotine+ passes the search on from one client to the other"""
        root = await start_client()
        leaf = await start_client(OTHER_CLIENT)
        searches: list[SearchRequestReceived] = []
        leaf.events.on(SearchRequestReceived, searches.append)
        for username in (CLIENT, USERNAME):
            await server.set_upload_speed(username, uploads=10, speed=UPLOAD_SPEED)

        await server.send_potential_parents(USERNAME, [CLIENT])
        await wait_for_branch(server, USERNAME, 1, CLIENT)
        await server.send_potential_parents(OTHER_CLIENT, [USERNAME])
        await wait_for_branch(server, OTHER_CLIENT, 2, CLIENT)
        assert root.session.distributed.children == (USERNAME,)

        await server.send_search_request(CLIENT, sender='searcher', query='test', ticket=4)
        await wait_until(lambda: [(search.username, search.query) for search in searches] == [('searcher', 'test')])
