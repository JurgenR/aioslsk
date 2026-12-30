"""The number of connections follows from what the system allows"""

from __future__ import annotations

import asyncio
import selectors
import sys

import pytest

from aioslsk._transport import capacity
from aioslsk._transport.capacity import SELECT_LIMIT, max_connections

MOST = 2048


async def on_loop(files: int | None, monkeypatch: pytest.MonkeyPatch) -> int:
    monkeypatch.setattr(capacity, '_open_files_limit', lambda: files)
    return max_connections(MOST)


@pytest.mark.parametrize(('files', 'expected'), [(None, MOST), (524_288, MOST), (1024, 768), (256, 192), (1, 1)])
async def test_it_follows_the_open_files(files: int | None, expected: int, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(capacity, '_select_limit', lambda: None)

    assert await on_loop(files, monkeypatch) == expected


def test_a_loop_that_uses_select_is_limited(monkeypatch: pytest.MonkeyPatch):
    loop = asyncio.SelectorEventLoop(selectors.SelectSelector())
    try:
        assert loop.run_until_complete(on_loop(None, monkeypatch)) == SELECT_LIMIT * 3 // 4

    finally:
        loop.close()


@pytest.mark.skipif(sys.platform == 'win32', reason="this is about epoll and kqueue")
def test_the_other_selectors_are_not(monkeypatch: pytest.MonkeyPatch):
    loop = asyncio.SelectorEventLoop(selectors.DefaultSelector())
    try:
        assert loop.run_until_complete(on_loop(None, monkeypatch)) == MOST

    finally:
        loop.close()


@pytest.mark.skipif(sys.platform != 'win32', reason="there is only a proactor on Windows")
def test_a_proactor_is_not(monkeypatch: pytest.MonkeyPatch):
    loop = asyncio.ProactorEventLoop()
    try:
        assert loop.run_until_complete(on_loop(None, monkeypatch)) == MOST

    finally:
        loop.close()


@pytest.mark.skipif(sys.platform == 'win32', reason="sockets are no files there")
async def test_the_limit_of_the_process_is_read(monkeypatch: pytest.MonkeyPatch):
    import resource

    monkeypatch.setattr(resource, 'getrlimit', lambda kind: (400, 4096))

    assert max_connections(MOST) == 300
