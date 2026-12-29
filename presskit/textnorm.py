"""Strict word-normalised text compare — the TightBucket standard (2026-12-29).

A read-back passes only when the fetched remote text has exactly the same
words as what was sent, after stripping markdown, URLs and HTML and
collapsing whitespace. Different words fail. (The bug this replaced:
60-char prefix / 0.8 similarity-ratio acceptance waved through
same-prefix different-body posts.)
"""
import html as _html
import re

_URL = re.compile(r'https?://\S+')
_IMG = re.compile(r'!\[([^\]]*)\]\([^)]*\)')
_LINK = re.compile(r'\[([^\]]*)\]\([^)]*\)')
_TAG = re.compile(r'<[^>]+>')
_WORD = re.compile(r"[a-z0-9][a-z0-9']*")


def word_tokens(text):
    if not text:
        return []
    t = _html.unescape(str(text))
    t = _IMG.sub(r'\1', t)
    t = _LINK.sub(r'\1', t)
    t = _URL.sub(' ', t)
    t = _TAG.sub(' ', t)
    t = t.lower()
    for ch in '#>*`_~|':
        t = t.replace(ch, ' ')
    return _WORD.findall(t)


def strict_equal(sent, fetched):
    return word_tokens(sent) == word_tokens(fetched)


def content_hash(text):
    import hashlib
    return hashlib.sha256(' '.join(word_tokens(text)).encode()).hexdigest()[:32]
