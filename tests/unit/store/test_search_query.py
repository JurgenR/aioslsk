"""Reading a query, and what the index is asked for"""

import pytest

from aioslsk._store.search_query import MAX_PLAN_TERMS, SearchPlan, SearchQuery, matcher, plan


class TestParse:
    def test_the_kinds_of_terms(self):
        query = SearchQuery.parse('Some *thing -else AC/DC')

        assert query == SearchQuery(('Some', 'AC/DC'), ('thing',), ('else',))

    def test_a_term_without_a_letter_or_digit_is_left_out(self):
        assert SearchQuery.parse('- * _ !! *- -* a') == SearchQuery(('a',))

    @pytest.mark.parametrize('text', ['', '   ', '-mp3', '-', '*'])
    def test_a_query_that_asks_for_nothing(self, text: str):
        assert not SearchQuery.parse(text).asks


class TestPlan:
    def test_a_term_is_split_in_its_words(self):
        assert plan(SearchQuery.parse('AC/DC')) == SearchPlan(('ac', 'dc'), (), ())

    def test_a_wildcard_is_for_the_word_it_touches(self):
        assert plan(SearchQuery.parse('*mix-one')) == SearchPlan(('one',), ('mix',), ())
        assert plan(SearchQuery.parse('*-mix')) == SearchPlan(('mix',), (), ())

    def test_only_an_exclusion_of_one_whole_word_selects(self):
        assert plan(SearchQuery.parse('a -Foo -foo! -b/c')).excluded == ('foo',)

    def test_a_query_that_excludes_what_it_asks_for(self):
        assert plan(SearchQuery.parse('mp3 -MP3')).impossible
        assert not plan(SearchQuery.parse('mp3 -flac')).impossible

    def test_a_long_query_selects_with_its_first_terms(self):
        asked = plan(SearchQuery.parse(' '.join(f'a{n}' for n in range(500))))

        assert len(asked.exact) == MAX_PLAN_TERMS


@pytest.mark.parametrize(
    'query, path, expected',
    [
        ('song', 'Artist\\Song.mp3', True),
        ('son', 'Artist\\Song.mp3', False),
        ('*ong', 'Artist\\Song.mp3', True),
        ('*son', 'Artist\\Song.mp3', False),
        ('song', 'my_song_1', True),
        ('ac/dc', 'AC/DC live', True),
        ('ac/dc', 'AC DC live', False),
        ('live -foo!', 'live foo', True),
        ('live -foo!', 'live foo! bar', False),
        ('(a.c)', 'x (abc)', False),
    ],
)
def test_the_matcher(query: str, path: str, expected: bool):
    assert matcher(SearchQuery.parse(query))(path) is expected
