"""What peers tell us about transfers

They are about our downloads, or they ask for files of ours. The handlers pass
them to the matching workflow without waiting. An attempt, which waits for the
peer, is a task of its own
"""

from __future__ import annotations


from ..._model.enums import RejectReason, TransferDirection
from ..._transport.connection import MessageConnection
from ..._transport.router import Router
from ..._util.log import FieldLogger
from ..._util.text import on_one_line
from ...protocol import messages as m
from ..ask import send_if_connected
from .downloads.workflow import Downloads
from .reasons import REASON_CANCELLED, REASON_QUEUED
from .record import TransferRecord
from .service import TransferService
from .uploads.workflow import UploadAnswer, Uploads
from .workflow import refuse

__all__ = ['TransferHandlers']

logger = FieldLogger(__name__)

REQUEST_TO_UPLOAD: int = 1
"""``direction`` of a ``PeerTransferRequest``: the peer sends us a file"""


class TransferHandlers:
    """The owner of the messages of transfers"""

    def __init__(self, service: TransferService, downloads: Downloads, uploads: Uploads) -> None:
        self._service: TransferService = service
        self._downloads = downloads
        self._uploads = uploads

    def register_handlers(self, router: Router) -> None:
        router.register(m.PeerTransferRequest.Request, self._on_transfer_request, owner='transfers')
        router.register(m.PeerTransferQueueFailed.Request, self._on_queue_failed, owner='transfers')
        router.register(m.PeerUploadFailed.Request, self._on_upload_failed, owner='transfers')
        router.register(m.PeerTransferQueue.Request, self._on_upload_request, owner='transfers')
        router.register(m.PeerPlaceInQueueRequest.Request, self._on_place_request, owner='transfers')
        router.register(m.PeerPlaceInQueueReply.Request, self._on_place_in_queue, owner='transfers')

    def _on_transfer_request(self, message: m.PeerTransferRequest.Request, connection: MessageConnection) -> None:
        username = connection.username
        if username is None:
            logger.warning("%s received PeerTransferRequest without a username", connection)
            return

        if message.direction != REQUEST_TO_UPLOAD:
            # An older way to ask for a file of ours. It is never sent on this
            # ticket: we offer it when it is its turn
            answer = self._uploads.upload_requested(username, message.filename)
            if answer is not UploadAnswer.BUSY:
                reason = REASON_QUEUED
                if isinstance(answer, RejectReason):
                    _log_refusal(connection, message.filename, answer)
                    reason = answer.value

                refuse(connection, message.ticket, reason)

            return

        record = self._service.find(username, message.filename, TransferDirection.DOWNLOAD)
        if record is None:
            refuse(connection, message.ticket, REASON_CANCELLED)
            return

        self._downloads.peer_offered(record, message.ticket, message.filesize, connection)

    def _on_upload_request(self, message: m.PeerTransferQueue.Request, connection: MessageConnection) -> None:
        username = connection.username
        if username is None:
            logger.warning("%s received PeerTransferQueue without a username", connection)
            return

        answer = self._uploads.upload_requested(username, message.filename)
        if isinstance(answer, RejectReason):
            _log_refusal(connection, message.filename, answer)
            send_if_connected(
                connection,
                m.PeerTransferQueueFailed.Request(filename=message.filename, reason=answer.value),
                what=f"upload refusal to {username}",
            )

    def _on_place_request(self, message: m.PeerPlaceInQueueRequest.Request, connection: MessageConnection) -> None:
        username = connection.username
        place = None if username is None else self._uploads.place_of_upload(username, message.filename)
        if place is not None:
            send_if_connected(
                connection,
                m.PeerPlaceInQueueReply.Request(filename=message.filename, place=place),
                what=f"queue position to {username}",
            )

    def _on_queue_failed(self, message: m.PeerTransferQueueFailed.Request, connection: MessageConnection) -> None:
        record = self._download(connection, message.filename)
        if record is not None:
            self._downloads.peer_refused(record, message.reason)

    def _on_upload_failed(self, message: m.PeerUploadFailed.Request, connection: MessageConnection) -> None:
        record = self._download(connection, message.filename)
        if record is not None:
            self._downloads.peer_upload_failed(record)

    def _on_place_in_queue(self, message: m.PeerPlaceInQueueReply.Request, connection: MessageConnection) -> None:
        record = self._download(connection, message.filename)
        if record is not None:
            self._downloads.peer_told_place(record, message.place)

    def _download(self, connection: MessageConnection, filename: str) -> TransferRecord | None:
        if connection.username is None:
            logger.warning("%s received transfer message without a username", connection)
            return None

        record = self._service.find(connection.username, filename, TransferDirection.DOWNLOAD)
        if record is None:
            logger.debug(
                "%s ignored transfer message for unknown download %s",
                connection,
                on_one_line(filename),
                extra={'remote_path': filename},
            )

        return record


def _log_refusal(connection: MessageConnection, remote_path: str, reason: RejectReason) -> None:
    logger.debug(
        "%s refused upload of %s : %s",
        connection,
        on_one_line(remote_path),
        reason.value,
        extra={'remote_path': remote_path, 'reason': reason.name.lower()},
    )
