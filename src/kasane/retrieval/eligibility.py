"""Deterministic eligibility policy for retrieval candidates.

This module answers whether a live record may enter a retrieval candidate set.
`applies_when` / `counterconditions` are matched against the request context
with the deterministic grammar in `kasane.conditions`; anything that does not
match (including malformed conditions and unknown context keys) is excluded.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal

from kasane.conditions import conditions_match, has_conditions
from kasane.vault.models import KnowledgeRecord, KnowledgeStatus

TierResolver = Callable[[KnowledgeRecord], int]
CANONICAL_TIER = 3

Freshness = Literal["fresh", "stale", "malformed"]
ExclusionReason = Literal[
    "scope", "lifecycle", "stale", "malformed_freshness", "applicability"
]
_EXCLUSION_REASONS: tuple[ExclusionReason, ...] = (
    "scope",
    "lifecycle",
    "stale",
    "malformed_freshness",
    "applicability",
)


@dataclass(frozen=True)
class EligibilityResult:
    """The complete, deterministic outcome for one retrieval record."""

    eligible: bool
    scope_specificity: int
    freshness: Freshness
    exclusion_reason: ExclusionReason | None


@dataclass(frozen=True)
class EligibilityCounts:
    """Eligibility diagnostics, in the same order as the Level 0 counters."""

    candidate_count: int
    excluded_scope: int
    excluded_lifecycle: int
    excluded_applicability: int
    excluded_stale: int
    malformed_freshness: int


class RetrievalEligibility:
    """Apply the Level 0 scope, lifecycle, freshness, and condition policy."""

    def evaluate(
        self,
        record: KnowledgeRecord,
        scope: Sequence[str],
        now: datetime,
        min_trust: int = CANONICAL_TIER,
        tier_of: TierResolver | None = None,
        context: Mapping[str, Any] | None = None,
    ) -> EligibilityResult:
        """Return the policy outcome without mutating the record or request."""

        if now.tzinfo is None:
            raise ValueError("retrieval clock must return a timezone-aware datetime")
        now = now.astimezone(UTC)
        specificity = scope_specificity(record.knowledge_ref, scope)
        if specificity < 0:
            return EligibilityResult(False, specificity, "fresh", "scope")
        if not _meets_trust(record, min_trust, tier_of):
            return EligibilityResult(False, specificity, "fresh", "lifecycle")
        freshness = record_freshness(record.stale_after, now)
        if freshness != "fresh":
            reason: ExclusionReason = (
                "malformed_freshness" if freshness == "malformed" else "stale"
            )
            return EligibilityResult(False, specificity, freshness, reason)
        if has_unevaluated_conditions(record) and not conditions_match(
            record.applies_when, record.counterconditions, context
        ):
            return EligibilityResult(False, specificity, freshness, "applicability")
        return EligibilityResult(True, specificity, freshness, None)

    def filter(
        self,
        records: list[KnowledgeRecord],
        scope: Sequence[str],
        now: datetime,
        min_trust: int = CANONICAL_TIER,
        tier_of: TierResolver | None = None,
        context: Mapping[str, Any] | None = None,
    ) -> tuple[list[KnowledgeRecord], EligibilityCounts]:
        eligible: list[KnowledgeRecord] = []
        excluded = {reason: 0 for reason in _EXCLUSION_REASONS}
        for record in records:
            result = self.evaluate(record, scope, now, min_trust, tier_of, context)
            if result.eligible:
                eligible.append(record)
            else:
                assert result.exclusion_reason is not None
                excluded[result.exclusion_reason] += 1
        return eligible, EligibilityCounts(
            len(records),
            excluded["scope"],
            excluded["lifecycle"],
            excluded["applicability"],
            excluded["stale"] + excluded["malformed_freshness"],
            excluded["malformed_freshness"],
        )


_STATUS_FLOOR = {
    KnowledgeStatus.CANDIDATE: 0,
    KnowledgeStatus.VERIFIED: 1,
    KnowledgeStatus.CANONICAL: 3,
}


def status_tier(record: KnowledgeRecord) -> int | None:
    """Tier implied by status alone; verified may still be T2 (needs events)."""

    return _STATUS_FLOOR.get(record.status)


def _meets_trust(
    record: KnowledgeRecord, min_trust: int, tier_of: TierResolver | None
) -> bool:
    floor = status_tier(record)
    if floor is None:  # deprecated, archived, superseded: never served
        return False
    if floor >= min_trust:
        return True
    if record.status is KnowledgeStatus.VERIFIED and min_trust == 2:
        # Only T2 needs the event log; resolve lazily and fail closed.
        return tier_of is not None and tier_of(record) >= 2
    return False


def scope_specificity(knowledge_ref: str, selectors: Sequence[str]) -> int:
    logical_path = knowledge_ref.removeprefix("vault://")
    matches = [
        len(selector.split("/"))
        for selector in selectors
        if logical_path == selector or logical_path.startswith(f"{selector}/")
    ]
    return max(matches, default=-1)


def record_freshness(stale_after: str | None, now: datetime) -> Freshness:
    if stale_after is None:
        return "fresh"
    try:
        if not isinstance(stale_after, str):
            return "malformed"
        parsed = datetime.fromisoformat(stale_after)
        if parsed.tzinfo is None:
            return "malformed"
        return "stale" if parsed.astimezone(UTC) <= now else "fresh"
    except (TypeError, ValueError, OverflowError):
        return "malformed"


def has_unevaluated_conditions(record: KnowledgeRecord) -> bool:
    """Whether the record carries any (non-empty) conditions to evaluate."""

    return has_conditions(record.applies_when, record.counterconditions)
