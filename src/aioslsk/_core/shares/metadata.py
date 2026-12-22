"""The attributes of audio files: reading them, and the bytes that a peer gets"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
import struct

import mutagen
from mutagen.aiff import AIFF
from mutagen.asf import ASF
from mutagen.flac import FLAC
from mutagen.monkeysaudio import MonkeysAudio
from mutagen.mp3 import MP3, BitrateMode
from mutagen.mp4 import MP4
from mutagen.oggflac import OggFLAC
from mutagen.oggopus import OggOpus
from mutagen.oggvorbis import OggVorbis
from mutagen.wave import WAVE
from mutagen.wavpack import WavPack

from ..._model.shares import AudioAttributes
from ...protocol.primitives import AttributeKey

__all__ = [
    'audio_attributes',
    'decode_attributes',
    'encode_attributes',
    'mutagen_extractor',
]

EXTRACTOR_VERSION: str = 'aioslsk/1'
"""Changes when the same file gives other attributes than before, the files
are read again then
"""
LOSSY: tuple[type, ...] = (MP3, MP4, ASF, OggVorbis, OggOpus)
LOSSLESS: tuple[type, ...] = (FLAC, OggFLAC, WAVE, AIFF, MonkeysAudio, WavPack)
MAX_VALUE: int = 2**32 - 1

_COUNT = struct.Struct('<I')
_ATTRIBUTE = struct.Struct('<II')


class _MutagenExtractor:
    """Reads the attributes with mutagen

    :raise mutagen.MutagenError: the file cannot be read
    """

    version: str = EXTRACTOR_VERSION

    def __call__(self, path: Path) -> AudioAttributes | None:
        audio = mutagen.File(path)
        # Not whether it is true: a file without tags is empty, and so false
        if audio is None:
            return None

        info = audio.info
        if isinstance(audio, LOSSLESS) or getattr(info, 'codec', None) == 'alac':
            return AudioAttributes(
                duration=_number(info, 'length'),
                sample_rate=_number(info, 'sample_rate'),
                bit_depth=_number(info, 'bits_per_sample'),
            )

        if isinstance(audio, LOSSY):
            return AudioAttributes(
                bitrate=_number(info, 'bitrate', divisor=1000),
                duration=_number(info, 'length'),
                vbr=_is_variable(info),
            )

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
