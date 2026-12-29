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

from aioslsk.client import SoulSeekClient
from aioslsk.commands import (
    PeerGetDirectoryContentCommand,
    PeerGetSharesCommand,
    PeerGetUserInfoCommand,
)
from aioslsk.network.connection import PeerConnectionType
from aioslsk.network.network import PeerConnectMode
from aioslsk.protocol.primitives import DirectoryData
from aioslsk.transfer.model import FailReason, Transfer, TransferState
from tests.e2e.fixtures import client_1, mock_server
from tests.e2e.mock.model import Settings, User
from tests.e2e.mock.server import MockServer
from tests.e2e.utils import wait_for_search_results, wait_for_transfer_state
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


async def wait_for_log(nicotine: Nicotine, *values: str, timeout: float = 10):
    """Waits for a line containing all values in the log of Nicotine+"""
    async with asyncio.timeout(timeout):
        while not any(all(value in line for value in values) for line in nicotine.read_log().splitlines()):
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

    @pytest.mark.skip(reason="a connection is made for each download, Nicotine+ only keeps one per user")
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
