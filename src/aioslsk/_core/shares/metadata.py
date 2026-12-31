"""The attributes of audio files: reading them, and the bytes that a peer gets"""

from __future__ import annotations

from pathlib import Path
import struct
from typing import BinaryIO

import mutagen
from mutagen.aiff import AIFF
from mutagen.asf import ASF
from mutagen.flac import FLAC, StreamInfo
from mutagen.monkeysaudio import MonkeysAudio
from mutagen.mp3 import MP3, BitrateMode, MPEGInfo
from mutagen.mp4 import MP4
from mutagen.oggflac import OggFLAC
from mutagen.oggopus import OggOpus
from mutagen.oggvorbis import OggVorbis
from mutagen.wave import WAVE
from mutagen.wavpack import WavPack

from ..._model.shares import AudioAttributes
from ...protocol.primitives import AttributeKey
from ..remote_files import audio_attributes

__all__ = [
    'decode_attributes',
    'encode_attributes',
    'mutagen_extractor',
]

EXTRACTOR_VERSION: str = 'aioslsk/1'
"""Changes when the same file gives other attributes than before, the files
are read again then
"""
LOSSY: tuple[type, ...] = (MP3, ASF, OggVorbis, OggOpus)
LOSSLESS: tuple[type, ...] = (FLAC, OggFLAC, WAVE, AIFF, MonkeysAudio, WavPack)
MAX_VALUE: int = 2**32 - 1
MP3_STARTS: tuple[bytes, ...] = (b'ID3', b'\xff\xf2', b'\xff\xf3', b'\xff\xfa', b'\xff\xfb')
"""The first bytes of a file with the name of an MP3 for which mutagen is sure
that it is one: tags or a frame
"""
FLAC_STARTS: tuple[bytes, ...] = (b'fLaC\x00\x00\x00\x22', b'fLaC\x80\x00\x00\x22')
"""The first bytes of a FLAC: its first block has what there is to know, and can
be the last one before the audio
"""
FLAC_INFO_SIZE: int = 34
MP4_SUFFIXES: tuple[str, ...] = ('.m4a', '.m4b', '.mp4')
READ_SIZE: int = 4096
"""Bytes to read at a time. The default of Python can be a lot more, on a network
drive for example
"""

_COUNT = struct.Struct('<I')
_ATTRIBUTE = struct.Struct('<II')


class _UntaggedMP4(MP4):
    """An MP4 of which the tags and the chapters are left alone"""

    MP4Tags = MP4Chapters = staticmethod(lambda atoms, fileobj: None)


class _MutagenExtractor:
    """Reads the attributes with mutagen

    Of an MP3 only the first frames are read, of a FLAC only the first block, and
    an MP4 without its tags. Mutagen reads all the tags as well, with the pictures,
    and that takes most of the time of a scan

    :raise mutagen.MutagenError: the file cannot be read
    """

    version: str = EXTRACTOR_VERSION

    def __call__(self, path: Path) -> AudioAttributes | None:
        attributes = _read_untagged(path)
        if attributes is not None:
            return attributes

        audio = mutagen.File(path)
        # Not whether it is true: a file without tags is empty, and so false
        if audio is None:
            return None

        info = audio.info
        if isinstance(audio, MP4):
            return _of_mp4(info)

        if isinstance(audio, LOSSLESS):
            return _lossless(info)

        if isinstance(audio, LOSSY):
            return _lossy(info)

        return None


mutagen_extractor: _MutagenExtractor = _MutagenExtractor()
"""Reads the attributes of the common audio formats, the default extractor"""


def encode_attributes(attributes: AudioAttributes | None) -> bytes:
    """The attributes as a list of the protocol, empty when there are none"""
    if attributes is None:
        return b''

    values = [
        (AttributeKey.BITRATE, attributes.bitrate),
        (AttributeKey.DURATION, attributes.duration),
        (AttributeKey.VBR, attributes.vbr),
        (AttributeKey.SAMPLE_RATE, attributes.sample_rate),
        (AttributeKey.BIT_DEPTH, attributes.bit_depth),
    ]
    known = [
        _ATTRIBUTE.pack(key.value, int(value)) for key, value in values if value is not None and 0 <= value <= MAX_VALUE
    ]
    return _COUNT.pack(len(known)) + b''.join(known) if known else b''


def decode_attributes(data: bytes | None) -> AudioAttributes:
    """What :func:`encode_attributes` made"""
    if data is None or len(data) == 0:
        return AudioAttributes()

    return audio_attributes(dict(_ATTRIBUTE.iter_unpack(data[_COUNT.size :])))


def _read_untagged(path: Path) -> AudioAttributes | None:
    """The attributes of an MP3, a FLAC or an MP4, without reading its tags

    :return: ``None`` when it takes all of mutagen to read the file, or to tell
        what is wrong with it
    """
    suffix = path.suffix.lower()
    if suffix == '.mp3':
        read = _read_mp3

    elif suffix == '.flac':
        read = _read_flac

    elif suffix in MP4_SUFFIXES:
        read = _read_mp4

    else:
        return None

    try:
        with open(path, 'rb', buffering=READ_SIZE) as file:
            return read(file)

    except (OSError, mutagen.MutagenError):
        return None


def _read_mp3(file: BinaryIO) -> AudioAttributes | None:
    return _lossy(MPEGInfo(file)) if file.read(3).startswith(MP3_STARTS) else None


def _read_flac(file: BinaryIO) -> AudioAttributes | None:
    if file.read(len(FLAC_STARTS[0])) not in FLAC_STARTS:
        return None

    return _lossless(StreamInfo(file.read(FLAC_INFO_SIZE)))


def _read_mp4(file: BinaryIO) -> AudioAttributes | None:
    return _of_mp4(_UntaggedMP4(file).info) if file.read(8).endswith(b'ftyp') else None


def _of_mp4(info: object) -> AudioAttributes:
    """It can have either kind of audio"""
    return _lossless(info) if getattr(info, 'codec', None) == 'alac' else _lossy(info)


def _lossy(info: object) -> AudioAttributes:
    return AudioAttributes(
        bitrate=_number(info, 'bitrate', divisor=1000),
        duration=_number(info, 'length'),
        vbr=_is_variable(info),
    )


def _lossless(info: object) -> AudioAttributes:
    return AudioAttributes(
        duration=_number(info, 'length'),
        sample_rate=_number(info, 'sample_rate'),
        bit_depth=_number(info, 'bits_per_sample'),
    )


def _number(info: object, name: str, *, divisor: int = 1) -> int | None:
    """A value of a file, which is 0 when mutagen does not know it"""
    value = getattr(info, name, None)
    return None if not value else int(value / divisor)


def _is_variable(info: object) -> bool | None:
    # Only an MP3 has it, and only when its header says so
    match getattr(info, 'bitrate_mode', BitrateMode.UNKNOWN):
        case BitrateMode.CBR:
            return False

        case BitrateMode.VBR | BitrateMode.ABR:
            return True

        case _:
            return None
