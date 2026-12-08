"""Deterministic lexical retrieval for Chinese text and technical identifiers."""

import re
import unicodedata


_STOP_WORDS = frozenset({
    'the', 'and', 'for', 'with', 'from', 'this', 'that', 'was', 'are', 'use', 'what', 'how',
    '使用', '进行', '需要', '可以', '如何',
})
# Split Han runs from identifiers, including mixed strings such as Python项目.
_HAN_CHAR = r'[\u3400-\u4dbf\u4e00-\u9fff\U00020000-\U0003134f]'
_TERMS = re.compile(fr'{_HAN_CHAR}+|(?:(?!{_HAN_CHAR})[^\W_])+')
_HAN = re.compile(fr'{_HAN_CHAR}+')


def search_terms(text):
    normalized = unicodedata.normalize('NFKC', text).casefold()
    result = set()
    for match in _TERMS.finditer(normalized):
        word = match.group()
        if _HAN.fullmatch(word):
            # Bigrams survive sentence changes without indexing individual Han characters.
            result.update(word[i:i + 2] for i in range(len(word) - 1))
        elif len(word) >= 3:
            result.add(word)
    return result - _STOP_WORDS
