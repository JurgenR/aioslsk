"""Measure how fast the shares are with many files, and how they hold up the loop

Files with made up names are stored in a temporary database, as a scan does.
Then the index is searched, in the way of somebody who may see nearly
everything and of somebody who may see very little, a file is looked up and the
list of all shares is made. While each of these runs a timer checks how long
the event loop was held up

    uv run python tools/performance.py
    uv run python tools/performance.py --files 1400000 --directory /mnt/disk

The numbers are of the computer that it runs on, so only compare those of the
same computer. Times are in milliseconds, unless another unit is given
"""

from __future__ import annotations

import argparse
import asyncio
from collections.abc import Awaitable, Callable, Collection
from contextlib import suppress
import json
from pathlib import Path
import platform
import random
import sqlite3
import statistics
import tempfile
import time

from aioslsk._core.shares.replies import encode_shares_reply
from aioslsk._store.db import Database
from aioslsk._store.search_query import SearchQuery
from aioslsk._store.shares_index import ScannedFile, SharesIndex
from aioslsk._util.config_view import ConfigView

FILES = 120_000
CHUNK = 500
PER_DIRECTORY = 12
SEARCHES = 200
SLOW_SEARCHES = 12
LOOKUPS = 2000
LIMIT = 100
BUDGET = 10_000
WORDS = 40_000
COMMON = 400
"""How many of the words are what people search for the most"""
BEAT = 0.002
"""Seconds between two looks at how late the event loop is"""
SYLLABLES = 'ka ro mi ta ne lo su vi da pe zu ha ri mo be ny ce fo gu xa'.split()

Report = dict[str, float]


class Names:
    """Words that are found as often as in real music: a few of them in many
    names and most of them in a few. The same seed gives the same names
    """

    def __init__(self, seed: int) -> None:
        self.random: random.Random = random.Random(seed)
        words = {''.join(self.random.choices(SYLLABLES, k=self.random.randint(2, 4))) for _ in range(WORDS)}
        self.words: list[str] = sorted(words)

    def word(self) -> str:
        if self.random.random() < 0.7:
            return self.words[min(int(self.random.paretovariate(0.6)) - 1, len(self.words) - 1)]

        return self.random.choice(self.words)

    def searched(self) -> str:
        return self.words[int(self.random.random() ** 3 * COMMON)]

    def directory(self) -> list[ScannedFile]:
        artist = f'{self.word()} {self.word()}'
        year = self.random.randint(1970, 2025)
        folder = f'{artist}\\{year} - {self.word()} {self.word()} {self.random.randrange(10**6)}'
        extension = 'flac' if self.random.random() < 0.3 else 'mp3'
        return [
            ScannedFile(
                folder,
                f'{number:02} - {artist} - {self.word()} {self.word()}.{extension}',
                self.random.randrange(10**7, 5 * 10**7),
                1,
            )
            for number in range(PER_DIRECTORY)
        ]


class Lag:
    """The longest time that the event loop was held up"""

    def __init__(self) -> None:
        self.longest: float = 0.0
        self._task: asyncio.Task[None] | None = None

    async def __aenter__(self) -> Lag:
        self._task = asyncio.create_task(self._beat())
        await asyncio.sleep(0)
        return self

    async def __aexit__(self, *exc: object) -> None:
        assert self._task is not None
        # What held up the loop at the very end is seen by one more beat
        await asyncio.sleep(BEAT)
        self._task.cancel()
        with suppress(asyncio.CancelledError):
            await self._task

    async def _beat(self) -> None:
        while True:
            before = time.perf_counter()
            await asyncio.sleep(BEAT)
            self.longest = max(self.longest, time.perf_counter() - before - BEAT)


async def timed(action: Callable[[], Awaitable[object]], times: int) -> list[float]:
    """Milliseconds that each of the runs took, the shortest first"""
    taken = []
    for _ in range(times):
        before = time.perf_counter()
        await action()
        taken.append((time.perf_counter() - before) * 1000)

    return sorted(taken)


async def store(index: SharesIndex, names: Names, count: int, report: Report) -> list[int]:
    """Fill three shares, a large one, one with a tenth and a small one"""
    shares = [await index.add_share(path) for path in ('/large', '/tenth', '/small')]
    spent, stored = 0.0, 0
    async with Lag() as lag:
        for share_id, wanted in zip(shares, (count * 89 // 100, count // 10, count // 500), strict=True):
            done = 0
            while done < wanted:
                chunk: list[ScannedFile] = []
                while len(chunk) < CHUNK and done + len(chunk) < wanted:
                    chunk += names.directory()

                before = time.perf_counter()
                await index.store_files(share_id, 1, chunk)
                spent += time.perf_counter() - before
                done += len(chunk)
                # Making up the names holds up the loop too, which is not measured
                await asyncio.sleep(0)

            stored += done

    report['files stored per second'] = stored / spent
    report['storing, loop held up (names included)'] = lag.longest * 1000
    return shares


async def search(index: SharesIndex, names: Names, seen: Collection[int], who: str, report: Report) -> None:
    kinds: dict[str, tuple[Callable[[], str], int]] = {
        'two words': (lambda: f'{names.word()} {names.word()}', SEARCHES),
        'word and mp3': (lambda: f'{names.searched()} mp3', SEARCHES),
        'mp3': (lambda: 'mp3', SLOW_SEARCHES),
        'no result': (lambda: f'mp3 q{names.random.randrange(99)}', SEARCHES),
        'wildcard': (lambda: f'*{names.searched()[-3:]}', SLOW_SEARCHES),
        'short wildcard': (lambda: f'*{names.random.choice("aeiou")}', SLOW_SEARCHES),
    }
    async with Lag() as lag:
        for kind, (make, times) in kinds.items():
            names.random.seed(5)
            queries = iter([SearchQuery.parse(make()) for _ in range(times)])
            taken = await timed(
                lambda queries=queries: index.search(next(queries), shares=set(seen), limit=LIMIT, budget=BUDGET),
                times,
            )
            report[f'search, {who}, {kind}'] = statistics.median(taken)
            report[f'search, {who}, {kind}, slowest'] = taken[-1]

    report[f'search, {who}, loop held up'] = lag.longest * 1000


async def look_up(index: SharesIndex, share_id: int, report: Report) -> None:
    """What every request for an upload does, on the event loop"""
    files = await index.files(share_id, after=0, limit=LOOKUPS)
    before = time.perf_counter()
    for file in files:
        assert index.find(share_id, file.path) is not None

    report['looking up one file'] = (time.perf_counter() - before) * 1000 / len(files)


async def browse(index: SharesIndex, shares: Collection[int], report: Report) -> None:
    prefixes = {share_id: f'Share {share_id}\\' for share_id in shares}
    async with Lag() as lag:
        before = time.perf_counter()
        reply = await encode_shares_reply(index, prefixes, frozenset(shares), frozenset())
        report['list of all shares, seconds'] = time.perf_counter() - before

    report['list of all shares, MB'] = len(reply) / 1e6
    report['list of all shares, loop held up'] = lag.longest * 1000


def size_of(directory: str) -> int:
    return sum(item.stat().st_size for item in Path(directory).rglob('*') if item.is_file())


async def measure(files: int, directory: str | None, seed: int) -> Report:
    report: Report = {}
    names = Names(seed)
    with tempfile.TemporaryDirectory(dir=directory) as path:
        database = Database(ConfigView.fixed(Path(path)))
        await database.open()
        try:
            index = SharesIndex(database)
            await index.open()
            shares = await store(index, names, files, report)
            await search(index, names, shares[:2], 'sees nearly everything', report)
            await search(index, names, shares[2:], 'sees very little', report)
            await look_up(index, shares[0], report)
            report['counting all files'] = statistics.median(await timed(index.counts, 5))
            await browse(index, shares, report)

        finally:
            await database.close()

        report['database, MB'] = size_of(path) / 1e6

    return report


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--files', type=int, default=FILES, help='number of files to share')
    parser.add_argument('--directory', help='where to put the database, to measure another disk')
    parser.add_argument('--seed', type=int, default=1)
    parser.add_argument('--json', action='store_true', help='print JSON, to keep and compare')
    args = parser.parse_args()

    report = asyncio.run(measure(args.files, args.directory, args.seed))
    if args.json:
        print(json.dumps({'files': args.files, 'results': report}, indent=4))
        return

    print(f'{args.files:,} files, Python {platform.python_version()}, SQLite {sqlite3.sqlite_version}\n')
    width = max(map(len, report))
    for name, value in report.items():
        print(f'{name:{width}}  {value:12,.{0 if value >= 1000 else 3}f}')


if __name__ == '__main__':
    main()
