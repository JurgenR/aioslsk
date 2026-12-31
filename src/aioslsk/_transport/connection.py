"""Connections to the server and to peers

:class:`MessageConnection` carries framed messages (the server, peer and
distributed channels), :class:`FileConnection` carries a file and has no
framing. Neither knows who owns it: the owner reads from it, watches
:attr:`MessageConnection.closed` and closes it
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
import struct
from typing import Protocol

from ..protocol import obfuscation
from ..protocol.codec import Channel
from ..protocol.errors import ElementCountError, IncompleteFrameError, LimitExceededError, ProtocolError
from ..protocol.primitives import MessageDataclass
from .._util.clock import Clock, SystemClock, TimerHandle
from .._util.log import FieldLogger, LogFields
from .._util.tasks import run_uninterruptible
from .._util.text import on_one_line
from .bodies import BodySink
from .budget import ByteBudget
from .constants import (
    CHUNK_SIZE,
    DISCONNECT_TIMEOUT,
    PEER_READ_TIMEOUT,
    PIECE_SIZE,
    TRANSFER_TIMEOUT,
    WRITE_HIGH_WATER,
    WRITE_TIMEOUT,
)
from .decoder import Decoder
from .errors import ConnectionLost, ConnectionOverloaded
from .framing import BodyReader, MessageHeader, read_body, read_header, read_message_id
from .limits import RateLimits
from .types import CloseReason, PeerKind

__all__ = [
    'ConnectionLabel',
    'FileConnection',
    'FileSink',
    'FileSource',
    'MessageConnection',
]

logger = FieldLogger(__name__)

SERVER_LABEL: str = 'S'
"""The server in a log, peers have the letter of their :class:`.PeerKind`"""

OBFUSCATED_AT_ONCE: int = 256 * 1024
"""Bytes that are obfuscated in about a millisecond, more is done in a thread"""
TICKET_FORMAT: struct.Struct = struct.Struct('<I')
OFFSET_FORMAT: struct.Struct = struct.Struct('<Q')

# Reasons after which the end of the stream is the end of the story, and not
# something that went wrong
_QUIET_REASONS = frozenset({CloseReason.REQUESTED, CloseReason.EOF})


def _peer_address(writer: asyncio.StreamWriter) -> tuple[str, int]:
    peername = writer.get_extra_info('peername')
    if isinstance(peername, tuple) and len(peername) >= 2:
        return str(peername[0]), int(peername[1])
    return '', 0


def _drop(owner: object, writer: asyncio.StreamWriter) -> None:
    logger.warning("%s close timed out, discarding %d bytes", owner, writer.transport.get_write_buffer_size())
    writer.transport.abort()


async def _finish_closing(owner: object, writer: asyncio.StreamWriter, clock: Clock) -> None:
    """Wait for a closing writer, and drop what the peer does not take

    ``writer.close()`` first sends what is buffered. A peer that does not read
    keeps that from ever finishing, so after the timeout the transport is
    aborted and the socket is closed. The abort is left standing when the
    caller is cancelled, the socket has to close all the same

    ``wait_closed()`` waits on one future that every caller shares, and a
    task that is cancelled while it waits on a future cancels that future.
    Another caller, such as the shutdown that closes the same connection as a
    start that is being cancelled, would be cancelled without being asked to.
    So each caller waits through its own shield
    """
    handle = clock.call_later(DISCONNECT_TIMEOUT, _drop, owner, writer)
    try:
        await asyncio.shield(writer.wait_closed())
    except OSError as exc:
        logger.debug("%s error while closing : %r", owner, exc)

    handle.cancel()


@dataclass(frozen=True, slots=True)
class ConnectionLabel:
    """A connection in a log, also one that is not made yet

    :param kind: ``None`` for the server
    """

    host: str
    port: int
    kind: PeerKind | None
    username: str | None = None

    def __str__(self) -> str:
        """What a line starts with, such as ``[1.2.3.4:2234|P|alice]``"""
        parts = [f'{self.host}:{self.port}', self._type]
        if self.username is not None:
            parts.append(on_one_line(self.username))

        return f"[{'|'.join(parts)}]"

    @property
    def _type(self) -> str:
        return SERVER_LABEL if self.kind is None else self.kind.value

    def log_fields(self) -> LogFields:
        fields: dict[str, str | int] = {'host': self.host, 'port': self.port, 'connection_type': self._type}
        if self.username is not None:
            fields['username'] = self.username

        return fields


class MessageConnection:
    """A connection that carries framed messages

    :param kind: the channel of the messages, which decides how they are decoded
    :param username: the other end, for peer connections
    :param obfuscated: whether the frames are obfuscated
    :param read_timeout: idle time (nothing read and nothing sent) after which
        the connection is closed with :attr:`.CloseReason.TIMEOUT`
    :param unused_timeout: as ``read_timeout``, for a connection on which
        nothing was sent or received since it was made. See also
        :attr:`needed`
    :param high_water: bytes that may wait in the write buffer before
        :meth:`send_nowait` refuses to write more
    :param budget: where the memory for the frames that are read is reserved,
        none for a connection that is not held to it
    """

    def __init__(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        kind: Channel,
        *,
        decoder: Decoder,
        clock: Clock | None = None,
        username: str | None = None,
        obfuscated: bool = False,
        read_timeout: float = PEER_READ_TIMEOUT,
        unused_timeout: float | None = None,
        write_timeout: float = WRITE_TIMEOUT,
        high_water: int = WRITE_HIGH_WATER,
        budget: ByteBudget | None = None,
    ) -> None:
        if kind is Channel.PEER_INIT:
            raise ValueError("the init messages are read by the handshake, not by a connection")

        self.kind: Channel = kind
        self.username: str | None = username
        self.obfuscated: bool = obfuscated
        self.generation: int = 0
        """Which connection to the server this is, counted by the server link"""
        self.host: str
        self.port: int
        self.host, self.port = _peer_address(writer)
        self.body_sink: Callable[[int, int], BodySink | None] | None = None
        """Tells by the message code where a body goes that is read in pieces,
        ``None`` for one that is read as a whole
        """
        self.needed: Callable[[], bool] | None = None
        """Tells whether something is still expected of a connection that was
        not used yet, it then has the whole read timeout
        """
        self.closed: asyncio.Future[CloseReason] = asyncio.get_running_loop().create_future()
        self._reader: asyncio.StreamReader = reader
        self._writer: asyncio.StreamWriter = writer
        self._decoder: Decoder = decoder
        self._clock: Clock = clock if clock is not None else SystemClock()
        self._read_timeout: float = read_timeout
        self._unused_timeout: float = read_timeout if unused_timeout is None else unused_timeout
        self._write_timeout: float = write_timeout
        self._high_water: int = high_water
        self._budget: ByteBudget | None = budget
        self._reserved: int = 0
        self._used: bool = False
        """Something was written, or a message has begun to come in"""
        self._waits_for_us: bool = False
        """Not reading, for memory or for who takes a body in pieces"""
        self._written: int = 0
        self._unsent: int = 0
        """Bytes of the large message that the transport does not have yet"""
        self._preparing: bool = False
        """The large message has its turn, and nothing of it is written yet"""
        self._held: list[bytes] = []
        """What was written while a large message is sent, it goes after it"""
        self._large: asyncio.Lock = asyncio.Lock()
        """Held while a large message is sent"""
        self._sent_before: int = 0
        """What was sent when the connection was last looked at for being idle"""
        self._last_activity: float = self._clock.monotonic()
        self._last_piece: float | None = None
        """When something came in of a body that is read in pieces, ``None``
        outside of one. What we send does not keep such a body waiting
        """
        self._idle: TimerHandle | None = self._clock.call_later(self._unused_timeout, self._on_idle)
        self._deadline: TimerHandle | None = None
        """When a closed connection drops what the peer did not take"""

    def __str__(self) -> str:
        """The connection in a log"""
        return str(self._label())

    def log_fields(self) -> LogFields:
        return self._label().log_fields()

    def _label(self) -> ConnectionLabel:
        if self.kind is Channel.SERVER:
            return ConnectionLabel(self.host, self.port, None)

        kind = PeerKind.PEER if self.kind is Channel.PEER else PeerKind.DISTRIBUTED
        return ConnectionLabel(self.host, self.port, kind, self.username)

    def __repr__(self) -> str:
        return f"<MessageConnection {self.kind.value} {self.username or ''} {self.host}:{self.port}>"

    @property
    def close_reason(self) -> CloseReason | None:
        """Why the connection is closed, ``None`` while it is open"""
        return self.closed.result() if self.closed.done() else None

    @property
    def local_host(self) -> str:
        """The address on our side of the connection"""
        sockname = self._writer.get_extra_info('sockname')
        return str(sockname[0]) if isinstance(sockname, tuple) else ''

    @property
    def buffered(self) -> int:
        """Bytes that are written but not yet sent"""
        return self._writer.transport.get_write_buffer_size() + self._unsent + sum(map(len, self._held))

    @property
    def _sent(self) -> int:
        """Bytes that left the write buffer"""
        return self._written - self.buffered

    async def messages(self) -> AsyncIterator[MessageDataclass]:
        """The messages that arrive, until the connection ends

        Ends when the stream ends or when the connection is closed on request.
        A message that cannot be decoded is logged and skipped

        :raise ConnectionLost: reading failed, the connection was idle for too
            long, or the peer broke a limit of the protocol
        """
        while True:
            message = await self.receive()
            if message is None:
                return
            yield message

    async def frames(self) -> AsyncIterator[tuple[MessageDataclass, bytes]]:
        """As :meth:`messages`, with the bytes that each message came in. These
        include the length and are not obfuscated

        Only for small messages: the memory of the frame is not reserved
        anymore once its message is decoded
        """
        while True:
            received = await self._receive()
            if received is None:
                return
            yield received

    async def receive(self) -> MessageDataclass | None:
        """Read one message, ``None`` if the stream has ended

        :raise ConnectionLost: as for :meth:`messages`
        """
        received = await self._receive()
        return None if received is None else received[0]

    async def _receive(self) -> tuple[MessageDataclass, bytes] | None:
        while True:
            try:
                frame = await self._read_frame()
                if frame is None:
                    return None

                self._touch()
                try:
                    message = await self._decoder.decode(
                        self.kind, frame, from_server=True, release=self._hand_over_frame()
                    )
                    return message, frame
                except (ElementCountError, LimitExceededError) as exc:
                    self._abort(CloseReason.PROTOCOL_ERROR)
                    raise ConnectionLost(CloseReason.PROTOCOL_ERROR, str(exc)) from exc
                except ProtocolError as exc:
                    logger.warning("%s failed to decode message : %s", self, exc)
            finally:
                self._release_frame()

    def send_nowait(self, *messages: MessageDataclass | bytes) -> None:
        """Write into the buffer of the transport, in order

        :param messages: bytes are a message that is serialized already
        :raise ConnectionLost: the connection is closed
        :raise ConnectionOverloaded: the peer is not reading what we send
        """
        data = self._encode(messages)
        buffered = self.buffered
        if buffered > self._high_water:
            raise ConnectionOverloaded(buffered, self._high_water)

        self._write(data)

    async def send(self, *messages: MessageDataclass) -> None:
        """Write and wait until the data has left the buffer

        :raise ConnectionLost: the connection is closed, writing failed, or the
            peer took nothing for the write timeout
        :raise ConnectionOverloaded: too much waits for a large message to end
        """
        held = sum(map(len, self._held))
        if held > self._high_water:
            raise ConnectionOverloaded(held, self._high_water)

        self._write(self._encode(messages))
        waits = self._large.locked()
        async with self._large:
            if waits:
                self._require_open()

            await self._drain(self._write_timeout)

    async def send_serialized(self, data: bytes, *, valid: Callable[[], bool] = lambda: True) -> bool:
        """Send a message that is serialized already, such as a large reply

        A slow peer has the time that it needs, as long as it takes something
        within the read timeout. What others send meanwhile waits for it

        It goes in pieces. On Windows the transport does not tell how much of
        a write was sent, only that all of it was, so with everything in one
        write a slow peer looks like one that takes nothing

        :param valid: asked when it is the turn of this message, right before
            its first byte. A message that is not valid any more is not sent.
            Once it has begun it is sent to its end
        :return: whether it was sent
        :raise ConnectionLost: as for :meth:`send`
        """
        async with self._large:
            self._require_open()
            self._preparing = True
            try:
                if self.obfuscated:
                    data = await self._obfuscate(data)

                if not valid():
                    return False

                self._used = True
                self._unsent = len(data)
                self._written += len(data)
                self._touch()
                for start in range(0, len(data), PIECE_SIZE):
                    piece = data[start : start + PIECE_SIZE]
                    self._put(piece)
                    self._unsent -= len(piece)
                    await self._drain(self._read_timeout)

            finally:
                self._preparing = False
                if self._unsent:
                    # Nothing can come after half a message
                    self._unsent = 0
                    self._held.clear()
                    self._abort(CloseReason.REQUESTED)

                elif self._held:
                    held = b''.join(self._held)
                    self._held.clear()
                    if not self.closed.done():
                        self._put(held)

            self._touch()
            return True

    async def _obfuscate(self, data: bytes) -> bytes:
        if len(data) > OBFUSCATED_AT_ONCE:
            return await run_uninterruptible(None, obfuscation.encode, data)

        return obfuscation.encode(data)

    async def _drain(self, timeout: float) -> None:
        """Wait until the buffer is as good as empty, for as long as the peer
        takes something of it every ``timeout`` seconds
        """
        while True:
            sent = self._sent
            try:
                async with self._clock.timeout(timeout):
                    await self._writer.drain()

                return
            except TimeoutError as exc:
                if self._sent > sent:
                    continue

                self._abort(CloseReason.TIMEOUT)
                raise ConnectionLost(CloseReason.TIMEOUT, "write timed out") from exc
            except OSError as exc:
                self._abort(CloseReason.WRITE_ERROR)
                raise ConnectionLost(CloseReason.WRITE_ERROR, str(exc)) from exc

    def set_obfuscated(self, obfuscated: bool) -> None:
        """Switch obfuscation for the frames read and written from now on"""
        self.obfuscated = obfuscated

    async def close(self, reason: CloseReason = CloseReason.REQUESTED) -> None:
        """Close the connection, it is not an error to close it twice"""
        self._abort(reason)
        self._cancel_deadline()
        await _finish_closing(self, self._writer, self._clock)

    def abort(self, reason: CloseReason = CloseReason.REQUESTED) -> None:
        """Close the connection without waiting for it to finish

        For an owner that cannot await, such as a callback. What is buffered
        is still sent first, and dropped when the peer does not take it in
        time. With :attr:`.CloseReason.OVERLOADED` it is dropped at once, that
        is what the peer does not read
        """
        self._abort(reason)

    def _encode(self, messages: tuple[MessageDataclass | bytes, ...]) -> bytes:
        serialized = (message if isinstance(message, bytes) else message.serialize() for message in messages)
        # Every frame has a key of its own, so a batch is obfuscated per message
        if self.obfuscated:
            return b''.join(map(obfuscation.encode, serialized))

        return b''.join(serialized)

    def _require_open(self) -> None:
        if self.closed.done():
            raise ConnectionLost(self.closed.result())

    def _write(self, data: bytes) -> None:
        self._require_open()
        if self._preparing or self._unsent or self._held:
            self._held.append(data)

        else:
            self._put(data)

        self._used = True
        self._written += len(data)
        self._touch()

    def _put(self, data: bytes) -> None:
        """Give data to the transport"""
        self._require_open()
        try:
            self._writer.write(data)
        except OSError as exc:
            self._abort(CloseReason.WRITE_ERROR)
            raise ConnectionLost(CloseReason.WRITE_ERROR, str(exc)) from exc

    async def _read_frame(self) -> bytes | None:
        try:
            frame = await self._read_whole_frame()
        except LimitExceededError as exc:
            self._abort(CloseReason.PROTOCOL_ERROR)
            raise ConnectionLost(CloseReason.PROTOCOL_ERROR, str(exc)) from exc
        except IncompleteFrameError as exc:
            reason = self._failure_reason(CloseReason.READ_ERROR)
            self._abort(reason)
            raise ConnectionLost(reason, str(exc)) from exc
        except OSError as exc:
            reason = self._failure_reason(CloseReason.READ_ERROR)
            self._abort(reason)
            raise ConnectionLost(reason, str(exc)) from exc

        if frame is None:
            # The end of the stream, unless we ended it because of a failure
            reason = self.close_reason
            if reason is not None and reason not in _QUIET_REASONS:
                raise ConnectionLost(reason)
            self._abort(CloseReason.EOF)

        return frame

    async def _read_whole_frame(self) -> bytes | None:
        """The next frame that is read as a whole. What comes before it in
        pieces goes to its sink
        """
        while True:
            header = await read_header(self._reader, self.kind, obfuscated=self.obfuscated, limits=self._decoder.limits)
            if header is None:
                return None

            self._used = True
            self._touch()
            sink = None
            if self.body_sink is not None:
                message_id = await read_message_id(self._reader, header)
                sink = None if message_id is None else self.body_sink(message_id, header.missing)

            if sink is None:
                if self._budget is not None:
                    await self._admit(header.length)

                return await read_body(self._reader, header, progress=self._touch)

            await self._read_into(sink, header)

    async def _read_into(self, sink: BodySink, header: MessageHeader) -> None:
        self._last_piece = self._clock.monotonic()
        try:
            body = BodyReader(self._reader, header)
            while data := await body.read():
                self._waits_for_us = True
                try:
                    await sink.write(data)

                finally:
                    self._waits_for_us = False
                    self._last_piece = self._clock.monotonic()

        except BaseException as exc:
            sink.fail(ConnectionLost(self._failure_reason(CloseReason.READ_ERROR), str(exc)))
            raise

        finally:
            self._last_piece = None
            self._touch()

        sink.finish()

    def _failure_reason(self, default: CloseReason) -> CloseReason:
        """What to report for a failed read: the reason we closed it for"""
        reason = self.close_reason
        return reason if reason is not None else default

    async def _admit(self, length: int) -> None:
        """Wait for memory for a frame of ``length`` bytes"""
        assert self._budget is not None
        self._waits_for_us = True
        try:
            await self._budget.reserve(length)
        finally:
            self._waits_for_us = False

        self._reserved = length
        self._touch()

    def _hand_over_frame(self) -> Callable[[], None] | None:
        """Give the reservation of the frame to whoever decodes it, which
        releases it when it has stopped using the frame
        """
        reserved, self._reserved = self._reserved, 0
        budget = self._budget
        if not reserved or budget is None:
            return None

        return lambda: budget.release(reserved)

    def _release_frame(self) -> None:
        if self._reserved and self._budget is not None:
            self._budget.release(self._reserved)
        self._reserved = 0

    def _touch(self) -> None:
        self._last_activity = self._clock.monotonic()

    def _on_idle(self) -> None:
        self._idle = None
        if self._waits_for_us:
            # That is not the fault of the peer
            self._idle = self._clock.call_later(self._read_timeout, self._on_idle)
            return

        sent, before = self._sent, self._sent_before
        self._sent_before = sent
        if self.buffered and sent > before:
            # The peer is still taking what was written earlier
            self._touch()

        last = self._last_activity if self._last_piece is None else self._last_piece
        timeout = self._idle_timeout()
        remaining = last + timeout - self._clock.monotonic()
        if remaining > 0:
            self._idle = self._clock.call_later(remaining, self._on_idle)
            return

        logger.debug("%s idle timeout after %s seconds", self, timeout)
        self._abort(CloseReason.TIMEOUT)

    def _idle_timeout(self) -> float:
        if self._used or (self.needed is not None and self.needed()):
            return self._read_timeout

        return self._unused_timeout

    def _abort(self, reason: CloseReason) -> None:
        """Close the transport and record why, the first reason wins

        The reader hears of it when the transport is closed, and that takes
        until everything is sent. So the time for that starts here, the reader
        may be the one who would call :meth:`close`
        """
        if not self.closed.done():
            self.closed.set_result(reason)
            logger.debug("%s disconnected : %s", self, reason.value, extra={'reason': reason.name.lower()})

        if self._idle is not None:
            self._idle.cancel()
            self._idle = None

        if self._writer.is_closing():
            return

        if reason is CloseReason.OVERLOADED:
            self._writer.transport.abort()
            return

        self._writer.close()
        if self._writer.transport.get_write_buffer_size():
            self._deadline = self._clock.call_later(DISCONNECT_TIMEOUT, self._on_deadline)

    def _on_deadline(self) -> None:
        self._deadline = None
        if self._writer.transport.get_write_buffer_size():
            _drop(self, self._writer)

    def _cancel_deadline(self) -> None:
        deadline, self._deadline = self._deadline, None
        if deadline is not None:
            deadline.cancel()


class FileSink(Protocol):
    """Where a received file goes"""

    async def write(self, data: bytes, /) -> object: ...


class FileSource(Protocol):
    """Where a file that is sent comes from"""

    async def read(self, size: int, /) -> bytes: ...


class FileConnection:
    """A connection that carries one file

    It has no framing and no reader loop: the transfer calls the methods in
    the order of the protocol. Every chunk asks :class:`.RateLimits` for the
    current limiter, so a new limit applies to a running transfer
    """

    def __init__(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        *,
        username: str,
        limits: RateLimits,
        clock: Clock | None = None,
        transfer_timeout: float = TRANSFER_TIMEOUT,
    ) -> None:
        self.username: str = username
        self.host: str
        self.port: int
        self.host, self.port = _peer_address(writer)
        self._reader: asyncio.StreamReader = reader
        self._writer: asyncio.StreamWriter = writer
        self._limits: RateLimits = limits
        self._clock: Clock = clock if clock is not None else SystemClock()
        self._timeout: float = transfer_timeout
        self._ended: bool = False

    def __str__(self) -> str:
        """The connection in a log"""
        return str(self._label())

    def log_fields(self) -> LogFields:
        return self._label().log_fields()

    def _label(self) -> ConnectionLabel:
        return ConnectionLabel(self.host, self.port, PeerKind.FILE, self.username)

    def __repr__(self) -> str:
        return f"<FileConnection {self.username} {self.host}:{self.port}>"

    @property
    def is_closing(self) -> bool:
        return self._writer.is_closing()

    async def read_ticket(self, timeout: float) -> int:
        """Read the ticket of the transfer, the first thing an uploader sends

        :raise ConnectionLost: nothing came within ``timeout`` seconds, or
            the stream ended
        """
        return int(TICKET_FORMAT.unpack(await self._read_exactly(TICKET_FORMAT.size, timeout))[0])

    async def send_ticket(self, ticket: int) -> None:
        await self._send(TICKET_FORMAT.pack(ticket))

    async def read_offset(self) -> int:
        """Read the offset to start the file at, which the downloader sends"""
        return int(OFFSET_FORMAT.unpack(await self._read_exactly(OFFSET_FORMAT.size, self._timeout))[0])

    async def send_offset(self, offset: int) -> None:
        await self._send(OFFSET_FORMAT.pack(offset))

    async def receive_into(self, sink: FileSink, nbytes: int, on_progress: Callable[[int], None]) -> None:
        """Read ``nbytes`` bytes into ``sink``

        :param on_progress: called with the size of every chunk that was written
        :raise ConnectionLost: the stream ended or stalled before ``nbytes``
        """
        remaining = nbytes
        while remaining > 0:
            allowed = await self._limits.download.take_tokens()
            data = b''
            try:
                data = await self._read_some(min(allowed, remaining, CHUNK_SIZE))
            finally:
                # Tokens are for bytes that were transferred, not asked for
                self._limits.download.add_tokens(allowed - len(data))

            await sink.write(data)
            remaining -= len(data)
            on_progress(len(data))

    async def send_from(self, source: FileSource, nbytes: int, on_progress: Callable[[int], None]) -> None:
        """Send ``nbytes`` bytes read from ``source``

        :param on_progress: called with the size of every chunk that was sent
        :raise ConnectionLost: sending failed or stalled
        :raise EOFError: ``source`` ended before ``nbytes``
        """
        remaining = nbytes
        while remaining > 0:
            allowed = await self._limits.upload.take_tokens()
            sent = 0
            try:
                data = await source.read(min(allowed, remaining, CHUNK_SIZE))
                if not data:
                    raise EOFError(f"the source ended {remaining} bytes before the end of the file")

                self._put(data)
                # The transport has the data now, whatever happens to the wait
                sent = len(data)
                await self._drain()
            finally:
                self._limits.upload.add_tokens(allowed - sent)

            remaining -= sent
            on_progress(sent)

    async def finish_sending(self, timeout: float) -> None:
        """Wait until all that was sent is taken, and then for the peer to
        close the connection. It does that when it has the file, and closing
        before it can lose the end

        :param timeout: seconds that the peer has to close it, after which
            nothing is wrong
        :raise ConnectionLost: the connection went before all was taken
        """
        self._writer.transport.set_write_buffer_limits(high=0)
        await self._drain()
        try:
            async with self._clock.timeout(timeout):
                while await self._reader.read(CHUNK_SIZE):
                    pass

        except (TimeoutError, OSError) as exc:
            logger.debug("%s connection was not closed by the peer : %r", self, exc)

    def abort(self, reason: CloseReason = CloseReason.REQUESTED) -> None:
        """Close the connection without waiting for it to finish"""
        self._log_end(reason)
        if not self._writer.is_closing():
            self._writer.close()

    def drop(self) -> None:
        """Close the connection at once, what is buffered is not sent"""
        self._log_end(CloseReason.REQUESTED)
        self._writer.transport.abort()

    def _log_end(self, reason: CloseReason) -> None:
        """The first reason is what ended it"""
        if not self._ended:
            self._ended = True
            logger.debug("%s disconnected : %s", self, reason.value, extra={'reason': reason.name.lower()})

    async def close(self, reason: CloseReason = CloseReason.REQUESTED) -> None:
        self.abort(reason)
        await _finish_closing(self, self._writer, self._clock)

    async def _read_exactly(self, size: int, timeout: float) -> bytes:
        try:
            async with self._clock.timeout(timeout):
                return await self._reader.readexactly(size)
        except TimeoutError as exc:
            self.abort(CloseReason.TIMEOUT)
            raise ConnectionLost(CloseReason.TIMEOUT, "read timed out") from exc
        except asyncio.IncompleteReadError as exc:
            self.abort(CloseReason.EOF)
            raise ConnectionLost(CloseReason.EOF, "the stream ended") from exc
        except OSError as exc:
            self.abort(CloseReason.READ_ERROR)
            raise ConnectionLost(CloseReason.READ_ERROR, str(exc)) from exc

    async def _read_some(self, size: int) -> bytes:
        try:
            async with self._clock.timeout(self._timeout):
                data = await self._reader.read(size)
        except TimeoutError as exc:
            self.abort(CloseReason.TIMEOUT)
            raise ConnectionLost(CloseReason.TIMEOUT, "read timed out") from exc
        except OSError as exc:
            self.abort(CloseReason.READ_ERROR)
            raise ConnectionLost(CloseReason.READ_ERROR, str(exc)) from exc

        if not data:
            self.abort(CloseReason.EOF)
            raise ConnectionLost(CloseReason.EOF, "the stream ended inside the file")

        return data

    async def _send(self, data: bytes) -> None:
        self._put(data)
        await self._drain()

    def _put(self, data: bytes) -> None:
        """Hand data to the transport, which owns it from here on"""
        try:
            self._writer.write(data)
        except OSError as exc:
            self.abort(CloseReason.WRITE_ERROR)
            raise ConnectionLost(CloseReason.WRITE_ERROR, str(exc)) from exc

    async def _drain(self) -> None:
        try:
            async with self._clock.timeout(self._timeout):
                await self._writer.drain()
        except TimeoutError as exc:
            self.abort(CloseReason.TIMEOUT)
            raise ConnectionLost(CloseReason.TIMEOUT, "write timed out") from exc
        except OSError as exc:
            self.abort(CloseReason.WRITE_ERROR)
            raise ConnectionLost(CloseReason.WRITE_ERROR, str(exc)) from exc
