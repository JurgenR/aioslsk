"""Check the protocol limits against the largest message there is

That is a shares reply for 1.4 million files (``insert_data_long.sql``)

    uv run python tools/protocol_limits.py insert_data_long.sql

Prints the size of the frame (compressed), the inflated size, and the time
and peak memory of encoding and decoding it, next to the limits. Without a
file it generates a synthetic listing: ``--synthetic 1400000``
"""

from __future__ import annotations

import argparse
import re
import resource
import sys
import time
from collections import defaultdict
from pathlib import Path

from aioslsk.protocol import codec
from aioslsk.protocol.codec import DEFAULT_LIMITS
from aioslsk.protocol.messages import PeerSharesReply
from aioslsk.protocol.primitives import Attribute, DirectoryData, FileData

ROW = re.compile(r"^\('(.*)', '(.*)'\)[,;]?$")

FLAC = [Attribute(0, 950), Attribute(1, 245), Attribute(4, 44100), Attribute(5, 16)]
MP3 = [Attribute(0, 320), Attribute(1, 201), Attribute(2, 0)]


def rows_from_sql(path: Path) -> list[tuple[str, str]]:
    rows = []
    with path.open(encoding='utf-8', errors='replace') as handle:
        for line in handle:
            match = ROW.match(line.rstrip('\n'))
            if match:
                rows.append((match.group(1).replace("''", "'"), match.group(2).replace("''", "'")))
    return rows


def rows_synthetic(count: int) -> list[tuple[str, str]]:
    rows = []
    for index in range(count):
        album = index // 12
        rows.append(
            (
                f'@@abcde\\Music\\Artist {album // 10}\\Album number {album} (Deluxe Edition)',
                f'{index % 12 + 1:02d} Artist - Track title {index}.flac',
            )
        )
    return rows


def build_message(rows: list[tuple[str, str]]) -> PeerSharesReply.Request:
    directories: dict[str, list[FileData]] = defaultdict(list)
    for position, (subdir, filename) in enumerate(rows):
        extension = filename.rsplit('.', 1)[-1].lower() if '.' in filename else ''
        attributes = FLAC if extension == 'flac' else MP3 if extension == 'mp3' else []
        directories[subdir].append(
            FileData(1, filename, 20_000_000 + position % 5_000_000, extension, list(attributes))
        )

    return PeerSharesReply.Request(directories=[DirectoryData(name, files) for name, files in directories.items()])


def peak_rss_mib() -> float:
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return peak / 1024 if sys.platform != 'darwin' else peak / (1024 * 1024)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('sql', nargs='?', type=Path)
    parser.add_argument('--synthetic', type=int, default=0, help="generate this many files instead")
    args = parser.parse_args()

    rows = rows_synthetic(args.synthetic) if args.synthetic else rows_from_sql(args.sql)
    message = build_message(rows)
    files = sum(len(directory.files) for directory in message.directories)
    print(f"{files:,} files in {len(message.directories):,} directories (rss {peak_rss_mib():.0f} MiB)")

    start = time.perf_counter()
    plain = message.serialize(compress=False)
    plain_time = time.perf_counter() - start

    start = time.perf_counter()
    frame = message.serialize()
    encode_time = time.perf_counter() - start
    mib = 1024 * 1024
    print(f"inflated payload : {len(plain) / mib:8.1f} MiB   (limit {DEFAULT_LIMITS.max_decompressed / mib:.0f} MiB)")
    print(
        f"frame (zlib)     : {len(frame) / mib:8.1f} MiB   (peer frame limit {DEFAULT_LIMITS.peer_frame / mib:.0f} MiB)"
    )
    print(f"encode           : {plain_time:8.2f} s without compression, {encode_time:.2f} s with")

    del message, plain
    start = time.perf_counter()
    decoded = codec.decode_peer(frame)
    decode_time = time.perf_counter() - start
    assert isinstance(decoded, PeerSharesReply.Request)
    print(f"decode           : {decode_time:8.2f} s    (peak rss {peak_rss_mib():.0f} MiB)")
    print(f"headroom         : frame x{DEFAULT_LIMITS.peer_frame / len(frame):.1f}")


if __name__ == '__main__':
    main()
