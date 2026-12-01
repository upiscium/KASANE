"""Condition grammar validation and deterministic matching (#42)."""

from __future__ import annotations

from typing import Any

import pytest

from kasane.conditions import (
    InvalidConditionError,
    conditions_match,
    describe,
    has_conditions,
    validate_conditions,
)


@pytest.mark.parametrize("empty", [None, {}, []])
def test_empty_values_are_unconditional(empty: Any) -> None:
    validate_conditions(empty, empty)
    assert not has_conditions(empty, empty)
    assert conditions_match(empty, empty, None)


@pytest.mark.parametrize(
    ("applies_when", "counterconditions"),
    [
        ({"language": "python"}, []),
        ({"language": {"in": ["a", "b"]}, "ci": True, "n": 3}, None),
        ({"all_of": [{"a": "x"}, {"any_of": [{"b": "y"}, {"c": 1}]}]}, []),
        (None, [{"environment": "prod"}, {"mode": {"in": ["x"]}}]),
    ],
)
def test_valid_conditions(applies_when: Any, counterconditions: Any) -> None:
    validate_conditions(applies_when, counterconditions)


@pytest.mark.parametrize(
    ("applies_when", "counterconditions"),
    [
        ({"language": ["python"]}, []),
        ({"language": {"regex": ".*"}}, []),
        ({"language": {"in": []}}, []),
        ({"language": {"in": ["a", "a"]}}, []),
        ({"language": 1.5}, []),
        ({"language": ""}, []),
        ({"bad key": "x"}, []),
        ({"all_of": []}, []),
        ({"all_of": [{"a": "x"}], "b": "y"}, []),
        ({"all_of": [{}]}, []),
        (None, [{"a": "x"}] * 17),
        (None, {"a": "x"}),
        ("python", []),
        (
            {"all_of": [{"all_of": [{"all_of": [{"all_of": [{"a": "x"}]}]}]}]},
            [],
        ),
    ],
)
def test_malformed_conditions_are_rejected(
    applies_when: Any, counterconditions: Any
) -> None:
    with pytest.raises(InvalidConditionError):
        validate_conditions(applies_when, counterconditions)


def test_depth_limit_allows_exactly_four_levels() -> None:
    validate_conditions(
        {"all_of": [{"all_of": [{"all_of": [{"a": "x"}]}]}]},
        [],
    )


def test_matching_semantics() -> None:
    when = {"language": "python", "framework": {"in": ["django", "flask"]}}
    counter = [{"environment": {"in": ["prod", "staging"]}}]
    ok = {"language": "python", "framework": "flask"}

    assert conditions_match(when, counter, ok)
    assert not conditions_match(when, counter, {"language": "python"})
    assert not conditions_match(when, counter, None)
    assert not conditions_match(when, counter, {**ok, "environment": "prod"})
    assert conditions_match(when, counter, {**ok, "environment": "dev"})
    assert conditions_match(when, counter, {**ok, "framework": ["x", "django"]})


def test_absent_counter_condition_key_does_not_suppress() -> None:
    assert conditions_match(None, [{"environment": "prod"}], {})


def test_equality_is_type_strict() -> None:
    assert not conditions_match({"n": 1}, [], {"n": True})
    assert not conditions_match({"flag": True}, [], {"flag": 1})
    assert conditions_match({"flag": True}, [], {"flag": True})
    assert not conditions_match({"n": "1"}, [], {"n": 1})


def test_any_of_and_all_of() -> None:
    when = {"any_of": [{"a": "x"}, {"all_of": [{"b": "y"}, {"c": "z"}]}]}
    assert conditions_match(when, [], {"a": "x"})
    assert conditions_match(when, [], {"b": "y", "c": "z"})
    assert not conditions_match(when, [], {"b": "y"})


def test_malformed_stored_conditions_fail_closed() -> None:
    assert not conditions_match({"language": {"regex": "x"}}, [], {"language": "x"})
    assert not conditions_match(None, "not-a-list", {})
    assert not conditions_match({"x": 1.5}, [], {"x": 1.5})


def test_describe_is_deterministic() -> None:
    assert describe({"a": "x", "b": {"in": [1, True]}}) == "a = x and b in [1, true]"
    nested = {"any_of": [{"a": "x"}, {"all_of": [{"b": 1}, {"c": False}]}]}
    assert describe(nested) == "(a = x or (b = 1 and c = false))"


def test_condition_keys_and_unsent_counter_conditions() -> None:
    from kasane.conditions import condition_keys, unsent_counter_conditions

    nested = {"any_of": [{"a": "x"}, {"all_of": [{"b": 1}, {"c": True}]}]}
    assert condition_keys(nested) == {"a", "b", "c"}
    counters = [{"environment": "prod"}, nested, {"language": "go"}]

    assert unsent_counter_conditions(counters, None) == 3
    assert unsent_counter_conditions(counters, {"environment": "dev"}) == 2
    # Keys all sent (value irrelevant): not counted.
    assert (
        unsent_counter_conditions(
            counters,
            {"environment": "dev", "a": 1, "b": 1, "c": 1, "language": "py"},
        )
        == 0
    )
    # A single missing key inside a nested condition is enough.
    assert unsent_counter_conditions([nested], {"a": 1, "b": 1}) == 1
    assert unsent_counter_conditions([], {}) == 0
    assert unsent_counter_conditions(None, {}) == 0


def test_unsent_counter_conditions_counts_malformed_as_zero() -> None:
    from kasane.conditions import unsent_counter_conditions

    malformed = [{"all_of": 5}, {"any_of": [3]}, {"all_of": None}, "x", 7]
    assert unsent_counter_conditions(malformed, {}) == 0
    assert unsent_counter_conditions([{"a": 1}, {"all_of": 5}], {}) == 1
