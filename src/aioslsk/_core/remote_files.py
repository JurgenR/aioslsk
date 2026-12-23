"""The files of others, from what the messages of the protocol say about them"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
import os

from .._model.paths import REMOTE_SEPARATOR
from .._model.shares import AudioAttributes, RemoteFile
from ..protocol.primitives import AttributeKey, FileData

__all__ = ['audio_attributes', 'extension_of', 'remote_files']


def extension_of(name: str) -> str:
    """In lower case and without the dot, empty when there is none"""
    return os.path.splitext(name)[1][1:].lower()


def audio_attributes(values: Mapping[int, int]) -> AudioAttributes:
    """The attributes from the numbers that the protocol gives them"""
    vbr = values.get(AttributeKey.VBR.value)
    return AudioAttributes(
        bitrate=values.get(AttributeKey.BITRATE.value),
        duration=values.get(AttributeKey.DURATION.value),
        vbr=None if vbr is None else bool(vbr),
        sample_rate=values.get(AttributeKey.SAMPLE_RATE.value),
        bit_depth=values.get(AttributeKey.BIT_DEPTH.value),
    )


def remote_files(files: Iterable[FileData] | None, directory: str | None = None) -> tuple[RemoteFile, ...]:
    """
    :param directory: what the files are in, ``None`` when their names are
        whole paths
    """
    prefix = '' if directory is None else directory + REMOTE_SEPARATOR
    return tuple(
        RemoteFile(
            prefix + file.filename,
            file.filesize,
            extension_of(file.filename.rpartition(REMOTE_SEPARATOR)[2]),
            audio_attributes({attribute.key: attribute.value for attribute in file.attributes}),
        )
        for file in files or ()
    )
