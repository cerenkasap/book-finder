"""Baseline vibe search using an inverted index.

This is the v1 baseline. The eval harness measures it, then hybrid search
(keyword + pgvector) must beat its numbers to be merged.

Big-O notes (good interview material):
- books: dict id -> Book gives O(1) lookup (a list would be O(n)).
- inverted: dict token -> set of ids. A query touches only matching postings,
  not every book, so cost is roughly O(sum of posting sizes), not O(N).
- Ranking sorts only matched ids: O(m log m) where m <= N.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from pydantic import BaseModel

TOKEN = re.compile(r"[a-z]+")
STOPWORDS = frozenset(
    {"a", "an", "the", "about", "and", "of", "to", "in", "for", "with", "on", "is", "that", "books"}
)


class Book(BaseModel):
    id: str
    title: str
    author: str
    description: str
    tags: list[str]


def tokenize(text: str) -> set[str]:
    return {t for t in TOKEN.findall(text.lower()) if t not in STOPWORDS}


def load_books(path: Path) -> list[Book]:
    return [Book(**row) for row in json.loads(path.read_text())]


class SearchIndex:
    def __init__(self, books: list[Book]) -> None:
        self.books: dict[str, Book] = {b.id: b for b in books}
        self.inverted: dict[str, set[str]] = {}
        for b in books:
            for tok in tokenize(f"{b.title} {b.description} {' '.join(b.tags)}"):
                self.inverted.setdefault(tok, set()).add(b.id)

    def search(self, query: str, k: int = 5) -> list[tuple[Book, int]]:
        scores: dict[str, int] = {}
        for tok in tokenize(query):
            for book_id in self.inverted.get(tok, ()):
                scores[book_id] = scores.get(book_id, 0) + 1
        ranked = sorted(scores.items(), key=lambda kv: (-kv[1], kv[0]))[:k]
        return [(self.books[book_id], score) for book_id, score in ranked]
