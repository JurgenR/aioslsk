"""Splitting names and queries into the terms of the search index

The index only selects candidates, a regular expression that ignores case
decides which of them match. So the terms have to be equal whenever the
expression says that the characters are equal: a term that is not loses
results, and one that is equal too often excludes files that should be found

``str.lower()`` alone does neither right. It keeps characters apart that
``re.IGNORECASE`` treats as equal, such as the micro sign and the Greek mu, and
it makes two characters of ``İ``, the second of which is a separator. The fold
here maps one character to one character, so it never moves the end of a word
"""

from __future__ import annotations

import hashlib
import re
import unicodedata

__all__ = ['fingerprint', 'fold', 'tokenize']

TOKENIZER_VERSION: int = 1
"""Goes up when the terms of a text change for a reason that is not in the
other parts of the fingerprint
"""
TERM_PATTERN: re.Pattern[str] = re.compile(r'[^\W_]+')
DOTTED_CAPITAL_I: str = '\u0130'
"""The only character that ``str.lower()`` makes longer"""
EQUIVALENTS: dict[str, str] = {
    '\u0131': 'i',  # dotless i
    '\u017f': 's',  # long s
    '\u00b5': '\u03bc',  # micro sign, mu
    '\u03c2': '\u03c3',  # final sigma, sigma
    '\u03d0': '\u03b2',  # beta symbol, beta
    '\u03d1': '\u03b8',  # theta symbol, theta
    '\u03d5': '\u03c6',  # phi symbol, phi
    '\u03d6': '\u03c0',  # pi symbol, pi
    '\u03f0': '\u03ba',  # kappa symbol, kappa
    '\u03f1': '\u03c1',  # rho symbol, rho
    '\u03f5': '\u03b5',  # lunate epsilon, epsilon
    '\u1fbe': '\u03b9',  # prosgegrammeni, iota
    '\u1fd3': '\u0390',  # iota with dialytika and oxia, with tonos
    '\u1fe3': '\u03b0',  # upsilon with dialytika and oxia, with tonos
    '\u1c80': '\u0432',  # rounded ve, ve
    '\u1c81': '\u0434',  # long-legged de, de
    '\u1c82': '\u043e',  # narrow o, o
    '\u1c83': '\u0441',  # wide es, es
    '\u1c84': '\u0442',  # tall te, te
    '\u1c85': '\u0442',  # three-legged te, te
    '\u1c86': '\u044a',  # tall hard sign, hard sign
    '\u1c87': '\u0463',  # tall yat, yat
    '\u1c88': '\ua64b',  # unblended uk, monograph uk
    '\u1e9b': '\u1e61',  # long s with dot above, s with dot above
    '\ufb05': '\ufb06',  # ligature long s t, ligature st
}
"""Lower case characters that ``re.IGNORECASE`` treats as equal to another one.
The combining iota (U+0345) is left out on purpose: it is equal to the letter
iota there, but it separates words and the letter does not
"""
_FOLD_TABLE: dict[int, str] = str.maketrans(EQUIVALENTS)


def fold(text: str) -> str:
    """Make the characters equal that ``re.IGNORECASE`` treats as equal. The
    result has the length of ``text``
    """
    return text.replace(DOTTED_CAPITAL_I, 'i').lower().translate(_FOLD_TABLE)


def tokenize(text: str) -> list[str]:
    """The terms of a text, folded and in order, also the ones that repeat"""
    return [match.group() for match in TERM_PATTERN.finditer(fold(text))]


def fingerprint() -> str:
    """Tells whether two tokenizers give the same terms

    An index that was made with another fingerprint has to be made again. It
    changes with the version of Unicode, which comes with Python and says what
    a letter is
    """
    table = ''.join(f'{source}{target}' for source, target in sorted(EQUIVALENTS.items()))
    digest = hashlib.sha256(table.encode()).hexdigest()[:16]
    return f'{TOKENIZER_VERSION}:{unicodedata.unidata_version}:{digest}'
