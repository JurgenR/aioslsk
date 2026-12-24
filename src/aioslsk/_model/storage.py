"""Where the bytes of a download go

The library decides when partial data may be resumed and when a download is
done, and the storage keeps the bytes. The storage keeps one rule: the size
of the data it holds for a transfer is the number of bytes received

Provisional: the signatures may still change, until the shipped
implementations and the library have settled them
"""

from __future__ import annotations

from collections.abc import Collection, Set
from dataclasses import dataclass
import enum
from pathlib import Path
from typing import Protocol

from .enums import OnExists
from .transfers import TransferSnapshot
from .types import TransferId

__all__ = [
    'DownloadStorage',
    'FinalisationLog',
    'PartialWriter',
    'Recovery',
    'RecoveryKind',
    'StoredBytes',
]


class RecoveryKind(enum.Enum):
    """What the library does with a download that a crash left half way"""

    NOTHING = 'nothing'
    """Nothing is wrong, the download goes on as usual"""
    FINALISE = 'finalise'
    """All bytes are there: finalise without asking the peer"""
    COMPLETE = 'complete'
    """The file is in its final place: the transfer is complete"""
    FAILED = 'failed'
    """It cannot be told what happened and nothing was deleted: the transfer
    fails, and starting it again is for the user to decide
    """


@dataclass(frozen=True, slots=True)
class Recovery:
    """The verdict of the storage on a download after a crash"""

    kind: RecoveryKind
    local_path: Path | None = None
    """Where the file is, for ``COMPLETE``"""
    message: str = ''
    version: object = None
    """Of that file, see :class:`StoredBytes`"""


@dataclass(frozen=True, slots=True)
class StoredBytes:
    """What was read of a download

    :param version: of a finished download, which file it was read from. Equal
        for as long as it is the same file and nobody wrote to it, ``None``
        when the storage cannot tell or when that never changes
    """

    data: bytes
    version: object = None


class PartialWriter(Protocol):
    """The partial data of one transfer, open for appending"""

    offset: int
    """The bytes that were there when it was opened, where the file goes on"""
    incomplete_path: Path | None
    """Where the data lives, ``None`` for storage without files"""

    async def write(self, data: bytes) -> None:
        """Append, the size of the data grows by ``len(data)``

        When this returns, :meth:`DownloadStorage.read_at` gives these bytes too
        """

    async def flush(self) -> None:
        """The last byte was written: hand over what is still in a buffer"""

    async def close(self) -> None:
        """Flush and release, also after a failure

        :raise OSError: what was written may not be there. A download does not
            complete with it, and goes on with the :attr:`offset` bytes that
            were there before. When :meth:`DownloadStorage.stored_size` tells
            that there are more, what was written could not be taken back:
            none of it is used and the next try opens it with ``resume=False``
        """


class FinalisationLog(Protocol):
    """What a storage uses to make finalising a download crash safe

    The library keeps what is stored with the transfer. The storage decides
    what it means: for the library it is text that it gives back after a
    crash
    """

    @property
    def data(self) -> str | None:
        """What was stored last, ``None`` when there is nothing"""

    async def store(self, data: str | None) -> None:
        """Store ``data``, it is on disk when this returns"""

    async def commit(self, local_path: Path | None, version: object = None) -> None:
        """Make the transfer complete with ``local_path`` and drop what was
        stored, it is on disk when this returns

        :param version: of the file that was put there, as
            :meth:`DownloadStorage.read_at` gives it

        A storage calls this once, at the moment the file is where it belongs
        and before it removes what the download leaves behind
        """


class DownloadStorage(Protocol):
    """Opens, finalises and throws away the partial data of downloads"""

    async def open_partial(self, transfer: TransferSnapshot, size: int, *, resume: bool) -> PartialWriter:
        """Open the partial data of a transfer to append to it

        :param size: the size of the file that the peer announces
        :param resume: the data that is there may be continued: the library
            knows that its identity was stored for this transfer and for this
            size. Whether there is data, and how much, is for the storage to
            say, through the ``offset`` of the writer: with nothing to
            continue it starts at 0. Without ``resume`` the data starts
            empty, whatever was there is thrown away
        :raise OSError: the data cannot be opened, for example for lack of
            space or permission
        """

    async def stored_size(self, transfer: TransferSnapshot) -> int:
        """How many bytes of the partial data of a transfer there are, 0 when
        there are none
        """

    async def read_at(self, transfer: TransferSnapshot, offset: int, size: int) -> StoredBytes:
        """Read data of a download, which can be received or finalised at the
        same time. Of a finished file all bytes are of the version that is
        told with them

        The library asks for bytes that it knows are there. A finalisation can
        have moved them after ``transfer`` was made: then this raises
        ``FileNotFoundError`` and the library asks again

        :param transfer: a download that is ``COMPLETE`` is read from where it
            was put
        :param size: more than 0, fewer bytes may be returned
        :raise FileNotFoundError: the data is not there, or not any more. Also
            when something of another size has its place
        :raise OSError: it cannot be read
        """

    async def finalise(
        self,
        transfer: TransferSnapshot,
        size: int,
        target: Path | None,
        on_exists: OnExists,
        log: FinalisationLog,
    ) -> Path | None:
        """Put the data where it belongs, once all of it has come in

        Either the transfer is complete afterwards, or the partial data is
        still there. The storage calls ``log.commit()`` at the moment the data
        is in place

        :param size: the size that the partial data has to have
        :param target: where it goes, a number is added when the name is
            taken. ``None`` for a storage that declares ``needs_target = False``,
            which then needs no download directory either
        :return: not used by the library, the path that ``log.commit()`` is
            given is what counts
        :raise OSError: it could not be done
        """

    async def recover(self, transfer: TransferSnapshot, size: int | None, log: FinalisationLog) -> Recovery:
        """Look at a download that was running when the process died

        :param size: the size that the partial data belongs to
        """

    async def undo_finalise(self, transfer: TransferSnapshot, log: FinalisationLog) -> bool:
        """Take back what a finalisation that failed has done so far and drop
        what it stored, because the file is to go somewhere else

        All of the data is still there afterwards, and the next
        :meth:`finalise` begins anew. When the data is where it belongs
        already it is too late: the storage calls ``log.commit()``

        :return: ``False`` when it was too late
        :raise OSError: it could not be done, or not without losing data. What
            is stored stays
        """

    async def adopt_existing(self, transfer: TransferSnapshot, size: int, target: Path, log: FinalisationLog) -> bool:
        """Complete a download with a file that it would only make again: the
        one at ``target``, or at a numbered name next to it, that has ``size``
        bytes

        The storage calls ``log.commit()`` with that file, and then throws away
        what it holds for the transfer. The file must not be, or depend on,
        something that it throws away

        :return: ``False`` when there is none, which is what a storage without
            files always answers, or when it could not be looked up
        :raise OSError: the completion could not be stored
        """

    async def discard(self, transfer: TransferSnapshot, log: FinalisationLog) -> None:
        """Throw away everything held for a transfer"""

    async def cleanup(
        self,
        live: Set[TransferId],
        directories: Collection[Path],
        target_directories: Collection[Path] = (),
    ) -> None:
        """Throw away what is left of transfers that are not in ``live``

        :param live: the downloads that are not over
        :param directories: where the stored transfers keep partial data, to
            be searched besides the usual place
        :param target_directories: where finished downloads were put, only
            searched for the copies that finalisation makes next to a target

        A storage without files ignores both directories
        """
