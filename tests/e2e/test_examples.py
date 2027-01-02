"""The programs in ``examples`` do what they say, against the mock server"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from importlib.util import find_spec
from pathlib import Path
import sys
from typing import Any

import pytest

from aioslsk import TransferState
from tests.docs_examples import ROOT
from tests.e2e.examples_world import TRACK, World, world
from tests.waiting import eventually

EXAMPLES: Path = ROOT / 'examples'
DEADLINE = 30
REMOTE_PATH = 'Music\\Artist\\01 - Track.flac'
SAVE_INPUT = 'import pathlib, sys; pathlib.Path(sys.argv[1]).write_bytes(sys.stdin.buffer.read())'
"""A player that writes what it gets to a file"""
HAS_TKINTER = find_spec('_tkinter') is not None
"""Some systems have tkinter in a package of its own, which may not be there"""
WINDOW_ATTEMPTS = 3


def load(world: World, name: str) -> dict[str, Any]:
    """The names in a program, of which the output goes to ``world.words``"""
    path = EXAMPLES / name
    names = {'__name__': 'example', 'print': lambda *values: world.printed.append(values)}
    exec(compile(path.read_text(encoding='utf-8'), path, 'exec'), names)
    return names


def has_screen() -> bool:
    """A window can be opened here

    The first window of a process connects to the screen, and tkinter keeps that
    connection for the windows that follow. So this is called before the tests,
    which would otherwise see a file that is left open
    """
    if not HAS_TKINTER:
        return False

    import tkinter

    try:
        tkinter.Tk().destroy()

    except tkinter.TclError:
        return False

    return True


needs_screen = pytest.mark.skipif(not has_screen(), reason="a window cannot be opened here")


@asynccontextmanager
async def running(main: Callable[..., Any], *args: object) -> AsyncIterator[None]:
    """A program that goes on until Ctrl+C, which cancels it"""
    task = asyncio.create_task(main(*args))
    try:
        yield

    finally:
        task.cancel()
        await asyncio.wait([task])

    assert task.cancelled()


@pytest.fixture(autouse=True)
def account(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv('SOULSEEK_USERNAME', 'my_user')
    monkeypatch.setenv('SOULSEEK_PASSWORD', 'Secret123')


async def pass_search_time(world: World, *, answered: bool) -> None:
    """End the search of ``my_user``, after the friend answered or without an answer"""

    def is_ready() -> bool:
        clients = [client for client in world.clients if client.config.credentials.username == 'my_user']
        searches = [search for client in clients for search in client.search.active] if clients else []
        return any(search.results or not answered for search in searches)

    await eventually(is_ready)
    await world.clock.advance(11)


async def test_search_and_download(world: World):
    await world.start_friend()
    main = load(world, 'search_and_download.py')['main']

    async with asyncio.timeout(DEADLINE):
        await asyncio.gather(main('artist track', world.root / 'downloads'), pass_search_time(world, answered=True))

    assert (world.root / 'downloads' / '01 - Track.flac').read_bytes() == TRACK
    assert f'1 users have it, downloading from my_friend : {REMOTE_PATH}' in world.words
    assert 'the download is complete' in world.words
    assert f"saved as {world.root / 'downloads' / '01 - Track.flac'}" in world.words


async def test_search_and_download_when_nobody_has_it(world: World):
    main = load(world, 'search_and_download.py')['main']

    async with asyncio.timeout(DEADLINE):
        await asyncio.gather(main('artist track', world.root / 'downloads'), pass_search_time(world, answered=False))

    assert world.words == 'nobody has it'


async def test_play_gives_the_whole_file_to_the_player(world: World):
    await world.start_friend()
    played = world.root / 'played'
    main = load(world, 'play.py')['main']

    async with asyncio.timeout(DEADLINE):
        await main('my_friend', REMOTE_PATH, [sys.executable, '-c', SAVE_INPUT, str(played)])

    assert played.read_bytes() == TRACK


async def test_play_ends_when_the_player_is_closed(world: World):
    """The file is larger than what fits in a pipe, so there is something left to write"""
    await world.start_friend()
    (world.root / 'friend' / 'Music' / 'Artist' / '01 - Track.flac').write_bytes(TRACK * 50)
    await world.of('my_friend').shares.scan()
    main = load(world, 'play.py')['main']

    async with asyncio.timeout(DEADLINE):
        await main('my_friend', REMOTE_PATH, [sys.executable, '-c', 'pass'])

    assert world.words == 'the player was closed'


async def test_share_directory(world: World):
    main = load(world, 'share_directory.py')['main']

    async with running(main, world.root / 'music', world.root / 'data'):
        await eventually(lambda: 'sharing 1 files in 1 folders' in world.words)
        friend = await world.start_friend()
        async with await friend.search.start('mine') as search:
            await search.collect(max_results=1)

        transfer = await friend.transfers.download('my_user', 'music\\mine.mp3')
        assert (await transfer.wait()).state is TransferState.COMPLETE
        await eventually(lambda: 'complete : music\\mine.mp3 to my_friend' in world.words)

    assert "my_friend found 1 files with 'mine'" in world.words


@asynccontextmanager
async def opened_window(world: World) -> AsyncIterator[Any]:
    """The window of ``gui.py``, which has to end by itself when it is closed"""
    names = load(world, 'gui.py')
    windows: list[Any] = []

    class KeptWindow(names['Window']):
        def __init__(self, *args: object) -> None:
            for attempt in range(1, WINDOW_ATTEMPTS + 1):
                try:
                    super().__init__(*args)
                    break

                except names['tk'].TclError as exc:
                    # The Windows machines of the CI cannot always read this
                    # file of Python, also when an earlier window could
                    if 'init.tcl' not in str(exc) or attempt == WINDOW_ATTEMPTS:
                        raise

            windows.append(self)

    names['Window'] = KeptWindow
    async with asyncio.timeout(DEADLINE), asyncio.TaskGroup() as group:
        group.create_task(names['main'](world.root / 'downloads'))
        await eventually(lambda: bool(windows))
        try:
            yield windows[0]

        finally:
            # The class refers to the list. With the window in it the garbage
            # collector has to free the window, which can happen in another
            # thread and then tkinter ends the process
            windows.pop().close()


def download_states(window: Any) -> list[str]:
    files = window.downloads.files
    return [files.set(row, 'status') for row in files.get_children()]


@needs_screen
async def test_gui_searches_and_downloads(world: World):
    await world.start_friend()

    async with opened_window(world) as window:
        window.search.query.insert(0, 'artist track')
        window.search.search_button.invoke()
        await eventually(lambda: bool(window.search.files.get_children()))
        (row,) = window.search.files.get_children()
        assert window.search.files.set(row, 'user') == 'my_friend'
        assert window.search.files.set(row, 'file') == REMOTE_PATH

        window.search.files.selection_set(row)
        window.search.download_button.invoke()
        await eventually(lambda: download_states(window) == ['complete'])
        (row,) = window.downloads.files.get_children()
        values = window.downloads.files.set(row)
        assert (values['progress'], values['size'], values['speed']) == ('100%', '0.1 MB', '')

        await world.clock.advance(31)
        await eventually(lambda: window.status['text'] == '1 files found')

    assert (world.root / 'downloads' / '01 - Track.flac').read_bytes() == TRACK


@needs_screen
async def test_gui_downloads_with_a_double_click(world: World):
    await world.start_friend()

    async with opened_window(world) as window:
        window.search.query.insert(0, 'artist track')
        window.search.search_button.invoke()
        await eventually(lambda: bool(window.search.files.get_children()))
        (row,) = window.search.files.get_children()
        await eventually(lambda: bool(window.search.files.bbox(row)))
        x, y, _, height = window.search.files.bbox(row)

        def double_click(y: int) -> None:
            for _ in range(2):
                window.search.files.event_generate('<ButtonPress-1>', x=x + 5, y=y)
                window.search.files.event_generate('<ButtonRelease-1>', x=x + 5, y=y)

        window.search.files.selection_set(row)
        double_click(y - height // 2)
        assert not window.search.client.transfers.list()

        window.search.files.selection_set(())
        double_click(y + height // 2)
        await eventually(lambda: download_states(window) == ['complete'])


@needs_screen
async def test_gui_starts_over_with_another_search(world: World):
    await world.start_friend()

    async with opened_window(world) as window:
        window.search.query.insert(0, 'artist track')
        window.search.search_button.invoke()
        await eventually(lambda: bool(window.search.files.get_children()))
        window.search.files.selection_set(window.search.files.get_children())
        window.search.download_button.invoke()
        await eventually(lambda: download_states(window) == ['complete'])

        window.search.query.delete(0, 'end')
        window.search.query.insert(0, 'something else')
        window.search.search_button.invoke()
        assert not window.search.files.get_children()
        assert download_states(window) == ['complete']
        await eventually(lambda: [search.query for search in window.search.client.search.active] == ['something else'])


@needs_screen
async def test_gui_shows_what_went_wrong(world: World):
    async with opened_window(world) as window:
        window.search.search_button.invoke()
        await eventually(lambda: not window.background.tasks)

        assert not window.status['text'].startswith(('Logged in', 'Searching'))


@pytest.mark.parametrize('path', sorted(EXAMPLES.glob('*.py')), ids=lambda path: path.name)
async def test_the_command_explains_itself(path: Path):
    if path.name == 'gui.py' and not HAS_TKINTER:
        pytest.skip("tkinter is not installed")

    process = await asyncio.create_subprocess_exec(
        sys.executable, path, '--help', stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT
    )
    output, _ = await process.communicate()

    assert process.returncode == 0, output.decode()
    assert output.startswith(b'usage: ')
