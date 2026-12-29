import asyncio
import os
import time
from typing import Optional
from unittest.mock import AsyncMock, call, Mock, MagicMock, patch

import pytest

from aioslsk.events import TransferProgressEvent
from aioslsk.exceptions import (
    InvalidStateTransition,
    ConnectionWriteError,
    PeerConnectionError,
    RequestPlaceFailedError,
    FileNotFoundError,
    FileNotSharedError,
)
from aioslsk.user.model import UserStatus, TrackingFlag
from aioslsk.network.connection import CloseReason, PeerConnection, PeerConnectionType
from aioslsk.protocol.messages import (
    GetUserStatus,
    PeerPlaceInQueueRequest,
    PeerPlaceInQueueReply,
    PeerTransferQueue,
    PeerTransferQueueFailed,
    PeerTransferRequest,
    PeerTransferReply,
)
from aioslsk.transfer.cache import TransferShelveCache
from aioslsk.transfer.model import FailReason, Transfer, TransferDirection
from aioslsk.transfer.manager import (
    DENIED_DOWNLOADS_RETRY_DELAY,
    QUEUE_RETRY_MAX_DELAY,
    QUEUE_RETRY_MIN_DELAY,
    TransferManager,
)
from aioslsk.transfer.state import (
    AbortedState,
    CompleteState,
    DownloadingState,
    InitializingState,
    QueuedState,
    TransferState,
    UploadingState,
)
from aioslsk.settings import Settings
from aioslsk.shares.model import SharedDirectory, SharedItem
from aioslsk.user.manager import UserManager


FRIEND = 'friend0'
DEFAULT_SETTINGS = {
    'credentials': {'username': 'user0', 'password': 'pass0'},
    'transfers': {'limits': {'upload_slots': 2}},
    'users': {'friends': [FRIEND]},
}
DEFAULT_FILENAME = "myfile.mp3"
DEFAULT_USERNAME = "username"
RESOURCES = os.path.join(os.path.dirname(os.path.realpath(__file__)), 'resources')


@pytest.fixture
def user_manager() -> UserManager:
    user_manager = UserManager(
        Settings(**DEFAULT_SETTINGS),
        Mock(),  # Event bus
        AsyncMock(),  # Network
    )
    user_manager.track_user = AsyncMock()
    user_manager.untrack_user = AsyncMock()
    return user_manager


@pytest.fixture
def manager(tmpdir, user_manager: UserManager) -> TransferManager:
    network = AsyncMock()
    network.upload_rate_limiter = MagicMock()
    network.download_rate_limiter = MagicMock()
    event_bus = Mock()
    event_bus.emit = AsyncMock()
    event_bus.register = Mock()
    shares_manager = Mock()
    shares_manager = AsyncMock()

    return TransferManager(
        Settings(**DEFAULT_SETTINGS),
        event_bus,  # event bus
        user_manager,
        shares_manager,  # shares manager
        network,  # network
        cache=TransferShelveCache(tmpdir),
    )


class TestTransferManager:
    @pytest.mark.asyncio
    async def test_whenAddTransfer_shouldAddTransfer(
        self,
        manager: TransferManager,
    ):

        transfer = Transfer(DEFAULT_USERNAME, DEFAULT_FILENAME, TransferDirection.DOWNLOAD)
        await manager.add(transfer)

        assert transfer.state.VALUE == TransferState.VIRGIN
        assert transfer in manager.transfers

        assert manager._management_queue.qsize() == 1

    @pytest.mark.asyncio
    async def test_whenAddTransfer_alreadyExists_shouldNotAdd(
        self,
        manager: TransferManager,
    ):

        transfer = Transfer(DEFAULT_USERNAME, DEFAULT_FILENAME, TransferDirection.DOWNLOAD)
        await manager.add(transfer)

        new_transfer = Transfer(DEFAULT_USERNAME, DEFAULT_FILENAME, TransferDirection.DOWNLOAD)
        ret_transfer = await manager.add(new_transfer)

        assert ret_transfer == transfer
        assert len(manager.transfers) == 1

    @pytest.mark.asyncio
    async def test_whenQueueTransfer_shouldSetQueuedState(
        self,
        manager: TransferManager,
    ):

        transfer = Transfer(DEFAULT_USERNAME, DEFAULT_FILENAME, TransferDirection.DOWNLOAD)
        await manager.add(transfer)

        await manager.queue(transfer)

        assert transfer.state.VALUE == TransferState.QUEUED

    @pytest.mark.asyncio
    async def test_whenAbortTransfer_download_shouldSetAbortStateAndDeleteFile(
        self,
        manager: TransferManager,
    ):

        transfer = Transfer(DEFAULT_USERNAME, DEFAULT_FILENAME, TransferDirection.DOWNLOAD)
        local_path = '/some/path.mp3'
        transfer.local_path = local_path
        await manager.add(transfer)

        await transfer.state.queue()
        await transfer.state.initialize()
        await transfer.state.start_transferring()
        with patch('aiofiles.os.path.exists', return_value=True):
            with patch('aiofiles.os.remove', return_value=None) as patched_remove:
                await manager.abort(transfer)

        assert transfer.state.VALUE == TransferState.ABORTED
        patched_remove.assert_awaited_once_with(local_path)

    @pytest.mark.asyncio
    async def test_whenAbortTransfer_upload_shouldSetAbortState(
        self,
        manager: TransferManager,
    ):

        transfer = Transfer(DEFAULT_USERNAME, DEFAULT_FILENAME, TransferDirection.UPLOAD)
        transfer.local_path = '/some/path.mp3'
        await manager.add(transfer)

        await transfer.state.queue()
        await transfer.state.initialize()
        await transfer.state.start_transferring()
        with patch('aiofiles.os.path.exists', return_value=True):
            with patch('aiofiles.os.remove', return_value=None) as patched_remove:
                await manager.abort(transfer)

        assert transfer.state.VALUE == TransferState.ABORTED
        patched_remove.assert_not_awaited()

    # Speed calculations
    def test_whenGetUploadSpeed_returnsUploadSpeed(
        self,
        manager: TransferManager,
    ):

        transfer1 = Transfer(None, None, TransferDirection.UPLOAD)
        transfer1.state = UploadingState(transfer1)
        transfer2 = Transfer(None, None, TransferDirection.UPLOAD)
        transfer2.state = UploadingState(transfer2)
        transfer3 = Transfer(None, None, TransferDirection.UPLOAD)
        transfer3.state = UploadingState(transfer3)
        transfer1.get_speed = MagicMock(return_value=1.0)
        transfer2.get_speed = MagicMock(return_value=2.0)
        transfer3.get_speed = MagicMock(return_value=0.0)

        manager._transfers = [
            transfer1,
            transfer2,
            transfer3,
        ]

        assert manager.get_upload_speed() == 3.0

    def test_whenGetUploadSpeedAndNothingUploading_returnsZero(
        self,
        manager: TransferManager,
    ):

        transfer1 = Transfer(None, None, TransferDirection.DOWNLOAD)
        transfer1.state = DownloadingState(transfer1)
        transfer1.get_speed = MagicMock(return_value=1.0)

        manager._transfers = [
            transfer1,
        ]

        assert manager.get_upload_speed() == 0.0

    def test_whenGetDownloadSpeed_returnsDownloadSpeed(
        self,
        manager: TransferManager,
    ):

        transfer1 = Transfer(None, None, TransferDirection.DOWNLOAD)
        transfer1.state = DownloadingState(transfer1)
        transfer2 = Transfer(None, None, TransferDirection.DOWNLOAD)
        transfer2.state = DownloadingState(transfer2)
        transfer3 = Transfer(None, None, TransferDirection.DOWNLOAD)
        transfer3.state = DownloadingState(transfer3)
        transfer1.get_speed = MagicMock(return_value=1.0)
        transfer2.get_speed = MagicMock(return_value=2.0)
        transfer3.get_speed = MagicMock(return_value=0.0)

        manager._transfers = [
            transfer1,
            transfer2,
            transfer3,
        ]

        assert manager.get_download_speed() == 3.0

    def test_whenGetDownloadSpeedAndNothingDownloading_returnsZero(
        self,
        manager: TransferManager,
    ):

        transfer1 = Transfer(None, None, TransferDirection.UPLOAD)
        transfer1.state = UploadingState(transfer1)
        transfer1.get_speed = MagicMock(return_value=1.0)

        manager._transfers = [
            transfer1,
        ]

        assert manager.get_download_speed() == 0.0

    def test_whenGetAverageUploadSpeed_shouldReturnSpeed(
        self,
        manager: TransferManager,
    ):

        transfer1 = Transfer(None, None, TransferDirection.DOWNLOAD)
        transfer1.state = CompleteState(transfer1)
        transfer2 = Transfer(None, None, TransferDirection.DOWNLOAD)
        transfer2.state = DownloadingState(transfer2)
        transfer3 = Transfer(None, None, TransferDirection.UPLOAD)
        transfer3.state = UploadingState(transfer3)
        transfer4 = Transfer(None, None, TransferDirection.UPLOAD)
        transfer4.state = CompleteState(transfer4)
        transfer5 = Transfer(None, None, TransferDirection.UPLOAD)
        transfer5.state = CompleteState(transfer5)
        transfer1.get_speed = MagicMock(return_value=100.0)
        transfer2.get_speed = MagicMock(return_value=100.0)
        transfer3.get_speed = MagicMock(return_value=100.0)
        transfer4.get_speed = MagicMock(return_value=10.0)
        transfer5.get_speed = MagicMock(return_value=20.0)

        manager._transfers = [
            transfer1,
            transfer2,
            transfer3,
            transfer4,
            transfer5,
        ]

        assert manager.get_average_upload_speed() == 15.0

    def test_whenGetAverageUploadSpeedNoCompleteUploads_shouldReturnZero(
        self,
        manager: TransferManager,
    ):

        transfer1 = Transfer(None, None, TransferDirection.UPLOAD)
        transfer1.state = UploadingState(transfer1)
        transfer1.get_speed = MagicMock(return_value=100.0)

        manager._transfers = [
            transfer1,
        ]

        assert manager.get_average_upload_speed() == 0.0

    # Retrieval of single transfer
    def test_whenGetTransferExists_shouldReturnTransfer(
        self,
        manager: TransferManager,
    ):

        transfer = Transfer("myuser", "myfile", TransferDirection.UPLOAD)
        manager._transfers = [
            transfer,
        ]

        assert manager.get_transfer("myuser", "myfile", TransferDirection.UPLOAD) == transfer

    def test_whenGetTransferNotExists_shouldRaiseException(
        self,
        manager: TransferManager,
    ):

        transfer = Transfer("myuser", "myfile", TransferDirection.UPLOAD)
        manager._transfers = [
            transfer,
        ]

        with pytest.raises(ValueError):
            manager.get_transfer("myuser", "myfile", TransferDirection.DOWNLOAD)

        with pytest.raises(ValueError):
            manager.get_transfer("myuser", "mynonfile", TransferDirection.UPLOAD)

        with pytest.raises(ValueError):
            manager.get_transfer("mynonuser", "myfile", TransferDirection.UPLOAD)

    # Retrieval of multiple transfers

    def test_whenGetUploading_shouldReturnUploading(
        self,
        manager: TransferManager,
    ):

        transfer0 = Transfer(None, None, TransferDirection.UPLOAD)
        transfer0.state = InitializingState(transfer0)
        transfer1 = Transfer(None, None, TransferDirection.UPLOAD)
        transfer1.state = UploadingState(transfer1)
        transfer2 = Transfer(None, None, TransferDirection.DOWNLOAD)
        transfer2.state = DownloadingState(transfer2)
        manager._transfers = [
            transfer0,
            transfer1,
            transfer2,
        ]

        assert manager.get_uploading() == [
            transfer0,
            transfer1,
        ]

    def test_whenGetDownloading_shouldReturnDownloading(
        self,
        manager: TransferManager,
    ):

        transfer0 = Transfer(None, None, TransferDirection.DOWNLOAD)
        transfer0.state = InitializingState(transfer0)
        transfer1 = Transfer(None, None, TransferDirection.UPLOAD)
        transfer1.state = UploadingState(transfer1)
        transfer2 = Transfer(None, None, TransferDirection.DOWNLOAD)
        transfer2.state = DownloadingState(transfer2)
        manager._transfers = [
            transfer0,
            transfer1,
            transfer2,
        ]

        assert manager.get_downloading() == [
            transfer0,
            transfer2,
        ]

    def test_whenGetUploads_shouldReturnUploads(self, manager: TransferManager):
        transfer1 = Transfer(None, None, TransferDirection.UPLOAD)
        transfer2 = Transfer(None, None, TransferDirection.DOWNLOAD)
        transfer3 = Transfer(None, None, TransferDirection.UPLOAD)
        manager._transfers = [
            transfer1,
            transfer2,
            transfer3,
        ]

        assert manager.get_uploads() == [transfer1, transfer3]

    def test_whenGetDownloads_shouldReturnDownloads(
        self,
        manager: TransferManager,
    ):

        transfer1 = Transfer(None, None, TransferDirection.UPLOAD)
        transfer2 = Transfer(None, None, TransferDirection.DOWNLOAD)
        transfer3 = Transfer(None, None, TransferDirection.UPLOAD)
        manager._transfers = [
            transfer1,
            transfer2,
            transfer3,
        ]

        assert manager.get_downloads() == [
            transfer2,
        ]

    @pytest.mark.parametrize('init_state', [(InitializingState), (UploadingState)])
    def test_getQueuedTransfers_alreadyUploading_shouldNotQueue(
        self,
        manager: TransferManager,
        init_state,
    ):

        transfer1 = Transfer('user0', 'user/file1', TransferDirection.UPLOAD)
        transfer1.state = init_state(transfer1)
        transfer2 = Transfer('user0', 'user/file2', TransferDirection.UPLOAD)
        transfer2.state = QueuedState(transfer2)
        transfer3 = Transfer('user0', 'user/file3', TransferDirection.UPLOAD)
        transfer3.state = QueuedState(transfer3)
        manager._transfers = [transfer1, transfer2, transfer3]

        _, uploads = manager._get_queued_transfers()

        assert len(uploads) == 0

    def test_getQueuedTransfers_multipleQueued_shouldQueueOnlyOne(
        self,
        manager: TransferManager,
    ):

        transfer1 = Transfer('user0', None, TransferDirection.UPLOAD)
        transfer1.state = QueuedState(transfer1)
        transfer2 = Transfer('user0', None, TransferDirection.UPLOAD)
        transfer2.state = QueuedState(transfer2)

        transfer3 = Transfer('user1', None, TransferDirection.UPLOAD)
        transfer3.state = QueuedState(transfer3)

        manager._transfers = [
            transfer1,
            transfer2,
            transfer3,
        ]

        _, uploads = manager._get_queued_transfers()

        # During prioritization the transfers get ranked, the list is reversed
        # to prioritize the uploads. Because both have equal ranking they will
        # be in reversed order
        assert uploads == [transfer3, transfer1]

    def test_prioritizeUploads_userOnline_shouldSortUploads(
        self,
        manager: TransferManager,
    ):

        USER = 'user0'
        USER2 = 'user1'

        user = manager._user_manager.get_user_object(USER)
        user.status = UserStatus.UNKNOWN
        user2 = manager._user_manager.get_user_object(USER2)
        user2.status = UserStatus.ONLINE

        transfer = Transfer(USER, 'C:\\dir0', TransferDirection.UPLOAD)
        transfer2 = Transfer(USER2, 'C:\\dir0', TransferDirection.UPLOAD)

        assert manager._prioritize_uploads([transfer, transfer2]) == [transfer2, transfer]

    def test_prioritizeUploads_privileged_shouldSortUploads(
        self,
        manager: TransferManager,
    ):

        USER = 'user0'
        USER2 = 'user1'

        user = manager._user_manager.get_user_object(USER)
        user.privileged = False
        user2 = manager._user_manager.get_user_object(USER2)
        user2.privileged = True

        transfer = Transfer(USER, 'C:\\dir0', TransferDirection.UPLOAD)
        transfer2 = Transfer(USER2, 'C:\\dir0', TransferDirection.UPLOAD)

        assert manager._prioritize_uploads([transfer, transfer2]) == [transfer2, transfer]

    def test_prioritizeUploads_isFriend_shouldSortUploads(
        self,
        manager: TransferManager,
    ):

        USER = 'user0'
        USER2 = FRIEND

        manager._user_manager.get_user_object(USER)
        manager._user_manager.get_user_object(USER2)

        transfer = Transfer(USER, 'C:\\dir0', TransferDirection.UPLOAD)
        transfer2 = Transfer(USER2, 'C:\\dir0', TransferDirection.UPLOAD)

        assert manager._prioritize_uploads([transfer, transfer2]) == [transfer2, transfer]

    @pytest.mark.asyncio
    async def test_manageUserTracking_shouldTrackIfUnfinished(
        self,
        manager: TransferManager,
    ):

        transfer0 = Transfer('user0', 'file0-0.mp3', TransferDirection.DOWNLOAD)
        transfer0.state = DownloadingState(transfer0)
        transfer1 = Transfer('user0', 'file0-1.mp3', TransferDirection.DOWNLOAD)
        transfer1.state = CompleteState(transfer1)
        manager._transfers = [transfer0, transfer1]

        await manager.manage_user_tracking()

        manager._user_manager.track_user.assert_awaited_once_with('user0', TrackingFlag.TRANSFER)

    @pytest.mark.asyncio
    async def test_manageUserTracking_shouldUntrackIfAllFinished(
        self,
        manager: TransferManager,
    ):

        transfer0 = Transfer('user0', 'file0-0.mp3', TransferDirection.DOWNLOAD)
        transfer0.state = AbortedState(transfer0)
        transfer1 = Transfer('user0', 'file0-1.mp3', TransferDirection.DOWNLOAD)
        transfer1.state = CompleteState(transfer1)
        manager._transfers = [transfer0, transfer1]

        await manager.manage_user_tracking()

        manager._user_manager.untrack_user.assert_awaited_once_with('user0', TrackingFlag.TRANSFER)

    @pytest.mark.asyncio
    async def test_requestPlaceInQueue(self, manager: TransferManager):
        transfer = Transfer(DEFAULT_USERNAME, DEFAULT_FILENAME, TransferDirection.DOWNLOAD)
        expected_place = 10

        response = PeerPlaceInQueueReply.Request(DEFAULT_FILENAME, expected_place)
        manager._network.create_peer_response_future = AsyncMock(return_value=(None, response))

        place = await manager.request_place_in_queue(transfer)

        manager._network.send_peer_messages.assert_awaited_once_with(
            DEFAULT_USERNAME, PeerPlaceInQueueRequest.Request(DEFAULT_FILENAME)
        )
        assert transfer.place_in_queue == expected_place
        assert place == expected_place

    @pytest.mark.asyncio
    async def test_requestPlaceInQueue_failSendingRequest(
        self,
        manager: TransferManager,
    ):

        transfer = Transfer(DEFAULT_USERNAME, DEFAULT_FILENAME, TransferDirection.DOWNLOAD)

        manager._network.send_peer_messages = AsyncMock(side_effect=ConnectionWriteError('write error'))

        with pytest.raises(RequestPlaceFailedError):
            await manager.request_place_in_queue(transfer)

        manager._network.send_peer_messages.assert_awaited_once_with(
            DEFAULT_USERNAME, PeerPlaceInQueueRequest.Request(DEFAULT_FILENAME)
        )

    @pytest.mark.asyncio
    async def test_requestPlaceInQueue_timeoutWaitingForResponse(
        self,
        manager: TransferManager,
    ):

        transfer = Transfer(DEFAULT_USERNAME, DEFAULT_FILENAME, TransferDirection.DOWNLOAD)

        with pytest.raises(RequestPlaceFailedError):
            with patch('asyncio.timeout', side_effect=asyncio.TimeoutError()):
                await manager.request_place_in_queue(transfer)

        manager._network.send_peer_messages.assert_awaited_once_with(
            DEFAULT_USERNAME, PeerPlaceInQueueRequest.Request(DEFAULT_FILENAME)
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "state,expected_reason",
        [
            # Possible states with reason response
            (TransferState.PAUSED, FailReason.CANCELLED),
            (TransferState.ABORTED, FailReason.CANCELLED),
            (TransferState.COMPLETE, FailReason.COMPLETE),
            (TransferState.QUEUED, FailReason.QUEUED),
            # Possible states with no response
            (TransferState.INITIALIZING, None),
            (TransferState.FAILED, None),
            (TransferState.UPLOADING, None),
            # Exotic states that should not be reached
            (TransferState.VIRGIN, None),
            (TransferState.DOWNLOADING, None),
            (TransferState.INCOMPLETE, None),
        ],
    )
    async def test_onPeerTransferRequest_existingUpload_shouldDoNothing(
        self,
        manager: TransferManager,
        state: TransferState.State,
        expected_reason: Optional[str],
    ):

        manager.on_transfer_state_changed = AsyncMock()
        username = 'downloader0'
        ticket = 123

        # Setup peer connection, shared item and transfer mocks
        connection = self._create_peer_connection(manager, username)

        shared_item = self._create_shared_item()
        manager._shares_manager.find_shared_item = AsyncMock(return_value=shared_item)

        self._create_upload(manager, username, state, shared_item)

        # Execute request and verify
        message = PeerTransferRequest.Request(
            direction=TransferDirection.UPLOAD.value, ticket=ticket, filename=shared_item.get_remote_path()
        )
        await manager._on_peer_transfer_request(message, connection)

        if expected_reason:
            connection.send_message.assert_awaited_once_with(
                PeerTransferReply.Request(ticket=ticket, allowed=False, reason=expected_reason)
            )
        else:
            connection.send_message.assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("exception_type", [(FileNotSharedError), (FileNotFoundError)])
    async def test_onPeerTransferRequest_nonExistingUpload_fileNotSharedOrFound_shouldDoNothing(
        self,
        manager: TransferManager,
        exception_type,
    ):

        username = 'downloader0'
        ticket = 123

        # Setup peer connection, shared item and transfer mocks
        connection = self._create_peer_connection(manager, username)

        manager._shares_manager.get_shared_item = AsyncMock(side_effect=exception_type)

        # Execute request and verify
        message = PeerTransferRequest.Request(
            direction=TransferDirection.UPLOAD.value, ticket=ticket, filename=DEFAULT_FILENAME
        )
        await manager._on_peer_transfer_request(message, connection)

        connection.send_message.assert_awaited_once_with(
            PeerTransferReply.Request(ticket=ticket, allowed=False, reason=FailReason.FILE_NOT_SHARED)
        )

    @pytest.mark.asyncio
    async def test_onPeerTransferRequest_existingUpload_fileNotSharedOrFound_shouldFailTransfer(
        self,
        manager: TransferManager,
    ):

        manager.on_transfer_state_changed = AsyncMock()
        username = 'downloader0'
        ticket = 123

        # Setup peer connection, shared item and transfer mocks
        connection = self._create_peer_connection(manager, username)

        shared_item = self._create_shared_item()
        manager._shares_manager.find_shared_item = AsyncMock(return_value=None)

        upload = self._create_upload(manager, username, TransferState.QUEUED, shared_item)

        # Execute request and verify
        message = PeerTransferRequest.Request(
            direction=TransferDirection.UPLOAD.value, ticket=ticket, filename=shared_item.get_remote_path()
        )
        await manager._on_peer_transfer_request(message, connection)

        manager.on_transfer_state_changed.assert_awaited_once_with(upload, TransferState.QUEUED, TransferState.FAILED)
        connection.send_message.assert_awaited_once_with(
            PeerTransferReply.Request(ticket=ticket, allowed=False, reason=FailReason.FILE_NOT_SHARED)
        )

    @pytest.mark.asyncio
    async def test_onPeerTransferRequest_nonExistingDownload_shouldReplyCancelled(
        self,
        manager: TransferManager,
    ):

        manager.on_transfer_state_changed = AsyncMock()
        username = 'uploader'
        ticket = 123

        # Setup peer connection, shared item and transfer mocks
        connection = self._create_peer_connection(manager, username)

        shared_item = self._create_shared_item()

        # Execute request and verify
        message = PeerTransferRequest.Request(
            direction=TransferDirection.DOWNLOAD.value, ticket=ticket, filename=shared_item.get_remote_path()
        )
        await manager._on_peer_transfer_request(message, connection)

        connection.send_message.assert_awaited_once_with(
            PeerTransferReply.Request(ticket=ticket, allowed=False, reason=FailReason.CANCELLED)
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "state,expected_reason",
        [
            # Possible states with reason response
            (TransferState.PAUSED, FailReason.CANCELLED),
            (TransferState.ABORTED, FailReason.CANCELLED),
            (TransferState.COMPLETE, FailReason.COMPLETE),
            # Possible states with no response
            (TransferState.DOWNLOADING, None),
            (TransferState.INITIALIZING, None),
            # Possible states with no response
            (TransferState.INITIALIZING, None),
        ],
    )
    async def test_onPeerTransferRequest_existingDownload_shouldReply(
        self,
        manager: TransferManager,
        state: TransferState.State,
        expected_reason: Optional[str],
    ):

        manager.on_transfer_state_changed = AsyncMock()
        username = 'uploader'
        ticket = 123

        # Setup peer connection, shared item and transfer mocks
        connection = self._create_peer_connection(manager, username)

        shared_item = self._create_shared_item()
        manager._shares_manager.get_shared_item = AsyncMock(return_value=shared_item)

        self._create_download(manager, username, state, shared_item)

        # Execute request and verify
        message = PeerTransferRequest.Request(
            direction=TransferDirection.DOWNLOAD.value, ticket=ticket, filename=shared_item.get_remote_path()
        )
        await manager._on_peer_transfer_request(message, connection)

        if expected_reason:
            connection.send_message.assert_awaited_once_with(
                PeerTransferReply.Request(ticket=ticket, allowed=False, reason=expected_reason)
            )
        else:
            connection.send_message.assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "state,expected_reason",
        [
            # Possible states with reason response
            (TransferState.ABORTED, FailReason.CANCELLED),
            (TransferState.COMPLETE, FailReason.COMPLETE),
            # Possible states with no response
            (TransferState.DOWNLOADING, None),
            (TransferState.INITIALIZING, None),
            # Possible states with no response
            (TransferState.INITIALIZING, None),
        ],
    )
    async def test_onPeerTransferRequest_existingDownload_shouldReply(
        self,
        manager: TransferManager,
        state: TransferState.State,
        expected_reason: Optional[str],
    ):

        manager.on_transfer_state_changed = AsyncMock()
        username = 'uploader'
        ticket = 123

        # Setup peer connection, shared item and transfer mocks
        connection = self._create_peer_connection(manager, username)

        shared_item = self._create_shared_item()
        manager._shares_manager.get_shared_item = AsyncMock(return_value=shared_item)

        self._create_download(manager, username, state, shared_item)

        # Execute request and verify
        message = PeerTransferRequest.Request(
            direction=TransferDirection.DOWNLOAD.value, ticket=ticket, filename=shared_item.get_remote_path()
        )
        await manager._on_peer_transfer_request(message, connection)

        if expected_reason:
            connection.send_message.assert_awaited_once_with(
                PeerTransferReply.Request(ticket=ticket, allowed=False, reason=expected_reason)
            )
        else:
            connection.send_message.assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "state",
        [
            (TransferState.QUEUED),
            (TransferState.INCOMPLETE),
        ],
    )
    async def test_onPeerTransferRequest_existingDownload_ready_shouldStartDownload(
        self,
        manager: TransferManager,
        state: TransferState.State,
    ):

        manager.on_transfer_state_changed = AsyncMock()
        username = 'uploader'
        ticket = 123

        # Setup peer connection, shared item and transfer mocks
        connection = self._create_peer_connection(manager, username)

        shared_item = self._create_shared_item()
        manager._shares_manager.get_shared_item = AsyncMock(return_value=shared_item)

        download = self._create_download(manager, username, state, shared_item)
        # Specific to failed state, should retry when there is no valid failed
        # reason
        download.fail_reason = None

        manager._initialize_download = AsyncMock()

        # Execute request and verify
        message = PeerTransferRequest.Request(
            direction=TransferDirection.DOWNLOAD.value, ticket=ticket, filename=shared_item.get_remote_path()
        )
        await manager._on_peer_transfer_request(message, connection)

        manager.on_transfer_state_changed.assert_not_awaited()
        manager._initialize_download.assert_called_once_with(download, connection, message)

    @pytest.mark.asyncio
    async def test_onPeerTransferRequest_existingDownload_fromFailedState_shouldQueueAndStartDownload(
        self,
        manager: TransferManager,
    ):

        manager.on_transfer_state_changed = AsyncMock()
        username = 'uploader'
        ticket = 123

        # Setup peer connection, shared item and transfer mocks
        connection = self._create_peer_connection(manager, username)

        shared_item = self._create_shared_item()
        manager._shares_manager.get_shared_item = AsyncMock(return_value=shared_item)

        download = self._create_download(manager, username, TransferState.FAILED, shared_item)

        manager._initialize_download = AsyncMock()

        # Execute request and verify
        message = PeerTransferRequest.Request(
            direction=TransferDirection.DOWNLOAD.value, ticket=ticket, filename=shared_item.get_remote_path()
        )
        await manager._on_peer_transfer_request(message, connection)

        manager.on_transfer_state_changed.assert_awaited_once_with(download, TransferState.FAILED, TransferState.QUEUED)
        manager._initialize_download.assert_called_once_with(download, connection, message)

    @pytest.mark.asyncio
    @pytest.mark.parametrize('send_error', [None, PeerConnectionError(), ConnectionWriteError()])
    async def test_uploadFile_fileCannotBeOpened_shouldNotifyPeerAndDisconnect(
        self,
        manager: TransferManager,
        tmp_path,
        send_error: Optional[Exception],
    ):

        transfer = self._create_transfer(
            manager,
            DEFAULT_USERNAME,
            TransferState.INITIALIZING,
            self._create_shared_item(),
            TransferDirection.UPLOAD,
        )
        transfer.local_path = str(tmp_path / 'missing.mp3')
        connection = AsyncMock()
        connection.set_connection_state = Mock()

        # Message should be sent before the file connection is closed
        calls = Mock()
        manager._network.send_peer_messages.side_effect = send_error
        calls.attach_mock(manager._network.send_peer_messages, 'send')
        calls.attach_mock(connection.disconnect, 'disconnect')

        await manager._upload_file(transfer, connection)

        assert transfer.state.VALUE == TransferState.FAILED
        assert transfer.fail_reason == FailReason.FILE_READ_ERROR
        assert calls.mock_calls == [
            call.send(
                DEFAULT_USERNAME,
                PeerTransferQueueFailed.Request(transfer.remote_path, reason=FailReason.FILE_READ_ERROR),
            ),
            call.disconnect(CloseReason.REQUESTED),
        ]

    def _create_upload(
        self,
        manager: TransferManager,
        username: str,
        state: TransferState.State,
        shared_item: SharedItem,
    ) -> Transfer:

        return self._create_transfer(manager, username, state, shared_item, TransferDirection.UPLOAD)

    def _create_download(
        self,
        manager: TransferManager,
        username: str,
        state: TransferState.State,
        shared_item: SharedItem,
    ) -> Transfer:

        return self._create_transfer(manager, username, state, shared_item, TransferDirection.DOWNLOAD)

    def _create_transfer(
        self,
        manager: TransferManager,
        username: str,
        state: TransferState.State,
        shared_item: SharedItem,
        direction: TransferDirection,
    ) -> Transfer:

        transfer = Transfer(username=username, remote_path=shared_item.get_remote_path(), direction=direction)
        transfer.state = TransferState.init_from_state(state, transfer)
        transfer.state_listeners.append(manager)
        manager._transfers = [
            transfer,
        ]
        return transfer

    def _create_peer_connection(
        self,
        manager: TransferManager,
        username: str,
    ) -> PeerConnection:

        connection = PeerConnection(
            '1.2.3.4', 1234, manager._network, username=username, connection_type=PeerConnectionType.PEER
        )
        connection.send_message = AsyncMock()
        connection.queue_message = Mock()
        return connection

    def _create_shared_item(self) -> SharedItem:
        """Creates a dummy shared item"""
        abs_dir_path = os.path.join('testdir', 'music')
        file_subdir = 'someband'
        shared_directory = SharedDirectory(directory='testdir', absolute_path=abs_dir_path, alias='abcdef')
        return SharedItem(
            shared_directory=shared_directory, subdir=file_subdir, filename=DEFAULT_FILENAME, modified=1.0
        )


class DownloadRequestTests:
    @staticmethod
    async def _add_downloads(manager: TransferManager, amount: int, username: str = DEFAULT_USERNAME) -> list[Transfer]:
        return [await manager.download(username, f'file{idx}.mp3') for idx in range(amount)]

    @staticmethod
    async def _manage(manager: TransferManager) -> list[str]:
        """Runs a management cycle and returns the files that were requested"""
        manager._network.send_peer_messages.reset_mock()
        manager.manage_transfers()
        await asyncio.gather(*[task for transfer in manager.transfers for task in transfer.get_tasks()])

        requested = []
        for args in manager._network.send_peer_messages.await_args_list:
            assert isinstance(args.args[1], PeerTransferQueue.Request)
            requested.append(args.args[1].filename)

        return requested


class TestDeniedDownloads(DownloadRequestTests):
    @staticmethod
    async def _deny(manager: TransferManager, *downloads: Transfer, reason: str = FailReason.TOO_MANY_FILES):
        for download in downloads:
            await manager._on_peer_transfer_queue_failed(
                PeerTransferQueueFailed.Request(download.remote_path, reason), Mock(username=download.username)
            )

    @staticmethod
    async def _complete(download: Transfer):
        await download.state.initialize()
        await download.state.start_transferring()
        download.filesize = download.bytes_transfered = 1
        await download.state.complete()

    @staticmethod
    def _expire(manager: TransferManager, username: str = DEFAULT_USERNAME):
        """Pretend that the retry delay has passed. Use more than the delay, the
        clock might not have advanced and subtracting the exact delay could be
        off by a rounding error
        """
        elapsed = DENIED_DOWNLOADS_RETRY_DELAY + 1
        manager._denied_downloads[username].retry_at -= elapsed
        for transfer in manager.transfers:
            transfer.last_queue_denied -= elapsed

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        'reason', ['Too many files', 'Too many megabytes', 'Pending shutdown.', 'TOO MANY FILES', 'too many megabytes']
    )
    async def test_temporaryReason_shouldStayQueuedAndNotBeRequested(self, manager: TransferManager, reason: str):
        (download,) = await self._add_downloads(manager, 1)
        assert await self._manage(manager) == ['file0.mp3']

        await self._deny(manager, download, reason=reason)

        assert download.state.VALUE == TransferState.QUEUED
        assert download.queue_denied_reason == reason
        assert download.fail_reason is None
        assert download.remotely_queued is False
        assert await self._manage(manager) == []

    @pytest.mark.asyncio
    @pytest.mark.parametrize('reason', ['File not shared.', 'Banned', 'Too many files!'])
    async def test_otherReason_shouldFail(self, manager: TransferManager, reason: str):
        (download,) = await self._add_downloads(manager, 1)
        await self._deny(manager, download, reason=reason)

        assert download.state.VALUE == TransferState.FAILED
        assert download.fail_reason == reason
        assert download.queue_denied_reason is None

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        'state',
        [TransferState.INITIALIZING, TransferState.DOWNLOADING, TransferState.PAUSED, TransferState.COMPLETE],
    )
    async def test_temporaryReason_notWaiting_shouldIgnore(self, manager: TransferManager, state: TransferState.State):
        (download,) = await self._add_downloads(manager, 1)
        download.state = TransferState.init_from_state(state, download)

        await self._deny(manager, download)

        assert download.state.VALUE == state
        assert download.queue_denied_reason is None

    @pytest.mark.asyncio
    async def test_deniedBeforeSendReturns_shouldNotBeRemotelyQueued(self, manager: TransferManager):
        (download,) = await self._add_downloads(manager, 1)

        async def deny(*args):
            await self._deny(manager, download)

        manager._network.send_peer_messages.side_effect = deny

        assert await self._manage(manager) == ['file0.mp3']
        assert download.remotely_queued is False
        assert download.queue_denied_reason == FailReason.TOO_MANY_FILES
        assert await self._manage(manager) == []

    @pytest.mark.asyncio
    async def test_acceptedDownloadsCompleted_shouldRequestDenied(self, manager: TransferManager):
        downloads = await self._add_downloads(manager, 4)
        await self._manage(manager)
        await self._deny(manager, *downloads[2:])

        await self._complete(downloads[0])
        # Another download is still in the queue of the uploader
        assert await self._manage(manager) == []

        await downloads[1].state.initialize()
        assert await self._manage(manager) == []

        await downloads[1].state.start_transferring()
        downloads[1].filesize = downloads[1].bytes_transfered = 1
        await downloads[1].state.complete()
        assert await self._manage(manager) == ['file2.mp3', 'file3.mp3']

    @pytest.mark.asyncio
    async def test_nothingAccepted_shouldOnlyRequestAfterDelay(self, manager: TransferManager):
        downloads = await self._add_downloads(manager, 2)
        await self._manage(manager)
        await self._deny(manager, *downloads)

        assert await self._manage(manager) == []

        self._expire(manager)
        assert await self._manage(manager) == ['file0.mp3', 'file1.mp3']

        # Denied again, should wait for the full delay
        await self._deny(manager, *downloads)
        assert await self._manage(manager) == []
        self._expire(manager)
        assert await self._manage(manager) == ['file0.mp3', 'file1.mp3']

    @pytest.mark.asyncio
    async def test_delayPassed_downloading_shouldWait(self, manager: TransferManager):
        downloads = await self._add_downloads(manager, 2)
        await self._manage(manager)
        await self._deny(manager, downloads[1])
        await downloads[0].state.initialize()
        self._expire(manager)

        assert await self._manage(manager) == []

    @pytest.mark.asyncio
    async def test_multipleDenied_shouldNotExtendDelay(self, manager: TransferManager):
        downloads = await self._add_downloads(manager, 2)
        await self._deny(manager, downloads[0])
        self._expire(manager)
        await self._deny(manager, downloads[1])

        assert await self._manage(manager) == ['file0.mp3', 'file1.mp3']

    @pytest.mark.asyncio
    @pytest.mark.parametrize('accepted,batch_size', [(0, 5), (3, 5), (7, 7)])
    async def test_shouldRequestInBatches(self, manager: TransferManager, accepted: int, batch_size: int):
        downloads = await self._add_downloads(manager, 20)
        await self._manage(manager)
        await self._deny(manager, *downloads[accepted:])

        self._expire(manager)

        expected = [download.remote_path for download in downloads[accepted : accepted + batch_size]]
        assert await self._manage(manager) == expected
        # Remaining downloads should wait
        assert await self._manage(manager) == []

    @pytest.mark.asyncio
    async def test_otherUser_shouldNotBeAffected(self, manager: TransferManager):
        (denied,) = await self._add_downloads(manager, 1)
        await self._deny(manager, denied)
        await self._add_downloads(manager, 1, username='other')

        await self._manage(manager)

        manager._network.send_peer_messages.assert_awaited_once_with('other', PeerTransferQueue.Request('file0.mp3'))

    @pytest.mark.asyncio
    async def test_userOffline_shouldRequestWhenBackOnline(self, manager: TransferManager):
        (download,) = await self._add_downloads(manager, 1)
        await self._deny(manager, download, reason=FailReason.PENDING_SHUTDOWN)

        user = Mock(status=UserStatus.OFFLINE)
        with patch.object(manager._user_manager, 'get_user_object', return_value=user):
            self._expire(manager)
            assert await self._manage(manager) == []

            await manager._on_get_user_status(
                GetUserStatus.Response(DEFAULT_USERNAME, UserStatus.OFFLINE.value, False), Mock()
            )
            assert await self._manage(manager) == []

            user.status = UserStatus.ONLINE
            assert await self._manage(manager) == ['file0.mp3']

    @pytest.mark.asyncio
    async def test_pauseAndQueue_shouldRequestImmediately(self, manager: TransferManager):
        (download,) = await self._add_downloads(manager, 1)
        await self._deny(manager, download)

        await manager.pause(download)
        assert download.queue_denied_reason is None
        assert await self._manage(manager) == []

        await manager.queue(download)
        assert await self._manage(manager) == ['file0.mp3']

    @pytest.mark.asyncio
    async def test_removeDenied_shouldCleanUp(self, manager: TransferManager):
        (download,) = await self._add_downloads(manager, 1)
        await self._deny(manager, download)

        await manager.remove(download)
        await self._manage(manager)

        assert manager._denied_downloads == {}

    @pytest.mark.asyncio
    async def test_job_shouldOnlyRequestCycleIfDenied(self, manager: TransferManager):
        (download,) = await self._add_downloads(manager, 1)
        manager._management_queue.get_nowait()

        await manager._retry_downloads_job()
        assert manager._management_queue.empty()

        await self._deny(manager, download)
        await manager._retry_downloads_job()
        assert manager._management_queue.qsize() == 1

    @pytest.mark.asyncio
    async def test_batchRepeatedlyDenied_shouldRequestOtherDownloads(self, manager: TransferManager):
        downloads = await self._add_downloads(manager, 12)
        await self._deny(manager, *downloads)

        batches = []
        for _ in range(4):
            self._expire(manager)
            requested = await self._manage(manager)
            batches.append(requested)
            await self._deny(manager, *[download for download in downloads if download.remote_path in requested])

        order = [download.remote_path for download in downloads]
        assert batches == [order[:5], order[5:10], order[:3] + order[10:], order[3:8]]

    @pytest.mark.asyncio
    async def test_requestInProgress_shouldNotRequestAgain(self, manager: TransferManager):
        (download,) = await self._add_downloads(manager, 1)
        is_sent = asyncio.Event()

        async def send(*args):
            await is_sent.wait()

        manager._network.send_peer_messages.side_effect = send
        manager.manage_transfers()
        await asyncio.sleep(0)
        task = download._remotely_queue_task
        manager.manage_transfers()
        await asyncio.sleep(0)

        manager._network.send_peer_messages.assert_awaited_once()
        assert download._remotely_queue_task is task

        is_sent.set()
        await task
        await asyncio.sleep(0)
        assert download._remotely_queue_task is None
        assert download.remotely_queued is True

    @pytest.mark.asyncio
    async def test_requestTaskComplete_shouldNotUnsetNewerTask(self):
        transfer = Transfer(DEFAULT_USERNAME, DEFAULT_FILENAME, TransferDirection.DOWNLOAD)
        old_task, new_task = Mock(), Mock()
        transfer._remotely_queue_task = new_task

        transfer._remotely_queue_task_complete(old_task)
        assert transfer._remotely_queue_task is new_task

        transfer._remotely_queue_task_complete(new_task)
        assert transfer._remotely_queue_task is None

    @pytest.mark.asyncio
    @pytest.mark.parametrize('state', [TransferState.QUEUED, TransferState.INCOMPLETE, TransferState.FAILED])
    @pytest.mark.parametrize('exception', [ConnectionWriteError, PeerConnectionError])
    async def test_deniedBeforeSendFails_shouldStayDenied(
        self,
        manager: TransferManager,
        state: TransferState.State,
        exception: type[Exception],
    ):
        (download,) = await self._add_downloads(manager, 1)
        download.state = TransferState.init_from_state(state, download)

        async def deny(*args):
            await self._deny(manager, download)
            raise exception("failed")

        manager._network.send_peer_messages.side_effect = deny

        assert await self._manage(manager) == ['file0.mp3']
        assert download.queue_denied_reason == FailReason.TOO_MANY_FILES
        assert await self._manage(manager) == []

    @pytest.mark.asyncio
    async def test_pausedDownloads_shouldNotCountForBatchSize(self, manager: TransferManager):
        downloads = await self._add_downloads(manager, 20)
        await self._manage(manager)
        for download in downloads[:8]:
            await manager.pause(download)

        await self._deny(manager, *downloads[8:])
        self._expire(manager)

        assert await self._manage(manager) == [download.remote_path for download in downloads[8:13]]

    @pytest.mark.asyncio
    async def test_deniedAndReleased_shouldReportProgress(self, manager: TransferManager):
        (download,) = await self._add_downloads(manager, 1)
        await manager._progress_reporting_job()
        manager._event_bus.emit.reset_mock()

        await self._deny(manager, download)
        await manager._progress_reporting_job()
        self._expire(manager)
        await self._manage(manager)
        await manager._progress_reporting_job()

        events = [args.args[0] for args in manager._event_bus.emit.await_args_list]
        assert all(isinstance(event, TransferProgressEvent) for event in events)
        reasons = [
            (previous.queue_denied_reason, current.queue_denied_reason)
            for event in events
            for _, previous, current in event.updates
        ]
        assert reasons == [(None, FailReason.TOO_MANY_FILES), (FailReason.TOO_MANY_FILES, None)]

    @pytest.mark.asyncio
    async def test_retriedDownloadDenied_shouldStartNewDelay(self, manager: TransferManager):
        (download,) = await self._add_downloads(manager, 1)
        await self._deny(manager, download)
        self._expire(manager)
        assert await self._manage(manager) == ['file0.mp3']

        before = time.monotonic()
        # A management cycle can run before receiving the denial
        await self._manage(manager)
        await self._deny(manager, download)

        assert manager._denied_downloads[DEFAULT_USERNAME].retry_at >= before + DENIED_DOWNLOADS_RETRY_DELAY
        assert await self._manage(manager) == []


class TestFailedDownloadRequests(DownloadRequestTests):
    @staticmethod
    def _pass_time(manager: TransferManager, elapsed: float):
        for transfer in manager.transfers:
            transfer.last_queue_attempt -= elapsed

    async def _fail(self, manager: TransferManager, exception: type[Exception] = PeerConnectionError) -> list[str]:
        """Runs a management cycle in which all requests fail"""
        manager._network.send_peer_messages.side_effect = exception("failed")
        requested = await self._manage(manager)
        manager._network.send_peer_messages.side_effect = None
        return requested

    @pytest.mark.asyncio
    @pytest.mark.parametrize('state', [TransferState.QUEUED, TransferState.INCOMPLETE, TransferState.FAILED])
    @pytest.mark.parametrize('exception', [ConnectionWriteError, PeerConnectionError])
    async def test_requestFailed_shouldRetryAfterDelay(
        self,
        manager: TransferManager,
        state: TransferState.State,
        exception: type[Exception],
    ):
        (download,) = await self._add_downloads(manager, 1)
        download.state = TransferState.init_from_state(state, download)
        assert await self._fail(manager, exception) == ['file0.mp3']

        assert download.state.VALUE == TransferState.QUEUED
        assert download.queue_attempts == 1
        assert await self._manage(manager) == []

        self._pass_time(manager, QUEUE_RETRY_MIN_DELAY + 1)
        assert await self._manage(manager) == ['file0.mp3']
        assert download.remotely_queued is True
        assert download.queue_attempts == 0

    @pytest.mark.asyncio
    @pytest.mark.parametrize('state', [TransferState.INITIALIZING, TransferState.DOWNLOADING, TransferState.COMPLETE])
    async def test_requestFailed_transferStarted_shouldKeepState(
        self, manager: TransferManager, state: TransferState.State
    ):
        """The uploader started the transfer while the request was being sent"""
        (download,) = await self._add_downloads(manager, 1)

        async def start_transfer(*args):
            download.state = TransferState.init_from_state(state, download)
            raise PeerConnectionError("failed")

        manager._network.send_peer_messages.side_effect = start_transfer
        assert await self._manage(manager) == ['file0.mp3']

        assert download.state.VALUE == state

    @pytest.mark.asyncio
    async def test_requestRepeatedlyFailed_shouldIncreaseDelay(self, manager: TransferManager):
        await self._add_downloads(manager, 1)
        await self._fail(manager)

        for minutes in (1, 2, 4, 8, 16, 30, 30):
            self._pass_time(manager, minutes * 60 - 5)
            assert await self._fail(manager) == []
            self._pass_time(manager, 6)
            assert await self._fail(manager) == ['file0.mp3']

        assert QUEUE_RETRY_MAX_DELAY == 30 * 60

    @pytest.mark.asyncio
    async def test_job_shouldRequestCycleIfFailed(self, manager: TransferManager):
        await self._add_downloads(manager, 1)
        manager._management_queue.get_nowait()
        await self._fail(manager)
        assert manager._management_queue.empty()

        await manager._retry_downloads_job()
        assert manager._management_queue.qsize() == 1

    @pytest.mark.asyncio
    @pytest.mark.parametrize('stop', ['pause', 'abort'])
    async def test_job_stoppedDownload_shouldNotRequestCycle(self, manager: TransferManager, stop: str):
        (download,) = await self._add_downloads(manager, 1)
        await self._fail(manager)
        await getattr(manager, stop)(download)
        while not manager._management_queue.empty():
            manager._management_queue.get_nowait()

        await manager._retry_downloads_job()

        assert manager._management_queue.empty()

    @pytest.mark.asyncio
    async def test_otherRequestSucceeds_shouldRetryForSameUser(self, manager: TransferManager):
        await self._add_downloads(manager, 1)
        await self._add_downloads(manager, 1, username='other')
        await self._fail(manager)

        await manager.download(DEFAULT_USERNAME, 'new.mp3')
        assert await self._manage(manager) == ['new.mp3']

        assert await self._manage(manager) == ['file0.mp3']
        assert await self._manage(manager) == []

    @pytest.mark.asyncio
    async def test_userWasOffline_shouldRetry(self, manager: TransferManager):
        await self._add_downloads(manager, 1)
        await self._fail(manager)

        for status in (UserStatus.OFFLINE, UserStatus.ONLINE):
            await manager._on_get_user_status(
                GetUserStatus.Response(DEFAULT_USERNAME, status=status.value, privileged=False), Mock()
            )

        assert await self._manage(manager) == ['file0.mp3']

    @pytest.mark.asyncio
    async def test_sessionInitialized_shouldRetry(self, manager: TransferManager):
        await self._add_downloads(manager, 1)
        await self._fail(manager)

        await manager._on_session_initialized(Mock())

        assert await self._manage(manager) == ['file0.mp3']

    @pytest.mark.asyncio
    async def test_failedWhileOffline_shouldRetryWhenOnline(self, manager: TransferManager):
        """The request was already being sent when the user went offline"""
        await self._add_downloads(manager, 1)
        await manager._on_get_user_status(
            GetUserStatus.Response(DEFAULT_USERNAME, status=UserStatus.OFFLINE.value, privileged=False), Mock()
        )
        await self._fail(manager)

        await manager._on_get_user_status(
            GetUserStatus.Response(DEFAULT_USERNAME, status=UserStatus.ONLINE.value, privileged=False), Mock()
        )

        assert await self._manage(manager) == ['file0.mp3']

    @pytest.mark.asyncio
    @pytest.mark.parametrize('stop', ['pause', 'abort'])
    @pytest.mark.parametrize('use_download', [True, False])
    async def test_stoppedAndQueued_shouldRetry(self, manager: TransferManager, stop: str, use_download: bool):
        (download,) = await self._add_downloads(manager, 1)
        await self._fail(manager)

        await getattr(manager, stop)(download)
        if use_download:
            assert await manager.download(download.username, download.remote_path) is download
        else:
            await manager.queue(download)

        assert await self._manage(manager) == ['file0.mp3']

    @pytest.mark.asyncio
    async def test_queueAlreadyQueued_shouldStillRetryAfterDelay(self, manager: TransferManager):
        (download,) = await self._add_downloads(manager, 1)
        await self._fail(manager)
        while not manager._management_queue.empty():
            manager._management_queue.get_nowait()

        with pytest.raises(InvalidStateTransition):
            await manager.queue(download)

        await manager._retry_downloads_job()
        assert manager._management_queue.qsize() == 1
        self._pass_time(manager, QUEUE_RETRY_MIN_DELAY + 1)
        assert await self._manage(manager) == ['file0.mp3']

    @pytest.mark.asyncio
    async def test_transferRequestedByUploader_shouldRetry(self, manager: TransferManager):
        """The uploader contacted us but the transfer did not start"""
        (download,) = await self._add_downloads(manager, 1)
        await self._fail(manager)

        await download.state.initialize()
        await download.state.queue()

        assert await self._manage(manager) == ['file0.mp3']

    @pytest.mark.asyncio
    @pytest.mark.parametrize('fail_reason,is_tracked', [(None, True), (FailReason.CANCELLED, False)])
    async def test_failedDownload_shouldTrackUserIfRetried(
        self, manager: TransferManager, fail_reason: Optional[str], is_tracked: bool
    ):
        (download,) = await self._add_downloads(manager, 1)
        await download.state.fail(reason=fail_reason)
        manager._user_manager.track_user.reset_mock()

        await manager.manage_user_tracking()

        assert bool(manager._user_manager.track_user.await_count) is is_tracked
        assert bool(manager._user_manager.untrack_user.await_count) is not is_tracked
