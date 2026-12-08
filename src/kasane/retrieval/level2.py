"""Level 2 capsule assembly (#84): the Librarian outcome as a schema-valid capsule.

Deterministic and authoritative.  The model supplied wording; this module
decides what the caller receives.  Evidence ids ``e1``..``eN`` of the Librarian
map to the capsule's ``evidence-N`` / ``knowledge-N`` by position, claims keep
only citations that survive budget degradation, and conflicts and missing
information are reported as unresolved items, never resolved.
"""

from __future__ import annotations

import copy
import re
from dataclasses import replace
from typing import Any

from .budget import BudgetAccountant, Measurement
from .excerpt import best_window
from .librarian import ComposedClaim, LibrarianResult
from .models import RetrievalRequest

# The capsule schema's bound on one evidence excerpt (a longer model window is cut).
EVIDENCE_EXCERPT_MAX = 512

_CLAIM_FIELD = {
    "critical_fact": "critical_facts",
    "constraint": "constraints",
    "pitfall": "pitfalls",
}


def assemble_level2(
    level0: Any,
    request: RetrievalRequest,
    ranked: list[Any],
    result: LibrarianResult,
    path: tuple[int, ...],
    accountant: BudgetAccountant,
    byte_ceiling: int | None = None,
) -> tuple[dict[str, Any] | None, Measurement | None, int]:
    """Build the Level 2 capsule, degrading until it fits the budget.

    ``ranked`` are the records behind ``result.candidates`` in the same order.
    Returns ``(None, None, 0)`` when nothing fits, so the caller falls back to
    the lower level's capsule instead of emitting a failed Level 2 one.

    ``byte_ceiling`` (the lower level's capsule size for the same request) makes
    Level 2 trim the evidence that no claim cites, from the end, until the
    capsule is no larger than that.  It never removes cited evidence or claims,
    so the result can still exceed the ceiling; the request budget stays the
    only hard limit (#92).
    """

    composition = result.composition
    assessment = result.assessment
    if composition is None or assessment is None:
        return None, None, 0
    # Evidence selection: the capsule shows the evidence behind the claims first
    # (in order of first citation), then the rest by rank.  Candidates the model
    # did not cite and that do not fit are not "lost": Level 2 chose.
    ranked, result, cited = _select_evidence(ranked, result)
    composition = result.composition
    assert composition is not None
    cap = request.budget.max_evidence_items
    candidates = ranked[:cap]
    claim_total = len(composition.claims)
    reference = request.evidence_detail == "reference"
    # The capsule shows the text the model saw, so claims trace to it.
    # A model window longer than the schema's bound is cut to the stretch of it
    # that is densest in the request's terms, not to its first characters, so the
    # supporting text is the part the caller can read.
    shown = {
        c.knowledge_ref: c.excerpt
        if len(c.excerpt) <= EVIDENCE_EXCERPT_MAX
        else best_window(c.excerpt, "", request.query, EVIDENCE_EXCERPT_MAX)
        for c in result.candidates
    }
    start = len(candidates)
    if byte_ceiling is not None:
        # Uncited evidence is padding: trim it to the ceiling, never below the
        # cited evidence.  The loop below then starts at that floor.
        start = min(start, max(cited, 1))
        for selected_count in range(len(candidates), start, -1):
            base = level0._evidence_payload(
                request,
                candidates[:selected_count],
                degraded=False,
                level=2,
                path=path,
                excerpts=shown,
            )
            payload = _payload(
                base, result, selected_count, claim_total, False, reference
            )
            outcome = "degraded" if payload["status"] == "degraded" else "within_budget"
            capsule, measurement = accountant.finalize(payload, outcome=outcome)
            if measurement.fits and measurement.serialized_bytes <= byte_ceiling:
                return capsule, measurement, selected_count
    for selected_count in range(start, 0, -1):
        selected = candidates[:selected_count]
        degraded = cited > selected_count  # cited evidence had to be cut
        base = level0._evidence_payload(
            request,
            selected,
            degraded=degraded,
            level=2,
            path=path,
            excerpts=shown,
        )
        for claim_limit in range(claim_total, -1, -1):
            payload = _payload(
                base, result, selected_count, claim_limit, degraded, reference
            )
            outcome = "degraded" if payload["status"] == "degraded" else "within_budget"
            capsule, measurement = accountant.finalize(payload, outcome=outcome)
            if measurement.fits:
                return capsule, measurement, selected_count
    return None, None, 0


# A context sentence is dropped when at least this share of its terms already
# appears in the capsule's claims (#117).
CONTEXT_COVERED_SHARE = 0.6
# A full stop ends a sentence, an ellipsis ("...", "…") does not: "Wait... go
# now." is one sentence, and judging "Wait..." alone could drop it and leave a
# broken fragment (#130).
_SENTENCE_END = re.compile(
    r"(?<=[!?])\s+|(?<=[^.\u2026]\.)\s+|(?<=[\u3002\uff01\uff1f])"
)
_NUMBER = re.compile(r"\d+(?:[.:,]\d+)*")  # 3.5, 02:00, 1,000 stay whole
_WORD = re.compile(r"\d+(?:[.:,]\d+)*|\w+")
_CJK = re.compile(r"[\u3040-\u30ff\u3400-\u9fff]")
_STOP_TERMS = frozenset(
    {
        "the",
        "and",
        "for",
        "are",
        "was",
        "were",
        "but",
        "with",
        "that",
        "this",
        "from",
        "have",
        "has",
        "had",
        "will",
        "would",
        "should",
        "can",
        "its",
        "their",
        "there",
        "than",
        "then",
        "when",
        "which",
        "while",
        "into",
        "onto",
        "over",
        "per",
        "via",
        "our",
        "your",
        "you",
    }
)


# Negations and scope words are compared exactly: "do not rotate" or "only on
# Friday" must not count as covered by "rotate" or "on Friday".
_EXACT_WORDS = frozenset(
    {
        "only",
        "unless",
        "except",
        "always",
        "must",
        "may",
        "all",
        "any",
        "each",
        "every",
        "no",
        "not",
        "never",
        "none",
        "nor",
        "without",
        "cannot",
        "don",
        "doesn",
        "isn",
        "aren",
        "won",
        "wasn",
        "weren",
        "didn",
        "hasn",
        "haven",
        "hadn",
        # Modality is part of what a sentence says: "should" is not "must".
        "should",
        "shall",
        "can",
        "could",
        "might",
        "will",
        "would",
        "shouldn",
        "mustn",
        "couldn",
        "wouldn",
        "need",
        "needs",
        "required",
        "optional",
        "recommended",
        "forbidden",
        "prohibited",
    }
)
# The words of _EXACT_WORDS that negate.  A claim that negates must be matched by
# a sentence that negates the same way: "Keys are not rotated" does not cover
# "The system rotates keys" (#130).
_NEGATIONS = frozenset(
    {
        "no",
        "not",
        "never",
        "none",
        "nor",
        "without",
        "cannot",
        "don",
        "doesn",
        "isn",
        "aren",
        "won",
        "wasn",
        "weren",
        "didn",
        "hasn",
        "haven",
        "hadn",
        "shouldn",
        "mustn",
        "couldn",
        "wouldn",
        "forbidden",
        "prohibited",
    }
)


# Japanese and Chinese have no spaces to find negation or scope words by, so a
# sentence that holds one of these markers must find the same marker in the
# claims or it stays (a different CJK sentence can share most character pairs).
_CJK_MARKERS = (
    "ない", "ず", "ぬ", "禁止", "不", "非", "無", "未", "否", "別", "以外",
    "のみ", "だけ", "限り", "必ず", "すべて", "全て", "全ての", "各", "毎",
    "ただし", "除く", "なし", "べき", "てはならない",
)  # fmt: skip
_ANY_NUMBER = re.compile(r"\d+(?:[.:,]\d+)*")


def _guards(text: str) -> set[str]:
    """Numbers (also inside words such as ``v2``) and CJK markers in ``text``."""

    folded = text.casefold()
    found = set(_ANY_NUMBER.findall(folded))
    if _CJK.search(folded):
        found.update(marker for marker in _CJK_MARKERS if marker in folded)
    return found


def _terms(text: str) -> set[str]:
    """Comparable terms: words cut to five letters (so rotate/rotated/rotation
    meet), numbers whole, and character pairs for Japanese and Chinese."""

    found: set[str] = set()
    for word in _WORD.findall(text.casefold()):
        if _CJK.search(word):
            found.update(word[i : i + 2] for i in range(len(word) - 1))
        elif _NUMBER.fullmatch(word) or word in _EXACT_WORDS:
            found.add(word)
        elif len(word) >= 3 and word not in _STOP_TERMS:
            found.add(word[:5])
    return found


def condense_context(context: str, claim_statements: list[str]) -> str:
    """The context without the sentences the claims already say (#117).

    Deterministic, not a prompt change: the Librarian's synthesis often restates
    its claims, and the caller reads both.  A sentence is dropped only when most
    of its terms (and all of its numbers) occur in the claims shown; a sentence
    with anything new stays whole.  With no claims, nothing is dropped.  When
    every sentence is covered the context is empty (the schema allows it): the
    claims, with their citations, are the synthesis.
    """

    if not claim_statements:
        return context
    claims_text = " ".join(claim_statements)
    covered = _terms(claims_text)
    claim_terms = [_terms(statement) for statement in claim_statements]
    covered_guards = _guards(claims_text)
    kept: list[str] = []
    for sentence in _SENTENCE_END.split(context):
        sentence = sentence.strip()
        if not sentence:
            continue
        terms = _terms(sentence)
        # Numbers, negations and scope words must be carried by the claims: a
        # sentence that says "not", "only" or "24" where the claims do not is
        # not a repeat.
        exact = {t for t in terms if _NUMBER.fullmatch(t) or t in _EXACT_WORDS}
        # The claim that says most of this sentence must not negate where the
        # sentence does not (the sentence would contradict it, not repeat it).
        # A tie goes to the claim that negates (so the order of the claims does not
        # decide whether the sentence is kept).
        closest = max(
            claim_terms,
            key=lambda claim: (len(claim & terms), len(claim & _NEGATIONS)),
        )
        redundant = (
            bool(terms)
            and exact <= covered
            and (closest & _NEGATIONS) <= (terms & _NEGATIONS)
            and _guards(sentence) <= covered_guards
            and len(terms & covered) >= CONTEXT_COVERED_SHARE * len(terms)
        )
        if not redundant:
            kept.append(sentence)
    return " ".join(kept)


MISSING_PREFIX = "No eligible evidence found for: "
MISSING_HANDLE_CHARS = 48
MISSING_NOTE_CHARS = 200


def shorten(text: str, limit: int) -> str:
    """At most ``limit`` characters, cut at a word boundary, ``…`` when cut.

    Whitespace is normalised first; an empty (or blank) input gives ``""`` (the
    callers never pass one: handles are validated to be non-empty upstream).
    """

    text = " ".join(text.split())
    if len(text) <= limit:
        return text
    cut = text[: limit - 1]
    boundary = cut.rfind(" ")
    if boundary >= limit // 2:
        cut = cut[:boundary]
    return cut.rstrip(" ,;:.-") + "\u2026"


def missing_note(handles: tuple[str, ...]) -> str:
    """The capsule's note for what the Librarian could not find.

    Every handle is shortened and the whole note is bounded, so its size does not
    depend on how verbosely the model phrased what it missed.
    """

    shown = "; ".join(shorten(handle, MISSING_HANDLE_CHARS) for handle in handles)
    return MISSING_PREFIX + shorten(shown, MISSING_NOTE_CHARS - len(MISSING_PREFIX))


def _select_evidence(
    ranked: list[Any], result: LibrarianResult
) -> tuple[list[Any], LibrarianResult, int]:
    """Reorder candidates so cited evidence comes first; relabel the claims."""

    composition = result.composition
    assert composition is not None
    cited: list[int] = []
    for claim in composition.claims:
        for evidence_id in claim.evidence_ids:
            position = int(evidence_id[1:])
            if position not in cited:
                cited.append(position)
    rest = [p for p in range(1, len(ranked) + 1) if p not in cited]
    order = cited + rest
    new_position = {old: new for new, old in enumerate(order, start=1)}
    claims = tuple(
        replace(
            claim,
            evidence_ids=tuple(
                f"e{new_position[int(i[1:])]}" for i in claim.evidence_ids
            ),
        )
        for claim in composition.claims
    )
    reordered = replace(
        result,
        candidates=tuple(result.candidates[p - 1] for p in order),
        composition=replace(composition, claims=claims),
    )
    return [ranked[p - 1] for p in order], reordered, len(cited)


def _payload(
    base: dict[str, Any],
    result: LibrarianResult,
    selected_count: int,
    claim_limit: int,
    degraded: bool,
    reference: bool = False,
) -> dict[str, Any]:
    composition = result.composition
    assessment = result.assessment
    assert composition is not None and assessment is not None
    payload = copy.deepcopy(base)
    kept = 0
    lost_with_evidence = 0
    for claim in composition.claims[:claim_limit]:
        added = _claim(claim, selected_count, kept + 1)
        if added is None:
            lost_with_evidence += 1
            continue
        kept += 1
        payload[_CLAIM_FIELD[claim.kind]].append(added)
    dropped_by_budget = len(composition.claims) - claim_limit
    payload["context"] = condense_context(
        composition.context,
        [
            str(claim["statement"])
            for field in _CLAIM_FIELD.values()
            for claim in payload[field]
        ],
    )

    unresolved: list[dict[str, Any]] = payload["unresolved"]
    refs = {c.knowledge_ref: i for i, c in enumerate(result.candidates, start=1)}
    visible_conflicts = 0
    hidden_conflicts = 0
    for number, conflict in enumerate(assessment.conflicts, start=1):
        positions = [refs.get(r) for r in conflict.knowledge_refs]
        if all(p is not None and p <= selected_count for p in positions):
            visible_conflicts += 1
            ids = [int(p) for p in positions if p is not None]
            unresolved.append(
                {
                    "id": f"conflict-{number}",
                    "kind": "conflicting_evidence",
                    "question": f"Conflicting evidence: {conflict.reason}"[:4096]
                    if conflict.reason
                    else "Two evidence items state incompatible things",
                    "knowledge_refs": [f"knowledge-{p}" for p in ids],
                    "evidence_refs": [f"evidence-{p}" for p in ids],
                }
            )
        else:
            hidden_conflicts += 1
    if hidden_conflicts:
        unresolved.append(
            {
                "id": "l2-conflict-hidden",
                "kind": "insufficient_evidence",
                "question": f"{hidden_conflicts} conflict(s) between evidence items "
                "were left out because one side did not fit the evidence limit",
                "knowledge_refs": [],
                "evidence_refs": [],
            }
        )
    if assessment.missing:
        # One short note, not one long item per handle: the caller needs to know
        # that something was not found, not the model's wording of every search
        # handle.  The full handles stay in the run log (#112).
        unresolved.append(
            {
                "id": "missing",
                "kind": "insufficient_evidence",
                "question": missing_note(assessment.missing),
                "knowledge_refs": [],
                "evidence_refs": [],
            }
        )
    if composition.dropped_claims or dropped_by_budget or lost_with_evidence:
        parts = []
        if composition.dropped_claims:
            parts.append(
                f"{composition.dropped_claims} model-written claim(s) were dropped "
                "for missing or invalid citations"
            )
        if dropped_by_budget:
            parts.append(f"{dropped_by_budget} claim(s) did not fit the budget")
        if lost_with_evidence:
            parts.append(
                f"{lost_with_evidence} claim(s) cited evidence that did not fit"
            )
        unresolved.append(
            {
                "id": "l2-claims",
                "kind": "insufficient_evidence",
                "question": "; ".join(parts),
                "knowledge_refs": [],
                "evidence_refs": [],
            }
        )
    claims_lost = bool(
        composition.dropped_claims or dropped_by_budget or lost_with_evidence
    )
    if not assessment.sufficient and not assessment.missing and not visible_conflicts:
        unresolved.append(
            {
                "id": "l2-assessment",
                "kind": "insufficient_evidence",
                "question": "The Librarian judged the evidence insufficient",
                "knowledge_refs": [],
                "evidence_refs": [],
            }
        )

    reduced = degraded or claims_lost or hidden_conflicts > 0
    payload["status"] = "degraded" if reduced else "complete"
    if visible_conflicts:
        reason = "conflict"
    elif not assessment.sufficient or assessment.missing:
        reason = "insufficient_evidence"
    elif reduced:
        reason = "budget_limited"
    else:
        reason = "sufficient"
    payload["retrieval"]["terminal_reason"] = reason
    if reference:
        _omit_cited_excerpts(payload)
    return payload


def _omit_cited_excerpts(payload: dict[str, Any]) -> None:
    """Evidence by reference: no excerpt where a model-written claim already carries it.

    The claim cites ``evidence-N``; the caller fetches the record by its logical
    reference and revision when it wants the source text.  Evidence that no claim
    cites keeps its excerpt (it is the only content for that record), and so does
    evidence a conflict item points at: the caller needs both texts to judge it.
    """

    cited = {
        ref
        for field in ("critical_facts", "constraints", "pitfalls")
        for claim in payload[field]
        if str(claim.get("id", "")).startswith("l2-")
        for ref in claim.get("evidence_refs", [])
    }
    in_conflict = {
        ref
        for item in payload["unresolved"]
        if item.get("kind") == "conflicting_evidence"
        for ref in item.get("evidence_refs", [])
    }
    for evidence in payload["evidence"]:
        if evidence["id"] in cited and evidence["id"] not in in_conflict:
            evidence.pop("excerpt", None)


def _claim(
    claim: ComposedClaim, selected_count: int, number: int
) -> dict[str, Any] | None:
    positions = sorted(
        {int(i[1:]) for i in claim.evidence_ids if int(i[1:]) <= selected_count}
    )
    if not positions:
        return None  # every cited evidence item was removed by degradation
    return {
        "id": f"l2-{number}",
        "statement": claim.statement,
        "confidence": "medium",
        "knowledge_refs": [f"knowledge-{p}" for p in positions],
        "evidence_refs": [f"evidence-{p}" for p in positions],
    }
