"""The checks after every test catch what they are there to catch

Runs a project of its own with the real fixtures, in which every test leaks
something. They have to fail, and the clean ones have to pass. The checks are
part of the suite's safety net: this is the test that the net has no holes
"""

import asyncio
import os
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]

INNER_CONFTEST = """
from tests.leakcheck import (
    _leak_guard, _task_leak_check, clock, leaks, pytest_runtest_setup, pytest_runtest_teardown, scope,
)
"""

INNER_INI = """
[pytest]
asyncio_mode = auto
asyncio_default_fixture_loop_scope = function
asyncio_default_test_loop_scope = function
asyncio_debug = true
filterwarnings =
    error::ResourceWarning
    error::pytest.PytestUnraisableExceptionWarning
    error:coroutine .* was never awaited:RuntimeWarning
"""

INNER_TESTS = '''
import asyncio
import threading

from aioslsk._util.waiters import KeyedWaiters

KEEP = []


def test_clean_sync():
    pass


async def test_clean():
    await asyncio.sleep(0)


async def test_clean_with_a_scope_and_a_clock(scope, clock):
    async def job():
        await clock.sleep(5)

    scope.spawn(job(), name="job")
    await clock.advance(5)


async def test_leaked_task():
    asyncio.create_task(asyncio.Event().wait(), name="leaked-task")


def test_leaked_thread():
    stop = threading.Event()
    thread = threading.Thread(target=stop.wait, name="leaked-thread", daemon=True)
    thread.start()
    KEEP.append((thread, stop))


def test_leaked_file_descriptor():
    KEEP.append(open(__file__))


def test_file_dropped_without_closing():
    open(__file__)


async def test_registry_entry_left(leaks):
    waiters = KeyedWaiters()
    leaks.track("waiters", waiters)
    expectation = waiters.expect("alice")
    await expectation.__aenter__()  # never exited
    KEEP.append(expectation)


def test_event_loop_left_open():
    KEEP.append(asyncio.new_event_loop())


async def test_timer_left_on_the_fake_clock(clock):
    clock.call_later(60, lambda: None)


async def test_coroutine_never_awaited():
    asyncio.sleep(0)
'''


# What Windows looks like: the open file descriptors cannot be listed
NO_FD_LISTING = """
import tests.leakcheck
tests.leakcheck._open_fds = lambda: None
"""


def run_inner(pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch, conftest: str) -> pytest.RunResult:
    monkeypatch.setenv('PYTHONPATH', os.pathsep.join([str(ROOT), str(ROOT / 'src')]))
    pytester.makeini(INNER_INI)
    pytester.makeconftest(conftest)
    pytester.makepyfile(test_inner=INNER_TESTS)
    return pytester.runpytest_subprocess('-p', 'no:cacheprovider', '-rfE', '-q', '--tb=line')


@pytest.fixture
def inner(pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch) -> pytest.RunResult:
    return run_inner(pytester, monkeypatch, INNER_CONFTEST)


class TestLeakChecks:
    def failed(self, inner: pytest.RunResult, name: str) -> bool:
        output = inner.stdout.str()
        return f'test_inner.py::{name}' in output and any(
            f'{kind} test_inner.py::{name}' in output for kind in ('FAILED', 'ERROR')
        )

    @pytest.mark.parametrize('name', ['test_clean_sync', 'test_clean', 'test_clean_with_a_scope_and_a_clock'])
    def test_clean_tests_pass(self, inner: pytest.RunResult, name: str):
        assert not self.failed(inner, name), inner.stdout.str()

    @pytest.mark.parametrize(
        'name, message',
        [
            ('test_leaked_task', 'leaked-task'),
            ('test_leaked_thread', 'leaked-thread'),
            ('test_registry_entry_left', 'waiters still holds 1 entries'),
            ('test_timer_left_on_the_fake_clock', '1 timers still scheduled'),
        ],
    )
    def test_leak_is_reported(self, inner: pytest.RunResult, name: str, message: str):
        assert self.failed(inner, name), inner.stdout.str()
        assert message in inner.stdout.str()

    @pytest.mark.skipif(not Path('/proc/self/fd').is_dir() and not Path('/dev/fd').is_dir(), reason="no fd listing")
    def test_open_file_descriptor_is_reported(self, inner: pytest.RunResult):
        assert self.failed(inner, 'test_leaked_file_descriptor'), inner.stdout.str()
        assert 'file descriptors left open' in inner.stdout.str()

    def test_event_loop_left_open_is_reported(self, inner: pytest.RunResult):
        assert self.failed(inner, 'test_event_loop_left_open'), inner.stdout.str()
        assert 'event loops left open' in inner.stdout.str()

    def test_event_loop_left_open_is_reported_without_an_fd_listing(
        self, pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
    ):
        result = run_inner(pytester, monkeypatch, INNER_CONFTEST + NO_FD_LISTING)

        assert self.failed(result, 'test_event_loop_left_open'), result.stdout.str()
        assert 'event loops left open' in result.stdout.str()
        assert not self.failed(result, 'test_clean'), result.stdout.str()

    def test_unclosed_file_is_a_resource_warning_error(self, inner: pytest.RunResult):
        assert self.failed(inner, 'test_file_dropped_without_closing'), inner.stdout.str()

    def test_coroutine_that_is_never_awaited_is_an_error(self, inner: pytest.RunResult):
        assert self.failed(inner, 'test_coroutine_never_awaited'), inner.stdout.str()


CYCLE_TESTS = '''
class Holder:
    """Refers to itself, so only a collection closes its file"""

    def __init__(self):
        self.me = self
        self.file = open(__file__)


KEPT = []


def test_clean_before():
    pass


def test_dropped_at_once():
    Holder()


def test_after_dropped_at_once():
    pass


def test_kept():
    KEPT.append(Holder())


def test_clean_after_kept():
    pass


def test_dropped_later():
    KEPT.clear()


def test_last_of_the_file():
    pass
'''


def test_files_in_a_cycle_are_reported_without_an_fd_listing(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
):
    """What a test made and dropped is found right after it, and what it dropped
    of an earlier test at the end of the file. The error is of the next test,
    that is where pytest looks for them
    """
    monkeypatch.setenv('PYTHONPATH', os.pathsep.join([str(ROOT), str(ROOT / 'src')]))
    pytester.makeconftest(INNER_CONFTEST + NO_FD_LISTING)
    pytester.makeini(INNER_INI)
    pytester.makepyfile(test_first=CYCLE_TESTS, test_second="def test_first_of_the_next_file():\n    pass\n")

    result = pytester.runpytest_subprocess('-v', '-p', 'no:cacheprovider')

    lines = [line for line in result.outlines if line.startswith(('ERROR ', 'FAILED '))]
    reported = {line.split('::')[1].split(' ')[0] for line in lines}
    assert reported == {'test_after_dropped_at_once', 'test_first_of_the_next_file'}


async def test_asyncio_debug_mode_is_on():
    assert asyncio.get_running_loop().get_debug()
