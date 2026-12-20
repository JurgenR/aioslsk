"""Waiting for something that real sockets do

The clock is virtual, so time cannot be used to wait for a socket. This yields to
the loop until the condition holds, which is as long as the I/O needs and not a
moment longer
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable

DEADLINE: float = 10
"""Wall clock seconds after which a condition that never holds fails the test"""


async def eventually(condition: Callable[[], object], *, deadline: float = DEADLINE) -> None:
    """Yield to the loop until ``condition()`` is true

    :raise AssertionError: it did not become true within ``deadline`` seconds
    """
    loop = asyncio.get_running_loop()
    end = loop.time() + deadline
    while not condition():
        if loop.time() > end:
            raise AssertionError("the condition did not become true")
        await asyncio.sleep(0)


async def let_the_loop_run(turns: int = 20) -> None:
    """Give everything that is ready a chance to run, to check that something does not happen"""
    for _ in range(turns):
        await asyncio.sleep(0)


async def until_reached(event: asyncio.Event, task: asyncio.Future[object]) -> None:
    """Wait for a test's gate to be reached by ``task``, and fail at once when
    the task ended without getting there: a test that waits for an event that
    can no longer be set would otherwise hang

    :raise AssertionError: the point was not reached in time
    """
    await eventually(lambda: event.is_set() or task.done())
    if not event.is_set():
        task.result()  # raises what stopped it
        raise AssertionError("the task ended without reaching the point")
