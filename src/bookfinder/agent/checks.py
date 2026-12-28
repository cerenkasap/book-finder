"""What the agent may publish, decided in code.

The prompt asks Claude to behave, but a hidden instruction in a book blurb could talk it out of
that. It can't talk its way past these checks. The rule: everything a visitor sees is either
copied from a trusted list (the catalog, my log) or tested here.

What code can't catch: a private note retold in other words, or a real book pushed by its
own blurb. See docs/RELIABILITY.md.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable, Sequence

from bookfinder.integrations.hardcover import CatalogBook
from bookfinder.library import LoggedBook, normalize_title

HIDDEN = "(hidden by the safety check)"

# A run of this many words shared with a private note counts as copying it. Shorter would
# flag everyday phrases, longer would let half a sentence through.
COPIED_WORDS = 4

_INVISIBLE = re.compile("[\u00ad\u200b-\u200f\u2060\ufeff]")
_BRACKETED_DOT = re.compile(r"\s*[\[({]\s*(?:\.|dot)\s*[\])}]\s*", re.IGNORECASE)
_SPELLED_DOT = re.compile(
    r"\s+dot\s+(?=(?:com|net|org|io|co|app|shop|site|xyz|info|dev|me|ly|ru)\b)", re.IGNORECASE
)
# word.word with no space after the dot: evil.shop, but not "Mr. Penumbra" or "J.R.R. Tolkien".
_LINK = re.compile(r"://|\bwww\.|\b[\w-]{2,}\.[^\W\d_]{2,}\b", re.IGNORECASE)


def has_link(text: str) -> bool:
    plain = _INVISIBLE.sub("", unicodedata.normalize("NFKC", text)).replace("。", ".")
    return bool(_LINK.search(_SPELLED_DOT.sub(".", _BRACKETED_DOT.sub(".", plain))))


def _runs(text: str, n: int = COPIED_WORDS) -> set[tuple[str, ...]]:
    words = re.findall(r"\w+", _INVISIBLE.sub("", unicodedata.normalize("NFKC", text)).lower())
    return {tuple(words[i : i + n]) for i in range(len(words) - n + 1)}


class OutputChecks:
    """The checks for one run. Knows my private notes and which books the catalog returned."""

    def __init__(self, books: Sequence[LoggedBook]) -> None:
        # Set of word runs: O(words in the notes) to build, O(words in the text) to check.
        self._private = {run for b in books for run in _runs(b.notes or "")}
        self._catalog: dict[str, list[CatalogBook]] = {}

    def safe(self, text: str) -> bool:
        return not has_link(text) and self._private.isdisjoint(_runs(text))

    def shown(self, text: str) -> str:
        return text if self.safe(text) else HIDDEN

    def remember(self, hits: Iterable[CatalogBook]) -> None:
        for h in hits:
            self._catalog.setdefault(normalize_title(h.title), []).append(h)

    def in_catalog(self, title: str, author: str) -> CatalogBook | None:
        """The catalog's own entry for a pick, or None if no search returned it."""
        found = self._catalog.get(normalize_title(title), [])
        surname = author.lower().split()[-1:]
        return next((h for h in found if set(surname) & set(h.author.lower().split())),
                    found[0] if found else None)  # fmt: skip
