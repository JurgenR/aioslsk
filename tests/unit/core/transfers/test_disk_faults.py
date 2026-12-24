"""Every call to the disk fails once, wherever that is in the life of a download

Afterwards the disk works again. The download has to get there then, with the
content that it should have, and without anything that stays behind
"""

from collections.abc import Callable
from dataclasses import replace
import errno
from typing import Any

import pytest

from aioslsk._core.transfers.record import InvalidTransition, TransferRecord
from aioslsk._model.enums import OnExists, TransferState
from tests.unit.core.transfers.helpers import FaultyOps
from tests.unit.core.transfers.test_lifecycle_machine import CONTENT, DownloadMachine

S = TransferState
FILE = '@@a\\one\\track.flac'
DATA = CONTENT[FILE]
VARIANTS: dict[str, dict[str, bool]] = {
    'link': {'use_links': True, 'across': False},
    'placeholder': {'use_links': False, 'across': False},
    'across': {'use_links': True, 'across': True},
}
"""The ways in which a file gets its name"""


class CountingOps(FaultyOps):
    """Fails one call by its number, or all from that one on"""

    count: int = 0
    fail_at: int | None = None
    lasting: bool = False
    failed: str | None = None

    def __getattribute__(self, name: str) -> Any:
        attribute = object.__getattribute__(self, name)
        if name.startswith('_') or not callable(attribute) or name in ('fail', 'checkpoint', 'device'):
            return attribute

        def call(*args: Any, **kwargs: Any) -> Any:
            number = self.count
            self.count += 1
            if self.fail_at is not None and (number == self.fail_at or (self.lasting and number > self.fail_at)):
                self.failed = self.failed or name
                if name == 'close':
                    attribute(*args, **kwargs)  # it is closed all the same

                raise OSError(errno.EIO, 'the disk')

            return attribute(*args, **kwargs)

        return call


class Life:
    """The life of one download, on a disk that can fail"""

    def __init__(self, variant: str) -> None:
        self.machine = DownloadMachine()
        self.ops = self.machine.ops = CountingOps()
        self.machine.begin(skip=False, **VARIANTS[variant])
        self.machine.run(self.machine.service.add_download('alice', FILE))
        self.machine.run(self.machine._settle())

    @property
    def record(self) -> TransferRecord | None:
        return next(iter(self.machine.service), None)

    def change(self, **changes: Any) -> None:
        self.machine.config = replace(self.machine.config, **changes)

    def there_is(self, data: bytes) -> None:
        path = self.machine.downloads / 'track.flac'
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        self.machine.finished[path] = data

    def offer(self, part: int | None = None) -> None:
        if self.record is not None:
            self.machine.run(self.machine._offer(self.record, part))

    def offer_without_commit(self) -> None:
        """The file gets its name, and the database fails"""
        self.machine.store.write_through_hook = self.machine._refuse_the_commit
        self.offer()
        self.machine.store.write_through_hook = None

    def do(self, operation: str, *args: Any) -> None:
        """Something that the user does, which may be refused"""
        if self.record is not None:
            try:
                self.machine.run(getattr(self.machine.controller, operation)(self.record, *args))

            except (OSError, InvalidTransition):
                pass

            self.machine.run(self.machine._settle())

    def get_there(self) -> None:
        """What the user and the peer do until the download is over"""
        for _ in range(4):
            record = self.record
            if record is None or record.state in (S.COMPLETE, S.ABORTED):
                break

            if record.state is S.QUEUED:
                self.offer()
            else:
                self.do('resume')

    def files(self) -> set[bytes]:
        return {path.read_bytes() for path in self.machine.downloads.rglob('*') if path.is_file()}


def at_once(life: Life) -> None:
    life.offer()


def in_two_parts(life: Life) -> None:
    life.offer(100)
    life.offer()


def next_to_another(life: Life) -> None:
    life.there_is(b'other')
    life.offer()


def over_another(life: Life) -> None:
    life.change(on_exists=OnExists.OVERWRITE)
    life.there_is(b'other')
    life.machine.finished.clear()
    life.offer()


def with_what_is_there(life: Life) -> None:
    life.offer(100)
    life.change(skip_existing=True)
    life.there_is(DATA)
    life.offer()


def paused(life: Life) -> None:
    life.offer(100)
    life.do('pause')
    life.do('set_destination', 'albums', None)
    life.do('resume')
    life.offer()


def moved_after_all(life: Life) -> None:
    life.offer_without_commit()
    life.do('pause')
    life.do('set_destination', 'albums', None)
    life.do('resume')
    life.offer()


def started_over(life: Life) -> None:
    life.offer()
    life.do('restart')
    life.offer()


def started_again(life: Life) -> None:
    life.offer_without_commit()
    life.machine.start_again()


def aborted(life: Life) -> None:
    life.offer(100)
    life.do('abort')


def removed(life: Life) -> None:
    life.offer_without_commit()
    life.do('remove')


GET_THERE = (
    at_once,
    in_two_parts,
    next_to_another,
    over_another,
    with_what_is_there,
    paused,
    moved_after_all,
    started_over,
    started_again,
)
GO_AWAY = (aborted, removed)


def live(scenario: Callable[[Life], None], variant: str, fail_at: int | None, lasting: bool) -> int:
    """
    :return: the calls to the disk that there were
    """
    life = Life(variant)
    try:
        life.ops.count = 0
        life.ops.fail_at, life.ops.lasting = fail_at, lasting
        scenario(life)
        calls, life.ops.fail_at = life.ops.count, None
        where = f"call {fail_at}, {life.ops.failed}, {lasting=}"
        # A placeholder that cannot be removed any more is like one of a
        # crash: it costs a number
        empty = {b''} if lasting and life.ops.failed == 'identity' else set()

        if scenario in GO_AWAY:
            life.do('remove')
            life.machine.start_again()
            assert life.record is None and life.files() <= empty, where

        else:
            life.get_there()
            life.machine.start_again()
            record = life.record
            assert record is not None and record.state is S.COMPLETE, where
            assert record.data.local_path is not None
            assert record.data.local_path.read_bytes() == DATA, where
            assert life.files() <= {DATA, b'other'} | empty, where
            assert list((life.machine.downloads / '.incomplete').glob('*')) == [], where

        life.machine.nothing_went_wrong_on_the_way()
        return calls

    finally:
        life.machine.teardown()


@pytest.mark.parametrize('variant', VARIANTS)
@pytest.mark.parametrize('scenario', [*GET_THERE, *GO_AWAY], ids=lambda scenario: scenario.__name__)
def test_the_download_gets_there(scenario: Callable[[Life], None], variant: str):
    """All calls in all variants take a minute, so each variant takes its part
    of them, one half with a disk that keeps on failing
    """
    calls = live(scenario, variant, None, False)
    first = list(VARIANTS).index(variant)

    for step, fail_at in enumerate(range(first, calls, len(VARIANTS))):
        live(scenario, variant, fail_at, lasting=step % 2 == 1)
