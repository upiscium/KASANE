"""Deterministic drift flags for claims written by a model (#71, #72).

A claim may be worded freely, but numbers, negations and scope words are where a
paraphrase silently changes the meaning.  ``drift_terms`` lists those that occur
in a claim yet in none of the excerpts it cites, so a reader (and the run log)
can find exactly where wording left the evidence.  It is a flag, not a verdict:
nothing is dropped because of it.
"""

from __future__ import annotations

import re
from collections.abc import Iterable

_NUMBER = re.compile(r"\d+(?:[.:,]\d+)*")
_WORD = re.compile(r"[a-z]+(?:'[a-z]+)?")
_ENGLISH = frozenset(
    {
        "not",
        "no",
        "never",
        "cannot",
        "can't",
        "don't",
        "doesn't",
        "without",
        "unless",
        "except",
        "only",
        "always",
        "must",
        "all",
        "any",
        "none",
    }
)
_JAPANESE = ("禁止", "不可", "のみ", "除く", "以外", "必ず", "決して")


def drift_terms(claim: str, cited_excerpts: Iterable[str]) -> list[str]:
    """Numbers, negation and scope words in ``claim`` absent from every excerpt."""

    excerpts = [text.casefold() for text in cited_excerpts]
    cited_numbers = {n for text in excerpts for n in _NUMBER.findall(text)}
    cited_words = {w for text in excerpts for w in _WORD.findall(text)}
    cited_text = "\n".join(excerpts)
    lowered = claim.casefold()

    terms: set[str] = set()
    terms.update(n for n in _NUMBER.findall(lowered) if n not in cited_numbers)
    terms.update(
        w for w in _WORD.findall(lowered) if w in _ENGLISH and w not in cited_words
    )
    terms.update(
        word for word in _JAPANESE if word in lowered and word not in cited_text
    )
    return sorted(terms)
