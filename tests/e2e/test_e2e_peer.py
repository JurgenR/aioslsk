from aioslsk.client import SoulSeekClient
from aioslsk.commands import (
    PeerGetDirectoryContentCommand,
    PeerGetSharesCommand,
    PeerGetUserInfoCommand,
)
from aioslsk.events import UserDirectoryEvent, UserSharesReplyEvent, UserInfoUpdateEvent
from aioslsk.shares.model import DirectoryShareMode
from .mock.server import MockServer
from .fixtures import mock_server, client_1, client_2
from .utils import (
    wait_until_clients_initialized,
    wait_for_listener_awaited,
)
import asyncio
import os
import pytest
import sys
from unittest.mock import AsyncMock


class TestE2EPeer:
    @pytest.mark.asyncio
    async def test_get_shares(
        self,
        mock_server: MockServer,
        client_1: SoulSeekClient,
        client_2: SoulSeekClient,
    ):

        listener = AsyncMock()
        client_1.events.register(UserSharesReplyEvent, listener)
        await wait_until_clients_initialized(mock_server, amount=2)

        directories, locked_directories = await client_1.execute(
            PeerGetSharesCommand(client_2.settings.credentials.username), response=True
        )

        assert len(directories) > 0
        assert len(locked_directories) == 0

        event = await wait_for_listener_awaited(listener)

        assert isinstance(event, UserSharesReplyEvent)
        assert len(event.directories) > 0

    @pytest.mark.asyncio
    async def test_get_user_info(
        self,
        mock_server: MockServer,
        client_1: SoulSeekClient,
        client_2: SoulSeekClient,
    ):

        description = 'I am client 2'
        picture = bytes.fromhex('AABBCCDDEE')
        upload_slots = 5
        client_2.settings.credentials.info.description = description
        client_2.settings.credentials.info.picture = picture
        client_2.settings.transfers.limits.upload_slots = upload_slots

        listener = AsyncMock()
        client_1.events.register(UserInfoUpdateEvent, listener)
        await wait_until_clients_initialized(mock_server, amount=2)

        user_info = await client_1.execute(
            PeerGetUserInfoCommand(client_2.settings.credentials.username), response=True
        )
        assert user_info.description == description
        assert user_info.picture == picture
        assert user_info.upload_slots == upload_slots
        assert user_info.has_slots_free is True
        assert user_info.queue_length == 0

        event = await wait_for_listener_awaited(listener)

        assert isinstance(event, UserInfoUpdateEvent)
        assert event.current.description == description
        assert event.current.picture == picture
        assert event.current.upload_slots == upload_slots
        assert event.current.has_slots_free is True
        assert event.current.queue_length == 0

    @pytest.mark.asyncio
    async def test_get_directory(
        self,
        mock_server: MockServer,
        client_1: SoulSeekClient,
        client_2: SoulSeekClient,
    ):

        listener = AsyncMock()
        client_1.events.register(UserDirectoryEvent, listener)
        await wait_until_clients_initialized(mock_server, amount=2)

        username = client_2.settings.credentials.username

        # Get the remote path of the directory from the shares listing
        shares, _ = await client_1.execute(PeerGetSharesCommand(username), response=True)
        directory_name = next(directory.name for directory in shares if directory.name.endswith('Cool_Test_Album'))

        directories = await client_1.execute(PeerGetDirectoryContentCommand(username, directory_name), response=True)

        assert len(directories) == 1
        assert directories[0].name == directory_name
        assert [file.filename for file in directories[0].files] == ['Strange_Drone_Impact.mp3']

        event = await wait_for_listener_awaited(listener)

        assert isinstance(event, UserDirectoryEvent)
        assert event.user.name == username
        assert event.directory == directory_name
        assert len(event.directories) == 1

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        'share_mode,expect_files',
        [
            (DirectoryShareMode.EVERYONE, True),
            (DirectoryShareMode.FRIENDS, False),
            (DirectoryShareMode.USERS, False),
        ],
    )
    async def test_get_directory_respectsShareMode(
        self,
        mock_server: MockServer,
        client_1: SoulSeekClient,
        client_2: SoulSeekClient,
        share_mode: DirectoryShareMode,
        expect_files: bool,
    ):

        await wait_until_clients_initialized(mock_server, amount=2)

        shared_directory = client_2.shares.shared_directories[0]
        client_2.shares.update_shared_directory(shared_directory, share_mode=share_mode, users=[])
        remote_directory = shared_directory.get_remote_path()

        directories = await client_1.execute(
            PeerGetDirectoryContentCommand(client_2.settings.credentials.username, remote_directory),
            response=True,
        )

        files = [file for directory in directories for file in directory.files]
        assert bool(files) is expect_files

    @pytest.mark.asyncio
    @pytest.mark.skipif(sys.platform != 'linux', reason="needs a filesystem that accepts non-UTF-8 names")
    async def test_get_shares_withNonUTF8Filename(
        self, mock_server: MockServer, client_1: SoulSeekClient, client_2: SoulSeekClient
    ):

        await wait_until_clients_initialized(mock_server, amount=2)
        shared_directory = client_2.shares.shared_directories[0]
        bad_path = os.fsencode(shared_directory.absolute_path) + b'/bad\xff name.mp3'
        os.close(os.open(bad_path, os.O_CREAT | os.O_WRONLY))
        await client_2.shares.scan()

        directories, _ = await asyncio.wait_for(
            client_1.execute(PeerGetSharesCommand(client_2.settings.credentials.username), response=True), timeout=5
        )

        filenames = [file.filename for directory in directories for file in directory.files]
        assert len(filenames) > 0
        assert not any('bad' in filename for filename in filenames)
