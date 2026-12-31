"""Measure how a whole client holds up when everything happens at once

A client that shares many made up files runs in a process of its own. Another
process is the server and all other users, over real connections on this
computer. Every combination of these is measured for some seconds:

* searches that come in: none, 10 or 50 a second
* uploads that are being sent: none or 50
* a scan that stores new files the whole time, or not

Meanwhile the client downloads small files one after another, and one more
measurement makes the list of all shares while everything is busy

    uv run python tools/performance_matrix.py --files 100000 --directory ~/.cache
    uv run python tools/performance_matrix.py --files 1400000 --only 50,50,scan

The numbers are of the computer that it runs on, so only compare those of the
same computer, with nothing else running. The files that are uploaded are made
of nothing, so reading them from a disk is not in the numbers, and neither is
reading the attributes of audio files. Use a directory on the disk to measure,
``/tmp`` is often in memory
"""

from __future__ import annotations

import argparse
import asyncio
from collections import Counter
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, replace
from itertools import count, product
import json
import logging
import os
from pathlib import Path
import platform
import random
import shutil
import sqlite3
import statistics
import sys
import tempfile
import time
from typing import Any

sys.path[:0] = [str(Path(__file__).parent), str(Path(__file__).parent.parent)]

from performance import BEAT, CHUNK, Names  # ruff: ignore[module-import-not-at-top-of-file]

from aioslsk import Client, Config, Credentials, TransferDirection, TransferState  # ruff: ignore[module-import-not-at-top-of-file]
from aioslsk.config import (  # ruff: ignore[module-import-not-at-top-of-file]
    DownloadConfig,
    LimitsConfig,
    NetworkConfig,
    SharedDirectoryConfig,
    SharesConfig,
    TransferConfig,
)
from aioslsk.events import ScanProgressed  # ruff: ignore[module-import-not-at-top-of-file]
from aioslsk.protocol import messages as m  # ruff: ignore[module-import-not-at-top-of-file]
from aioslsk._transport.connection import FileConnection  # ruff: ignore[module-import-not-at-top-of-file]
from tests.e2e.mock.server import MockServer  # ruff: ignore[module-import-not-at-top-of-file]

LOCALHOST = '127.0.0.1'
SHARER = 'sharer'
GIVER = 'giver'
SEARCHES = (0, 10, 50)
UPLOADS = (0, 50)
SCANNED_FILES = 100_000
"""More than a scan stores while it is measured"""
SMALL_FILES = 400
SMALL_SIZE = 64 * 1024
BIG_SIZE = 1 << 32
"""More than one upload sends while it is measured, and it has to fit on the disk"""
START_TIMEOUT = 120.0
SAMPLE = 0.02
"""Seconds between two looks at the queues"""

Report = dict[str, Any]


@dataclass(frozen=True, slots=True)
class Load:
    searches: int
    uploads: int
    scan: bool
    browse: bool = False

    def __str__(self) -> str:
        parts = [f'{self.searches} searches/s', f'{self.uploads} uploads', 'scan' if self.scan else 'no scan']
        return ', '.join([*parts, 'list'] if self.browse else parts)


def config_of(name: str, port: int, root: Path, **shares: Any) -> Config:
    return Config(
        Credentials(name, 'secret'),
        NetworkConfig(server_host=LOCALHOST, server_port=port, listening_port=0, obfuscated_port=0, upnp=False),
        data_dir=root / f'data-{name}',
        shares=SharesConfig(scan_on_start=False, follow_symlinks=False, **shares),
        transfers=TransferConfig(download=DownloadConfig(directory=root / f'downloads-{name}', min_free_space=0)),
    )


def percentile(values: list[float], part: float) -> float:
    return sorted(values)[min(int(len(values) * part), len(values) - 1)] if values else 0.0


# The client that is measured


def sharer_config(root: Path, port: int, rate: int) -> Config:
    # These are not there, which is as with a disk that is not connected: what
    # is known of them stays shared
    directories = [SharedDirectoryConfig(root / 'Large'), SharedDirectoryConfig(root / 'Tenth')]
    directories.append(SharedDirectoryConfig(root / 'Real'))
    config = config_of(SHARER, port, root, directories=tuple(directories))
    return replace(
        config,
        network=replace(config.network, limits=LimitsConfig(upload_kbps=rate)),
        transfers=replace(config.transfers, upload_slots=max(UPLOADS)),
    )


class Sharer:
    def __init__(self, client: Client) -> None:
        self.client = client
        self.run = client._run  # type: ignore[attr-defined]
        self.started: dict[tuple[str, int], float] = {}
        self.answers: list[float] = []
        self.late: list[float] = []
        self.search_queue = 0
        self.writer_queue = 0
        self.wal = 0
        self.small: list[float] = []
        self.scanned = 0
        self._watch_searches()

    async def fill(self, files: int) -> None:
        """Store made up files as if a scan had found them"""
        catalog = self.run.shares.catalog
        names = Names(1)
        targets = catalog.plan.targets
        for name, wanted in (('Large', files * 9 // 10), ('Tenth', files // 10)):
            path = next(root.path for root in catalog.plan.roots if root.path.name == name)
            share_id = catalog.plan.ids[path]
            generation = await catalog._index.next_generation(share_id)
            done = 0
            while done < wanted:
                chunk: list[Any] = []
                while len(chunk) < CHUNK and done + len(chunk) < wanted:
                    chunk += names.directory()

                assert await catalog._index.store_files(share_id, generation, chunk) is not None
                done += len(chunk)

            if not await catalog._index.set_scanned(share_id, generation, time.time(), targets[share_id].fingerprint):
                raise RuntimeError(f"share {share_id} changed while loading test data")

        await catalog.refresh_counts()

    def _watch_searches(self) -> None:
        responder = self.run.search_responder
        handle, counted = responder.handle, responder._count

        def handled(search: Any) -> None:
            self.started[search.username, search.ticket] = time.perf_counter()
            handle(search)

        def count_one(search: Any, outcome: Any) -> None:
            counted(search, outcome)
            before = self.started.pop((search.username, search.ticket), None)
            if before is not None and 'dropped' not in outcome.value:
                self.answers.append((time.perf_counter() - before) * 1000)

        responder.handle, responder._count = handled, count_one

    async def measure(self, load: Load, seconds: float, root: Path) -> Report:
        self.answers.clear()
        self.run.search_responder.counts.clear()
        before = self._sent()
        began = time.perf_counter()
        jobs = [self._beat(), self._sample(root), self._download_small()]
        if load.scan:
            jobs.append(self._scan(root))

        tasks = [asyncio.ensure_future(job) for job in jobs]
        report: Report = {}
        if load.browse:
            reply = await self.run.shares.queries.shares_reply(GIVER)
            report['list, s'] = time.perf_counter() - began
            report['list, MB'] = len(reply.data) / 1e6
            report['list kept, MB'] = self.run.shares.queries.replies.size / 1e6

        await asyncio.sleep(max(0.0, seconds - (time.perf_counter() - began)))
        taken, sent = time.perf_counter() - began, self._sent() - before
        failed = [task.exception() for task in tasks if task.done()]
        for task in tasks:
            task.cancel()

        await asyncio.gather(*tasks, return_exceptions=True)
        if failed:
            raise RuntimeError(f"a part of the measurement stopped : {failed}")

        outcomes: Counter[str] = Counter()
        for (_, outcome), number in self.run.search_responder.counts.items():
            outcomes[outcome.name] += number

        return report | {
            'loop late, p99 ms': percentile(self.late, 0.99),
            'loop late, max ms': max(self.late),
            'search, median ms': statistics.median(self.answers) if self.answers else 0.0,
            'search, p99 ms': percentile(self.answers, 0.99),
            'searches': outcomes.total(),
            'searches dropped': outcomes['FULL'] + outcomes['EXPIRED'],
            'searches failed': outcomes['FAILED'] + outcomes['NOT_SENT'],
            'searches waiting, max': self.search_queue,
            'uploaded, MB/s': sent / taken / 1e6,
            'small download, median ms': statistics.median(self.small) if self.small else 0.0,
            'small download, max ms': max(self.small, default=0.0),
            'small downloads': len(self.small),
            'scanned, files/s': self.scanned / taken,
            'jobs of the writer waiting, max': self.writer_queue,
            'WAL, max MB': self.wal / 1e6,
            'database, MB': self.run.database.path.stat().st_size / 1e6,
        }

    def _sent(self) -> int:
        """The uploads of a measurement do not end in it, so none is missed"""
        records = self.run.transfers.runtime.attempts.transfers()
        return sum(
            record.activity.bytes_transferred for record in records if record.direction is TransferDirection.UPLOAD
        )

    async def _beat(self) -> None:
        while True:
            before = time.perf_counter()
            await asyncio.sleep(BEAT)
            self.late.append((time.perf_counter() - before - BEAT) * 1000)

    async def _sample(self, root: Path) -> None:
        database = self.run.database
        wal = database.path.with_name(database.path.name + '-wal')
        while True:
            self.search_queue = max(self.search_queue, len(self.run.search_responder._queue))
            self.writer_queue = max(self.writer_queue, database._writer.queued)
            with suppress(FileNotFoundError):
                self.wal = max(self.wal, wal.stat().st_size)

            await asyncio.sleep(SAMPLE)

    async def _download_small(self) -> None:
        for number in range(SMALL_FILES):
            before = time.perf_counter()
            transfer = await self.client.transfers.download(GIVER, f'Small\\{number}.mp3')
            snapshot = await transfer.wait()
            if snapshot.state is not TransferState.COMPLETE:
                raise RuntimeError(f"a small download ended as {snapshot.state} : {snapshot.failure}")

            self.small.append((time.perf_counter() - before) * 1000)

        await asyncio.Event().wait()

    async def _scan(self, root: Path) -> None:
        self.client.events.on(ScanProgressed, self._scan_progressed)
        added = await self.client.shares.add_directory(root / 'Scanned', scan=False)
        await self.client.shares.scan([added.id])
        raise RuntimeError("the scan was done before the end of the measurement")

    def _scan_progressed(self, event: ScanProgressed) -> None:
        self.scanned = event.files_seen


async def be_sharer(arguments: Report) -> None:
    def tell(what: str, **values: Any) -> None:
        print(json.dumps({'is': what, **values}), flush=True)

    root = Path(arguments['root'])
    before = time.perf_counter()
    client = Client(sharer_config(root, arguments['port'], arguments['rate']), attribute_extractor=lambda path: None)
    await client.start()
    started = time.perf_counter() - before
    sharer = Sharer(client)
    if arguments['fill'] is not None:
        before = time.perf_counter()
        await sharer.fill(arguments['fill'])
        await client.shares.scan([share.id for share in client.shares.directories if share.path.name == 'Real'])
        tell('filled', seconds=time.perf_counter() - before)

    else:
        catalog = sharer.run.shares.catalog
        while len(catalog.view_for(GIVER).open) < len(catalog.plan.roots):  # ruff: ignore[async-busy-wait]
            await asyncio.sleep(0.01)

        tell('ready', files=client.shares.stats().files, starting=started, visible=time.perf_counter() - before)
        await asyncio.to_thread(sys.stdin.readline)
        report = await sharer.measure(Load(**arguments['load']), arguments['seconds'], root)
        tell('measured', report=report)
        await asyncio.to_thread(sys.stdin.readline)
        await client.transfers.clear(tuple(TransferState))

    before = time.perf_counter()
    await client.stop()
    tell('stopped', stopping=time.perf_counter() - before, peak=peak_memory())


def peak_memory() -> float:
    """MB, 0 when the system does not tell"""
    if sys.platform == 'win32':
        return 0.0

    status = Path('/proc/self/status')
    if status.exists():
        # The other way also counts the process that started this one
        lines = status.read_text().splitlines()
        return next(int(line.split()[1]) * 1024 / 1e6 for line in lines if line.startswith('VmHWM'))

    import resource

    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return peak / 1e6 if sys.platform == 'darwin' else peak * 1024 / 1e6


# Everybody else


async def throw_away(self: FileConnection, sink: Any, nbytes: int, on_progress: Callable[[int], None]) -> None:
    """Take a file without keeping it, so the other users do not need the disk"""
    while nbytes > 0:
        data = await self._read_some(min(nbytes, 1 << 18))
        nbytes -= len(data)


class Others:
    """The server and the other users"""

    def __init__(self, server: MockServer, port: int, users: list[Client], seed: int) -> None:
        self.server = server
        self.port = port
        self.users = users
        self.names = Names(seed)
        self.tickets = count(1)
        self.random = random.Random(seed)
        for user in users:
            # An answer to a search that they did not do is of no use
            router = user._run.router  # type: ignore[attr-defined]
            router._handlers.pop(m.PeerSearchReply.Request, None)
            router.register(m.PeerSearchReply.Request, lambda message, connection: None, owner='nobody')

    def query(self) -> str:
        """Mostly what people search for, and sometimes what is hard to find"""
        kind = self.random.random()
        if kind < 0.5:
            return f'{self.names.word()} {self.names.word()}'

        if kind < 0.8:
            return f'{self.names.searched()} mp3'

        if kind < 0.9:
            return f'mp3 q{self.random.randrange(99)}'

        return 'mp3' if kind < 0.95 else f'*{self.random.choice("aeiou")}'

    async def search(self, rate: int) -> None:
        """Send searches at a steady pace, also when some come late"""
        peer = self.server.find_peer_by_name(SHARER)
        assert peer is not None
        began = time.perf_counter()
        for number in count(1):
            username = f'user{number % len(self.users)}'
            await peer.send_message(m.FileSearch.Response(username, next(self.tickets), self.query()))
            await asyncio.sleep(max(0.0, began + number / rate - time.perf_counter()))

    @asynccontextmanager
    async def downloading(self, number: int) -> AsyncIterator[None]:
        transfers = [await user.transfers.download(SHARER, 'Real\\big') for user in self.users[:number]]
        try:
            async with asyncio.timeout(START_TIMEOUT):
                while waiting := [t.snapshot() for t in transfers if t.state is not TransferState.TRANSFERRING]:
                    failed = [snapshot for snapshot in waiting if snapshot.state is TransferState.FAILED]
                    if failed:
                        raise RuntimeError(f"a download of an upload to measure failed : {failed[0].failure}")

                    await asyncio.sleep(0.02)

            yield

        finally:
            for transfer in transfers:
                await transfer.remove()


@asynccontextmanager
async def others(root: Path, seed: int) -> AsyncIterator[Others]:
    FileConnection.receive_into = throw_away  # type: ignore[method-assign]
    port = free_port()
    server = MockServer(hostname=LOCALHOST, ports={port})
    await server.connect(start_serving=True)
    small = root / 'Small'
    small.mkdir()
    for number in range(SMALL_FILES):
        (small / f'{number}.mp3').write_bytes(bytes(SMALL_SIZE))

    clients: list[Client] = []
    try:
        for number in range(max(UPLOADS)):
            clients.append(Client(config_of(f'user{number}', port, root)))

        giver_config = config_of(GIVER, port, root, directories=(SharedDirectoryConfig(small),))
        clients.append(Client(giver_config, attribute_extractor=lambda path: None))
        for client in clients:
            await client.start()

        await clients[-1].shares.scan()
        yield Others(server, port, clients[:-1], seed)

    finally:
        for client in clients:
            await client.stop()

        await server.disconnect()


def free_port() -> int:
    import socket

    with socket.socket() as sock:
        sock.bind((LOCALHOST, 0))
        return sock.getsockname()[1]


class SharerProcess:
    def __init__(self, process: asyncio.subprocess.Process) -> None:
        self.process = process

    @classmethod
    async def start(cls, **arguments: Any) -> SharerProcess:
        return cls(
            await asyncio.create_subprocess_exec(
                sys.executable,
                __file__,
                '--sharer',
                json.dumps(arguments),
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
            )
        )

    async def hear(self, what: str) -> Report:
        assert self.process.stdout is not None
        line = await self.process.stdout.readline()
        if not line:
            raise RuntimeError(f"the sharer ended before it was {what}")

        heard = json.loads(line)
        assert heard.pop('is') == what, heard
        return heard

    async def go_on(self) -> None:
        assert self.process.stdin is not None
        self.process.stdin.write(b'\n')
        await self.process.stdin.drain()


def copy_directory(source: Path, target: Path) -> None:
    """Also waits for the disk, or everything that is measured does"""
    shutil.copytree(source, target)
    for path in target.rglob('*'):
        if path.is_file():
            with path.open('rb+') as file:
                os.fsync(file.fileno())


async def measure(users: Others, root: Path, load: Load, seconds: float, rate: int) -> Report:
    # Each combination begins with the same database
    data = root / f'data-{SHARER}'
    shutil.rmtree(data, ignore_errors=True)
    await asyncio.to_thread(copy_directory, root / 'filled', data)
    fields = {name: getattr(load, name) for name in Load.__slots__}
    sharer = await SharerProcess.start(
        root=str(root), port=users.port, rate=rate, fill=None, load=fields, seconds=seconds
    )
    try:
        ready = await sharer.hear('ready')
        async with users.downloading(load.uploads):
            searching = asyncio.ensure_future(users.search(load.searches)) if load.searches else None
            try:
                await sharer.go_on()
                report = (await sharer.hear('measured'))['report']

            finally:
                if searching is not None:
                    searching.cancel()
                    with suppress(asyncio.CancelledError):
                        await searching

            await sharer.go_on()
            stopped = await sharer.hear('stopped')

        await sharer.process.wait()
        return report | {
            'starting, s': ready['starting'],
            'stopping, s': stopped['stopping'],
            'peak memory, MB': stopped['peak'],
        }

    finally:
        if sharer.process.returncode is None:
            sharer.process.kill()
            await sharer.process.wait()


def loads(only: str | None) -> Iterator[Load]:
    if only is not None:
        searches, uploads, *rest = only.split(',')
        yield Load(int(searches), int(uploads), 'scan' in rest, 'list' in rest)
        return

    for scan, uploads, searches in product((False, True), UPLOADS, SEARCHES):
        yield Load(searches, uploads, scan)

    yield Load(max(SEARCHES), max(UPLOADS), True, True)


async def run(args: argparse.Namespace) -> None:
    results: dict[str, Report] = {}
    with tempfile.TemporaryDirectory(dir=args.directory, prefix='aioslsk-performance-') as directory:
        root = Path(directory)
        (root / 'Real').mkdir()
        with (root / 'Real' / 'big').open('wb') as file:
            file.truncate(BIG_SIZE)

        for number in range(SCANNED_FILES):
            folder = root / 'Scanned' / f'artist {number // 200}' / f'album {number // 20}'
            folder.mkdir(parents=True, exist_ok=True)
            (folder / f'{number} song.mp3').touch()

        async with others(root, args.seed) as users:
            sharer = await SharerProcess.start(root=directory, port=users.port, rate=args.rate * 1000, fill=args.files)
            filled = await sharer.hear('filled')
            await sharer.process.wait()
            (root / f'data-{SHARER}').rename(root / 'filled')
            print(f"{args.files:,} files stored in {filled['seconds']:.0f} s", file=sys.stderr, flush=True)
            for load in loads(args.only):
                report = await measure(users, root, load, args.seconds, args.rate * 1000)
                results[str(load)] = report
                print(f'\n{load}', file=sys.stderr)
                for name, value in report.items():
                    print(f'    {name:34} {value:12,.1f}', file=sys.stderr, flush=True)

    versions = {'python': platform.python_version(), 'sqlite': sqlite3.sqlite_version, 'system': platform.system()}
    if args.json:
        args.json.write_text(json.dumps({'files': args.files, **versions, 'results': results}, indent=4))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--files', type=int, default=100_000, help='number of files to share')
    parser.add_argument('--directory', help='where to put everything, to measure another disk')
    parser.add_argument('--seconds', type=float, default=6.0, help='how long to measure each combination')
    parser.add_argument('--rate', type=int, default=100, help='MB/s that all uploads together may use, 0 is no limit')
    parser.add_argument('--only', help='one combination: searches,uploads[,scan][,list], such as 50,50,scan')
    parser.add_argument('--seed', type=int, default=1)
    parser.add_argument('--json', type=Path, help='a file to write the results to, to keep and compare')
    parser.add_argument('--sharer', help=argparse.SUPPRESS)
    args = parser.parse_args()
    # The mock server turns all logging on, which would be measured too
    logging.disable(logging.WARNING)
    asyncio.run(run(args) if args.sharer is None else be_sharer(json.loads(args.sharer)))


if __name__ == '__main__':
    main()
