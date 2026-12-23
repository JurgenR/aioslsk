"""``client.transfers``: downloads, uploads and the transfers that exist"""

from __future__ import annotations

import builtins
from collections.abc import Collection
from typing import Protocol

from .._model.enums import TransferDirection, TransferState
from .._model.errors import ClientStoppedError, TransferRemovedError
from .._model.paths import StrPath
from .._model.transfers import TransferStats
from .._model.types import TransferId
from .._core.transfers.record import TransferRecord
from .handles import Transfer, TransferComponent
from .run import RunAccess

__all__ = ['Transfers']


class TransfersRun(Protocol):
    """What the facade needs of a run"""

    @property
    def opened_transfers(self) -> tuple[TransferComponent, str] | None:
        """The transfers that can be read, and the identity of the database
        they are in. ``None`` before the client started the first time
        """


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
        record = await transfers.download(username, remote_path, directory=directory, filename=filename, paused=paused)
        return self._handle(record, store_id)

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
        return transfers.controller.stats()

    async def clear(self, states: Collection[TransferState] = (TransferState.COMPLETE,)) -> None:
        """Remove the transfers in ``states``, files that were completed stay

        :raise ClientStoppedError: the client is stopped
        """
        transfers, _ = self._current()
        for record in tuple(transfers.service):
            if record.state in states:
                await transfers.controller.remove(record)
