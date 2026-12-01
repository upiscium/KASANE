"""The latency benchmark's data generation is deterministic and runnable (#58)."""

from __future__ import annotations

from kasane.conditions import validate_conditions
from kasane.evaluation.conditional_latency import generate_records, run_benchmark


def test_generation_is_deterministic_and_conditions_are_valid() -> None:
    first = generate_records(40, conditional=True, seed=3)
    assert first == generate_records(40, conditional=True, seed=3)
    assert first != generate_records(40, conditional=True, seed=4)
    conditional = [r for r in first if "applies_when" in r or "counterconditions" in r]
    assert len(conditional) == 20  # every second record
    for record in conditional:
        validate_conditions(record.get("applies_when"), record.get("counterconditions"))
    assert not any("applies_when" in r for r in generate_records(40, conditional=False))


def test_tiny_benchmark_runs_end_to_end() -> None:
    report = run_benchmark([20], runs=2)

    size = report["sizes"]["20"]
    assert size["unconditional"]["selected"] > 0
    assert (
        size["mixed_context"]["applicability_excluded"]
        < size["mixed_no_context"]["applicability_excluded"]
    )


def test_invalid_arguments_are_rejected() -> None:
    import pytest

    with pytest.raises(ValueError):
        run_benchmark([10], runs=0)
    with pytest.raises(ValueError):
        run_benchmark([10, 10], runs=1)
    with pytest.raises(ValueError):
        run_benchmark([0], runs=1)
