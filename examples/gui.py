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

from aioslsk import Client, Config, Credentials, SearchResult, TransferSnapshot, TransferState
from aioslsk.config import DownloadConfig, TransferConfig
from aioslsk.errors import AioSlskError
from aioslsk.events import TransfersProgressed, TransferStateChanged

COLUMNS = {'user': 120, 'file': 480, 'size': 80, 'download': 100}
"""The width of every column"""
SEARCH_TIME = 30
"""Seconds to wait for answers"""
UPDATE_INTERVAL = 0.02
"""Seconds between two updates of the window"""


class Window:
    """A search box with the files that were found below it"""

    def __init__(self, client: Client) -> None:
        self.client = client
        self.is_open = True
        self.tasks: set[asyncio.Task[None]] = set()
        self.search_task: asyncio.Task[None] | None = None
        self.rows: dict[tuple[str, str], str] = {}
        """The row of a file, by its user and path"""

        self.root = tk.Tk()
        self.root.title("aioslsk")
        self.root.protocol('WM_DELETE_WINDOW', self.close)
        self.root.columnconfigure(0, weight=1)
        self.root.rowconfigure(1, weight=1)

        self.query = ttk.Entry(self.root)
        self.query.grid(row=0, column=0, sticky='ew')
        self.query.bind('<Return>', lambda event: self.search())
        self.search_button = ttk.Button(self.root, text="Search", command=self.search)
        self.search_button.grid(row=0, column=1)

        self.files = ttk.Treeview(self.root, columns=tuple(COLUMNS), show='headings')
        self.files.grid(row=1, column=0, columnspan=2, sticky='nsew')
        self.files.bind('<Double-1>', self.on_double_click)
        for name, width in COLUMNS.items():
            self.files.heading(name, text=name.capitalize())
            self.files.column(name, width=width)

        self.status = ttk.Label(self.root, text=f"Logged in as {client.session.username}")
        self.status.grid(row=2, column=0, sticky='w')
        self.download_button = ttk.Button(self.root, text="Download", command=self.download)
        self.download_button.grid(row=2, column=1)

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
            for task in self.tasks:
                task.cancel()

            # A cancelled task refers to the window. Without this the garbage
            # collector has to free the window, maybe in another thread, and
            # tkinter cannot handle that
            self.search_task = None
            self.root.destroy()

    def close(self) -> None:
        self.is_open = False

    def start(self, work: Coroutine[None, None, None]) -> asyncio.Task[None]:
        """Do something that takes time, a button cannot wait for it"""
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

    # What the buttons do

    def search(self) -> None:
        if self.search_task is not None:
            self.search_task.cancel()

        self.files.delete(*self.files.get_children())
        self.rows.clear()
        self.search_task = self.start(self.show_results(self.query.get()))

    async def show_results(self, query: str) -> None:
        async with await self.client.search.start(query, timeout=SEARCH_TIME) as search:
            self.status['text'] = "Searching"
            async for result in search:
                self.add(result)

        self.status['text'] = f"{len(self.rows)} files found"

    def add(self, result: SearchResult) -> None:
        for file in result.files:
            values = (result.username, file.remote_path, f"{file.size / 1024**2:.1f} MB", '')
            self.rows[result.username, file.remote_path] = self.files.insert('', 'end', values=values)

    def on_double_click(self, event: tk.Event) -> None:
        # The names of the columns can be clicked too, they are not a row
        if self.files.identify_row(event.y):
            self.download()

    def download(self) -> None:
        selected = self.files.selection()
        for (username, remote_path), row in self.rows.items():
            if row in selected:
                self.start(self.queue(username, remote_path))

    async def queue(self, username: str, remote_path: str) -> None:
        transfer = await self.client.transfers.download(username, remote_path)
        self.show(transfer.snapshot())

    # What the client tells

    def on_state(self, event: TransferStateChanged) -> None:
        self.show(event.snapshot)

    def on_progress(self, event: TransfersProgressed) -> None:
        for snapshot in event.updates:
            self.show(snapshot)

    def show(self, snapshot: TransferSnapshot) -> None:
        text = str(snapshot.state)
        if snapshot.state is TransferState.TRANSFERRING and snapshot.size is not None and snapshot.size > 0:
            text = f"{snapshot.bytes_transferred / snapshot.size:.0%}"

        row = self.rows.get((snapshot.username, snapshot.remote_path))
        if row is not None:
            self.files.set(row, 'download', text)


async def main(directory: Path) -> None:
    config = Config(
        Credentials(os.environ['SOULSEEK_USERNAME'], os.environ['SOULSEEK_PASSWORD']),
        transfers=TransferConfig(DownloadConfig(directory=directory)),
    )
    async with Client(config) as client:
        window = Window(client)
        with (
            client.events.on(TransferStateChanged, window.on_state),
            client.events.on(TransfersProgressed, window.on_progress),
        ):
            await window.run()


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description="A window to search and download with")
    parser.add_argument('--directory', type=Path, default=Path('downloads'), help="where the files go")
    args = parser.parse_args()
    with suppress(KeyboardInterrupt):
        asyncio.run(main(args.directory))
