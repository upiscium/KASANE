"""Query-aware excerpt selection for the Level 2 Librarian (#94).

The Level 0 excerpt is centred on the *first* place a query term occurs.  In a
long record the sentence that answers the question is often elsewhere, so the
model never sees it and either omits the fact or writes "the evidence does not
specify" (#101).  This picks, deterministically, the window of ``limit``
characters that covers the most *distinct* query terms (ties go to the window
with the most occurrences, then to the earliest).  It only chooses which part of
a record is shown; it never rewrites text.
"""

from __future__ import annotations

import re

from .index import lexical_tokens

MIN_TERM_CHARS = 3
_WORD = re.compile(r"[^\W_]+", re.UNICODE)


def best_window(body: str, title: str, query: str, limit: int) -> str:
    """The ``limit``-character stretch of ``body`` that best covers ``query``."""

    source = body.strip() or title.strip()
    if not source:
        return "Untitled canonical knowledge"
    if limit < 1:
        raise ValueError("limit must be positive")
    if len(source) <= limit:
        return source
    # Whole-word matches only: a term like "an" must not match inside "and".
    # Very short terms (articles, prepositions) carry no signal and are ignored.
    terms = {t for t in lexical_tokens(query) if len(t) >= MIN_TERM_CHARS}
    occurrences = [
        (m.start(), m.group().casefold())
        for m in _WORD.finditer(source)  # positions index ``source`` itself
        if m.group().casefold() in terms
    ]
    if not occurrences:
        return _cut(source, 0, limit)
    occurrences.sort()
    best_start = 0
    best_score: tuple[int, int] = (-1, -1)
    # A window starts a little before an occurrence so the match has context.
    lead = limit // 8
    for position, _ in occurrences:
        start = max(0, min(position - lead, len(source) - limit))
        end = start + limit
        inside = [t for p, t in occurrences if start <= p < end]
        score = (len(set(inside)), len(inside))
        if score > best_score:
            best_score, best_start = score, start
    return _cut(source, best_start, limit)


def _cut(source: str, start: int, limit: int) -> str:
    end = min(len(source), start + limit)
    start = max(0, end - limit)
    excerpt = source[start:end]
    if start > 0:
        excerpt = "…" + excerpt[1:]
    if end < len(source):
        excerpt = excerpt[:-1] + "…"
    return excerpt
