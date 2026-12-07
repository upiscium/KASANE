"""Internal Level 0 retrieval models kept outside the wire schemas."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class RetrievalBudget:
    max_tokens: int
    max_bytes: int
    max_evidence_items: int


@dataclass(frozen=True)
class RetrievalTask:
    summary: str | None
    repository: str | None
    languages: tuple[str, ...]
    topics: tuple[str, ...]


@dataclass(frozen=True)
class RetrievalRequest:
    query: str
    scope: tuple[str, ...]
    mode: str
    budget: RetrievalBudget
    tokenizer_id: str | None
    task: RetrievalTask | None
    # Lowest trust tier to return: 0 candidate .. 3 canonical (see #40/#41).
    min_trust: int = 1
    # Structured caller situation facts matched against applies_when /
    # counterconditions (docs/conditions.md); never used for ranking.
    context: dict[str, Any] = field(default_factory=dict)
    # "excerpt" (default): every evidence item carries its excerpt.  "reference":
    # a Level 2 capsule omits the excerpt of evidence that a model-written claim
    # cites (the claim carries the fact; fetch the record by ref and revision for
    # the source text).  Levels 0 and 1 have no claims and are unaffected (#106).
    evidence_detail: str = "excerpt"


@dataclass(frozen=True)
class RetrievalDiagnostics:
    candidate_count: int
    selected_count: int
    excluded_scope_count: int
    excluded_lifecycle_count: int
    excluded_applicability_count: int
    excluded_stale_count: int
    malformed_freshness_count: int
    index_rebuilt: bool
    index_watermark: str
    serialized_bytes: int
    elapsed_ms: float
    level: int = 0
    path: tuple[int, ...] = (0,)
    lexical_candidate_count: int = 0
    semantic_candidate_count: int = 0
    reranker_provider_id: str | None = None
    reranker_model_id: str | None = None
    fallback_reason: str | None = None
    semantic_records_seen: int = 0
    semantic_records_truncated: int = 0
    semantic_record_cap: int | None = None
    # Selected records' counter-conditions that name a context key the caller
    # did not send (such a counter-condition cannot match; see #42/#56).
    unsent_counter_condition_count: int = 0
    unsent_counter_record_count: int = 0
    # Level 2 (internal, never in the capsule; see docs/level-2-librarian.md).
    llm_call_count: int = 0
    llm_input_tokens: int = 0
    llm_output_tokens: int = 0
    librarian_rounds: int = 0
    librarian_plan_used_task: bool = False
    claims_dropped: int = 0
    claims_drift_flagged: int = 0
    fallback_detail: str | None = None
    librarian_run_id: str | None = None
    run_log_error: str | None = None


@dataclass(frozen=True)
class RetrievalResult:
    capsule: dict[str, Any] | None
    error: dict[str, Any] | None
    diagnostics: RetrievalDiagnostics

    @property
    def artifact(self) -> dict[str, Any]:
        artifact = self.capsule if self.capsule is not None else self.error
        if artifact is None:  # pragma: no cover - constructor invariant
            raise RuntimeError("retrieval result has no artifact")
        return artifact


@dataclass(frozen=True)
class RankedKnowledge:
    knowledge_ref: str
    lexical_score: float
    exact_title: bool
    exact_tag: bool
    exact_topic: bool
    scope_specificity: int
    trust_rank: int = 0
