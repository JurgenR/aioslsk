"""What peers tell us about transfers

Only what concerns our downloads is here. The handlers decide and start work,
they never wait: an attempt, which waits for the peer, is a task of its own
"""

from __future__ import annotations

import logging

from ..._model.enums import AttemptStep, TransferDirection, TransferState
from ..._transport.connection import MessageConnection
from ..._transport.errors import ConnectionLost
from ..._transport.router import Router
from ...protocol import messages as m
from .attempts import REASON_CANCELLED, REASON_COMPLETE, REASON_QUEUED, AttemptRegistry
from .record import TransferRecord
from .requester import DownloadRequester
from .service import TransferService

__all__ = ['TransferHandlers']

logger = logging.getLogger(__name__)

REQUEST_TO_UPLOAD: int = 1
"""``direction`` of a ``PeerTransferRequest`` in which the peer sends us a file"""
REASON_NOT_SHARED: str = 'File not shared.'

# What a peer is told when it is ready to send a file in a state of ours
REFUSALS: dict[TransferState, str] = {
    TransferState.PAUSED: REASON_CANCELLED,
    TransferState.ABORTED: REASON_CANCELLED,
    TransferState.FAILED: REASON_CANCELLED,
    TransferState.COMPLETE: REASON_COMPLETE,
}


class TransferHandlers:
    """The owner of the messages of transfers"""

    def __init__(self, service: TransferService, attempts: AttemptRegistry, requester: DownloadRequester) -> None:
        self._service: TransferService = service
        self._attempts: AttemptRegistry = attempts
        self._requester: DownloadRequester = requester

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
            self._refuse(connection, message.ticket, REASON_NOT_SHARED)
            return

        record = self._service.find(username, message.filename, TransferDirection.DOWNLOAD)
        if record is None:
            self._refuse(connection, message.ticket, REASON_CANCELLED)
            return

        if record.state in REFUSALS:
            self._refuse(connection, message.ticket, REFUSALS[record.state])
            return

        if record.state is TransferState.QUEUED:
            if message.filesize is None:
                logger.warning("%s offers %s without a size", username, message.filename)
                self._refuse(connection, message.ticket, REASON_CANCELLED)
                return

            if not self._attempts.has_room(username):
                # The peer keeps the file queued for us and offers it again
                self._refuse(connection, message.ticket, REASON_QUEUED)
                return

            if self._attempts.start_download(record, message.ticket, message.filesize, connection) is None:
                logger.debug("%s offers %s with ticket %d, which is in use", username, message.filename, message.ticket)
            return

        # Busy: the try in progress goes on
        attempt = self._attempts.get(record)
        if attempt is None or attempt.ticket == message.ticket:
            return  # a resend, or the end of an attempt that is about to be told

        if record.step is AttemptStep.TRANSFERRING:
            self._refuse(connection, message.ticket, REASON_QUEUED)
        else:
            logger.debug("ignoring the offer of %s from %s : a try is in progress", message.filename, username)

    def _on_queue_failed(self, message: m.PeerTransferQueueFailed.Request, connection: MessageConnection) -> None:
        record = self._download(connection, message.filename)
        if record is not None:
            self._requester.queue_failed(record, message.reason)

    def _on_upload_failed(self, message: m.PeerUploadFailed.Request, connection: MessageConnection) -> None:
        record = self._download(connection, message.filename)
        if record is not None:
            self._requester.upload_failed(record)

    def _on_place_in_queue(self, message: m.PeerPlaceInQueueReply.Request, connection: MessageConnection) -> None:
        record = self._download(connection, message.filename)
        if record is not None:
            self._requester.place_in_queue(record, message.place)

    def _download(self, connection: MessageConnection, filename: str) -> TransferRecord | None:
        if connection.username is None:
            logger.warning("a transfer message on a connection that has no user")
            return None

        record = self._service.find(connection.username, filename, TransferDirection.DOWNLOAD)
        if record is None:
            logger.debug("%s sent news of %s, which is not a download", connection.username, filename)

        return record

    def _refuse(self, connection: MessageConnection, ticket: int, reason: str) -> None:
        try:
            connection.send_nowait(m.PeerTransferReply.Request(ticket=ticket, allowed=False, reason=reason))
        except ConnectionLost:
            logger.debug("could not refuse ticket %d", ticket)
