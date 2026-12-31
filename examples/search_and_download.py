"""Search for a file and download it from the user who can probably send it first

    python examples/search_and_download.py "artist track" --directory ~/Downloads

The account is read from the environment variables ``SOULSEEK_USERNAME`` and
``SOULSEEK_PASSWORD``
"""

import argparse
import asyncio
from contextlib import suppress
import os
from pathlib import Path

from aioslsk import Client, Config, Credentials
from aioslsk.config import DownloadConfig, TransferConfig
from aioslsk.events import TransfersProgressed, TransferStateChanged

SEARCH_TIME = 10
"""Seconds to wait for answers. Most users answer within a few seconds"""


def on_state(event: TransferStateChanged) -> None:
    print("the download is", event.snapshot.state)


def on_progress(event: TransfersProgressed) -> None:
    for snapshot in event.updates:
        if snapshot.size is not None:
            print(f"{snapshot.bytes_transferred / snapshot.size:.0%} at {snapshot.speed / 1024:.0f} KiB/s")


async def main(query: str, directory: Path) -> None:
    config = Config(
        Credentials(os.environ['SOULSEEK_USERNAME'], os.environ['SOULSEEK_PASSWORD']),
        transfers=TransferConfig(DownloadConfig(directory=directory)),
    )
    async with Client(config) as client:
        async with await client.search.start(query, timeout=SEARCH_TIME) as search:
            # A user who only has locked files for us is also a result
            results = [result for result in await search.collect() if result.files]

        if not results:
            print("nobody has it")
            return

        best = max(results, key=lambda result: (result.has_free_slots, result.average_speed))
        file = best.files[0]
        print(f"{len(results)} users have it, downloading from {best.username} : {file.remote_path}")

        client.events.on(TransferStateChanged, on_state)
        client.events.on(TransfersProgressed, on_progress)
        transfer = await client.transfers.download(best.username, file.remote_path)

        # A user can have a long queue, this waits for as long as it takes
        snapshot = await transfer.wait(raise_on_failure=True)
        print("saved as", snapshot.local_path)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description="Search for a file and download it")
    parser.add_argument('query', help="words that are in the path of the file")
    parser.add_argument('--directory', type=Path, default=Path('downloads'), help="where the file goes")
    args = parser.parse_args()
    with suppress(KeyboardInterrupt):
        asyncio.run(main(args.query, args.directory))
