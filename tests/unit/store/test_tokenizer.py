"""The terms of the search index, against what ``re.IGNORECASE`` says is equal"""

from collections import defaultdict
import re
import sqlite3
import sys

import pytest

from aioslsk._store import tokenizer
from aioslsk._store.tokenizer import EQUIVALENTS, fingerprint, fold, tokenize

COMBINING_IOTA = '\u0345'
WORD = re.compile(r'[^\W_]')


@pytest.fixture(scope='module')
def characters() -> list[str]:
    return [chr(code) for code in range(sys.maxunicode + 1)]


@pytest.fixture(scope='module')
def cased(characters: list[str]) -> list[str]:
    """Every character that has a relation with another one through its case,
    the others are only equal to themselves
    """
    found = set(EQUIVALENTS) | set(EQUIVALENTS.values())
    for char in characters:
        forms = {char.lower(), char.upper(), char.title(), char.casefold()}
        if forms != {char}:
            found.add(char)
            found.update(form for form in forms if len(form) == 1)

    return sorted(found)


class TestFold:
    def test_it_is_equal_exactly_when_the_expression_says_so(self, cased: list[str]):
        """Both directions count: a pair that only the expression has loses
        results, a pair that only the fold has excludes too much
        """
        haystack = ''.join(cased)
        by_fold: dict[str, set[str]] = defaultdict(set)
        for char in cased:
            by_fold[fold(char)].add(char)

        different = {}
        for char in cased:
            expected = set(re.findall(re.escape(char), haystack, re.IGNORECASE)) - {COMBINING_IOTA}
            if char != COMBINING_IOTA and expected != by_fold[fold(char)]:
                different[char] = (expected, by_fold[fold(char)])

        assert len(cased) > 2500
        assert different == {}

    def test_one_character_stays_one_character(self, characters: list[str]):
        assert [char for char in characters if len(fold(char)) != 1] == []

    def test_a_separator_stays_a_separator_and_a_letter_a_letter(self, characters: list[str]):
        changed = [char for char in characters if bool(WORD.match(char)) != bool(WORD.match(fold(char)))]

        assert changed == []

    def test_folding_again_changes_nothing(self, cased: list[str]):
        assert [char for char in cased if fold(fold(char)) != fold(char)] == []

    @pytest.mark.parametrize('text', ['ΟΔΟΣ', 'οδος', 'οδοσ', 'ΟΔΟσ ΟΔΟΣ'])
    def test_where_a_sigma_stands_does_not_matter(self, text: str):
        assert set(tokenize(text)) == {'οδοσ'}


class TestTokenize:
    @pytest.mark.parametrize(
        ('text', 'terms'),
        [
            ('', []),
            ('- _ .', []),
            ('@@music\\Artist Name\\01 - Track_One.FLAC', ['music', 'artist', 'name', '01', 'track', 'one', 'flac']),
            ("don't stop, don't", ['don', 't', 'stop', 'don', 't']),
            ('Café Straße', ['café', 'straße']),
            ('東京 事変', ['東京', '事変']),
            ('µ-Ziq', ['μ', 'ziq']),
        ],
    )
    def test_a_text_is_split_on_what_is_not_a_letter_or_a_digit(self, text: str, terms: list[str]):
        assert tokenize(text) == terms

    @pytest.mark.parametrize(
        ('name', 'query'),
        [('µ-Ziq', 'μ-ziq'), ('01 - İstanbul.flac', 'istanbul'), ('ΟΔΟΣ ΟΝΕΙΡΩΝ.mp3', 'οδοσ ονειρων')],
    )
    def test_names_are_found_that_lower_case_alone_misses(self, name: str, query: str):
        assert set(tokenize(query)) <= set(tokenize(name))

    def test_a_dotted_capital_i_makes_no_term_of_its_own(self):
        """With one, a search that excludes ``i`` would lose the file"""
        assert tokenize('01 - İstanbul.flac') == ['01', 'istanbul', 'flac']

    def test_a_combining_iota_does_not_become_a_part_of_the_word(self):
        """A search for the letter in front of it finds the name"""
        assert tokenize(f'α{COMBINING_IOTA}') == ['α']
        assert re.search(r'α(?=[\W_]|$)', f'α{COMBINING_IOTA}', re.IGNORECASE)

    def test_a_name_that_is_not_valid_unicode_gives_terms_that_can_be_stored(self):
        terms = tokenize('caf\udce9 live')

        assert terms == ['caf', 'live']
        assert all(term.encode() for term in terms)


def test_the_index_of_sqlite_does_not_split_a_term_again(characters: list[str]):
    """Its own tables of Unicode are of another version than those of Python"""
    connection = sqlite3.connect(':memory:')
    try:
        try:
            connection.execute("CREATE VIRTUAL TABLE terms USING fts5(term, tokenize='ascii')")

        except sqlite3.OperationalError:
            pytest.skip("this SQLite has no FTS5")

        connection.execute("CREATE VIRTUAL TABLE vocabulary USING fts5vocab(terms, 'row')")
        expected = {term for char in characters for term in tokenize(f'a{char}b')}
        connection.executemany("INSERT INTO terms VALUES (?)", ((term,) for term in expected))
        stored = {row[0] for row in connection.execute("SELECT term FROM vocabulary")}

    finally:
        connection.close()

    assert len(expected) > 100_000
    assert stored == expected


class TestFingerprint:
    def test_it_stays_the_same(self):
        assert fingerprint() == fingerprint()

    def test_it_changes_with_unicode(self, monkeypatch: pytest.MonkeyPatch):
        before = fingerprint()
        monkeypatch.setattr(tokenizer.unicodedata, 'unidata_version', '1.0.0')

        assert fingerprint() != before

    def test_it_changes_with_the_version(self, monkeypatch: pytest.MonkeyPatch):
        before = fingerprint()
        monkeypatch.setattr(tokenizer, 'TOKENIZER_VERSION', tokenizer.TOKENIZER_VERSION + 1)

        assert fingerprint() != before

    def test_it_changes_with_the_table(self, monkeypatch: pytest.MonkeyPatch):
        before = fingerprint()
        monkeypatch.setitem(EQUIVALENTS, 'a', 'b')

        assert fingerprint() != before
