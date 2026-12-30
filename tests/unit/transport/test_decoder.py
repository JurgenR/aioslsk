"""Decoding in a thread, and the budget of the threads"""

import asyncio
import threading
import zlib

import pytest

from tests.waiting import let_the_loop_run

from aioslsk._transport import decoder as decoder_module
from aioslsk._transport.decoder import THREAD_NAME_PREFIX, Decoder
from aioslsk.protocol import codec
from aioslsk.protocol.codec import Channel, ProtocolLimits
from aioslsk.protocol.errors import MalformedMessageError, ProtocolError, UnknownMessageError
from aioslsk.protocol.messages import Login, PeerPlaceInQueueRequest, PeerSharesReply, PeerUserInfoRequest
from aioslsk.protocol.primitives import uint32


def compressed_frame() -> bytes:
    return PeerSharesReply.Request(directories=[], unknown=0, locked_directories=[]).serialize()


class Recorder:
    """Decode function that notes the thread it ran in"""

    def __init__(self) -> None:
        self.threads: list[str] = []

    def __call__(self, frame: bytes, limits: ProtocolLimits):
        self.threads.append(threading.current_thread().name)
        return codec.decode_peer(frame, limits)


@pytest.fixture
def recorder(monkeypatch: pytest.MonkeyPatch) -> Recorder:
    recorder = Recorder()
    monkeypatch.setattr(decoder_module, '_decoder_for', lambda channel, from_server: recorder)
    return recorder


class TestWhereItRuns:
    async def test_a_small_message_is_decoded_on_the_loop(self, recorder: Recorder):
        decoder = Decoder()

        message = await decoder.decode(Channel.PEER, PeerUserInfoRequest.Request().serialize())

        assert isinstance(message, PeerUserInfoRequest.Request)
        assert recorder.threads == [threading.current_thread().name]
        await decoder.close()

    async def test_a_compressed_message_goes_to_a_thread_whatever_its_size(self, recorder: Recorder):
        decoder = Decoder(threshold=10**9)
        frame = compressed_frame()
        assert len(frame) < 100

        await decoder.decode(Channel.PEER, frame)

        assert recorder.threads[0].startswith(THREAD_NAME_PREFIX)
        await decoder.close()

    async def test_a_large_message_goes_to_a_thread(self, recorder: Recorder):
        decoder = Decoder(threshold=10)

        await decoder.decode(Channel.PEER, PeerPlaceInQueueRequest.Request('x' * 100).serialize())

        assert recorder.threads[0].startswith(THREAD_NAME_PREFIX)
        await decoder.close()

    async def test_nothing_starts_until_a_thread_is_needed(self):
        decoder = Decoder()

        await decoder.decode(Channel.PEER, PeerUserInfoRequest.Request().serialize())

        assert not any(t.name.startswith(THREAD_NAME_PREFIX) for t in threading.enumerate())
        await decoder.close()

    async def test_the_result_is_the_same_in_and_out_of_a_thread(self):
        frame = Login.Request('alice', 'secret', 160, 'x' * 32, 1).serialize()
        inline, threaded = Decoder(threshold=10**9), Decoder(threshold=1)

        assert await inline.decode(Channel.SERVER, frame, from_server=False) == await threaded.decode(
            Channel.SERVER, frame, from_server=False
        )

        await inline.close()
        await threaded.close()


class TestErrors:
    @pytest.mark.parametrize('threshold', [1, 10**9])
    async def test_a_protocol_error_is_raised_to_the_caller(self, threshold: int):
        decoder = Decoder(threshold=threshold)

        with pytest.raises(UnknownMessageError):
            await decoder.decode(Channel.PEER, uint32(4).serialize() + uint32(9999).serialize())

        await decoder.close()

    async def test_a_frame_too_short_for_a_code(self):
        decoder = Decoder()

        with pytest.raises(MalformedMessageError):
            await decoder.decode(Channel.PEER, b'\x01\x00')

        await decoder.close()

    async def test_the_inflated_size_is_limited_in_the_thread_too(self):
        bomb = uint32(1 + 4 + 1000).serialize() + uint32(5).serialize() + zlib.compress(b'\0' * 1000)
        decoder = Decoder(ProtocolLimits(max_decompressed=100))

        with pytest.raises(ProtocolError):
            await decoder.decode(Channel.PEER, bomb)

        await decoder.close()

    async def test_decoding_after_close_is_refused(self, recorder: Recorder):
        decoder = Decoder(threshold=1)
        await decoder.close()

        with pytest.raises(RuntimeError):
            await decoder.decode(Channel.PEER, compressed_frame())


class Blocking:
    """Decode function that holds its thread until it is released"""

    def __init__(self) -> None:
        self.started = threading.Semaphore(0)
        self.release = threading.Event()

    def __call__(self, frame: bytes, limits: ProtocolLimits):
        self.started.release()
        assert self.release.wait(10)
        return codec.decode_peer(frame, limits)


@pytest.fixture
def blocking(monkeypatch: pytest.MonkeyPatch):
    blocking = Blocking()
    monkeypatch.setattr(decoder_module, '_decoder_for', lambda channel, from_server: blocking)
    yield blocking
    blocking.release.set()  # so a failing test does not hang the thread


async def wait_for_start(blocking: Blocking, count: int = 1) -> None:
    for _ in range(count):
        await asyncio.get_running_loop().run_in_executor(None, blocking.started.acquire)


class TestBudget:
    async def test_decodes_in_threads_are_limited_by_the_budget(self, blocking: Blocking):
        decoder = Decoder(budget=2, queue=2, threshold=1)
        frame = compressed_frame()
        tasks = [asyncio.create_task(decoder.decode(Channel.PEER, frame)) for _ in range(4)]

        await wait_for_start(blocking, 2)
        await let_the_loop_run()  # the loop decides what is submitted: a third has had its chance
        assert decoder.in_flight == 2
        assert blocking.started.acquire(blocking=False) is False

        blocking.release.set()
        await asyncio.gather(*tasks)
        # The result can be there just before the thread is done with the decode
        await decoder.close()
        assert decoder.in_flight == 0

    async def test_readers_wait_when_the_queue_is_full(self, blocking: Blocking):
        decoder = Decoder(budget=1, queue=1, threshold=1)
        frame = compressed_frame()
        running = asyncio.create_task(decoder.decode(Channel.PEER, frame))
        await wait_for_start(blocking)
        queued = asyncio.create_task(decoder.decode(Channel.PEER, frame))
        await let_the_loop_run()

        # One running, one waiting for the thread: the third waits for a slot,
        # which is the reader that stops reading from its connection
        third = asyncio.create_task(decoder.decode(Channel.PEER, frame))
        await let_the_loop_run()
        assert not third.done() and not queued.done() and not running.done()

        blocking.release.set()
        await asyncio.gather(running, queued, third)
        await decoder.close()

    async def test_a_caller_that_leaves_keeps_its_slot_until_the_thread_is_done(self, blocking: Blocking):
        decoder = Decoder(budget=1, queue=1, threshold=1)
        frame = compressed_frame()
        leaving = asyncio.create_task(decoder.decode(Channel.PEER, frame))
        await wait_for_start(blocking)

        leaving.cancel()
        with pytest.raises(asyncio.CancelledError):
            await leaving
        assert decoder.in_flight == 1  # still running, still counted

        blocking.release.set()
        await decoder.close()
        assert decoder.in_flight == 0

    async def test_closing_while_a_decode_waits_for_a_thread(self, blocking: Blocking):
        decoder = Decoder(budget=1, queue=1, threshold=1)
        frame = compressed_frame()
        running = asyncio.create_task(decoder.decode(Channel.PEER, frame))
        await wait_for_start(blocking)
        waiting = asyncio.create_task(decoder.decode(Channel.PEER, frame))
        await let_the_loop_run()
        closing = asyncio.create_task(decoder.close())
        await let_the_loop_run()

        blocking.release.set()

        await running
        with pytest.raises(RuntimeError):
            await waiting
        await closing
        assert decoder.in_flight == 0

    async def test_close_waits_for_the_running_decodes(self, blocking: Blocking):
        decoder = Decoder(threshold=1)
        task = asyncio.create_task(decoder.decode(Channel.PEER, compressed_frame()))
        await wait_for_start(blocking)

        closing = asyncio.create_task(decoder.close())
        await let_the_loop_run()
        assert not closing.done()

        blocking.release.set()
        await closing
        await task

    @pytest.mark.parametrize('budget, queue', [(0, 1), (1, 0)])
    def test_the_limits_must_be_positive(self, budget: int, queue: int):
        with pytest.raises(ValueError):
            Decoder(budget=budget, queue=queue)


class TestRelease:
    """The caller's reservation for the frame is given back when the decoder is done with it"""

    async def test_an_inline_decode_releases_at_once(self):
        decoder = Decoder()
        released: list[int] = []

        await decoder.decode(
            Channel.PEER, PeerUserInfoRequest.Request().serialize(), release=lambda: released.append(1)
        )

        assert released == [1]

    async def test_a_frame_that_cannot_be_decoded_is_released_too(self):
        decoder = Decoder()
        released: list[int] = []

        with pytest.raises(ProtocolError):
            await decoder.decode(Channel.PEER, b'\x01\x00', release=lambda: released.append(1))

        assert released == [1]

    async def test_a_thread_releases_when_it_is_done(self, blocking: Blocking):
        decoder = Decoder(threshold=1)
        released: list[int] = []
        task = asyncio.create_task(decoder.decode(Channel.PEER, compressed_frame(), release=lambda: released.append(1)))
        await wait_for_start(blocking)

        assert released == []
        blocking.release.set()
        await task

        assert released == [1]
        await decoder.close()

    async def test_a_caller_that_leaves_does_not_release_what_the_thread_still_uses(self, blocking: Blocking):
        decoder = Decoder(threshold=1)
        released: list[int] = []
        task = asyncio.create_task(decoder.decode(Channel.PEER, compressed_frame(), release=lambda: released.append(1)))
        await wait_for_start(blocking)

        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await let_the_loop_run()
        assert released == []  # the thread has the frame

        blocking.release.set()
        await decoder.close()
        await let_the_loop_run()
        assert released == [1]

    async def test_a_decode_that_never_gets_a_thread_releases_when_it_leaves(self, blocking: Blocking):
        decoder = Decoder(budget=1, queue=1, threshold=1)
        running = asyncio.create_task(decoder.decode(Channel.PEER, compressed_frame()))
        await wait_for_start(blocking)
        queued = asyncio.create_task(decoder.decode(Channel.PEER, compressed_frame()))
        released: list[int] = []
        waiting = asyncio.create_task(
            decoder.decode(Channel.PEER, compressed_frame(), release=lambda: released.append(1))
        )
        await let_the_loop_run()

        waiting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiting

        assert released == [1]
        blocking.release.set()
        await asyncio.gather(running, queued)
        await decoder.close()

    async def test_a_closed_decoder_releases(self):
        decoder = Decoder()
        await decoder.close()
        released: list[int] = []

        with pytest.raises(RuntimeError):
            await decoder.decode(Channel.PEER, b'', release=lambda: released.append(1))

        assert released == [1]
