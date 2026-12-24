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

Steps 3 to 6 cannot be interrupted. A record of what is going to happen is
stored before a name is taken, and what it says is checked when the client
starts, when the download is resumed and when it is to go somewhere else. So a
file that got its name is always found again, whatever the settings say by then
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Collection, Coroutine
from contextlib import AbstractAsyncContextManager
from dataclasses import asdict, dataclass
import enum
import errno
import json
import logging
from pathlib import Path
import re
import sys
from typing import Any, Protocol, TypeVar, TypeVarTuple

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
    source_identity: list[int] | None = None
    """Device and file number of the file that gets the name. It keeps them
    when it is linked or moved, so it is known again under the new name. The
    numbers can be others after the disk was mounted again
    """
    source_time: int | None = None
    """When that file was last written, which stays the same as well"""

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
                source_identity=_numbers(raw.get('source_identity')),
                source_time=None if raw.get('source_time') is None else int(raw['source_time']),
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError(f"not a finalisation record : {text[:80]!r}") from exc


def numbered(target: Path, number: int) -> Path:
    """``name.ext`` for 0, ``name (1).ext`` for 1..."""
    if number == 0:
        return target

    return target.with_name(f"{target.stem} ({number}){target.suffix}")


def existing_file(ops: FileOps, target: Path, size: int, own: Collection[list[int]] = ()) -> Path | None:
    """The file of ``size`` bytes at ``target`` or at a numbered name of it,
    the lowest number first. Numbers can be missing: files get deleted

    A symbolic link does not count, what it points to can go away. Whether
    capitals matter is up to the file system

    :param own: the files that are only there for the download itself, by
        identity. These do not count, also not under another name
    """

    def fits(candidate: Path) -> bool:
        return ops.file_size(candidate) == size and ops.identity(candidate) not in own

    if fits(target):
        return target

    # Nearly every name in a large folder is another one, which is seen
    # without the pattern
    start = f'{target.stem} ('.casefold()
    pattern = re.compile(rf'{re.escape(target.stem)} \(([1-9][0-9]*)\){re.escape(target.suffix)}', re.IGNORECASE)
    numbers = {
        int(match[1])
        for name in ops.names(target.parent)
        if name.casefold().startswith(start) and (match := pattern.fullmatch(name))
    }
    return next((path for number in sorted(numbers) if fits(path := numbered(target, number))), None)


def staging_name(install_id: str, transfer_id: int) -> str:
    return f".{install_id}-{transfer_id}.tmp"


class Finaliser:
    """Does the steps, and checks what a crash left

    :param io: runs a blocking function in a thread and cannot be interrupted
    :param alone: held while the partial file is moved or removed, nobody reads
        it then. Not while it is copied, which can take minutes
    :param platform: ``sys.platform``, changed by tests
    :param use_links: ``False`` never makes a hard link
    """

    def __init__(
        self,
        ops: FileOps,
        io: Io,
        alone: Callable[[int], AbstractAsyncContextManager[None]],
        install_id: str,
        *,
        platform: str = sys.platform,
        use_links: bool = True,
    ) -> None:
        self._ops: FileOps = ops
        self._io: Io = io
        self._alone: Callable[[int], AbstractAsyncContextManager[None]] = alone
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

        if record is not None and record.expected_size == size and await self._io(self._has_its_name, record):
            # By an earlier try that did not get to the commit
            placed = Path(record.target or '')
            await run_to_completion(self._in_turn(transfer_id, self._commit(record, original, placed, log)))
            return placed

        going_on = None
        if record is not None:
            going_on = await self._io(self._going_on_at, record, original, size, target)

        if record is not None and going_on is not None:
            target = going_on
            await self._io(self._ops.makedirs, target.parent)
            source = original if record.staging is None else Path(record.staging)
            await self._io(self._remove_own_placeholder, record)
        else:
            # Before anything of an earlier transaction is removed: the copy
            # that it made can be all that is left
            await self._io(self._check, original, size)
            if record is not None:
                await self._io(self._drop_obsolete, record)

            record = None
            await self._io(self._ops.makedirs, target.parent)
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
                await self._io(self._copy, original, staging)
                record.phase = Phase.STAGED
                await log.store(record.dumps())
                source = staging
            else:
                source = original

        # From the first name that is taken to the last file that is removed
        # nobody may leave: afterwards the download is complete or it is not
        place = self._place(transfer_id, original, source, record, size, target, on_exists, log)
        return await run_to_completion(self._in_turn(transfer_id, place))

    async def _in_turn(self, transfer_id: int, work: Coroutine[Any, Any, T]) -> T:
        async with self._alone(transfer_id):
            return await work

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

    def _copy(self, original: Path, staging: Path) -> None:
        """An old copy is not written over: it can have a second name by now"""
        self._remove(staging)
        self._ops.copy(original, staging)

    def _going_on_at(self, record: FinalisationRecord, original: Path, size: int, target: Path) -> Path | None:
        """The target that a transaction goes on with. ``None`` when what the
        record says is not there any more, or is not the data that this
        download has now: another size, or the partial file that the copy was
        made of has been written to since
        """
        if record.phase is Phase.COPYING or record.expected_size != size:
            return None

        begun = target if record.base is None else Path(record.base)
        if record.source_stamp is not None:
            stamp = self._ops.stamp(original)
            if stamp is not None and stamp != record.source_stamp:
                return None

        # Once a name was made or moved to it goes on where it began. A link
        # that was not made left nothing there
        chosen = target if record.phase is Phase.STAGED or record.strategy is Strategy.LINK else begun
        if record.staging is None:
            return chosen if self._ops.stat_size(original) == size else None

        staging = Path(record.staging)
        if self._ops.stat_size(staging) != size:
            return None

        if staging.parent == chosen.parent:
            return chosen

        # The target moved away from the copy, which is all there is when
        # the partial file is gone
        return None if self._ops.stat_size(original) == size else begun

    def _has_its_name(self, record: FinalisationRecord) -> bool:
        """Whether the file that is at the target is the one of the download,
        by what it is and not by its name or size alone. The number of a file
        that was deleted is given out again, so when it was written counts too
        """
        if record.phase not in (Phase.TARGET_RESERVED, Phase.MOVED) or record.target is None:
            return False

        path = Path(record.target)
        return (
            record.source_identity is not None
            and self._ops.identity(path) == record.source_identity
            and self._is_as_written(record, path)
        )

    def _is_as_written(self, record: FinalisationRecord, path: Path) -> bool:
        """Whether a file has the size of the one that got the name, and was
        last written at the same moment
        """
        stamp = self._ops.stamp(path)
        return stamp is not None and stamp[:2] == [record.expected_size, record.source_time]

    def _drop_obsolete(self, record: FinalisationRecord) -> None:
        """A transaction of data that is not the data of now: the copy that
        was made for it and the empty file that it made are removed. Both
        are this download's own, by name and by identity
        """
        self._remove_own_placeholder(record)
        if record.staging is not None:
            self._remove(Path(record.staging))

    def _remove(self, path: Path) -> None:
        try:
            self._ops.unlink(path)

        except FileNotFoundError:
            pass

    async def undo(self, transfer_id: int, original: Path | None, log: FinalisationLog) -> bool:
        """Forget the name that was chosen, the file is to go somewhere else.
        What was made for it is removed, the partial file stays. A file that
        got its name is committed instead

        :return: ``False`` when the file is in its place
        :raise OSError: it was not possible, or the copy that would be removed
            is all there is. The record stays
        """
        try:
            record = _load(log.data)
        except ValueError as exc:
            raise OSError(errno.EIO, f"finalisation interrupted : {exc}") from exc

        if record is None:
            return True

        original = original or Path(record.source)
        placed = await self._io(self._take_back, record, original)
        if placed is None:
            await log.store(None)
            return True

        await run_to_completion(self._in_turn(transfer_id, self._commit(record, original, placed, log)))
        return False

    def _take_back(self, record: FinalisationRecord, original: Path) -> Path | None:
        """Remove what was made for the name

        :return: where the file is, when it got its name. Nothing is removed
            then
        """
        placed = self._placed(record, original)
        if placed is not None:
            return placed

        if (
            record.staging is not None
            and self._ops.stat_size(Path(record.staging)) == record.expected_size
            and self._ops.stat_size(original) != record.expected_size
        ):
            raise OSError(
                errno.EBUSY, f"the partial file is gone and {record.staging} is all there is of it, resume the download"
            )

        if self._was_replaced(record, original):
            raise OSError(
                errno.EBUSY, f"the file was moved to {record.target}, and what is there now is not it, look at it first"
            )

        self._drop_obsolete(record)
        return None

    def _was_replaced(self, record: FinalisationRecord, original: Path) -> bool:
        """Whether the data is nowhere and something that is not it has the
        name that it was moved to
        """
        return (
            record.strategy is not Strategy.LINK
            and record.phase in (Phase.TARGET_RESERVED, Phase.MOVED)
            and record.target is not None
            and self._ops.stat_size(original) is None
            and (record.staging is None or self._ops.stat_size(Path(record.staging)) is None)
            and self._ops.stat_size(Path(record.target)) is not None
        )

    def _placed(self, record: FinalisationRecord, original: Path) -> Path | None:
        """Where the file is, when it got its name"""
        if self._has_its_name(record):
            return _optional(record.target)

        if record.strategy is Strategy.LINK:
            return None

        if record.phase not in (Phase.TARGET_RESERVED, Phase.MOVED) or record.target is None:
            return None

        # Not every file system keeps the number of a file. It was moved when
        # it is not where it was, and what is at the target was written at the
        # same moment. A size alone says nothing: somebody can have put
        # another file there
        target = Path(record.target)
        if not self._is_as_written(record, target):
            return None

        source_size = self._ops.stat_size(original if record.staging is None else Path(record.staging))
        moved = record.phase is Phase.MOVED and source_size == record.expected_size
        return target if source_size is None or moved else None

    def discard(self, record: FinalisationRecord) -> None:
        """Remove what a transaction made of a download that is thrown away,
        with the file itself when it got its name: nobody was told that it is
        complete
        """
        if self._has_its_name(record):
            assert record.target is not None
            self._ops.unlink(Path(record.target))

        self._drop_obsolete(record)

    def discard_unused(self, record: FinalisationRecord) -> None:
        """Remove what a transaction made besides the file itself"""
        self._drop_obsolete(record)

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
        written = await self._io(self._ops.stamp, source)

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

        record.source_time = None if written is None else written[1]
        if strategy is Strategy.LINK:
            chosen = await self._take_by_linking(source, target, record, log)
            if chosen is None:
                strategy = Strategy.PLACEHOLDER  # this file system has no hard links

        if chosen is None:
            record.strategy = strategy
            record.source_identity = await self._io(self._ops.identity, source)
            chosen = await self._take_by_moving(strategy, source, target, record, log)

        await self._commit(record, original, chosen, log, written)
        return chosen

    async def _commit(
        self,
        record: FinalisationRecord,
        original: Path,
        chosen: Path,
        log: FinalisationLog,
        written: list[int] | None = None,
    ) -> None:
        """The file has its name: tell so and remove what is left

        :param written: the stamp of the file before it got the name
        """
        version = await self._io(self._ops.stamp, chosen)
        if written is not None and (version is None or version[:2] != written[:2]):
            # Another download has put its file there already
            version = written

        await self._io(self._ops.fsync_dir, chosen.parent)
        if record.strategy is not Strategy.LINK and record.phase is not Phase.MOVED:
            record.phase = Phase.MOVED
            await log.store(record.dumps())

        self._ops.checkpoint('before_commit')
        await log.commit(chosen, version)
        self._ops.checkpoint('after_commit')
        await self._io(self._remove_leftovers, original, _optional(record.staging), chosen)

    async def _take_by_linking(
        self, source: Path, target: Path, record: FinalisationRecord, log: FinalisationLog
    ) -> Path | None:
        """Give the file a second name that nobody has. ``None`` when this
        file system cannot make a link

        The name is stored before, as for a move: the partial name stays, but
        it does not tell what the other one is
        """
        identity = await self._io(self._ops.identity, source)
        number = 0
        while number < MAX_NUMBER:
            number, has_it = await self._io(self._next_name, target, number, identity)
            candidate = numbered(target, number)
            if has_it:
                return candidate  # another name of the same file is as good

            record.source_identity = identity
            await self._store_target(record, candidate, log)
            try:
                await self._io(self._ops.link, source, candidate)

            except FileExistsError:
                number += 1  # taken since it was looked at
                continue

            except OSError as exc:
                if exc.errno in NO_HARD_LINKS:
                    return None

                raise

            self._ops.checkpoint('after_link')
            return candidate

        raise FileExistsError(errno.EEXIST, f"no free name for {target}")

    def _next_name(self, target: Path, number: int, identity: list[int] | None) -> tuple[int, bool]:
        """The first number from ``number`` on that nobody has, or that the
        file has already

        :return: the number, and whether the file has it
        """
        while number < MAX_NUMBER:
            found = self._ops.identity(numbered(target, number))
            if found is None:
                return number, False

            if found == identity:
                return number, True

            number += 1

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
            if path is not None and path != chosen:
                self._remove(path)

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
        """No record: the download stopped before a name was taken. When all
        the bytes are there, it is finalised again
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
        placed = self._placed(record, original)
        if source_size is None:
            if placed is not None:
                return Recovery(RecoveryKind.COMPLETE, local_path=placed)

            return _ambiguous("the data is gone and the target is not what it should be")

        if source_size != record.expected_size:
            return _ambiguous("the data is not what it should be")

        if record.phase is Phase.MOVED and placed is not None:
            return Recovery(RecoveryKind.COMPLETE, local_path=placed)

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
