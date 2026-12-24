"""Putting a finished download in its place, so that a crash at any point
leaves nothing that is lost, doubled or deleted by mistake

The steps, for a file that was received in full:

1. the partial file is synced
2. on another file system, a copy is made next to the target and synced
3. the final name is taken, without ever replacing a file (unless the user
   asked for that)
4. the folder is synced
5. the transfer is stored as complete, durably
6. what is left of the download is removed

Steps 3 to 6 cannot be interrupted. Where the name is taken by moving the
file, so that the partial name is gone at once, a record of what is going to
happen is stored first, and what the record says is checked when the client
starts
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass
import enum
import errno
import json
import logging
from pathlib import Path
import re
import sys
from typing import Protocol, TypeVar, TypeVarTuple

from ..._model.enums import OnExists
from ..._model.storage import FinalisationLog, Recovery, RecoveryKind
from ..._util.tasks import run_to_completion
from ..._util.fileops import FileOps

__all__ = [
    'FinalisationRecord',
    'Finaliser',
    'Phase',
    'Strategy',
    'existing_file',
    'numbered',
    'staging_name',
]

logger = logging.getLogger(__name__)

T = TypeVar('T')
Ts = TypeVarTuple('Ts')

MAX_NUMBER: int = 100_000
"""How far ``name (n)`` goes before the download gives up"""
ADOPT_SCAN: int = 100
"""How many numbered names are searched for a link that an earlier try made,
also when a name before it was freed meanwhile
"""
NO_HARD_LINKS: frozenset[int] = frozenset(
    {errno.EPERM, errno.ENOTSUP, errno.EOPNOTSUPP, errno.ENOSYS, errno.EMLINK, errno.EACCES}
)
"""What a file system without hard links answers to ``link()``"""


class Io(Protocol):
    """Runs a blocking function in a thread, also for a cancelled caller"""

    def __call__(self, fn: Callable[[*Ts], T], /, *args: *Ts) -> Awaitable[T]: ...


class Strategy(enum.StrEnum):
    LINK = 'link'
    RENAME = 'rename'
    PLACEHOLDER = 'placeholder'
    OVERWRITE = 'overwrite'


class Phase(enum.StrEnum):
    COPYING = 'COPYING'
    STAGED = 'STAGED'
    TARGET_RESERVED = 'TARGET_RESERVED'
    MOVED = 'MOVED'


@dataclass(slots=True)
class FinalisationRecord:
    """What is stored while a download is being put in its place"""

    strategy: Strategy
    source: str
    """The partial file"""
    staging: str | None
    """The copy next to the target, when the target is on another file system"""
    target: str | None
    """The final name, once it was chosen, and never worked out again"""
    expected_size: int
    phase: Phase
    base: str | None = None
    """The name that was asked for, before a number was added. A transaction
    that is continued goes on with it, whatever the settings say meanwhile
    """
    source_stamp: list[int] | None = None
    """Size, time of the last write and file number of the partial file when
    the copy was made. A copy is used again only for the data it was made of
    """
    target_identity: list[int] | None = None
    """Device and file number of the empty file that this download made at
    ``target``. Only a file that is this one is ever removed again
    """

    def dumps(self) -> str:
        return json.dumps(asdict(self), sort_keys=True)

    @classmethod
    def loads(cls, text: str) -> FinalisationRecord:
        """:raise ValueError: it is not a record that this version wrote"""
        try:
            raw = json.loads(text)
            return cls(
                strategy=Strategy(raw['strategy']),
                source=str(raw['source']),
                staging=None if raw['staging'] is None else str(raw['staging']),
                target=None if raw['target'] is None else str(raw['target']),
                expected_size=int(raw['expected_size']),
                phase=Phase(raw['phase']),
                base=None if raw.get('base') is None else str(raw['base']),
                source_stamp=_numbers(raw.get('source_stamp')),
                target_identity=_numbers(raw.get('target_identity')),
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError(f"not a finalisation record : {text[:80]!r}") from exc


def numbered(target: Path, number: int) -> Path:
    """``name.ext`` for 0, ``name (1).ext`` for 1..."""
    if number == 0:
        return target

    return target.with_name(f"{target.stem} ({number}){target.suffix}")


def existing_file(ops: FileOps, target: Path, size: int) -> Path | None:
    """The file of ``size`` bytes at ``target`` or at a numbered name of it,
    the lowest number first. Numbers can be missing: files get deleted
    """
    if ops.file_size(target) == size:
        return target

    pattern = re.compile(rf'{re.escape(target.stem)} \(([1-9][0-9]*)\){re.escape(target.suffix)}')
    numbers = sorted(int(match[1]) for name in ops.names(target.parent) if (match := pattern.fullmatch(name)))
    for number in numbers:
        candidate = numbered(target, number)
        if ops.file_size(candidate) == size:
            return candidate

    return None


def staging_name(install_id: str, transfer_id: int) -> str:
    return f".{install_id}-{transfer_id}.tmp"


class Finaliser:
    """Does the steps, and checks what a crash left

    :param io: runs a blocking function in a thread and cannot be interrupted
    :param platform: ``sys.platform``, changed by tests
    :param use_links: ``False`` never makes a hard link
    """

    def __init__(
        self,
        ops: FileOps,
        io: Io,
        install_id: str,
        *,
        platform: str = sys.platform,
        use_links: bool = True,
    ) -> None:
        self._ops: FileOps = ops
        self._io: Io = io
        self._install_id: str = install_id
        self._platform: str = platform
        self._use_links: bool = use_links

    def _strategy(self, on_exists: OnExists) -> Strategy:
        if on_exists is OnExists.OVERWRITE:
            return Strategy.OVERWRITE

        if self._platform == 'win32':
            return Strategy.RENAME

        return Strategy.LINK if self._use_links else Strategy.PLACEHOLDER

    # Finalising

    async def finalise(
        self,
        transfer_id: int,
        original: Path,
        size: int,
        target: Path,
        on_exists: OnExists,
        log: FinalisationLog,
    ) -> Path:
        """Put ``original`` at ``target``, or at the next free name

        :raise OSError: it was not possible. The partial file is still there,
            or the staging copy that a retry continues with
        """
        try:
            record = _load(log.data)
        except ValueError as exc:
            raise OSError(errno.EIO, f"finalisation interrupted : {exc}") from exc

        if record is not None and await self._io(self._resumable, record, original, size, target):
            if record.phase in (Phase.TARGET_RESERVED, Phase.MOVED) and record.base is not None:
                # A name was chosen: the transaction goes on where it began
                target = Path(record.base)

            await self._io(self._ops.makedirs, target.parent)
            source = original if record.staging is None else Path(record.staging)
            await self._io(self._remove_own_placeholder, record)
        else:
            if record is not None:
                await self._io(self._drop_obsolete, record)

            record = None
            await self._io(self._ops.makedirs, target.parent)
            await self._io(self._check, original, size)
            crossing = await self._io(self._crosses, original, target.parent)
            if crossing:
                staging = target.parent / staging_name(self._install_id, transfer_id)
                stamp = await self._io(self._ops.stamp, original)
                record = FinalisationRecord(
                    self._strategy(on_exists),
                    str(original),
                    str(staging),
                    None,
                    size,
                    Phase.COPYING,
                    base=str(target),
                    source_stamp=stamp,
                )
                await log.store(record.dumps())
                await self._io(self._ops.copy, original, staging)
                record.phase = Phase.STAGED
                await log.store(record.dumps())
                source = staging
            else:
                source = original

        # From the first name that is taken to the last file that is removed
        # nobody may leave: afterwards the download is complete or it is not
        return await run_to_completion(self._place(transfer_id, original, source, record, size, target, on_exists, log))

    def _crosses(self, original: Path, directory: Path) -> bool:
        return self._ops.device(original) != self._ops.device(directory)

    def _check(self, original: Path, size: int) -> None:
        """The data is all there, and is on disk"""
        found = self._ops.stat_size(original)
        if found is None:
            raise FileNotFoundError(errno.ENOENT, f"the partial file {original} is gone")

        if found != size:
            raise OSError(errno.EIO, f"the partial file has {found} bytes, {size} were announced")

        self._ops.fsync_path(original)

    def _resumable(self, record: FinalisationRecord, original: Path, size: int, target: Path) -> bool:
        """Whether what a record says is still there, and is the data that
        this download has now: the same size, and the partial file that the
        copy was made of has not been written to since
        """
        if record.phase is Phase.COPYING or record.expected_size != size:
            return False

        if record.source_stamp is not None:
            stamp = self._ops.stamp(original)
            if stamp is not None and stamp != record.source_stamp:
                return False

        if record.staging is None:
            return self._ops.stat_size(original) == size

        # The copy is next to the name that is going to be taken, or it is
        # on another file system than the target now is
        chosen = Path(record.base) if record.base is not None and record.phase is not Phase.STAGED else target
        staging = Path(record.staging)
        return staging.parent == chosen.parent and self._ops.stat_size(staging) == size

    def _drop_obsolete(self, record: FinalisationRecord) -> None:
        """A transaction of data that is not the data of now: the copy that
        was made for it and the empty file that it made are removed. Both
        are this download's own, by name and by identity
        """
        self._remove_own_placeholder(record)
        if record.staging is not None:
            try:
                self._ops.unlink(Path(record.staging))
            except FileNotFoundError:
                pass

    async def undo(self, log: FinalisationLog) -> None:
        """Forget the name that was chosen, the file is to go somewhere else.
        What was made for it is removed, the partial file stays

        :raise OSError: it was not possible, the record stays
        """
        try:
            record = _load(log.data)
        except ValueError as exc:
            raise OSError(errno.EIO, f"finalisation interrupted : {exc}") from exc

        if record is not None:
            await self._io(self._drop_obsolete, record)
            await log.store(None)

    def _remove_own_placeholder(self, record: FinalisationRecord) -> None:
        """The empty file that this download made to take a name that it did
        not get to use. A file is removed only when it is the one that was
        made, as the number on the disk says: an empty file that somebody
        else has put there is theirs
        """
        if record.strategy is not Strategy.PLACEHOLDER or record.target is None or record.target_identity is None:
            return

        path = Path(record.target)
        if self._ops.identity(path) == record.target_identity and self._ops.stat_size(path) == 0:
            self._ops.unlink(path)

    def _expect_size(self, source: Path, size: int) -> None:
        """The file that is going to get the name is the one that was
        announced
        """
        found = self._ops.stat_size(source)
        if found != size:
            raise OSError(errno.EIO, f"{source} has {found} bytes, {size} were announced")

    def _create_placeholder(self, candidate: Path) -> list[int] | None:
        self._ops.create_placeholder(candidate)
        return self._ops.identity(candidate)

    async def _place(
        self,
        transfer_id: int,
        original: Path,
        source: Path,
        record: FinalisationRecord | None,
        size: int,
        target: Path,
        on_exists: OnExists,
        log: FinalisationLog,
    ) -> Path:
        strategy = record.strategy if record is not None and record.phase is not Phase.COPYING else None
        strategy = strategy or self._strategy(on_exists)
        chosen: Path | None = None
        await self._io(self._expect_size, source, size)

        if strategy is Strategy.LINK:
            chosen = await self._io(self._take_link, source, target)
            if chosen is None:
                strategy = Strategy.PLACEHOLDER  # this file system has no hard links

        if chosen is None:
            if record is None:
                stamp = await self._io(self._ops.stamp, original)
                record = FinalisationRecord(
                    strategy,
                    str(original),
                    None,
                    None,
                    size,
                    Phase.TARGET_RESERVED,
                    base=str(target),
                    source_stamp=stamp,
                )

            record.strategy = strategy
            chosen = await self._take_by_moving(strategy, source, target, record, log)

        await self._io(self._ops.fsync_dir, chosen.parent)

        if record is not None:
            record.phase = Phase.MOVED
            record.target = str(chosen)
            await log.store(record.dumps())

        self._ops.checkpoint('before_commit')
        await log.commit(chosen)
        self._ops.checkpoint('after_commit')

        staging = None if record is None or record.staging is None else Path(record.staging)
        await self._io(self._remove_leftovers, original, staging, chosen)
        return chosen

    def _take_link(self, source: Path, target: Path) -> Path | None:
        """Give the file a second name that nobody has. ``None`` when this
        file system cannot make a link
        """
        for number in range(ADOPT_SCAN):
            candidate = numbered(target, number)
            if self._ops.same_file(candidate, source):
                return candidate  # by an earlier try that did not finish

        for number in range(MAX_NUMBER):
            candidate = numbered(target, number)
            try:
                self._ops.link(source, candidate)
            except FileExistsError:
                if self._ops.same_file(candidate, source):
                    return candidate  # by an earlier try that did not finish

                continue
            except OSError as exc:
                if exc.errno in NO_HARD_LINKS:
                    return None

                raise

            self._ops.checkpoint('after_link')
            return candidate

        raise FileExistsError(errno.EEXIST, f"no free name for {target}")

    async def _take_by_moving(
        self,
        strategy: Strategy,
        source: Path,
        target: Path,
        record: FinalisationRecord,
        log: FinalisationLog,
    ) -> Path:
        """Take the name by moving the file onto it, which ends the life of
        the name that it had. What is going to happen is stored before
        """
        if strategy is Strategy.OVERWRITE:
            await self._store_target(record, target, log)
            await self._io(self._ops.replace, source, target)
            self._ops.checkpoint('after_replace')
            return target

        for number in range(MAX_NUMBER):
            candidate = numbered(target, number)

            if strategy is Strategy.PLACEHOLDER:
                # The name is recorded only once the file that took it is
                # there, and with which file it is. A crash in between leaves
                # an empty file that nothing mentions: that costs a number,
                # where deleting a file on the strength of a name could cost
                # somebody a file of their own
                try:
                    identity = await self._io(self._create_placeholder, candidate)
                except FileExistsError:
                    continue

                self._ops.checkpoint('after_create')
                record.target_identity = identity
                await self._store_target(record, candidate, log)
                self._ops.checkpoint('after_placeholder')
                await self._io(self._ops.replace, source, candidate)
                self._ops.checkpoint('after_replace')
                return candidate

            await self._store_target(record, candidate, log)
            try:
                await self._io(self._ops.rename, source, candidate)
            except FileExistsError:
                continue

            self._ops.checkpoint('after_rename')
            return candidate

        raise FileExistsError(errno.EEXIST, f"no free name for {target}")

    async def _store_target(self, record: FinalisationRecord, candidate: Path, log: FinalisationLog) -> None:
        record.target = str(candidate)
        record.phase = Phase.TARGET_RESERVED
        await log.store(record.dumps())
        self._ops.checkpoint('after_intent')

    def _remove_leftovers(self, original: Path, staging: Path | None, chosen: Path) -> None:
        """The download is complete: what it was received into goes. The file
        that it was put at is never one of these
        """
        for path in (original, staging):
            if path is None or path == chosen:
                continue

            try:
                self._ops.unlink(path)
            except FileNotFoundError:
                pass

    # After a crash

    async def recover(
        self, transfer_id: int, original: Path | None, size: int | None, log: FinalisationLog
    ) -> Recovery:
        """Decide what a crash left. The rule: a transfer is complete only
        when the file that was recorded is there with the size it has to have,
        and when it is not clear what happened nothing is deleted
        """
        try:
            record = _load(log.data)
        except ValueError as exc:
            return Recovery(RecoveryKind.FAILED, message=f"finalisation interrupted : {exc}")

        if record is None:
            return await self._io(self._recover_plain, original, size)

        # What a complete download leaves behind is not removed here: the
        # verdict is not stored yet. The cleanup that follows takes it
        verdict: Recovery = await self._io(self._recover_record, record, original)
        if verdict.kind is RecoveryKind.FAILED:
            await self._io(self._remove_own_placeholder, record)

        return verdict

    def _recover_plain(self, original: Path | None, size: int | None) -> Recovery:
        """No record: the download stopped before a name was taken or after
        a link. When all the bytes are there, it is finalised again, and a name
        that is already the same file is adopted
        """
        if original is None or size is None:
            return Recovery(RecoveryKind.NOTHING)

        if self._ops.stat_size(original) == size:
            return Recovery(RecoveryKind.FINALISE)

        return Recovery(RecoveryKind.NOTHING)

    def _recover_record(self, record: FinalisationRecord, original: Path | None) -> Recovery:
        original = original or Path(record.source)
        source = original if record.staging is None else Path(record.staging)
        source_size = self._ops.stat_size(source)
        original_size = self._ops.stat_size(original)
        target = None if record.target is None else Path(record.target)
        target_size = None if target is None else self._ops.stat_size(target)

        if (
            record.source_stamp is not None
            and record.staging is not None
            and record.phase in (Phase.COPYING, Phase.STAGED)
        ):
            stamp = self._ops.stamp(original)
            if stamp is not None and stamp != record.source_stamp:
                # The data was written to since the copy was made: the copy
                # is of data that is gone, and is removed
                self._ops.unlink(Path(record.staging)) if self._ops.stat_size(
                    Path(record.staging)
                ) is not None else None
                return Recovery(RecoveryKind.NOTHING)

        if record.phase is Phase.COPYING:
            staging = _optional(record.staging)
            if staging is not None and self._ops.stat_size(staging) is not None:
                self._ops.unlink(staging)

            if original_size == record.expected_size:
                return Recovery(RecoveryKind.FINALISE)

            return _ambiguous("the data to copy is gone")

        if record.phase is Phase.STAGED:
            if source_size == record.expected_size:
                return Recovery(RecoveryKind.FINALISE)

            if original_size == record.expected_size:
                return Recovery(RecoveryKind.FINALISE)

            return _ambiguous("the copy is gone")

        # TARGET_RESERVED or MOVED: the source is the copy, when there is one
        if source_size is None:
            if target is not None and target_size == record.expected_size:
                return Recovery(RecoveryKind.COMPLETE, local_path=target)

            return _ambiguous("the data is gone and the target is not what it should be")

        if source_size != record.expected_size:
            return _ambiguous("the data is not what it should be")

        if record.phase is Phase.MOVED and target is not None and target_size == record.expected_size:
            return Recovery(RecoveryKind.COMPLETE, local_path=target)

        return Recovery(RecoveryKind.FINALISE)


def _load(data: str | None) -> FinalisationRecord | None:
    return None if data is None else FinalisationRecord.loads(data)


def _numbers(value: object) -> list[int] | None:
    if value is None:
        return None

    if not isinstance(value, list):
        raise TypeError("not a list of numbers")

    return [int(item) for item in value]


def _optional(path: str | None) -> Path | None:
    return None if path is None else Path(path)


def _ambiguous(why: str) -> Recovery:
    return Recovery(RecoveryKind.FAILED, message=f"finalisation interrupted : {why}")
