"""Share a directory and show what others do with it

    python examples/share_directory.py ~/Music --data-dir ~/.my-sharing

The account is read from the environment variables ``SOULSEEK_USERNAME`` and
``SOULSEEK_PASSWORD``. The files are shared until it is stopped with Ctrl+C
"""

import argparse
import asyncio
from contextlib import suppress
import os
from pathlib import Path

from aioslsk import Client, Config, Credentials, TransferDirection
from aioslsk.config import SharedDirectoryConfig, SharesConfig
from aioslsk.events import ClientStateChanged, ScanFinished, SearchRequestReceived, TransferStateChanged


async def main(directory: Path, data_dir: Path) -> None:
    config = Config(
        Credentials(os.environ['SOULSEEK_USERNAME'], os.environ['SOULSEEK_PASSWORD']),
        # Keeps what is known of the files, the next scan only reads what changed
        data_dir=data_dir,
        shares=SharesConfig(directories=(SharedDirectoryConfig(directory),)),
    )
    client = Client(config)
    kinds = (ClientStateChanged, ScanFinished, SearchRequestReceived, TransferStateChanged)

    # The directory is scanned at the start, so listen before that
    async with client.events.stream(*kinds) as events, client:
        async for event in events:
            match event:
                case ClientStateChanged():
                    print("the client is", event.current.value)

                case ScanFinished():
                    stats = client.shares.stats()
                    print(f"sharing {stats.files} files in {stats.folders} folders")

                case SearchRequestReceived():
                    print(f"{event.username} found {event.result_count} files with {event.query!r}")

                case TransferStateChanged(snapshot=upload) if upload.direction is TransferDirection.UPLOAD:
                    print(f"{upload.state} : {upload.remote_path} to {upload.username}")

                case _:
                    pass


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description="Share a directory and show what others do with it")
    parser.add_argument('directory', type=Path, help="the directory to share")
    parser.add_argument('--data-dir', type=Path, default=Path('aioslsk-data'), help="where the client keeps its data")
    args = parser.parse_args()
    with suppress(KeyboardInterrupt):
        asyncio.run(main(args.directory, args.data_dir))
