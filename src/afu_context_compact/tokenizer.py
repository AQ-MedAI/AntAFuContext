"""Qwen ordinary token counting, aligned with DashScope Java SDK 2.13.0."""

from __future__ import annotations

import base64
import json
from functools import lru_cache
from importlib.resources import files

import tiktoken
from afu_context_core import ContextItem

# Java Pattern uses ASCII \s by default. Keep that behavior explicitly rather
# than using tiktoken's Unicode whitespace class. Do not NFC-normalize input.
_PATTERN = (
    (
        r"(?i:'s|'t|'re|'ve|'m|'ll|'d)|[^\r\n\p{L}\p{N}]?\p{L}+|\p{N}|"
        r" ?[^\s\p{L}\p{N}]+[\r\n]*|\s*[\r\n]+|\s+(?!\S)|\s+"
    )
    .replace(r"\s", r"[ \t\n\x0b\f\r]")
    .replace(r"\S", r"[^ \t\n\x0b\f\r]")
)
_JAVA_WHITESPACE = frozenset(
    "\t\n\x0b\f\r\x1c\x1d\x1e\x1f \u1680"
    "\u2000\u2001\u2002\u2003\u2004\u2005\u2006"
    "\u2008\u2009\u200a\u2028\u2029\u205f\u3000"
)


@lru_cache(maxsize=1)
def _encoding() -> tiktoken.Encoding:
    vocab = files("afu_context_compact").joinpath("qwen.tiktoken").read_bytes()
    ranks = {
        base64.b64decode(token): int(rank)
        for token, rank in (line.split() for line in vocab.splitlines())
    }
    return tiktoken.Encoding(
        name="qwen-java-2.13.0", pat_str=_PATTERN, mergeable_ranks=ranks, special_tokens={}
    )


# BPE cost grows quadratically with one pre-token's length, and text without
# spaces (CJK, base64, minified code) forms a single huge pre-token. Counting in
# bounded chunks keeps this linear; boundaries prefer whitespace/punctuation so
# ordinary text counts exactly, and a forced split inside one run can differ
# from a whole-text count by at most a token per chunk.
_CHUNK = 2048


def _chunks(text: str):
    start = 0
    while len(text) - start > _CHUNK:
        end = start + _CHUNK
        cut = max(text.rfind(c, start + _CHUNK // 2, end) for c in " \n\t.,;:!?，。；：！？、")
        cut = cut + 1 if cut > start else end
        yield text[start:cut]
        start = cut
    yield text[start:]


class QwenTokenEstimator:
    """Local Qwen BPE, with no network calls or special-token interpretation.

    Blank text counts as zero. Explicit item
    token_count values remain authoritative. Counts exclude chat wire overhead.
    """

    def count_text(self, text: str) -> int:
        if not text or all(char in _JAVA_WHITESPACE for char in text):
            return 0
        if len(text) <= _CHUNK:
            return len(_encoding().encode_ordinary(text))
        return sum(len(_encoding().encode_ordinary(part)) for part in _chunks(text))

    def count_item(self, item: ContextItem) -> int:
        if item.token_count is not None:
            return item.token_count
        content = (
            item.content
            if isinstance(item.content, str)
            else json.dumps(item.content, ensure_ascii=False, sort_keys=True)
        )
        return self.count_text(content)
