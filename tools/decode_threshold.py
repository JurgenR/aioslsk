"""Measure at which frame size an uncompressed message should leave the loop

Decoding on the loop stalls everything else for as long as it takes. Decoding
in a thread costs a hop to the thread and back. The threshold is the frame
size from which the stall is longer than the budget, for the message that
decodes slowest per byte

    uv run python tools/decode_threshold.py
    uv run python tools/decode_threshold.py --budget-ms 2 --repeat 9

Prints, per message type, the time to decode frames of growing size, the
size at which the budget is passed, and the cost of the hop
"""

from __future__ import annotations

import argparse
import asyncio
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
import statistics
import time

from aioslsk.protocol import codec
from aioslsk.protocol.messages import ExcludedSearchPhrases, JoinRoom, PrivilegedUsers, RoomList
from aioslsk.protocol.primitives import MessageDataclass, UserStats

SIZES = [4 * 1024, 16 * 1024, 32 * 1024, 64 * 1024, 128 * 1024, 256 * 1024, 512 * 1024, 1024 * 1024]
BUDGET_MS = 1.0
REPEAT = 7

Builder = Callable[[int], MessageDataclass]


def names(count: int) -> list[str]:
    return [f'user_{index:07d}' for index in range(count)]


def room_list(count: int) -> MessageDataclass:
    return RoomList.Response(
        rooms=[f'room {index:07d}' for index in range(count)],
        rooms_user_count=list(range(count)),
        rooms_private_owned=[],
        rooms_private_owned_user_count=[],
        rooms_private=[],
        rooms_private_user_count=[],
        rooms_private_operated=[],
    )


def join_room(count: int) -> MessageDataclass:
    return JoinRoom.Response(
        room='room',
        users=names(count),
        users_status=[2] * count,
        users_stats=[UserStats(1000, 5000, 100, 10)] * count,
        users_slots_free=[1] * count,
        users_countries=['BE'] * count,
    )


def privileged_users(count: int) -> MessageDataclass:
    return PrivilegedUsers.Response(users=names(count))


def excluded_phrases(count: int) -> MessageDataclass:
    return ExcludedSearchPhrases.Response(phrases=[f'phrase {index:07d}' for index in range(count)])


CASES: dict[str, Builder] = {
    'RoomList': room_list,
    'JoinRoom': join_room,
    'PrivilegedUsers': privileged_users,
    'ExcludedSearchPhrases': excluded_phrases,
}


def frame_of_size(build: Builder, size: int) -> bytes:
    """The frame that is closest to ``size`` and not smaller"""
    low, high = 1, 1
    while len(build(high).serialize()) < size:
        high *= 2
    while low < high:
        middle = (low + high) // 2
        if len(build(middle).serialize()) < size:
            low = middle + 1
        else:
            high = middle
    return build(low).serialize()


def decode_ms(frame: bytes, repeat: int) -> float:
    timings = []
    for _ in range(repeat):
        start = time.perf_counter()
        codec.decode_server_response(frame)
        timings.append((time.perf_counter() - start) * 1000)
    return statistics.median(timings)


async def hop_ms(repeat: int) -> float:
    """The cost of running something in a thread and coming back"""
    loop = asyncio.get_running_loop()
    with ThreadPoolExecutor(max_workers=1) as executor:
        await loop.run_in_executor(executor, int)  # start the thread
        timings = []
        for _ in range(repeat * 20):
            start = time.perf_counter()
            await loop.run_in_executor(executor, int)
            timings.append((time.perf_counter() - start) * 1000)
    return statistics.median(timings)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--budget-ms', type=float, default=BUDGET_MS, help="longest stall of the loop that is accepted")
    parser.add_argument('--repeat', type=int, default=REPEAT)
    args = parser.parse_args()

    hop = asyncio.run(hop_ms(args.repeat))
    print(f"hop to a thread and back: {hop:.3f} ms\n")
    print(f"{'frame':>10} " + ' '.join(f'{name:>22}' for name in CASES))

    per_case: dict[str, list[tuple[int, float]]] = {name: [] for name in CASES}
    for size in SIZES:
        row = []
        for name, build in CASES.items():
            frame = frame_of_size(build, size)
            elapsed = decode_ms(frame, args.repeat)
            per_case[name].append((len(frame), elapsed))
            row.append(f'{elapsed:8.3f} ms ({len(frame) // 1024:>4} KiB)')
        print(f"{size // 1024:>7} KiB " + ' '.join(f'{cell:>22}' for cell in row))

    print(f"\nbudget: {args.budget_ms} ms\n")
    thresholds = []
    for name, points in per_case.items():
        # Bytes per millisecond at the largest size, which has the least noise
        size, elapsed = points[-1]
        rate = size / elapsed
        threshold = int(rate * args.budget_ms)
        thresholds.append(threshold)
        print(f"{name:>22}: {rate / 1024:8.0f} KiB/ms, the budget is spent at {threshold // 1024} KiB")

    slowest = min(thresholds)
    print(f"\nthe slowest message passes the budget at {slowest // 1024} KiB")


if __name__ == '__main__':
    main()
