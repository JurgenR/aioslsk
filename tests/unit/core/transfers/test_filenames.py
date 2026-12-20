"""The rules for the names of files that peers choose"""

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from aioslsk._model.paths import MAX_NAME_BYTES, sanitize_path_component, split_remote_path

RESERVED = ['CON', 'prn', 'Aux', 'NUL', 'COM1', 'com9', 'LPT3', 'CONIN$', 'conout$', 'COM¹', 'LPT²']


class TestPortable:
    @pytest.mark.parametrize(
        ('name', 'expected'),
        [
            ('track.flac', 'track.flac'),
            ('a:b*c?d.flac', 'a_b_c_d.flac'),
            ('a<b>c"d|e', 'a_b_c_d_e'),
            ('a/b\\c', 'a_b_c'),
            ('tab\there', 'tab_here'),
            ('nul\x00here', 'nul_here'),
            ('del\x7fhere', 'del_here'),
            ('name.', 'name_'),
            ('name. .', 'name___'),
            ('name ', 'name_'),
            ('', '_'),
            ('.', '_'),
            ('..', '__'),
            ('...', '___'),
            ('.hidden', '.hidden'),
            ('\ud800lone', '_lone'),
        ],
    )
    def test_what_changes(self, name: str, expected: str):
        assert sanitize_path_component(name) == expected

    @pytest.mark.parametrize('name', RESERVED)
    def test_the_names_of_devices_get_a_prefix(self, name: str):
        assert sanitize_path_component(name) == '_' + name

    @pytest.mark.parametrize('name', ['con.txt', 'NUL.tar.gz', 'COM1 .x'])
    def test_also_with_an_extension(self, name: str):
        assert sanitize_path_component(name).startswith('_')

    @pytest.mark.parametrize('name', ['CONSOLE', 'COM10', 'LPT', 'aux1', 'xCON'])
    def test_names_that_only_start_like_one_are_kept(self, name: str):
        assert sanitize_path_component(name) == name

    def test_without_the_windows_rules_only_the_separator_and_nul_change(self, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setattr('sys.platform', 'linux')

        assert sanitize_path_component('a:b*c?.', portable=False) == 'a:b*c?.'
        assert sanitize_path_component('CON', portable=False) == 'CON'
        assert sanitize_path_component('a/b\x00c', portable=False) == 'a_b_c'
        assert sanitize_path_component('..', portable=False) == '_'
        assert sanitize_path_component('', portable=False) == '_'

    def test_windows_always_uses_its_own_rules(self, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setattr('sys.platform', 'win32')

        assert sanitize_path_component('a:b', portable=False) == 'a_b'


class TestLength:
    def test_a_long_name_is_cut_to_the_limit(self):
        result = sanitize_path_component('x' * 400)

        assert len(result.encode()) == MAX_NAME_BYTES

    def test_the_extension_is_kept(self):
        result = sanitize_path_component('x' * 400 + '.flac')

        assert result.endswith('.flac')
        assert len(result.encode()) == MAX_NAME_BYTES

    def test_a_cut_is_at_a_character(self):
        result = sanitize_path_component('é' * 200 + '.mp3')

        assert result.endswith('é.mp3')
        assert len(result.encode()) <= MAX_NAME_BYTES
        result.encode()  # valid

    def test_a_long_extension_is_not_one(self):
        result = sanitize_path_component('a.' + 'x' * 400)

        assert len(result.encode()) == MAX_NAME_BYTES

    def test_room_is_left_for_what_comes_later(self):
        result = sanitize_path_component('x' * 400 + '.flac', reserve=20)

        assert len(result.encode()) == MAX_NAME_BYTES - 20

    def test_the_end_after_a_cut_is_fixed(self):
        # The cut leaves a dot at the end, which Windows would drop
        name = 'x' * 253 + '. .y' + 'z' * 100
        result = sanitize_path_component(name)

        assert not result.endswith(('.', ' '))

    def test_a_name_that_is_all_extension(self):
        result = sanitize_path_component('.' + 'x' * 400)

        assert len(result.encode()) <= MAX_NAME_BYTES


class TestRemotePaths:
    def test_the_parts_of_a_path(self):
        assert split_remote_path('@@music\\Artist\\Album\\01.flac') == ['@@music', 'Artist', 'Album', '01.flac']

    def test_empty_parts_go(self):
        assert split_remote_path('\\\\a\\\\b\\') == ['a', 'b']

    def test_a_slash_is_not_a_separator(self):
        assert split_remote_path('a/b\\c') == ['a/b', 'c']


names = st.text(
    alphabet=st.one_of(st.characters(codec=None, exclude_categories=()), st.sampled_from(list('./\\:*?<>| \x00'))),
    max_size=600,
)


class TestProperties:
    @settings(max_examples=300, deadline=None)
    @given(name=names, portable=st.booleans(), reserve=st.integers(0, 60))
    def test_the_result_is_always_one_usable_name(self, name: str, portable: bool, reserve: int):
        result = sanitize_path_component(name, portable=portable, reserve=reserve)

        assert result
        assert result not in ('.', '..')
        assert '/' not in result and '\x00' not in result
        encoded = result.encode('utf-8')  # no lone surrogates
        assert len(encoded) <= MAX_NAME_BYTES - reserve or len(encoded) <= 8

    @settings(max_examples=300, deadline=None)
    @given(name=names)
    def test_the_portable_result_is_valid_on_windows(self, name: str):
        result = sanitize_path_component(name)

        assert not any(c in result for c in '<>:"|?*\\')
        assert not any(ord(c) < 32 for c in result)
        assert not result.endswith(('.', ' '))
        assert result.split('.', 1)[0].rstrip(' ').upper() not in {'CON', 'PRN', 'AUX', 'NUL', 'CONIN$', 'CONOUT$'}

    @settings(max_examples=200, deadline=None)
    @given(name=names)
    def test_a_name_that_was_made_is_not_changed_again(self, name: str):
        once = sanitize_path_component(name)

        assert sanitize_path_component(once) == once
