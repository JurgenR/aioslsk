"""``client.transfers``: downloads, uploads and the transfers that exist"""

from __future__ import annotations

import asyncio
import builtins
from collections.abc import Collection, Iterable, Sequence
from typing import Protocol

from .._model.enums import RemoteSharesStatus, TransferDirection, TransferState
from .._model.errors import AioSlskError, ClientStoppedError, TransferRemovedError
from .._model.paths import REMOTE_SEPARATOR, StrPath, split_remote_path
from .._model.shares import DirectoryListing, SharesListing
from .._model.transfers import TransferStats
from .._model.types import TransferId
from .._core.transfers.record import TransferRecord
from .._util.log import FieldLogger
from .._util.tasks import run_uninterruptible
from .handles import Transfer, TransferComponent
from .remote_shares import RemoteShares
from .run import RunAccess
from .users import BROWSE_TIMEOUT

__all__ = ['DirectoryDownloadError', 'Transfers']

logger = FieldLogger(__name__)


class _FoundFiles:
    """The files of a directory that can be queued"""

    def __init__(self) -> None:
        self.paths: dict[str, None] = {}
        """In the order that they came, a user can send a file twice"""
        self.refused: int = 0
        """Files with a name that is not the name of one file"""

    def add(self, listings: Iterable[DirectoryListing]) -> None:
        for listing in listings:
            start = len(listing.directory) + len(REMOTE_SEPARATOR)
            for file in listing.files:
                name = file.remote_path[start:]
                if name in ('', '.', '..') or REMOTE_SEPARATOR in name:
                    self.refused += 1
                else:
                    self.paths[file.remote_path] = None


class DirectoryLister(Protocol):
    """Who is asked what is in a directory of a user"""

    async def browse(self, username: str, timeout: float, below: str | None = None) -> SharesListing: ...
    async def get_directory(self, username: str, directory: str) -> DirectoryListing: ...


class TransfersRun(Protocol):
    """What the facade needs of a run"""

    @property
    def opened_transfers(self) -> tuple[TransferComponent, str] | None:
        """The transfers that can be read, and the identity of the database
        they are in. ``None`` before the client started the first time
        """

    @property
    def user_service(self) -> DirectoryLister: ...


class DirectoryDownloadError(AioSlskError):
    """Not every file of a directory could be queued, the cause is kept as
    ``__cause__``

    :param queued: the downloads that are queued, they stay
    """

    def __init__(self, username: str, remote_directory: str, queued: Sequence[Transfer]) -> None:
        super().__init__(
            f"cannot queue every file of {remote_directory!r} of {username} : {len(queued)} of them are queued"
        )
        self.queued: tuple[Transfer, ...] = tuple(queued)


class Transfers:
    """Downloads, and finding the transfers that exist

    An upload starts when a user asks for a file that is shared with them, what
    a client does about it is up to its settings and its upload policy

    :param access: gives the run that is current
    """

    def __init__(self, access: RunAccess[TransfersRun]) -> None:
        self._access: RunAccess[TransfersRun] = access

    def _records(self, store_id: str, transfer_id: TransferId, *, running: bool) -> TransferComponent:
        """What a handle uses to find its transfers: the ones of the run that
        is current, when the database is the one the handle came from
        """
        run = self._access.current() if running else self._access.last()
        transfers, current_id = self._opened(run)
        if current_id != store_id:
            raise TransferRemovedError(transfer_id)

        return transfers

    def _current(self) -> tuple[TransferComponent, str]:
        return self._opened(self._access.current())

    @staticmethod
    def _opened(run: TransfersRun) -> tuple[TransferComponent, str]:
        opened = run.opened_transfers
        if opened is None:
            raise ClientStoppedError("the client has not been started")

        return opened

    def _handle(self, record: TransferRecord, store_id: str) -> Transfer:
        return Transfer(self, store_id, record)

    async def download(
        self,
        username: str,
        remote_path: str,
        *,
        directory: StrPath | None = None,
        filename: str | None = None,
        paused: bool = False,
    ) -> Transfer:
        """Queue a download of ``remote_path`` of ``username``

        A download that exists for this file is returned as it is, also when
        it is finished: ``restart()`` starts one over

        :param directory: where the file goes, absolute or relative to the
            download directory, instead of the layout of the settings
        :param filename: the name of the file instead of the remote one, it
            is made safe like any name
        :param paused: queue it ``PAUSED``, ``resume()`` starts it
        :raise ValueError: there is no download directory in the settings and
            ``directory`` is not absolute
        :raise UnsafeDownloadPathError: ``directory`` leaves the download
            directory
        :raise ClientStoppedError: the client is stopped
        """
        transfers, store_id = self._current()
        record = await transfers.placement.download(
            username, remote_path, directory=directory, filename=filename, paused=paused
        )
        return self._handle(record, store_id)

    async def download_directory(
        self,
        username: str,
        remote_directory: str,
        *,
        recursive: bool = True,
        directory: StrPath | None = None,
        shares: RemoteShares | None = None,
        timeout: float = BROWSE_TIMEOUT,
    ) -> builtins.list[Transfer]:
        """Queue a download of every file in a directory of ``username``

        The user is asked what is in it first, then the files are queued. They
        keep the folders that they are in from ``remote_directory`` on: a file
        ``Music\\Album\\CD1\\song.mp3`` of ``Music\\Album`` goes to
        ``Album/CD1/song.mp3``. The layout of the settings and a destination
        policy are not used

        Two directories of the user stay two folders. When their names cannot
        be told apart on this disk, one gets a number: ``Disc_1 (1)``

        A download that exists for a file is returned as it is, like
        :meth:`download` does. Files that the user locked for us are left out,
        and so are files whose name is not one name, such as ``CD1\\song.mp3``
        in the list of ``Album``

        :param remote_directory: as the user calls it
        :param recursive: also what is in the directories below it. For this
            the user sends the list of everything that it shares, which can
            take minutes. Without it only the one directory is asked
        :param directory: what the folder is put in, absolute or relative to
            the download directory
        :param shares: a complete list of the user from ``users.open_shares()``.
            The files are taken from it and the user is not asked, which saves
            a lot when more than one directory is downloaded
        :param timeout: seconds to wait for the list of everything, from the
            moment that the user was asked. It is not used without
            ``recursive`` or with ``shares``
        :return: the downloads in the order that the user sent the files. There
            are none when the user does not share the directory
        :raise ValueError: ``remote_directory`` is empty, the timeout is not
            more than 0, ``shares`` is of another user or not complete, or
            there is no download directory in the settings and ``directory``
            is not absolute
        :raise UnsafeDownloadPathError: ``directory`` leaves the download
            directory
        :raise AioSlskError: ``shares`` is closed, or cannot be read from disk
        :raise PeerError: the user could not be reached, or what it sent
            cannot be read
        :raise RequestTimeoutError: the user did not answer in time
        :raise DirectoryDownloadError: queueing failed. ``queued`` has the
            downloads that are queued, they stay
        :raise asyncio.CancelledError: at most the 200 files that are being
            stored are waited for. When files were queued already it has the
            same ``queued``, for who catches it around this call. It is lost
            where asyncio makes an exception of its own, as ``gather()`` does:
            :meth:`list` has the downloads in any case
        :raise ClientStoppedError: the client is stopped
        """
        depth = len(split_remote_path(remote_directory)) - 1
        if depth < 0:
            raise ValueError("remote_directory must not be empty")

        if not timeout > 0:
            raise ValueError("timeout must be more than 0")

        if shares is not None:
            _check_shares(shares, username)

        transfers, store_id = self._current()
        transfers.placement.check_directory(directory)
        found = _FoundFiles()
        if shares is not None:
            await shares._opened.read_directory(remote_directory, recursive, found.add)
        else:
            users = self._access.current().user_service
            await self._ask(users, username, remote_directory, recursive, timeout, found)

        if found.refused:
            logger.warning(
                "skipped %d files from %s : unusable file name", found.refused, username, extra={'username': username}
            )

        queued: builtins.list[Transfer] = []

        def add(records: Sequence[TransferRecord]) -> None:
            queued.extend(self._handle(record, store_id) for record in records)

        try:
            await transfers.placement.download_files(username, tuple(found.paths), depth, add, directory=directory)

        except asyncio.CancelledError as exc:
            vars(exc)['queued'] = tuple(queued)
            raise

        except Exception as exc:
            raise DirectoryDownloadError(username, remote_directory, queued) from exc

        return queued

    @staticmethod
    async def _ask(
        users: DirectoryLister,
        username: str,
        remote_directory: str,
        recursive: bool,
        timeout: float,
        found: _FoundFiles,
    ) -> None:
        """What the user sends is not kept after this, only the paths are"""
        if recursive:
            listings = (await users.browse(username, timeout, remote_directory)).directories
        else:
            listings = (await users.get_directory(username, remote_directory),)

        await run_uninterruptible(None, found.add, listings)

    def get(self, transfer_id: int) -> Transfer | None:
        """The transfer with this id, ``None`` when there is none

        :raise ClientStoppedError: the client is stopped
        """
        transfers, store_id = self._current()
        record = transfers.service.get(transfer_id)
        return None if record is None else self._handle(record, store_id)

    def find(self, username: str, remote_path: str, direction: TransferDirection) -> Transfer | None:
        """The transfer of this file of this user, ``None`` when there is none

        :raise ClientStoppedError: the client is stopped
        """
        transfers, store_id = self._current()
        record = transfers.service.find(username, remote_path, direction)
        return None if record is None else self._handle(record, store_id)

    def list(
        self,
        *,
        direction: TransferDirection | None = None,
        states: Collection[TransferState] | None = None,
        username: str | None = None,
    ) -> builtins.list[Transfer]:
        """The transfers that match, oldest first

        :raise ClientStoppedError: the client is stopped
        """
        transfers, store_id = self._current()
        return [
            self._handle(record, store_id)
            for record in sorted(transfers.service, key=lambda record: record.id)
            if (direction is None or record.direction is direction)
            and (states is None or record.state in states)
            and (username is None or record.username == username)
        ]

    def stats(self) -> TransferStats:
        """The speeds of all transfers together, and how busy the uploads are

        :raise ClientStoppedError: the client is stopped
        """
        transfers, _ = self._current()
        return transfers.runtime.stats()

    async def clear(self, states: Collection[TransferState] = (TransferState.COMPLETE,)) -> None:
        """Remove the transfers in ``states``, files that were completed stay

        :raise ClientStoppedError: the client is stopped
        """
        transfers, _ = self._current()
        for record in tuple(transfers.service):
            if record.state in states:
                await transfers.runtime.remove(record)


def _check_shares(shares: RemoteShares, username: str) -> None:
    if shares.username != username:
        raise ValueError(f"shares is the list of {shares.username}, not of {username}")

    if shares.status is not RemoteSharesStatus.COMPLETE:
        raise ValueError(f"shares is not complete, it is {shares.status.value}")
