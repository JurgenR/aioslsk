"""Timeouts and sizes of the transport, in seconds and bytes"""

DEFAULT_LISTENING_HOST: str = '0.0.0.0'

SERVER_CONNECT_TIMEOUT: float = 30
SERVER_LOGIN_TIMEOUT: float = 30
SERVER_PING_INTERVAL: float = 5 * 60
SERVER_READ_TIMEOUT: float = SERVER_PING_INTERVAL * 2
"""Idle time after which the server connection is considered dead"""

SERVER_KEEPALIVE_IDLE: int = 10
"""Time without traffic before the operating system checks the connection"""
SERVER_KEEPALIVE_INTERVAL: int = 2
"""Time between two checks when the previous one was not answered"""
SERVER_KEEPALIVE_COUNT: int = 10
"""Unanswered checks after which the connection is considered dead"""

PEER_CONNECT_TIMEOUT: float = 10
"""Direct connection timeout"""
PEER_INDIRECT_CONNECT_TIMEOUT: float = 60
PEER_LATE_CONNECT_TIMEOUT: float = 10
"""Time the other attempt of a race gets once the first one has succeeded"""
PEER_INIT_TIMEOUT: float = 5
"""Time an incoming connection has to send its first message"""
PEER_UNUSED_TIMEOUT: float = 10
"""Time after which a peer connection is closed on which nothing was sent or
received
"""
PEER_READ_TIMEOUT: float = 60
"""Idle time after which a peer or distributed connection is closed"""
NO_ADDRESS: str = '0.0.0.0'
"""What the server answers when it does not know the address of a user"""
SERVER_REQUEST_TIMEOUT: float = 10
"""Time the server has to answer a request, such as the one for the address
of a peer
"""

TRANSFER_TIMEOUT: float = 180
"""Time without data after which a file connection is given up"""
WRITE_TIMEOUT: float = 10
DISCONNECT_TIMEOUT: float = 5

WRITE_HIGH_WATER: int = 1024 * 1024
"""Bytes in the write buffer past which ``send_nowait`` refuses to write"""
PIECE_SIZE: int = 64 * 1024
"""Bytes of a large message that are given to the transport at a time. A peer
has to take one within the read timeout
"""
CHUNK_SIZE: int = 256 * 1024
"""Most bytes a file connection reads or writes in one go"""

MAX_HANDSHAKES: int = 64
"""Incoming connections that may be waiting for their first message at once"""
MAX_CONNECT_REQUESTS: int = 1024
"""Connections the server may ask us to make at once, more are refused"""
MAX_PEER_CONNECTIONS: int = 8
"""Open connections of type ``P`` to one user, more are closed"""

DECODE_BUDGET: int = 2
"""Decodes that run in the decode threads at once, in all connections"""
DECODE_QUEUE: int = 4
"""Large messages that may wait for a decode thread before readers stop"""
DECODE_THRESHOLD: int = 8 * 1024
"""Frame size from which an uncompressed message is decoded in a thread

Measured with ``tools/decode_threshold.py``: the slowest message (a room with
per user statistics) decodes at about 9 KiB per millisecond and the others at
26 to 36 KiB per millisecond, while the hop to a thread and back costs about
0.08 ms. At 8 KiB the loop stalls for 1 ms at most, and the hop is a tenth of
the work it avoids
"""

UPNP_CHECK_INTERVAL: float = 600
"""Longest time between two checks of the port mappings"""
UPNP_LEASE_DURATION: int = 6 * 60 * 60
UPNP_RENEW_MARGIN: float = 60
"""A mapping with less time than this left is renewed"""
UPNP_MIN_CHECK_INTERVAL: float = 30
"""Shortest time between two checks of the port mappings"""
UPNP_SEARCH_TIMEOUT: int = 10
UPNP_MAPPING_SERVICES: tuple[str, ...] = ('WANIPC', 'WANPPP')

FRAME_MEMORY: int = 512 * 1024 * 1024
"""Bytes of frames, in all connections together, that may wait to be decoded"""
MAX_POOL_CONNECTIONS: int = 2048
"""Open connections of type ``P`` in total, more are closed. There are fewer when
the system does not allow this many
"""
FRAME_READ_CHUNK: int = 256 * 1024
"""Most bytes read at a time from a body that is taken in pieces"""
FRAME_PROGRESS_SIZE: int = 64 * 1024
"""Bytes of a frame that a peer has to send within the read timeout"""
