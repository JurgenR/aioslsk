"""What peers tell us about transfers

Only what concerns our downloads is here. The handlers pass them on to the
controller, they never wait: an attempt, which waits for the peer, is a task of
its own
"""

from __future__ import annotations

import logging

from ..._model.enums import TransferDirection
from ..._transport.connection import MessageConnection
from ..._transport.router import Router
from ...protocol import messages as m
from .attempts import REASON_CANCELLED
from .controller import TransferController
from .record import TransferRecord
from .service import TransferService

__all__ = ['TransferHandlers']

logger = logging.getLogger(__name__)

REQUEST_TO_UPLOAD: int = 1
"""``direction`` of a ``PeerTransferRequest``: the peer sends us a file"""
REASON_NOT_SHARED: str = 'File not shared.'


class TransferHandlers:
    """The owner of the messages of transfers"""

    def __init__(self, service: TransferService, controller: TransferController) -> None:
        self._service: TransferService = service
        self._controller: TransferController = controller

    def register_handlers(self, router: Router) -> None:
        router.register(m.PeerTransferRequest.Request, self._on_transfer_request, owner='transfers')
        router.register(m.PeerTransferQueueFailed.Request, self._on_queue_failed, owner='transfers')
        router.register(m.PeerUploadFailed.Request, self._on_upload_failed, owner='transfers')
        router.register(m.PeerPlaceInQueueReply.Request, self._on_place_in_queue, owner='transfers')

    def _on_transfer_request(self, message: m.PeerTransferRequest.Request, connection: MessageConnection) -> None:
        username = connection.username
        if username is None:
            logger.warning("PeerTransferRequest on a connection that has no user")
            return

        if message.direction != REQUEST_TO_UPLOAD:
            # The peer wants a file of ours, which there is no way to send yet
            self._controller.refuse(connection, message.ticket, REASON_NOT_SHARED)
            return

        record = self._service.find(username, message.filename, TransferDirection.DOWNLOAD)
        if record is None:
            self._controller.refuse(connection, message.ticket, REASON_CANCELLED)
            return

        self._controller.peer_offered(record, message.ticket, message.filesize, connection)

    def _on_queue_failed(self, message: m.PeerTransferQueueFailed.Request, connection: MessageConnection) -> None:
        record = self._download(connection, message.filename)
        if record is not None:
            self._controller.queue_failed(record, message.reason)

    def _on_upload_failed(self, message: m.PeerUploadFailed.Request, connection: MessageConnection) -> None:
        record = self._download(connection, message.filename)
        if record is not None:
            self._controller.upload_failed(record)

    def _on_place_in_queue(self, message: m.PeerPlaceInQueueReply.Request, connection: MessageConnection) -> None:
        record = self._download(connection, message.filename)
        if record is not None:
            self._controller.place_in_queue(record, message.place)

    def _download(self, connection: MessageConnection, filename: str) -> TransferRecord | None:
        if connection.username is None:
            logger.warning("a transfer message on a connection that has no user")
            return None

        record = self._service.find(connection.username, filename, TransferDirection.DOWNLOAD)
        if record is None:
            logger.debug("%s sent news of %s, which is not a download", connection.username, filename)

        return record
