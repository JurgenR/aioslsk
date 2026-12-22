"""What a search asks for, and the two ways in which it is answered

The *plan* of a query selects candidates in the index and may select too many.
The *matcher* decides: a regular expression for each term, on the path of the
file inside its share. The plan never leaves out a file that the matcher
accepts, see :mod:`.tokenizer` for the one character that is an exception
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
import re

from .tokenizer import TERM_PATTERN, fold, tokenize

__all__ = ['SearchPlan', 'SearchQuery', 'matcher', 'plan']

MAX_PLAN_TERMS: int = 32
"""Terms of each kind that select candidates. The matcher looks at all of
them, so a longer query only gets more candidates than it needs
"""


@dataclass(frozen=True, slots=True)
class SearchQuery:
    """The terms of a query as they were written"""

    include: tuple[str, ...] = ()
    wildcard: tuple[str, ...] = ()
    """Written as ``*term``: a word that ends with the term"""
    exclude: tuple[str, ...] = ()
    """Written as ``-term``"""

    @classmethod
    def parse(cls, text: str) -> SearchQuery:
        """A term without a letter or a digit says nothing and is left out"""
        include: dict[str, None] = {}
        wildcard: dict[str, None] = {}
        exclude: dict[str, None] = {}
        for term in text.split():
            if not TERM_PATTERN.search(term):
                continue

            if term.startswith('*'):
                wildcard[term[1:]] = None

            elif term.startswith('-'):
                exclude[term[1:]] = None

            else:
                include[term] = None

        return cls(tuple(include), tuple(wildcard), tuple(exclude))

    @property
    def asks(self) -> bool:
        """It says what to look for, and not only what not to find"""
        return bool(self.include or self.wildcard)


@dataclass(frozen=True, slots=True)
class SearchPlan:
    """What the index is asked for, in terms of the tokenizer"""

    exact: tuple[str, ...]
    """All of these are in the path"""
    suffixes: tuple[str, ...]
    """For each of these there is a term in the path that ends with it"""
    excluded: tuple[str, ...]
    """None of these is in the path"""

    @property
    def impossible(self) -> bool:
        """It excludes what it asks for, which is known without looking"""
        return not set(self.exact).isdisjoint(self.excluded)


def plan(query: SearchQuery) -> SearchPlan:
    """What to ask the index for a query"""
    exact: dict[str, None] = {}
    suffixes: dict[str, None] = {}
    for term in query.include:
        exact.update(dict.fromkeys(tokenize(term)))

    for term in query.wildcard:
        first, *others = tokenize(term)
        # The wildcard is for the word that it touches: *-remix has a whole word
        if TERM_PATTERN.match(fold(term)):
            suffixes[first] = None

        else:
            exact[first] = None

        exact.update(dict.fromkeys(others))

    # Only a term that is one whole word: the word of -foo! is also in the
    # paths that do not have the exclamation mark
    excluded = [folded for folded in map(fold, query.exclude) if TERM_PATTERN.fullmatch(folded)]
    return SearchPlan(
        tuple(exact)[:MAX_PLAN_TERMS],
        tuple(suffixes)[:MAX_PLAN_TERMS],
        tuple(dict.fromkeys(excluded))[:MAX_PLAN_TERMS],
    )


def matcher(query: SearchQuery) -> Callable[[str], bool]:
    """The check that decides whether a path is a result"""
    wanted = [_pattern(term).search for term in query.include]
    wanted += [_pattern(term, wildcard=True).search for term in query.wildcard]
    unwanted = [_pattern(term).search for term in query.exclude]

    def matches(path: str) -> bool:
        return all(search(path) for search in wanted) and not any(search(path) for search in unwanted)

    return matches


def _pattern(term: str, *, wildcard: bool = False) -> re.Pattern[str]:
    word = r'[^\W_]*' if wildcard else ''
    return re.compile(rf'(?:(?<=[\W_])|^){word}{re.escape(term)}(?=[\W_]|$)', re.IGNORECASE)
