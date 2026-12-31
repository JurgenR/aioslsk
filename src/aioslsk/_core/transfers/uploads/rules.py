"""Who may have which of our files, and who goes first"""

from __future__ import annotations

from collections.abc import Callable
import os
from typing import BinaryIO, Protocol

from ...._model.enums import BlockFlag, RejectReason, UserStatus
from ...._model.hooks import Allow, Reject, UploadPolicy, UploadRequest
from ...._model.transfers import TransferSnapshot
from ...._model.users import UserSnapshot
from ...._util.log import FieldLogger
from ...._util.tasks import run_to_completion, run_uninterruptible
from ...._util.text import on_one_line
from ...shares.service import LocatedFile
from ...shares.source import NotSharedError

__all__ = ['DefaultUploadPolicy', 'SharedFiles', 'UploadRules']

logger = FieldLogger(__name__)

RANK_PRIVILEGED: int = 100
RANK_FRIEND: int = 5
RANK_ONLINE: int = 1


class SharedFiles(Protocol):
    def resolve(self, remote_path: str, username: str) -> LocatedFile | None:
        """The file, ``None`` when it is not shared with the user"""

    async def open_file(self, located: LocatedFile) -> BinaryIO:
        """Open a file to send it

        :raise NotSharedError: something else is there now
        :raise OSError: it is not there, or cannot be read
        """


class UploadRules:
    """The access to the shares and the policy of the application together

    :param describe: tells what is known about a user
    """

    def __init__(self, shares: SharedFiles, policy: UploadPolicy, describe: Callable[[str], UserSnapshot]) -> None:
        self._shares: SharedFiles = shares
        self._policy: UploadPolicy = policy
        self._describe: Callable[[str], UserSnapshot] = describe

    def has_access(self, username: str, remote_path: str) -> bool:
        """Whether a file is shared with the user, whatever the policy says"""
        return self._shares.resolve(remote_path, username) is not None

    async def open(self, username: str, remote_path: str) -> BinaryIO:
        """Open a file that the user has access to

        :raise NotSharedError: it is not shared with them, or something else is
            there now
        :raise OSError: it is not there, or cannot be read
        """
        found = self._shares.resolve(remote_path, username)
        if found is None:
            raise NotSharedError(f"{remote_path} is not shared with {username}")

        return await self._shares.open_file(found)

    async def check(self, username: str, remote_path: str, source: os.stat_result) -> bool:
        """Look on the disk whether the user could still open a file. The rules
        can be stricter than when it was opened, for what a link leads to too

        :param source: the file that was opened before
        :return: whether that is the file on this place. If not, this says
            nothing about it
        :raise NotSharedError: it is not shared with them any more
        :raise OSError: it is not there, or cannot be read
        """
        file = await run_to_completion(self.open(username, remote_path), discard=lambda file: file.close())
        try:
            return os.path.samestat(os.fstat(file.fileno()), source)

        finally:
            await run_to_completion(run_uninterruptible(None, file.close))

    def judge(self, username: str, remote_path: str) -> UploadRequest | Reject:
        """What the user asks for, or why it is refused. The policy is not
        asked about a file that the user has no access to
        """
        found = self._shares.resolve(remote_path, username)
        if found is None:
            return Reject(RejectReason.FILE_NOT_SHARED)

        request = UploadRequest(username, remote_path, found.local_path, found.file.size)
        try:
            answer = self._policy.allow(request, self._describe(username))

        except Exception:
            logger.exception(
                "upload policy failed for %s, refusing upload of %s",
                username,
                on_one_line(remote_path),
                extra={'username': username, 'remote_path': remote_path},
            )
            return Reject(RejectReason.FILE_NOT_SHARED)

        if isinstance(answer, Allow):
            return request

        if isinstance(answer, Reject):
            return answer

        logger.error(
            "upload policy returned invalid result %r for %s, refusing upload of %s",
            answer,
            username,
            on_one_line(remote_path),
            extra={'username': username, 'remote_path': remote_path},
        )
        return Reject(RejectReason.FILE_NOT_SHARED)

    def is_blocked(self, username: str) -> bool:
        return BlockFlag.UPLOADS in self._describe(username).blocked

    def rank(self, upload: TransferSnapshot) -> int:
        try:
            return self._policy.rank(upload, self._describe(upload.username))

        except Exception:
            logger.exception(
                "upload policy failed to rank upload to %s", upload.username, extra={'username': upload.username}
            )
            return 0


class DefaultUploadPolicy:
    """Everybody who is not blocked can have what they have access to. Users
    with privileges go first, then friends, then who is known to be online
    """

    def allow(self, request: UploadRequest, user: UserSnapshot) -> Allow | Reject:
        # Somebody who is blocked is not told that they are
        return Reject(RejectReason.FILE_NOT_SHARED) if BlockFlag.UPLOADS in user.blocked else Allow()

    def rank(self, upload: TransferSnapshot, user: UserSnapshot) -> int:
        rank = 0
        if user.privileged:
            rank += RANK_PRIVILEGED

        if user.friend:
            rank += RANK_FRIEND

        if user.status in (UserStatus.ONLINE, UserStatus.AWAY):
            rank += RANK_ONLINE

        return rank
