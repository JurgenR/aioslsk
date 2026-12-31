"""Play a file while it is downloaded

Any player that reads from its standard input will do, such as mpv:

    python examples/play.py some_user "Music\\Artist\\01 - Track.flac" mpv -

The example ``search_and_download.py`` prints the user and the path of a file.
The account is read from the environment variables ``SOULSEEK_USERNAME`` and
``SOULSEEK_PASSWORD``
"""

import argparse
import asyncio
from asyncio.subprocess import PIPE
from contextlib import suppress
import os
import tempfile

from aioslsk import Client, Config, Credentials, Transfer
from aioslsk.config import DownloadConfig, TransferConfig


async def play(transfer: Transfer, command: list[str]) -> None:
    player = await asyncio.create_subprocess_exec(*command, stdin=PIPE)
    assert player.stdin is not None
    try:
        async with transfer.open_reader() as reader:
            # Waits for bytes that are not received yet, empty is the end
            while chunk := await reader.read():
                player.stdin.write(chunk)
                await player.stdin.drain()

    except (BrokenPipeError, ConnectionResetError):
        print("the player was closed")

    finally:
        player.stdin.close()
        await player.wait()


async def main(username: str, remote_path: str, command: list[str]) -> None:
    # The file is only kept while it plays
    with tempfile.TemporaryDirectory() as directory:
        config = Config(
            Credentials(os.environ['SOULSEEK_USERNAME'], os.environ['SOULSEEK_PASSWORD']),
            transfers=TransferConfig(DownloadConfig(directory=directory)),
        )
        async with Client(config) as client:
            await play(await client.transfers.download(username, remote_path), command)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description="Play a file while it is downloaded")
    parser.add_argument('username', help="the user who has the file")
    parser.add_argument('path', help="the path of the file, as the user shares it")
    parser.add_argument('player', nargs=argparse.REMAINDER, help="the command of the player, such as: mpv -")
    args = parser.parse_args()
    if not args.player:
        parser.error("there is no player")

    with suppress(KeyboardInterrupt):
        asyncio.run(main(args.username, args.path, args.player))
