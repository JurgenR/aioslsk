import re


DEFAULT_LISTENING_HOST: str = '0.0.0.0'
DEFAULT_PARENT_MIN_SPEED: int = 1
DEFAULT_PARENT_SPEED_RATIO: int = 50
DEFAULT_WISHLIST_INTERVAL: int = 600
DEFAULT_READ_TIMEOUT: float = 60
PEER_ADDRESS_TIMEOUT: float = 10
"""Timeout waiting for the server to return the address of a peer"""
PEER_CONNECT_TIMEOUT: float = 10
"""Direct connection timeout"""
PEER_INDIRECT_CONNECT_TIMEOUT: float = 60
"""Indirect connection timeout"""
PEER_LATE_CONNECT_TIMEOUT: float = 10
"""Timeout for the indirect connection after the direct connection to the same
peer was successful
"""
PEER_INIT_TIMEOUT: float = 5
"""Timeout waiting for the initialization message (PeerInit or PeerPierceFirewall)
on an accepted connection
"""
PEER_FIRST_MESSAGE_TIMEOUT: float = 10
"""Timeout waiting for the first message on a peer (P) connection after it has
been initialized. Once a message is sent or received the PEER_READ_TIMEOUT is
used
"""
PEER_READ_TIMEOUT: float = 60
"""Timeout waiting for message on a peer or distributed connection"""
TRANSFER_TIMEOUT: float = 180
"""Timeout waiting for new data on a file connection"""
TRANSFER_REPLY_TIMEOUT = 30
SERVER_CONNECT_TIMEOUT: float = 30
SERVER_LOGIN_TIMEOUT: float = 30
SERVER_PING_INTERVAL: float = 5 * 60
SERVER_KEEPALIVE_IDLE: int = 10
"""Seconds without traffic before checking if the connection is still alive"""
SERVER_KEEPALIVE_INTERVAL: int = 2
"""Seconds between checks if the previous check was not answered"""
SERVER_KEEPALIVE_COUNT: int = 10
"""Amount of unanswered checks after which the connection is seen as broken"""
DISCONNECT_TIMEOUT: float = 5
MAX_MESSAGE_SIZE: int = 448 * 1024 * 1024
"""Maximum size of a received message in bytes. This needs to be large enough
for users sharing a lot of files
"""
MAX_SMALL_MESSAGE_SIZE: int = 16 * 1024
"""Maximum size in bytes of messages received during peer initialization and on
distributed connections
"""
MAX_DECOMPRESSED_SIZE: int = 1024 * 1024 * 1024
"""Maximum size in bytes of the decompressed contents of a message"""
MAX_LOGGED_DATA_SIZE: int = 100
"""Maximum amount of bytes of a message to include in logs and errors"""
PATH_SEPERATOR_PATTERN = re.compile(r"[\\/]+")
"""Pattern for splitting/normalizing remote paths"""
UPNP_DEFAULT_CHECK_INTERVAL: int = 600
UPNP_DEFAULT_LEASE_DURATION: int = 6 * 60 * 60
UPNP_DEFAULT_SEARCH_TIMEOUT: int = 10
UPNP_MAPPING_SERVICES: list[str] = ["WANIPC", "WANPPP"]
POTENTIAL_PARENTS_CACHE_SIZE: int = 20
"""Maximum amount of potential parents stored"""
DISTRIBUTED_SEARCH_CODE: int = 0x31
"""Code at the start of distributed search requests"""
PARENT_SEARCH_TIMEOUT: float = 60
"""Timeout waiting for a search request from the distributed parent"""
PARENT_SEARCH_CHECK_INTERVAL: float = 30
"""Interval at which to check if the distributed parent has timed out"""
DEFAULT_COMMAND_TIMEOUT: float = 10
MIN_TRANSFER_MGMT_INTERVAL: float = 0.05
MAX_TRANSFER_MGMT_INTERVAL: float = 0.25
RETRY_DOWNLOADS_CHECK_INTERVAL: float = 30
"""Interval at which to check if downloads that were denied or for which the
request failed can be requested again
"""
QUEUE_RETRY_MIN_DELAY: float = 60
"""Time before a download is requested again after the request failed. Doubles
for each following attempt
"""
QUEUE_RETRY_MAX_DELAY: float = 30 * 60
"""Maximum time before a download is requested again after the request failed"""
DENIED_DOWNLOADS_RETRY_DELAY: float = 10 * 60
"""Minimum time before denied downloads are requested again from a user that is
not uploading anything to us
"""
DENIED_DOWNLOADS_MIN_BATCH_SIZE: int = 5
"""Minimum amount of denied downloads to request again at the same time"""
