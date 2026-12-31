"""Interoperability tests with Nicotine+. The tests are skipped unless the
``NICOTINE_PATH`` environment variable is set, see the README
"""

from collections.abc import AsyncGenerator
from pathlib import Path
import asyncio
import filecmp
import os
import pytest
import pytest_asyncio
import re

from aioslsk.client import SoulSeekClient
from aioslsk.commands import (
    PeerGetDirectoryContentCommand,
    PeerGetSharesCommand,
    PeerGetUserInfoCommand,
)
from aioslsk.network.connection import PeerConnectionType
from aioslsk.network.network import PeerConnectMode
from aioslsk.protocol.primitives import DirectoryData
from aioslsk.transfer.model import AbortReason, FailReason, Transfer, TransferState
from tests.e2e.fixtures import client_1, client_2, mock_server
from tests.e2e.mock.model import Settings, User
from tests.e2e.mock.server import MockServer
from tests.e2e.utils import (
    wait_for_search_request,
    wait_for_search_results,
    wait_for_transfer_added,
    wait_for_transfer_state,
    wait_until_client_has_no_parent,
    wait_for_potential_parent,
    wait_until_client_has_parent,
)
from .nicotine import (
    DESCRIPTION,
    NICOTINE_PATH_VARIABLE,
    SHARE_NAME,
    UNUSED_PORT,
    UPLOAD_SLOTS,
    USERNAME,
    Nicotine,
)


NICOTINE_PATH = os.environ.get(NICOTINE_PATH_VARIABLE)
ALBUM_FILE = f'{SHARE_NAME}\\Cool_Test_Album\\Strange_Drone_Impact.mp3'
SMALL_FILE = f'{SHARE_NAME}\\Hot_Test_Album\\CD01\\01-Hot_Artist-Hot_Test_Song.mp3'
LARGE_FILE = f'{SHARE_NAME}\\Kevin_MacLeod-Galway.flac'
INDIRECT = 'indirect'
WISHLIST_INTERVAL = 1
PICTURE = bytes(range(256))
SPEED_LIMIT = 100
"""Speed (KB/s) with which there is enough time to stop a transfer"""
UPLOAD_SPEED = 10000
"""Average upload speed for which children are accepted"""
SEARCHING_USER = 'searching_user'

pytestmark = pytest.mark.skipif(not NICOTINE_PATH, reason=f"{NICOTINE_PATH_VARIABLE} is not set")


@pytest_asyncio.fixture
async def stopped_nicotine(tmp_path: Path, mock_server: MockServer) -> AsyncGenerator[Nicotine, None]:
    """Nicotine+ process which should be started by the test"""
    directory = tmp_path / 'nicotine'
    directory.mkdir()
    process = Nicotine(Path(NICOTINE_PATH).resolve(), directory)

    try:
        yield process

    finally:
        await process.stop()
        # Shown by pytest if the test failed
        if process.log_path.exists():
            print(process.read_log())


@pytest_asyncio.fixture
async def nicotine(stopped_nicotine: Nicotine, mock_server: MockServer) -> Nicotine:
    await stopped_nicotine.start(mock_server)
    return stopped_nicotine


@pytest.fixture(params=[PeerConnectMode.RACE, PeerConnectMode.FALLBACK, INDIRECT])
def connect_mode(
    request: pytest.FixtureRequest,
    mock_server: MockServer,
    nicotine: Nicotine,
    client_1: SoulSeekClient,
) -> PeerConnectMode | str:
    """Runs the test for each of the ways to connect to Nicotine+"""
    if request.param == INDIRECT:
        # Let the direct connection fail
        user: User = mock_server.find_user_by_name(USERNAME)
        user.port = UNUSED_PORT
        client_1.settings.network.peer.connect_mode = PeerConnectMode.FALLBACK

    else:
        client_1.settings.network.peer.connect_mode = request.param

    return request.param


@pytest.fixture(params=[True, False], ids=['direct', 'indirect'])
def is_reachable(request: pytest.FixtureRequest, mock_server: MockServer, client_1: SoulSeekClient) -> bool:
    """Runs the test with and without Nicotine+ being able to connect to the
    client
    """
    if not request.param:
        user: User = mock_server.find_user_by_name(client_1.session.user.name)
        user.port = UNUSED_PORT
        user.obfuscated_port = 0

    return request.param


def flatten(directories: list[DirectoryData]) -> dict[str, int]:
    """Returns the remote path and size of all files in the directories"""
    return {
        f'{directory.name}\\{file.filename}': file.filesize for directory in directories for file in directory.files
    }


def assert_connect_mode(client: SoulSeekClient, connect_mode: PeerConnectMode | str):
    """Verifies that the expected type of connection was made. Either type is
    possible when racing
    """
    connections = client.network.get_active_peer_connections(USERNAME, PeerConnectionType.PEER)
    assert connections

    if connect_mode != PeerConnectMode.RACE:
        assert all(connection.incoming is (connect_mode == INDIRECT) for connection in connections)


def assert_reachable(client: SoulSeekClient, is_reachable: bool):
    """Verifies that we made the connection if Nicotine+ cannot connect to the
    client. Either is possible if it can
    """
    connections = client.network.get_active_peer_connections(USERNAME, PeerConnectionType.PEER)
    assert connections

    if not is_reachable:
        assert not any(connection.incoming for connection in connections)


async def assert_downloaded(nicotine: Nicotine, transfer: Transfer):
    await wait_for_transfer_state(transfer, TransferState.COMPLETE)
    assert filecmp.cmp(transfer.local_path, nicotine.get_shared_files()[transfer.remote_path], shallow=False)


def get_shared_file(client: SoulSeekClient, filename: str) -> tuple[str, Path]:
    """Returns the remote path and the local path of a file shared by the client"""
    for directory in client.shares.shared_directories:
        for item in directory.items:
            if item.filename == filename:
                return item.get_remote_path(), Path(item.get_absolute_path())

    raise ValueError(f"file is not shared : {filename}")


def get_requested_offsets(nicotine: Nicotine) -> list[int]:
    """Returns the offsets Nicotine+ requested for its downloads"""
    return [int(offset) for offset in re.findall(r"OUT: <F - FileOffset> .*'offset': (\d+)", nicotine.read_log())]


async def wait_for_log(nicotine: Nicotine, *values: str, timeout: float = 10):
    """Waits for a line containing all values in the log of Nicotine+"""
    async with asyncio.timeout(timeout):
        while not any(all(value in line for value in values) for line in nicotine.read_log().splitlines()):
            await asyncio.sleep(0.05)


async def start_download(nicotine: Nicotine, client: SoulSeekClient) -> Transfer:
    """Starts a slow download and waits until a part of it is received"""
    await nicotine.run_command('limit_uploads', SPEED_LIMIT)
    transfer = await client.transfers.download(USERNAME, LARGE_FILE)
    await wait_for_transfer_state(transfer, TransferState.DOWNLOADING)
    await wait_for_bytes_transfered(transfer)
    return transfer


async def start_upload(nicotine: Nicotine, client: SoulSeekClient) -> Transfer:
    """Lets Nicotine+ start a slow download and waits until a part of it is sent"""
    client.network.set_upload_speed_limit(SPEED_LIMIT)
    remote_path, _ = get_shared_file(client, LARGE_FILE.rpartition('\\')[2])
    await nicotine.run_command('download', client.session.user.name, remote_path)
    transfer = await wait_for_transfer_added(client, initial_amount=0, timeout=10)
    await wait_for_transfer_state(transfer, TransferState.UPLOADING)
    await wait_for_bytes_transfered(transfer)
    return transfer


async def assert_uploaded(nicotine: Nicotine, client: SoulSeekClient, transfer: Transfer):
    await wait_for_transfer_state(transfer, TransferState.COMPLETE)
    await nicotine.wait_for_status('download_status', client.session.user.name, transfer.remote_path, 'Finished')
    local_path = Path(transfer.local_path)
    assert filecmp.cmp(nicotine.download_dir / local_path.name, local_path, shallow=False)


async def wait_for_branch(mock_server: MockServer, username: str, level: int, root: str, timeout: float = 10):
    """Waits until the user has reported the branch values to the server"""
    async with asyncio.timeout(timeout):
        while True:
            values = mock_server.distributed_tree[username]
            if (values.level, values.root) == (level, root):
                return

            await asyncio.sleep(0.05)


async def wait_for_bytes_transfered(transfer: Transfer, timeout: float = 10):
    async with asyncio.timeout(timeout):
        while not transfer.bytes_transfered:
            await asyncio.sleep(0.01)


class TestNicotine:
    @pytest.mark.asyncio
    async def test_browse(self, nicotine: Nicotine, client_1: SoulSeekClient, connect_mode: PeerConnectMode | str):
        directories, locked_directories = await client_1(PeerGetSharesCommand(USERNAME), response=True)

        assert flatten(directories) == {
            remote_path: path.stat().st_size for remote_path, path in nicotine.get_shared_files().items()
        }
        assert locked_directories == []
        assert_connect_mode(client_1, connect_mode)

    @pytest.mark.asyncio
    async def test_directory_contents(self, nicotine: Nicotine, client_1: SoulSeekClient):
        directory = ALBUM_FILE.rpartition('\\')[0]

        directories = await client_1(PeerGetDirectoryContentCommand(USERNAME, directory), response=True)

        assert flatten(directories) == {ALBUM_FILE: nicotine.get_shared_files()[ALBUM_FILE].stat().st_size}

    @pytest.mark.asyncio
    async def test_user_info(self, nicotine: Nicotine, client_1: SoulSeekClient):
        user_info = await client_1(PeerGetUserInfoCommand(USERNAME), response=True)

        assert user_info.description == DESCRIPTION
        assert user_info.upload_slots == UPLOAD_SLOTS
        assert user_info.has_slots_free is True
        assert user_info.queue_length == 0

    @pytest.mark.asyncio
    async def test_search(self, nicotine: Nicotine, client_1: SoulSeekClient):
        # Searches are handled in order: there can no longer be a result for the
        # first search if there is a result for the second
        no_match_request = await client_1.searches.search('Strange Galway')
        request = await client_1.searches.search('Strange Drone')
        await wait_for_search_results(request)

        assert no_match_request.results == []
        assert len(request.results) == 1
        result = request.results[0]
        assert result.username == USERNAME
        assert result.has_free_slots is True
        assert [(item.filename, item.filesize) for item in result.shared_items] == [
            (ALBUM_FILE, nicotine.get_shared_files()[ALBUM_FILE].stat().st_size)
        ]

    @pytest.mark.asyncio
    async def test_download(self, nicotine: Nicotine, client_1: SoulSeekClient, connect_mode: PeerConnectMode | str):
        transfer = await client_1.transfers.download(USERNAME, ALBUM_FILE)

        await assert_downloaded(nicotine, transfer)
        assert_connect_mode(client_1, connect_mode)

    @pytest.mark.asyncio
    async def test_download_resume(
        self,
        nicotine: Nicotine,
        client_1: SoulSeekClient,
        monkeypatch: pytest.MonkeyPatch,
    ):
        offsets = []
        calculate_offset = client_1.transfers._calculate_offset

        async def store_offset(transfer: Transfer) -> int:
            offsets.append(await calculate_offset(transfer))
            return offsets[-1]

        monkeypatch.setattr(client_1.transfers, '_calculate_offset', store_offset)

        # Download slow enough to be able to pause before the end of the file
        client_1.network.set_download_speed_limit(100)
        transfer = await client_1.transfers.download(USERNAME, LARGE_FILE)
        await wait_for_transfer_state(transfer, TransferState.DOWNLOADING)
        await wait_for_bytes_transfered(transfer)
        await client_1.transfers.pause(transfer)

        partial_size = Path(transfer.local_path).stat().st_size
        assert 0 < partial_size < transfer.filesize

        client_1.network.set_download_speed_limit(0)
        await client_1.transfers.queue(transfer)

        await assert_downloaded(nicotine, transfer)
        assert offsets == [0, partial_size]

    @pytest.mark.asyncio
    async def test_download_file_not_shared(self, nicotine: Nicotine, client_1: SoulSeekClient):
        transfer = await client_1.transfers.download(USERNAME, f'{SHARE_NAME}\\missing.mp3')

        await wait_for_transfer_state(transfer, TransferState.FAILED, reason=FailReason.FILE_NOT_SHARED)

    @pytest.mark.asyncio
    async def test_download_multiple(
        self,
        nicotine: Nicotine,
        client_1: SoulSeekClient,
        connect_mode: PeerConnectMode | str,
    ):
        """Downloads files at the same time while there is no connection yet.
        Nicotine+ only keeps a single peer (P) connection per user
        """
        transfers = [
            await client_1.transfers.download(USERNAME, remote_path)
            for remote_path in (LARGE_FILE, SMALL_FILE, ALBUM_FILE)
        ]

        for transfer in transfers:
            await assert_downloaded(nicotine, transfer)

    @pytest.mark.asyncio
    async def test_upload(
        self,
        mock_server: MockServer,
        client_1: SoulSeekClient,
        stopped_nicotine: Nicotine,
        is_reachable: bool,
    ):
        """Nicotine+ downloads multiple files from the client"""
        files = [
            get_shared_file(client_1, remote_path.rpartition('\\')[2])
            for remote_path in (LARGE_FILE, SMALL_FILE, ALBUM_FILE)
        ]
        await stopped_nicotine.start(
            mock_server, downloads=[(client_1.session.user.name, remote_path) for remote_path, _ in files]
        )

        async with asyncio.timeout(10):
            while len(client_1.transfers.transfers) < len(files):
                await asyncio.sleep(0.05)

        for transfer in client_1.transfers.transfers:
            await wait_for_transfer_state(transfer, TransferState.COMPLETE)

        for _, local_path in files:
            await wait_for_log(stopped_nicotine, 'Download finished', local_path.name)
            assert filecmp.cmp(stopped_nicotine.download_dir / local_path.name, local_path, shallow=False)

    @pytest.mark.asyncio
    @pytest.mark.parametrize('mock_server', [Settings(wishlist_interval=WISHLIST_INTERVAL)], indirect=True)
    async def test_search_received(
        self,
        mock_server: MockServer,
        client_1: SoulSeekClient,
        stopped_nicotine: Nicotine,
    ):
        """Nicotine+ searches the files of the client"""
        await stopped_nicotine.start(mock_server, wishlist=['Strange Drone'])

        # Only logged like this if Nicotine+ could decode the reply
        await wait_for_log(stopped_nicotine, 'IN: <P - FileSearchResponse>', "'freeulslots': True")
        search = client_1.searches.received_searches[0]
        assert (search.username, search.query, search.result_count) == (USERNAME, 'Strange Drone', 1)

    @pytest.mark.asyncio
    async def test_browse_received(self, nicotine: Nicotine, client_1: SoulSeekClient, is_reachable: bool):
        """Nicotine+ requests the shares of the client"""
        reply = await nicotine.run_command('browse', client_1.session.user.name)

        assert reply == {
            'username': client_1.session.user.name,
            'files': {
                item.get_remote_path(): Path(item.get_absolute_path()).stat().st_size
                for directory in client_1.shares.shared_directories
                for item in directory.items
            },
            'locked_files': {},
        }
        assert len(reply['files']) == len(nicotine.get_shared_files())
        assert_reachable(client_1, is_reachable)

    @pytest.mark.asyncio
    async def test_user_info_received(self, nicotine: Nicotine, client_1: SoulSeekClient, is_reachable: bool):
        """Nicotine+ requests the user info of the client"""
        client_1.settings.credentials.info.description = DESCRIPTION
        client_1.settings.credentials.info.picture = PICTURE

        reply = await nicotine.run_command('user_info', client_1.session.user.name)

        assert reply == {
            'username': client_1.session.user.name,
            'description': DESCRIPTION,
            'picture': PICTURE.hex(),
            'upload_slots': client_1.transfers.get_upload_slots(),
            'queue_size': 0,
            'has_slots_free': True,
        }
        assert_reachable(client_1, is_reachable)


class TestNicotineStopTransfer:
    """Stopping and continuing transfers from both sides"""

    @pytest.mark.asyncio
    async def test_download_abort(self, nicotine: Nicotine, client_1: SoulSeekClient):
        """We abort the download and queue it again"""
        username = client_1.session.user.name
        transfer = await start_download(nicotine, client_1)
        partial_path = Path(transfer.local_path)

        await client_1.transfers.abort(transfer)

        await wait_for_transfer_state(transfer, TransferState.ABORTED, abort_reason=AbortReason.REQUESTED)
        assert not partial_path.exists()
        await nicotine.wait_for_status('upload_status', username, LARGE_FILE, 'Cancelled')

        await nicotine.run_command('limit_uploads', 0)
        await client_1.transfers.queue(transfer)

        await assert_downloaded(nicotine, transfer)
        await nicotine.wait_for_status('upload_status', username, LARGE_FILE, 'Finished')

    @pytest.mark.asyncio
    async def test_download_aborted_by_nicotine(self, nicotine: Nicotine, client_1: SoulSeekClient):
        """Nicotine+ aborts the upload and starts it again"""
        username = client_1.session.user.name
        transfer = await start_download(nicotine, client_1)

        await nicotine.run_command('abort_upload', username, LARGE_FILE)

        await wait_for_transfer_state(transfer, TransferState.FAILED, reason=FailReason.CANCELLED)
        assert Path(transfer.local_path).stat().st_size < transfer.filesize

        await nicotine.run_command('limit_uploads', 0)
        await nicotine.run_command('retry_upload', username, LARGE_FILE)

        await assert_downloaded(nicotine, transfer)

    @pytest.mark.asyncio
    async def test_download_queued_aborted_by_nicotine(self, nicotine: Nicotine, client_1: SoulSeekClient):
        """Nicotine+ aborts an upload that is waiting for another upload"""
        active_transfer = await start_download(nicotine, client_1)
        transfer = await client_1.transfers.download(USERNAME, SMALL_FILE)
        await nicotine.wait_for_status('upload_status', client_1.session.user.name, SMALL_FILE, 'Queued')

        await nicotine.run_command('abort_upload', client_1.session.user.name, SMALL_FILE)

        await wait_for_transfer_state(transfer, TransferState.FAILED, reason=FailReason.CANCELLED)
        assert active_transfer.state.VALUE == TransferState.DOWNLOADING

    @pytest.mark.asyncio
    async def test_upload_paused_by_nicotine(self, nicotine: Nicotine, client_1: SoulSeekClient):
        """Nicotine+ pauses the download and continues it"""
        username = client_1.session.user.name
        transfer = await start_upload(nicotine, client_1)

        await nicotine.run_command('pause_download', username, transfer.remote_path)

        await wait_for_transfer_state(transfer, TransferState.FAILED)
        await nicotine.wait_for_status('download_status', username, transfer.remote_path, 'Paused')

        client_1.network.set_upload_speed_limit(0)
        await nicotine.run_command('retry_download', username, transfer.remote_path)

        await assert_uploaded(nicotine, client_1, transfer)
        # Continued from the partial file
        first_offset, last_offset = get_requested_offsets(nicotine)
        assert first_offset == 0
        assert 0 < last_offset < transfer.filesize

    @pytest.mark.asyncio
    @pytest.mark.parametrize('is_paused', [False, True], ids=['abort', 'pause'])
    async def test_upload_stop(self, nicotine: Nicotine, client_1: SoulSeekClient, is_paused: bool):
        """We abort or pause the upload and queue it again"""
        username = client_1.session.user.name
        transfer = await start_upload(nicotine, client_1)

        if is_paused:
            await client_1.transfers.pause(transfer)
            await wait_for_transfer_state(transfer, TransferState.PAUSED)

        else:
            await client_1.transfers.abort(transfer)
            await wait_for_transfer_state(transfer, TransferState.ABORTED, abort_reason=AbortReason.REQUESTED)

        await nicotine.wait_for_status('download_status', username, transfer.remote_path, 'Cancelled')

        client_1.network.set_upload_speed_limit(0)
        await client_1.transfers.queue(transfer)

        await assert_uploaded(nicotine, client_1, transfer)


class TestNicotineDistributed:
    @staticmethod
    async def _make_nicotine_root(mock_server: MockServer):
        """Nicotine+ only accepts children after receiving a search request from
        the server
        """
        await mock_server.set_upload_speed(USERNAME, uploads=10, speed=UPLOAD_SPEED)
        await mock_server.send_search_request(USERNAME, sender=SEARCHING_USER, query='first', ticket=1)

    @pytest.mark.asyncio
    async def test_parent(self, mock_server: MockServer, nicotine: Nicotine, client_1: SoulSeekClient):
        """Nicotine+ is the parent of the client"""
        username = client_1.session.user.name
        await self._make_nicotine_root(mock_server)
        await nicotine.wait_for_reply('distributed_search')

        await mock_server.send_potential_parents(username, [USERNAME])
        await wait_for_potential_parent(client_1, USERNAME)
        assert client_1.distributed_network.parent is None

        await mock_server.send_search_request(USERNAME, sender=SEARCHING_USER, query='second', ticket=2)
        await wait_until_client_has_parent(client_1)
        parent = client_1.distributed_network.parent
        assert (parent.username, parent.branch_level, parent.branch_root) == (USERNAME, 0, USERNAME)
        await wait_for_branch(mock_server, username, 1, USERNAME)

        await wait_for_search_request(client_1)
        search = client_1.searches.received_searches[-1]
        assert (search.username, search.query) == (SEARCHING_USER, 'second')

        await nicotine.stop()
        await wait_until_client_has_no_parent(client_1)

    @pytest.mark.asyncio
    async def test_child(self, mock_server: MockServer, nicotine: Nicotine, client_1: SoulSeekClient):
        """Nicotine+ is the child of the client"""
        username = client_1.session.user.name
        await mock_server.set_upload_speed(username, uploads=10, speed=UPLOAD_SPEED)

        await mock_server.send_potential_parents(USERNAME, [username])

        await wait_for_branch(mock_server, USERNAME, 1, username)
        assert [child.username for child in client_1.distributed_network.children] == [USERNAME]

        await mock_server.send_search_request(username, sender=SEARCHING_USER, query='test', ticket=3)
        search = await nicotine.wait_for_reply('distributed_search')
        assert search == {'username': SEARCHING_USER, 'query': 'test', 'ticket': 3}

        await nicotine.stop()
        async with asyncio.timeout(10):
            while client_1.distributed_network.children:
                await asyncio.sleep(0.05)

    @pytest.mark.asyncio
    async def test_parent_and_child(
        self,
        mock_server: MockServer,
        nicotine: Nicotine,
        client_1: SoulSeekClient,
        client_2: SoulSeekClient,
    ):
        """Nicotine+ is the child of the first and the parent of the second
        client
        """
        root, child = client_1.session.user.name, client_2.session.user.name
        await mock_server.set_upload_speed(root, uploads=10, speed=UPLOAD_SPEED)
        await mock_server.set_upload_speed(USERNAME, uploads=10, speed=UPLOAD_SPEED)

        await mock_server.send_potential_parents(USERNAME, [root])
        await wait_for_branch(mock_server, USERNAME, 1, root)
        await mock_server.send_potential_parents(child, [USERNAME])
        await wait_for_potential_parent(client_2, USERNAME)

        await mock_server.send_search_request(root, sender=SEARCHING_USER, query='test', ticket=4)
        await wait_for_branch(mock_server, child, 2, root)

        parent = client_2.distributed_network.parent
        assert (parent.username, parent.branch_level, parent.branch_root) == (USERNAME, 1, root)

        await wait_for_search_request(client_2)
        search = client_2.searches.received_searches[-1]
        assert (search.username, search.query) == (SEARCHING_USER, 'test')
