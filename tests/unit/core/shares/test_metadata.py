"""The attributes of audio files"""

import io
from pathlib import Path
import shutil
import struct
import wave

import mutagen
from mutagen.flac import FLAC, Picture
from mutagen.id3 import APIC, ID3
from mutagen.mp4 import MP4, MP4Cover, MP4Tags
import pytest

from aioslsk._core.shares.metadata import decode_attributes, encode_attributes, mutagen_extractor
from aioslsk._model.shares import AudioAttributes

RESOURCES = Path(__file__).parents[2] / 'resources'
SHARED = RESOURCES / 'shared'


@pytest.mark.parametrize(
    'path, expected',
    [
        ('Kevin_MacLeod-Galway.mp3', AudioAttributes(bitrate=128, duration=15, vbr=False)),
        ('Hot_Test_Album/CD01/01-Hot_Artist-Hot_Test_Song.mp3', AudioAttributes(bitrate=205, duration=3, vbr=True)),
        # Without tags, and without a header that says how the bitrate goes
        ('Cool_Test_Album/Strange_Drone_Impact.mp3', AudioAttributes(bitrate=256, duration=6)),
        ('Kevin_MacLeod-Galway.flac', AudioAttributes(duration=15, sample_rate=44100, bit_depth=16)),
    ],
)
def test_the_attributes_of_a_file(path: str, expected: AudioAttributes):
    assert mutagen_extractor(SHARED / path) == expected


class TestMp3:
    @pytest.fixture
    def mp3(self, tmp_path: Path) -> Path:
        path = tmp_path / 'a.MP3'
        shutil.copy(SHARED / 'Kevin_MacLeod-Galway.mp3', path)
        return path

    @pytest.mark.parametrize(
        'path, expected',
        [
            ('Kevin_MacLeod-Galway.mp3', AudioAttributes(bitrate=128, duration=15, vbr=False)),
            ('Hot_Test_Album/CD01/01-Hot_Artist-Hot_Test_Song.mp3', AudioAttributes(bitrate=205, duration=3, vbr=True)),
            ('Cool_Test_Album/Strange_Drone_Impact.mp3', AudioAttributes(bitrate=256, duration=6)),
        ],
    )
    def test_the_tags_are_not_read(self, path: str, expected: AudioAttributes, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setattr(mutagen, 'File', None)

        assert mutagen_extractor(SHARED / path) == expected

    def test_a_large_picture_is_skipped(self, mp3: Path, monkeypatch: pytest.MonkeyPatch):
        tags = ID3(mp3)
        tags.add(APIC(mime='image/png', type=3, data=b'\xff\xfb\x90\x00' * 500_000))
        tags.save(mp3)
        monkeypatch.setattr(mutagen, 'File', None)

        assert mutagen_extractor(mp3) == AudioAttributes(bitrate=128, duration=15, vbr=False)

    def test_a_file_that_is_something_else(self, mp3: Path):
        """Its name is wrong, and what is in it looks like the frames of an MP3"""
        with wave.open(str(mp3), 'wb') as file:
            file.setparams((1, 2, 8000, 0, 'NONE', ''))
            file.writeframes((b'\xff\xfb\x90\x00' + bytes(413)) * 100)

        assert mutagen_extractor(mp3) == AudioAttributes(duration=2, sample_rate=8000, bit_depth=16)

    @pytest.mark.parametrize('data', [b'', b'ID3', b'\xff\xfb' + bytes(5000)])
    def test_a_file_that_is_broken(self, mp3: Path, data: bytes):
        mp3.write_bytes(data)

        with pytest.raises(mutagen.MutagenError):
            mutagen_extractor(mp3)

    def test_a_file_that_is_gone(self, tmp_path: Path):
        with pytest.raises(mutagen.MutagenError):
            mutagen_extractor(tmp_path / 'a.mp3')


class TestFlac:
    @pytest.fixture
    def flac(self, tmp_path: Path) -> Path:
        path = tmp_path / 'a.FLAC'
        shutil.copy(SHARED / 'Kevin_MacLeod-Galway.flac', path)
        return path

    def test_the_tags_are_not_read(self, flac: Path, monkeypatch: pytest.MonkeyPatch):
        picture = Picture()
        picture.data = bytes(2_000_000)
        audio = FLAC(flac)
        audio.add_picture(picture)
        audio.save()
        monkeypatch.setattr(mutagen, 'File', None)

        assert mutagen_extractor(flac) == AudioAttributes(duration=15, sample_rate=44100, bit_depth=16)

    def test_the_tags_of_an_mp3_are_in_front(self, flac: Path):
        """Some programs put them there, it is still a FLAC"""
        ID3().save(flac)
        assert flac.read_bytes().startswith(b'ID3')

        assert mutagen_extractor(flac) == AudioAttributes(duration=15, sample_rate=44100, bit_depth=16)

    @pytest.mark.parametrize('size', [0, 4, 8, 20, 41])
    def test_a_file_that_is_cut_short(self, flac: Path, size: int):
        flac.write_bytes(flac.read_bytes()[:size])

        with pytest.raises(mutagen.MutagenError):
            mutagen_extractor(flac)

    def test_a_file_that_is_gone(self, tmp_path: Path):
        with pytest.raises(mutagen.MutagenError):
            mutagen_extractor(tmp_path / 'a.flac')


def test_a_wave_file_without_tags(tmp_path: Path):
    path = tmp_path / 'a.wav'
    with wave.open(str(path), 'wb') as file:
        file.setparams((1, 2, 8000, 0, 'NONE', ''))
        file.writeframes(bytes(2 * 8000 * 2))

    assert mutagen_extractor(path) == AudioAttributes(duration=2, sample_rate=8000, bit_depth=16)


class TestMp4:
    @pytest.fixture
    def mp4(self, tmp_path: Path) -> Path:
        path = tmp_path / 'a.M4A'
        shutil.copy(RESOURCES / 'mp4' / 'aac.m4a', path)
        return path

    @pytest.mark.parametrize('suffix', ['.m4a', '.m4b', '.mp4', '.other'])
    @pytest.mark.parametrize(
        'name, expected',
        [
            ('aac.m4a', AudioAttributes(bitrate=32, duration=2)),
            ('alac.m4a', AudioAttributes(duration=2, sample_rate=44100, bit_depth=16)),
        ],
    )
    def test_the_attributes_are_those_of_the_codec(
        self, tmp_path: Path, name: str, suffix: str, expected: AudioAttributes
    ):
        path = tmp_path / f'a{suffix}'
        shutil.copy(RESOURCES / 'mp4' / name, path)

        assert mutagen_extractor(path) == expected

    def test_the_tags_are_not_read(self, mp4: Path, monkeypatch: pytest.MonkeyPatch):
        audio = MP4(mp4)
        audio['covr'] = [MP4Cover(bytes(2_000_000))]
        audio.save()
        monkeypatch.setattr(mutagen, 'File', None)
        monkeypatch.setattr(MP4Tags, '__init__', None)

        assert mutagen_extractor(mp4) == AudioAttributes(bitrate=32, duration=2)

    @pytest.mark.parametrize('size', [8, 40, 600])
    def test_a_file_that_is_cut_short(self, mp4: Path, size: int):
        mp4.write_bytes(mp4.read_bytes()[:size])

        with pytest.raises(mutagen.MutagenError):
            mutagen_extractor(mp4)

    def test_a_file_that_is_something_else(self, mp4: Path):
        shutil.copy(SHARED / 'Kevin_MacLeod-Galway.mp3', mp4)

        assert mutagen_extractor(mp4) == AudioAttributes(bitrate=128, duration=15, vbr=False)


def test_a_file_that_is_not_audio(tmp_path: Path):
    path = tmp_path / 'a.txt'
    path.write_text('hello')

    assert mutagen_extractor(path) is None


def test_a_file_that_is_broken(tmp_path: Path):
    path = tmp_path / 'a.flac'
    path.write_bytes(b'fLaC' + bytes(10))

    with pytest.raises(mutagen.MutagenError):
        mutagen_extractor(path)


class TestEncoding:
    @pytest.mark.parametrize(
        'attributes',
        [
            AudioAttributes(320, 200, False),
            AudioAttributes(320, 200, True, 44100, 16),
            AudioAttributes(duration=0),
            AudioAttributes(),
        ],
    )
    def test_it_comes_back(self, attributes: AudioAttributes):
        assert decode_attributes(encode_attributes(attributes)) == attributes

    def test_the_bytes_are_those_of_the_protocol(self):
        data = io.BytesIO(encode_attributes(AudioAttributes(bitrate=128, vbr=True, bit_depth=16)))

        assert struct.unpack('<7I', data.read()) == (3, 0, 128, 2, 1, 5, 16)

    def test_nothing_is_empty(self):
        assert encode_attributes(None) == encode_attributes(AudioAttributes()) == b''
        assert decode_attributes(None) == AudioAttributes()

    def test_a_value_that_does_not_fit_is_left_out(self):
        attributes = AudioAttributes(bitrate=2**32, duration=-1, sample_rate=2**32 - 1)

        assert decode_attributes(encode_attributes(attributes)) == AudioAttributes(sample_rate=2**32 - 1)
