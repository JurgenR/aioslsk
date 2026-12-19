"""Decoding messages, in a thread where that is the cheaper choice for the loop

Decoding is CPU work and a large message can take a second (a shares reply of
120,000 files). So these are decoded in a thread:

* every compressed message, whatever its size: the size on the wire says
  nothing about what it inflates to
* any other message from ``threshold`` bytes

At most ``budget`` decodes run at the same time in all connections together,
which bounds the memory that inflated payloads take. When more than ``queue``
messages are waiting for a thread, the reader of the next one waits as well and
so stops reading from its connection
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from concurrent.futures import Future as ConcurrentFuture
from concurrent.futures import ThreadPoolExecutor
import logging

from ..protocol import codec
from ..protocol.codec import DEFAULT_LIMITS, Channel, ProtocolLimits
from ..protocol.errors import ProtocolError
from ..protocol.primitives import MessageDataclass
from .budget import ByteBudget
from .constants import DECODE_BUDGET, DECODE_QUEUE, DECODE_THRESHOLD, FRAME_MEMORY

__all__ = ['Decoder']

logger = logging.getLogger(__name__)

THREAD_NAME_PREFIX: str = 'aioslsk-decode'

Decode = Callable[[bytes, ProtocolLimits], MessageDataclass]


class Decoder:
    """Turns frames into messages

    :param limits: the limits of the protocol, applied to every frame
    :param budget: decodes in the threads at once
    :param queue: large messages that may wait for a thread
    :param threshold: frame size from which an uncompressed message goes to a
        thread
    :param frame_memory: bytes of frames that may wait for a decode in all
        connections together, see :attr:`frames`
    """

    def __init__(
        self,
        limits: ProtocolLimits = DEFAULT_LIMITS,
        *,
        budget: int = DECODE_BUDGET,
        queue: int = DECODE_QUEUE,
        threshold: int = DECODE_THRESHOLD,
        frame_memory: int = FRAME_MEMORY,
    ) -> None:
        if budget < 1 or queue < 1:
            raise ValueError("budget and queue must be at least 1")

        self.limits: ProtocolLimits = limits
        self.threshold: int = threshold
        self.frames: ByteBudget = ByteBudget(frame_memory)
        """What readers reserve before they read the body of a frame"""
        self._budget: int = budget
        self._queue: int = queue
        self._executor: ThreadPoolExecutor | None = None
        self._slots: asyncio.Semaphore | None = None
        self._running: asyncio.Semaphore | None = None
        self._in_flight: set[ConcurrentFuture[MessageDataclass]] = set()
        self._drained: asyncio.Event = asyncio.Event()
        self._drained.set()
        self._closed: bool = False

    @property
    def in_flight(self) -> int:
        """Decodes that are running in a thread"""
        return len(self._in_flight)

    async def decode(
        self,
        channel: Channel,
        frame: bytes,
        *,
        from_server: bool = True,
        release: Callable[[], None] | None = None,
    ) -> MessageDataclass:
        """Decode a complete frame, deobfuscated and with its length prefix

        :param release: called once, when the decoder does not need the frame
            any more. That is when the thread that decodes it has finished, also
            if the caller gave up waiting for it before. Whatever the caller
            reserved for the frame is given back here
        :raise ProtocolError: the frame is not a valid message, or a limit is
            exceeded
        :raise RuntimeError: the decoder is closed
        """
        if self._closed:
            _call(release)
            raise RuntimeError("the decoder is closed")

        try:
            decode = _decoder_for(channel, from_server)
            threaded = self._wants_thread(channel, frame, from_server)
        except BaseException:
            _call(release)
            raise

        if not threaded:
            try:
                return decode(frame, self.limits)
            finally:
                _call(release)

        return await self._decode_in_thread(decode, frame, release)

    async def close(self) -> None:
        """Wait for the running decodes and stop the threads"""
        self._closed = True
        await self._drained.wait()

        executor, self._executor = self._executor, None
        if executor is not None:
            executor.shutdown(wait=True)

    def _wants_thread(self, channel: Channel, frame: bytes, from_server: bool) -> bool:
        if len(frame) >= self.threshold:
            return True

        try:
            message_id = codec.peek_message_id(channel, frame, from_server=from_server)
        except ProtocolError:
            return False  # decoding it raises the error

        cls = codec.message_class(channel, message_id, from_server=from_server)
        return cls is not None and cls.COMPRESSED

    async def _decode_in_thread(
        self, decode: Decode, frame: bytes, release: Callable[[], None] | None
    ) -> MessageDataclass:
        """Run ``decode`` in a thread. ``release`` is called exactly once: when
        the thread is done with the frame, or at once when it never gets it
        """
        if self._closed:
            _call(release)
            raise RuntimeError("the decoder is closed")

        if self._executor is None:
            self._executor = ThreadPoolExecutor(max_workers=self._budget, thread_name_prefix=THREAD_NAME_PREFIX)
            self._slots = asyncio.Semaphore(self._budget + self._queue)
            self._running = asyncio.Semaphore(self._budget)

        assert self._slots is not None and self._running is not None
        loop = asyncio.get_running_loop()

        # A cancelled caller leaves its decode to finish in the thread, and the
        # slots are only given back when it has: that is what bounds the memory
        try:
            await self._slots.acquire()
        except BaseException:
            _call(release)
            raise
        try:
            await self._running.acquire()
        except BaseException:
            self._slots.release()
            _call(release)
            raise

        if self._closed:
            # Closed while this one waited for a slot
            self._running.release()
            self._slots.release()
            _call(release)
            raise RuntimeError("the decoder is closed")

        assert self._executor is not None
        try:
            future = self._executor.submit(decode, frame, self.limits)
        except BaseException:
            self._running.release()
            self._slots.release()
            _call(release)
            raise
        self._in_flight.add(future)
        self._drained.clear()

        def finished(done: ConcurrentFuture[MessageDataclass]) -> None:
            loop.call_soon_threadsafe(self._release, done, release)

        future.add_done_callback(finished)
        return await asyncio.wrap_future(future)

    def _release(self, future: ConcurrentFuture[MessageDataclass], release: Callable[[], None] | None) -> None:
        _call(release)
        self._in_flight.discard(future)
        if not self._in_flight:
            self._drained.set()
        if not future.cancelled():
            future.exception()  # retrieved: a caller that left does not report it
        assert self._slots is not None and self._running is not None
        self._running.release()
        self._slots.release()


def _call(release: Callable[[], None] | None) -> None:
    if release is not None:
        release()


def _decoder_for(channel: Channel, from_server: bool) -> Decode:
    match channel:
        case Channel.SERVER:
            return codec.decode_server_response if from_server else codec.decode_server_request
        case Channel.PEER:
            return codec.decode_peer
        case Channel.DISTRIBUTED:
            return codec.decode_distributed
        case Channel.PEER_INIT:
            return codec.decode_peer_init
