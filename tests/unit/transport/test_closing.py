"""Waiting for a writer to close, with more than one caller"""

import asyncio
from typing import Any

import pytest

from aioslsk._transport.connection import _finish_closing
from aioslsk._transport.constants import DISCONNECT_TIMEOUT
from aioslsk._util.clock import ManualClock
from tests.waiting import let_the_loop_run


class Transport:
    def __init__(self, writer: 'SharedCloseWriter') -> None:
        self._writer = writer

    def get_write_buffer_size(self) -> int:
        return 0

    def abort(self) -> None:
        self._writer.aborted = True
        self._writer.finish()


class SharedCloseWriter:
    """Like ``StreamWriter``: every ``wait_closed()`` waits on the same future

    Cancelling one task that waits on a future cancels the future itself, so
    the other callers are cancelled with it unless they are shielded
    """

    def __init__(self) -> None:
        self.closed: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        self.aborted: bool = False
        self.transport = Transport(self)

    async def wait_closed(self) -> None:
        await self.closed

    def finish(self) -> None:
        if not self.closed.done():
            self.closed.set_result(None)


def as_writer(writer: SharedCloseWriter) -> Any:
    return writer


class TestFinishClosing:
    async def test_it_returns_when_the_writer_is_closed(self, clock: ManualClock):
        writer = SharedCloseWriter()
        closing = asyncio.ensure_future(_finish_closing(object(), as_writer(writer), clock))
        await let_the_loop_run()

        writer.finish()
        await closing

    async def test_a_closer_that_is_cancelled_does_not_cancel_the_other(self, clock: ManualClock):
        """Regression: the shutdown was cancelled by a start closing the link"""
        writer = SharedCloseWriter()
        first = asyncio.ensure_future(_finish_closing(object(), as_writer(writer), clock))
        second = asyncio.ensure_future(_finish_closing(object(), as_writer(writer), clock))
        await let_the_loop_run()

        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        await let_the_loop_run()

        assert not second.done()
        writer.finish()
        await second  # returns normally

        # The abort of the closer that left stays standing: the socket closes
        await clock.advance(DISCONNECT_TIMEOUT)
        assert writer.aborted

    async def test_the_cancelled_closer_leaves_nothing_running(self, clock: ManualClock):
        writer = SharedCloseWriter()
        closing = asyncio.ensure_future(_finish_closing(object(), as_writer(writer), clock))
        await let_the_loop_run()
        before = asyncio.all_tasks()

        closing.cancel()
        with pytest.raises(asyncio.CancelledError):
            await closing
        writer.finish()
        await let_the_loop_run()

        assert not (asyncio.all_tasks() - before) - {asyncio.current_task()}
        await clock.advance(DISCONNECT_TIMEOUT)  # the abort that stays standing
