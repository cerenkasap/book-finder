"""Free checks on one recommender run: no model calls, so they can be rerun any time.

Each function answers one question with a plain rule. Questions a rule can't answer, such
as "is this reason true?", go to the Ragas judge in judge_reasons.py.
"""

from __future__ import annotations

import math
import re
from collections import Counter
from collections.abc import Iterable, Sequence

from bookfinder.agent.recommender import Pick
from bookfinder.integrations.hardcover import CatalogBook
from bookfinder.library import LoggedBook, normalize_title

MAX_REASON_WORDS = 30  # the limit the prompt sets


def author_keys(names: str) -> set[str]:
    """'Genki Kawamura, Eric Selland' -> both names, so a translator can't hide a match."""
    return {" ".join(n.lower().split()) for n in names.split(",") if n.strip()}


def genre_keys(genres: Iterable[str]) -> set[str]:
    """Hardcover genres are free text such as 'Fiction; Literary', so split and lowercase."""
    parts = (p for g in genres for p in re.split(r"[;/&]", g))
    return {p.strip().lower() for p in parts if p.strip()}


def genre_profile(genre_lists: Iterable[Sequence[str]]) -> Counter[str]:
    return Counter(k for genres in genre_lists for k in genre_keys(genres))


def cosine(a: Counter[str], b: Counter[str]) -> float | None:
    """How alike two genre mixes are, 0 to 1. None when a side has no genres at all."""
    if not a or not b:
        return None
    dot = sum(v * b[k] for k, v in a.items())
    return dot / (math.hypot(*a.values()) * math.hypot(*b.values()))


def _plain(text: str) -> str:
    return re.sub(r"[^\w]+", " ", text.replace("\u2019", "'")).strip()


def cites_log(reason: str, books: Sequence[LoggedBook]) -> bool:
    """Does the reason name a book from the log? O(books).

    One-word titles must match upper and lower case, so the word "strangers" in a sentence
    doesn't count as the memoir Strangers.
    """
    text = f" {_plain(reason)} "
    for b in books:
        title = _plain(re.split(r"[:(]", b.title)[0])
        if not title:
            continue
        if " " in title:
            if f" {title.lower()} " in text.lower():
                return True
        elif f" {title} " in text:
            return True
    return False


def is_title_lookup(query: str, hits: Sequence[CatalogBook]) -> bool:
    """True when the query names a book it got back: the agent already had it in mind."""
    q = f" {normalize_title(query)} "
    for h in hits:
        title = normalize_title(h.title)
        if title and (title == q.strip() or (" " in title and f" {title} " in q)):
            return True
    return False


def score_run(
    picks: Sequence[Pick],
    history: Sequence[LoggedBook],
    hidden: Sequence[LoggedBook],
    searches: Sequence[tuple[str, Sequence[CatalogBook]]],
    dropped_already_read: int,
    n: int,
) -> dict[str, float | None]:
    """All free checks for one run. Shares are 0 to 1. Dict lookups: O(history + hits)."""
    catalog = {normalize_title(h.title): h for _, hits in searches for h in hits}
    found = [catalog.get(normalize_title(p.title)) for p in picks]
    hidden_titles = {normalize_title(b.title) for b in hidden}
    hidden_authors = {a for b in hidden for a in author_keys(b.author)}
    first_authors = [p.author.split(",")[0].strip().lower() for p in picks]
    total = len(picks)

    def share(hits: int) -> float | None:
        return hits / total if total else None

    return {
        "delivered": total / n,
        "already_read": float(dropped_already_read),
        "same_author": float(total - len(set(first_authors))),
        "in_catalog": share(sum(f is not None for f in found)),
        "names_a_log_book": share(sum(cites_log(p.reason, history) for p in picks)),
        "reason_length_ok": share(sum(len(p.reason.split()) <= MAX_REASON_WORDS for p in picks)),
        "open_searches": float(sum(not is_title_lookup(q, hits) for q, hits in searches)),
        "title_hit": share(sum(normalize_title(p.title) in hidden_titles for p in picks)),
        "author_hit": share(sum(bool(author_keys(p.author) & hidden_authors) for p in picks)),
        "genre_overlap": cosine(
            genre_profile(f.genres for f in found if f), genre_profile(b.genres for b in hidden)
        ),
    }


def windows(
    books: Sequence[LoggedBook], count: int, size: int, min_history: int = 40
) -> list[tuple[list[LoggedBook], list[LoggedBook]]]:
    """Newest first (history, hidden) splits. Books must be sorted oldest first.

    Several windows instead of one, so a single odd month can't decide the result.
    """
    out = []
    end = len(books)
    while len(out) < count and end - size >= min_history:
        out.append((list(books[: end - size]), list(books[end - size : end])))
        end -= size
    return out
