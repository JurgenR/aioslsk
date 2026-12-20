"""Work that runs in a thread

The thread cannot be driven by a manual clock: a test that moves the clock
past a deadline while a thread is still finishing its job would see the
deadline pass first. The code that hands work to a thread says so here and a
manual clock waits for it to be delivered before it moves on. A real clock
never looks at this
"""

from __future__ import annotations

import asyncio
import threading
from typing import Any

_lock = threading.Lock()
_pending: int = 0


def begin() -> None:
    """Work was handed to a thread"""
    global _pending
    with _lock:
        _pending += 1


def end() -> None:
    """The result of the work is delivered, or it will never be"""
    global _pending
    with _lock:
        _pending -= 1


def track(future: asyncio.Future[Any]) -> None:
    """Count the work behind ``future`` until the future is done"""
    begin()
    future.add_done_callback(lambda _: end())


def pending() -> int:
    """How many pieces of work were handed to a thread and are not delivered"""
    with _lock:
        return _pending
