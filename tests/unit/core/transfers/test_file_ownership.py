"""A file on the disk belongs to one download

Two downloads get the same name and the same size, and the first one is cut
short after its file got the name. Until it is settled the file is the one of
the first, which can still throw it away. So the second does not complete with
it, whatever the way in which the file got there
"""

from collections.abc import Awaitable, Callable, Iterator
import errno

import pytest

from aioslsk._core.transfers.record import TransferRecord
from aioslsk._model.enums import TransferState
from tests.unit.core.transfers.test_disk_faults import VARIANTS
from tests.unit.core.transfers.test_lifecycle_machine import CONTENT, DownloadMachine

S = TransferState
FIRST = '@@a\\one\\track.flac'
SECOND = '@@a\\two\\track.flac'
BROKEN = OSError(errno.EIO, 'the disk')


class Two:
    """Two downloads that want the same name, in a client that skips a file
    that exists
    """

    def __init__(self, variant: str) -> None:
        self.machine = DownloadMachine()
        self.machine.begin(skip=True, **VARIANTS[variant])
        self.downloads = self.machine.downloads
        self.machine.download(FIRST)
        self.machine.download(SECOND)

    @property
    def first(self) -> TransferRecord:
        return self.record(FIRST)

    @property
    def second(self) -> TransferRecord:
        return self.record(SECOND)

    def record(self, path: str) -> TransferRecord:
        return next(record for record in self.machine.service if record.remote_path == path)

    def offer(self, record: TransferRecord) -> None:
        self.machine.run(self.machine._offer(record, None))

    def cut_short(self) -> None:
        """The file of the first gets its name, and the disk fails"""
        self.machine.ops.fail('fsync_dir', BROKEN)
        self.offer(self.first)
        assert self.first.state is S.FAILED
        assert self.first.data.finalisation is not None
        assert (self.downloads / 'track.flac').read_bytes() == CONTENT[FIRST]

    def start_again(self) -> None:
        """The disk still fails, so that the start does not settle it"""
        self.machine.ops.fail('fsync_dir', BROKEN)
        self.machine.start_again()
        self.machine.ops.faults.clear()
        assert self.first.data.finalisation is not None

    def do(self, operation: str) -> None:
        self.machine.run(getattr(self.machine.controller, operation)(self.first))
        self.machine.run(self.machine._settle())

    def files(self) -> dict[str, bytes]:
        return {
            str(path.relative_to(self.downloads)): path.read_bytes()
            for path in self.downloads.rglob('*')
            if path.is_file()
        }

    def check(self) -> None:
        self.machine.nothing_went_wrong_on_the_way()
        self.machine.a_completed_file_stays_as_it_was()
        self.machine.there_is_no_file_that_nobody_knows()
        self.machine.partial_data_belongs_to_a_download_that_can_continue()


@pytest.fixture(params=sorted(VARIANTS))
def two(request: pytest.FixtureRequest) -> Iterator[Two]:
    made = Two(request.param)
    yield made
    made.machine.teardown()


@pytest.mark.parametrize('starts', [False, True])
@pytest.mark.parametrize('operation', ['restart', 'abort', 'remove'])
def test_the_second_has_its_own_file(two: Two, operation: str, starts: bool):
    two.cut_short()
    if starts:
        two.start_again()

    two.offer(two.second)
    assert (two.second.state, two.second.data.local_path) == (S.COMPLETE, two.downloads / 'track (1).flac')

    two.do(operation)

    assert two.files() == {'track (1).flac': CONTENT[SECOND]}
    two.check()


@pytest.mark.parametrize('operation', ['abort', 'remove'])
def test_an_abort_that_failed_still_owns_the_file(two: Two, operation: str):
    """Nothing settles that one at the start of the client"""
    two.cut_short()
    two.machine.ops.fail('unlink', BROKEN)
    with pytest.raises(OSError, match='the disk'):
        two.do('abort')

    two.machine.start_again()
    assert two.first.state is S.ABORTED and two.first.data.finalisation is not None

    two.offer(two.second)
    two.do(operation)

    assert two.files() == {'track (1).flac': CONTENT[SECOND]}
    two.check()


def test_the_first_goes_on_with_its_own(two: Two):
    two.cut_short()
    two.offer(two.second)

    two.do('resume')

    assert (two.first.state, two.first.data.local_path) == (S.COMPLETE, two.downloads / 'track.flac')
    assert two.files() == {'track.flac': CONTENT[FIRST], 'track (1).flac': CONTENT[SECOND]}
    two.check()


def test_a_file_that_is_settled_is_used(two: Two):
    two.cut_short()
    two.do('resume')
    assert two.first.state is S.COMPLETE

    two.offer(two.second)

    assert (two.second.state, two.second.data.local_path) == (S.COMPLETE, two.downloads / 'track.flac')
    two.do('restart')
    assert two.files() == {'track.flac': CONTENT[FIRST]}
    two.check()


def test_a_number_of_the_name_that_is_nobodys_is_used(two: Two):
    two.cut_short()
    kept = two.downloads / 'track (4).flac'
    kept.write_bytes(CONTENT[SECOND])
    two.machine.finished[kept] = CONTENT[SECOND]

    two.offer(two.second)
    assert two.second.data.local_path == kept
    two.do('abort')

    assert two.files() == {'track (4).flac': CONTENT[SECOND]}
    two.check()


def test_the_first_begins_while_the_second_searches(two: Two, monkeypatch: pytest.MonkeyPatch):
    """The search finds a file that nobody had told about when it began"""
    two.cut_short()
    storage = two.machine.storage
    search, told = storage._find_existing, storage.unsettled
    searches = 0

    def find(*args):  # type: ignore[no-untyped-def]
        nonlocal searches
        searches += 1
        return search(*args)

    monkeypatch.setattr(storage, '_find_existing', find)
    monkeypatch.setattr(storage, 'unsettled', lambda: told() if searches else [])

    two.offer(two.second)

    assert searches == 2
    assert two.second.data.local_path == two.downloads / 'track (1).flac'


class During:
    """Does something right after a call of the storage in a thread, while the
    second transfer looks for its file
    """

    def __init__(self, two: Two, monkeypatch: pytest.MonkeyPatch, call: str, do: Callable[[], Awaitable[None]]) -> None:
        self.done = 0
        self._io, self._call, self._do = two.machine.storage._io, call, do
        monkeypatch.setattr(two.machine.storage, '_io', self.io)

    async def io(self, fn, *args):  # type: ignore[no-untyped-def]
        result = await self._io(fn, *args)
        if fn.__name__ == self._call and not self.done:
            self.done += 1
            await self._do()

        return result


@pytest.mark.parametrize('operation', ['restart', 'abort', 'remove'])
def test_the_first_is_thrown_away_after_the_search(two: Two, operation: str, monkeypatch: pytest.MonkeyPatch):
    """The file that was found is gone when the second would complete with it"""
    two.cut_short()
    during = During(two, monkeypatch, '_find_existing', lambda: getattr(two.machine.controller, operation)(two.first))

    two.offer(two.second)
    two.machine.run(two.machine._settle())

    assert during.done == 1
    assert two.second.state is S.COMPLETE
    path = two.second.data.local_path
    assert path is not None and path.read_bytes() == CONTENT[SECOND]
    assert two.files() == {path.name: CONTENT[SECOND]}
    two.check()


@pytest.mark.parametrize('operation', ['restart', 'abort', 'remove'])
def test_the_first_comes_and_goes_during_the_search(two: Two, operation: str, monkeypatch: pytest.MonkeyPatch):
    """Nothing tells of it before the search and nothing after it"""
    machine = two.machine
    storage = machine.storage
    first = two.first
    search = storage._find_existing
    told = storage.unsettled
    seen: list[object] = []

    async def begin() -> None:
        machine.ops.fail('fsync_dir', BROKEN)
        await machine._offer(first, None)
        assert first.data.finalisation is not None and len(told()) == 1

    async def io(fn, *args):  # type: ignore[no-untyped-def]
        if fn is not find or args[0].id == first.id or seen:
            return await original(fn, *args)

        seen.append(None)
        # The peer of the second goes on with its own ticket, and looks at
        # what ended
        ticket = machine.tickets
        ended, machine.controller.ended = machine.controller.ended, []
        await begin()
        found = await original(fn, *args)
        seen.append(found)
        await getattr(machine.controller, operation)(first)
        assert told() == []
        machine.controller.ended = ended
        machine.tickets = ticket
        return found

    def find(*args):  # type: ignore[no-untyped-def]
        return search(*args)

    original = storage._io
    monkeypatch.setattr(storage, '_find_existing', find)
    monkeypatch.setattr(storage, '_io', io)

    two.offer(two.second)
    machine.run(machine._settle())

    assert len(seen) == 2 and seen[1] is not None, "the search has to find the file of the first"
    assert two.second.state is S.COMPLETE
    path = two.second.data.local_path
    assert path is not None and path.read_bytes() == CONTENT[SECOND]
    assert two.files() == {path.name: CONTENT[SECOND]}
    two.check()


@pytest.mark.parametrize('operation', ['restart', 'abort', 'remove'])
def test_the_first_is_thrown_away_before_the_second_completes(
    two: Two, operation: str, monkeypatch: pytest.MonkeyPatch
):
    """The file that the second completes with is not the one of the first"""
    two.cut_short()
    kept = two.downloads / 'track (4).flac'
    kept.write_bytes(CONTENT[SECOND])
    two.machine.finished[kept] = CONTENT[SECOND]
    during = During(two, monkeypatch, '_is_there', lambda: getattr(two.machine.controller, operation)(two.first))

    two.offer(two.second)
    two.machine.run(two.machine._settle())

    assert during.done == 1
    assert (two.second.state, two.second.data.local_path) == (S.COMPLETE, kept)
    assert two.files() == {'track (4).flac': CONTENT[SECOND]}
    two.check()


def test_a_file_that_is_deleted_after_the_search(two: Two, monkeypatch: pytest.MonkeyPatch):
    """By somebody else, so it is received like any other"""
    other = two.downloads / 'track.flac'
    other.parent.mkdir(exist_ok=True)
    other.write_bytes(CONTENT[SECOND])

    async def delete() -> None:
        other.unlink()

    during = During(two, monkeypatch, '_find_existing', delete)

    two.offer(two.second)

    assert during.done == 1
    assert (two.second.state, two.second.data.local_path) == (S.COMPLETE, other)
    assert two.files() == {'track.flac': CONTENT[SECOND]}
    two.check()
