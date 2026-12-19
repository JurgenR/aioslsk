"""Marker base classes that tie a message class to the channel it is used on

The message id to class tables of each channel are built from these in
:mod:`aioslsk.protocol.codec`
"""


class ServerMessage:
    """Messages on the connection to the server

    ``Request`` is what the client sends, ``Response`` is what the server
    sends
    """


class PeerInitializationMessage:
    """The first message on a peer connection

    Either ``PierceFirewall`` or ``PeerInit``
    """


class PeerMessage:
    """Messages on a peer (``P``) connection"""


class DistributedMessage:
    """Messages on a distributed (``D``) connection"""
