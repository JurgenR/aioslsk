"""Reading a shared directory from disk, to run in a thread

The files come one folder at a time, as they go into the index. What cannot be
shared is reported with the folder that it is in

What is shared follows from where a file really is. When a symbolic link leads
into another shared directory, or into something that is excluded, it is not
followed: the file would get the access of the link instead of its own. Folders
are compared by what they are on disk and not by their path, which can be
written in more than one way
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Iterator, Sequence
from dataclasses import dataclass, field
import os
from pathlib import Path
import stat
import sys

from ..._model.shares import ScanIssue
from ..._store.shares_index import ScannedFile
from .exclude import Exclusions
from .layout import SEPARATOR, remote_name

__all__ = ['WalkedFolder', 'is_hidden', 'is_unmounted', 'mount_of', 'name_key', 'walk']


Identity = tuple[int, int]
"""A folder on disk, by device and inode"""


@dataclass(slots=True)
class WalkedFolder:
    """What there is directly in a folder

    :param folder: the folder inside the share as others see it
    :param readable: whether it could be read. If not, nothing is known about
        what is in it, at any depth
    """

    folder: str
    readable: bool = True
    files: list[ScannedFile] = field(default_factory=list)
    unknown: list[str] = field(default_factory=list)
    """Paths inside the share of what is there and could not be looked at"""
    excluded: int = 0
    """Files and folders that a rule excludes"""
    issues: list[ScanIssue] = field(default_factory=list)
    only: frozenset[str] | None = None
    """The names that were looked at, by their :func:`name_key`. ``None`` is
    everything in the folder
    """
    empty: bool = False
    """There is nothing in it at all, also nothing that is excluded"""


@dataclass(frozen=True, slots=True)
class _Folder:
    """A folder that is still to be read

    :param real: where it is after following the links
    :param linked: a link was followed to get here
    :param around: the folders that it is in, and itself
    """

    parts: tuple[str, ...]
    remote: str
    path: Path
    real: Path
    linked: bool
    around: frozenset[Identity]


def walk(
    directory: Path,
    others: Collection[Path],
    exclusions: Exclusions,
    *,
    follow_symlinks: bool,
    stopped: Callable[[], bool],
    only: Collection[Sequence[str]] | None = None,
) -> Iterator[WalkedFolder]:
    """Read a shared directory, a folder before the folders in it

    :param others: the other shared directories
    :param only: read only these files and folders, with everything in them,
        each as the names on the way to it. The folders that they are in are
        given as well, with what was looked at
    :param stopped: asked before every file. When it says so the walk ends,
        also in the middle of a folder, which is not given then
    :raise OSError: the directory itself cannot be read
    """
    root = _identity(directory)
    walker = _Walker(root, others, exclusions, follow_symlinks, stopped)
    wanted = None if only is None else {tuple(map(name_key, parts)) for parts in only}
    pending = [_Folder((), '', directory, directory.resolve(), False, frozenset({root}))]
    while pending:
        folder = pending.pop()
        try:
            entries = _read(folder.path)

        except OSError as exc:
            if not folder.parts:
                raise

            yield WalkedFolder(folder.remote, readable=False, issues=[_issue(folder.path, exc)])
            continue

        empty = not entries
        names = None if wanted is None else _wanted_in(folder, wanted)
        if names is not None:
            entries = [entry for entry in entries if name_key(entry.name) in names]

        result = walker.read(folder, entries, pending)
        if result is None:
            return

        result.only = names
        result.empty = empty
        yield result


def mount_of(directory: Path) -> str | None:
    """Where the disk is mounted that a directory is on. ``None`` when that
    cannot be told
    """
    try:
        real = directory.resolve()
        mount = next((str(path) for path in (real, *real.parents) if os.path.ismount(path)), None)
        if mount is not None:
            mount.encode()

    except (OSError, UnicodeEncodeError):
        # The path can have bytes that are no text, which cannot be stored
        return None

    return mount


def is_unmounted(directory: Path, mount: str) -> bool:
    """Whether the disk that a directory was on is gone, and what is there now
    is what the disk covered

    :param mount: what :func:`mount_of` gave before. Another disk can be
        mounted there now, which is not noticed
    """
    # A link can lead to another place by now, which somebody chose
    return not os.path.ismount(mount) and directory.resolve().is_relative_to(mount)


class _Walker:
    """What is the same for every folder of a walk"""

    def __init__(
        self,
        root: Identity,
        others: Collection[Path],
        exclusions: Exclusions,
        follow_symlinks: bool,
        stopped: Callable[[], bool],
    ) -> None:
        self._root: Identity = root
        self._others: frozenset[Path] = frozenset(others)
        self._other_roots: dict[Identity, Path] = {}
        for other in others:
            try:
                self._other_roots[_identity(other)] = other

            except OSError:
                # It is not there, so nothing of it can be found either
                continue

        self._exclusions: Exclusions = exclusions
        self._follow_symlinks: bool = follow_symlinks
        self._stopped: Callable[[], bool] = stopped

    def read(self, folder: _Folder, entries: list[os.DirEntry[str]], pending: list[_Folder]) -> WalkedFolder | None:
        """Sort out what is in a folder, ``None`` when the walk is stopped"""
        result = WalkedFolder(folder.remote)
        names: dict[bool, set[str]] = {True: set(), False: set()}
        folders: list[_Folder] = []
        # A name that is given to others as it is goes before one that is
        # changed into the same
        for entry in sorted(entries, key=lambda entry: (remote_name(entry.name) != entry.name, entry.name)):
            if self._stopped():
                return None

            path = folder.path / entry.name
            if path in self._others:
                # It has its own scan
                continue

            try:
                self._read_entry(folder, entry, path, names, folders, result)

            except OSError as exc:
                result.issues.append(_issue(path, exc))
                if not isinstance(exc, FileNotFoundError):
                    name = remote_name(entry.name)
                    result.unknown.append(f'{folder.remote}{SEPARATOR}{name}' if folder.parts else name)

        # Taken from the end
        pending.extend(reversed(folders))
        return result

    def _read_entry(
        self,
        folder: _Folder,
        entry: os.DirEntry[str],
        path: Path,
        names: dict[bool, set[str]],
        folders: list[_Folder],
        result: WalkedFolder,
    ) -> None:
        parts = (*folder.parts, entry.name)
        # Only Windows gives this without asking the disk
        hidden = sys.platform == 'win32' and is_hidden(entry.stat(follow_symlinks=False))
        if self._exclusions.why_entry(parts, path, hidden=hidden) is not None:
            result.excluded += 1
            return

        if not _is_unicode(entry.name):
            result.issues.append(ScanIssue(path, "the name is not valid unicode"))
            return

        link = _is_link(entry)
        if link and not self._follow_symlinks:
            return

        # Of what a link leads to
        info = path.stat()
        is_folder = stat.S_ISDIR(info.st_mode)
        if not is_folder and not stat.S_ISREG(info.st_mode):
            return

        real = path.resolve(strict=True) if link else folder.real / entry.name
        linked = folder.linked or link
        identity = (info.st_dev, info.st_ino)
        reason = self._shared_itself(real) if link else None
        if is_folder and identity in self._other_roots and identity != self._root:
            reason = f"it is {self._other_roots[identity]}, which is shared itself"

        if reason is None and linked:
            reason = self._exclusions.why_place(real)

        if reason is not None:
            result.issues.append(ScanIssue(path, reason))
            return

        if is_folder and identity in folder.around:
            result.issues.append(ScanIssue(path, "it leads to a folder that it is in"))
            return

        name = remote_name(entry.name)
        if name in names[is_folder]:
            result.issues.append(ScanIssue(path, f"there is another one that others see as {name!r}"))
            return

        names[is_folder].add(name)
        if is_folder:
            remote = f'{folder.remote}{SEPARATOR}{name}' if folder.parts else name
            folders.append(_Folder(parts, remote, path, real, linked, folder.around | {identity}))
            return

        result.files.append(scanned_file(folder.parts, folder.remote, entry.name, info))

    def _shared_itself(self, real: Path) -> str | None:
        """Why something that a link leads to is not shared, because it is in
        another shared directory
        """
        for folder in real.parents:
            identity = _identity(folder)
            if identity == self._root:
                return None

            if identity in self._other_roots:
                return f"it is in {self._other_roots[identity]}, which is shared itself"

        return None


def scanned_file(parts: Collection[str], folder: str, name: str, info: os.stat_result) -> ScannedFile:
    """A file as the index has it

    :param parts: the names of the folders on disk between the share and it
    :param folder: the same as others see it
    :param name: the name on disk
    """
    local_folder = os.sep.join(parts)
    remote = remote_name(name)
    return ScannedFile(
        folder,
        remote,
        info.st_size,
        info.st_mtime_ns,
        local_folder=None if local_folder.replace(os.sep, SEPARATOR) == folder else local_folder,
        local_name=None if name == remote else name,
    )


def name_key(name: str) -> str:
    """The same for names that are the same file for others or for the system"""
    return os.path.normcase(remote_name(name))


def _wanted_in(folder: _Folder, wanted: Collection[tuple[str, ...]]) -> frozenset[str] | None:
    """What to look at in a folder, ``None`` when that is everything"""
    parts = tuple(map(name_key, folder.parts))
    names: set[str] = set()
    for path in wanted:
        if parts[: len(path)] == path:
            return None

        if path[: len(parts)] == parts:
            names.add(path[len(parts)])

    return frozenset(names)


def _read(path: Path) -> list[os.DirEntry[str]]:
    with os.scandir(path) as entries:
        return list(entries)


def _identity(path: Path) -> Identity:
    info = path.stat()
    return info.st_dev, info.st_ino


def _issue(path: Path, exc: OSError) -> ScanIssue:
    return ScanIssue(path, exc.strerror or str(exc))


def _is_link(entry: os.DirEntry[str]) -> bool:
    # Only Windows gives this without asking the disk
    return is_link(entry.stat(follow_symlinks=False)) if sys.platform == 'win32' else entry.is_symlink()


def is_link(info: os.stat_result) -> bool:
    """Whether something leads somewhere else

    :param info: of the thing itself, not of what it leads to
    """
    if sys.platform == 'win32':
        # A junction leads somewhere else too, but it is not a symbolic link
        return info.st_reparse_tag in (stat.IO_REPARSE_TAG_SYMLINK, stat.IO_REPARSE_TAG_MOUNT_POINT)

    return stat.S_ISLNK(info.st_mode)


def is_hidden(info: os.stat_result) -> bool:
    """Whether the system hides a file, other than by its name"""
    if sys.platform == 'win32':
        return bool(info.st_file_attributes & stat.FILE_ATTRIBUTE_HIDDEN)

    return False


def _is_unicode(name: str) -> bool:
    try:
        name.encode('utf-8')

    except UnicodeEncodeError:
        return False

    return True
