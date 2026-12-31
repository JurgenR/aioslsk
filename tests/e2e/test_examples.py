"""The programs in ``examples`` do what they say, against the mock server"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path
import sys
from typing import Any

import pytest

from aioslsk import TransferState
from aioslsk.events import RoomMessageReceived
from tests.docs_examples import ROOT
from tests.e2e.examples_world import TRACK, World, world
from tests.waiting import eventually

EXAMPLES: Path = ROOT / 'examples'
DEADLINE = 30
REMOTE_PATH = 'Music\\Artist\\01 - Track.flac'
SAVE_INPUT = 'import pathlib, sys; pathlib.Path(sys.argv[1]).write_bytes(sys.stdin.buffer.read())'
"""A player that writes what it gets to a file"""


def load(world: World, name: str) -> dict[str, Any]:
    """The names in a program, of which the output goes to ``world.words``"""
    path = EXAMPLES / name
    names = {'__name__': 'example', 'print': lambda *values: world.printed.append(values)}
    exec(compile(path.read_text(encoding='utf-8'), path, 'exec'), names)
    return names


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


async def test_chat_bot_answers_private_messages(world: World):
    friend = await world.start_friend()
    main = load(world, 'chat_bot.py')['main']

    async with running(main, None):
        await eventually(lambda: 'the client is ready' in world.words)
        for command in ('hello', '!help', '!dice', '!stats'):
            await friend.chat.send('my_user', command)

        await eventually(lambda: len(world.heard) == 3)

    assert world.heard[0] == 'I know !dice and !stats'
    assert world.heard[1].startswith('my_friend rolled ')
    assert world.heard[2] == 'my_friend shares 1 files'


async def test_chat_bot_answers_in_a_room(world: World):
    friend = await world.start_friend()
    said = []
    friend.events.on(RoomMessageReceived, lambda event: said.append((event.user, event.text)))
    main = load(world, 'chat_bot.py')['main']

    async with running(main, 'my room'):
        await eventually(lambda: 'the client is ready' in world.words)
        await friend.rooms.join('my room')
        await eventually(lambda: 'my_user' in friend.rooms.get('my room').members)
        await friend.rooms.send_message('my room', '!help')
        await eventually(lambda: len(said) == 2)

    assert said == [('my_friend', '!help'), ('my_user', 'I know !dice and !stats')]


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


@pytest.mark.parametrize('path', sorted(EXAMPLES.glob('*.py')), ids=lambda path: path.name)
async def test_the_command_explains_itself(path: Path):
    process = await asyncio.create_subprocess_exec(
        sys.executable, path, '--help', stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT
    )
    output, _ = await process.communicate()

    assert process.returncode == 0, output.decode()
    assert output.startswith(b'usage: ')
