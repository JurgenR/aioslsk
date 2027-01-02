"""A window to search and download with

    python examples/gui.py --directory ~/Downloads

It uses tkinter, which comes with Python. On some Linux systems that is a
package of its own, such as ``python3-tk``

The account is read from the environment variables ``SOULSEEK_USERNAME`` and
``SOULSEEK_PASSWORD``
"""

import argparse
import asyncio
from collections.abc import Coroutine
from contextlib import suppress
import os
from pathlib import Path
import tkinter as tk
from tkinter import ttk

from aioslsk import Client, Config, Credentials, SearchResult, TransferId, TransferSnapshot, TransferState
from aioslsk.config import DownloadConfig, TransferConfig
from aioslsk.errors import AioSlskError
from aioslsk.events import TransfersProgressed, TransferStateChanged

SEARCH_COLUMNS = {'user': 120, 'file': 560, 'size': 80}
DOWNLOAD_COLUMNS = {'user': 120, 'file': 320, 'status': 100, 'progress': 70, 'size': 80, 'speed': 90}
"""The names of the columns with their width"""
SEARCH_TIME = 30
"""Seconds to wait for answers"""
UPDATE_INTERVAL = 0.02
"""Seconds between two updates of the window"""


def create_table(parent: tk.Misc, columns: dict[str, int]) -> ttk.Treeview:
    table = ttk.Treeview(parent, columns=tuple(columns), show='headings')
    for name, width in columns.items():
        table.heading(name, text=name.capitalize())
        table.column(name, width=width)

    return table


def format_size(size: float) -> str:
    return f"{size / 1024**2:.1f} MB"


class Background:
    """Does what takes time, because a button cannot wait for it"""

    def __init__(self, status: ttk.Label) -> None:
        self.status = status
        self.tasks: set[asyncio.Task[None]] = set()

    def start(self, work: Coroutine[None, None, None]) -> asyncio.Task[None]:
        task = asyncio.create_task(self.show_error(work))
        # Asyncio does not keep a task alive by itself
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)
        return task

    async def show_error(self, work: Coroutine[None, None, None]) -> None:
        try:
            await work

        except (AioSlskError, ValueError) as exc:
            self.status['text'] = str(exc)

    def stop(self) -> None:
        for task in self.tasks:
            task.cancel()


class DownloadSection:
    """The files that are downloaded, with how far they are"""

    def __init__(self, parent: tk.Misc, client: Client, background: Background) -> None:
        self.frame = ttk.LabelFrame(parent, text="Downloads")
        self.client = client
        self.background = background
        self.rows: dict[TransferId, str] = {}
        """The row of every download"""

        self.frame.columnconfigure(0, weight=1)
        self.frame.rowconfigure(0, weight=1)
        self.files = create_table(self.frame, DOWNLOAD_COLUMNS)
        self.files.grid(row=0, column=0, sticky='nsew')

    def download(self, username: str, remote_path: str) -> None:
        self.background.start(self.queue(username, remote_path))

    async def queue(self, username: str, remote_path: str) -> None:
        transfer = await self.client.transfers.download(username, remote_path)
        self.show(transfer.snapshot())

    def on_state(self, event: TransferStateChanged) -> None:
        self.show(event.snapshot)

    def on_progress(self, event: TransfersProgressed) -> None:
        for snapshot in event.updates:
            self.show(snapshot)

    def show(self, snapshot: TransferSnapshot) -> None:
        if snapshot.id not in self.rows:
            self.rows[snapshot.id] = self.files.insert('', 'end')

        progress = size = speed = ''
        # The size is not known until the other user tells it
        if snapshot.size is not None:
            size = format_size(snapshot.size)
            if snapshot.size > 0:
                progress = f"{snapshot.bytes_transferred / snapshot.size:.0%}"

        if snapshot.state is TransferState.TRANSFERRING:
            speed = f"{format_size(snapshot.speed)}/s"

        values = (snapshot.username, snapshot.remote_path, snapshot.state.value, progress, size, speed)
        self.files.item(self.rows[snapshot.id], values=values)


class SearchSection:
    """A search box with the files that were found below it"""

    def __init__(self, parent: tk.Misc, client: Client, background: Background, downloads: DownloadSection) -> None:
        self.frame = ttk.LabelFrame(parent, text="Search")
        self.client = client
        self.background = background
        self.downloads = downloads
        self.task: asyncio.Task[None] | None = None
        self.found: dict[str, tuple[str, str]] = {}
        """The user and path of the file in every row"""

        self.frame.columnconfigure(0, weight=1)
        self.frame.rowconfigure(1, weight=1)
        self.query = ttk.Entry(self.frame)
        self.query.grid(row=0, column=0, sticky='ew')
        self.query.bind('<Return>', lambda event: self.search())
        self.search_button = ttk.Button(self.frame, text="Search", command=self.search)
        self.search_button.grid(row=0, column=1)
        self.files = create_table(self.frame, SEARCH_COLUMNS)
        self.files.grid(row=1, column=0, columnspan=2, sticky='nsew')
        self.files.bind('<Double-1>', self.on_double_click)
        self.download_button = ttk.Button(self.frame, text="Download", command=self.download)
        self.download_button.grid(row=2, column=1)

    def search(self) -> None:
        self.stop()
        self.files.delete(*self.files.get_children())
        self.found.clear()
        self.task = self.background.start(self.show_results(self.query.get()))

    def stop(self) -> None:
        if self.task is not None:
            self.task.cancel()

        # A cancelled task refers to this section. Without this the garbage
        # collector has to free the window, maybe in another thread, and
        # tkinter cannot handle that
        self.task = None

    async def show_results(self, query: str) -> None:
        async with await self.client.search.start(query, timeout=SEARCH_TIME) as search:
            self.background.status['text'] = "Searching"
            async for result in search:
                self.add(result)

        self.background.status['text'] = f"{len(self.found)} files found"

    def add(self, result: SearchResult) -> None:
        for file in result.files:
            values = (result.username, file.remote_path, format_size(file.size))
            row = self.files.insert('', 'end', values=values)
            self.found[row] = (result.username, file.remote_path)

    def on_double_click(self, event: tk.Event) -> None:
        # The names of the columns can be clicked too, they are not a row
        if self.files.identify_row(event.y):
            self.download()

    def download(self) -> None:
        for row in self.files.selection():
            self.downloads.download(*self.found[row])


class Window:
    """The sections below each other, with a line that tells what happens"""

    def __init__(self, client: Client) -> None:
        self.is_open = True
        self.root = tk.Tk()
        self.root.title("aioslsk")
        self.root.protocol('WM_DELETE_WINDOW', self.close)
        self.root.columnconfigure(0, weight=1)
        self.root.rowconfigure((0, 1), weight=1)

        self.status = ttk.Label(self.root, text=f"Logged in as {client.session.username}")
        self.background = Background(self.status)
        self.downloads = DownloadSection(self.root, client, self.background)
        self.search = SearchSection(self.root, client, self.background, self.downloads)
        self.search.frame.grid(row=0, column=0, sticky='nsew')
        self.downloads.frame.grid(row=1, column=0, sticky='nsew')
        self.status.grid(row=2, column=0, sticky='w')

    async def run(self) -> None:
        """Keep the window working until it is closed

        Asyncio and tkinter both want to run the program. Here asyncio does,
        and it gives tkinter a turn many times per second
        """
        try:
            while self.is_open:
                self.root.update()
                await asyncio.sleep(UPDATE_INTERVAL)

        finally:
            self.search.stop()
            self.background.stop()
            self.root.destroy()

    def close(self) -> None:
        self.is_open = False


async def main(directory: Path) -> None:
    config = Config(
        Credentials(os.environ['SOULSEEK_USERNAME'], os.environ['SOULSEEK_PASSWORD']),
        transfers=TransferConfig(DownloadConfig(directory=directory)),
    )
    async with Client(config) as client:
        window = Window(client)
        with (
            client.events.on(TransferStateChanged, window.downloads.on_state),
            client.events.on(TransfersProgressed, window.downloads.on_progress),
        ):
            await window.run()


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description="A window to search and download with")
    parser.add_argument('--directory', type=Path, default=Path('downloads'), help="where the files go")
    args = parser.parse_args()
    with suppress(KeyboardInterrupt):
        asyncio.run(main(args.directory))
