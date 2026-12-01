"""Deterministic condition grammar for ``applies_when`` / ``counterconditions``.

The grammar is specified by ``schemas/knowledge-conditions.schema.json`` and
documented in ``docs/conditions.md``.  There is no natural-language or model
evaluation: a condition either matches a structured caller context or it does
not.  Unknown context keys never match.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from functools import lru_cache
from typing import Any

from kasane.contracts import ContractViolationError, validate_contract

CONDITIONS_SCHEMA = "knowledge-conditions.schema.json"
MAX_DEPTH = 4

Scalar = str | int | bool
Context = Mapping[str, Any]


class InvalidConditionError(ValueError):
    """``applies_when`` or ``counterconditions`` violates the condition grammar."""


def is_empty(value: Any) -> bool:
    """The defined unconditional values: ``null``, ``{}`` and ``[]``."""

    return value is None or (isinstance(value, (dict, list)) and not value)


def has_conditions(applies_when: Any, counterconditions: Any) -> bool:
    return not (is_empty(applies_when) and is_empty(counterconditions))


def validate_conditions(applies_when: Any, counterconditions: Any) -> None:
    """Raise ``InvalidConditionError`` unless both fields satisfy the grammar."""

    if _has_float([applies_when, counterconditions]):
        raise InvalidConditionError("condition values must not be floats")
    try:
        validate_contract(
            CONDITIONS_SCHEMA,
            {"applies_when": applies_when, "counterconditions": counterconditions},
        )
    except ContractViolationError as error:
        raise InvalidConditionError(str(error)) from error
    if not is_empty(applies_when):
        _check_depth(applies_when, 1)
    for condition in counterconditions or []:
        _check_depth(condition, 1)


def _has_float(value: Any) -> bool:
    if isinstance(value, float):
        return True
    if isinstance(value, dict):
        return any(_has_float(v) for v in value.values())
    if isinstance(value, list):
        return any(_has_float(v) for v in value)
    return False


def _check_depth(condition: Any, depth: int) -> None:
    if depth > MAX_DEPTH:
        raise InvalidConditionError(f"condition nesting exceeds depth {MAX_DEPTH}")
    for key in ("all_of", "any_of"):
        if key in condition:
            for child in condition[key]:
                _check_depth(child, depth + 1)


def conditions_match(
    applies_when: Any, counterconditions: Any, context: Context | None
) -> bool:
    """Whether a record is applicable to ``context``.

    True when ``applies_when`` matches (empty means it does) and no
    counter-condition matches.  Malformed stored conditions fail closed
    (False); a context key absent from the request never matches.
    """

    if not _is_valid(applies_when, counterconditions):
        return False
    ctx: Context = context or {}
    if not is_empty(applies_when) and not _match(applies_when, ctx):
        return False
    return not any(_match(item, ctx) for item in counterconditions or [])


def _is_valid(applies_when: Any, counterconditions: Any) -> bool:
    try:
        key = json.dumps([applies_when, counterconditions], sort_keys=True)
    except (TypeError, ValueError):
        return False
    return _valid_json(key)


@lru_cache(maxsize=4096)
def _valid_json(key: str) -> bool:
    applies_when, counterconditions = json.loads(key)
    try:
        validate_conditions(applies_when, counterconditions)
    except InvalidConditionError:
        return False
    return True


def _match(condition: Mapping[str, Any], context: Context) -> bool:
    if "all_of" in condition:
        return all(_match(child, context) for child in condition["all_of"])
    if "any_of" in condition:
        return any(_match(child, context) for child in condition["any_of"])
    return all(
        key in context and _term_matches(term, context[key])
        for key, term in condition.items()
    )


def _term_matches(term: Any, actual: Any) -> bool:
    wanted = term["in"] if isinstance(term, dict) else [term]
    actual_values = actual if isinstance(actual, list) else [actual]
    return any(_same(a, w) for a in actual_values for w in wanted)


def _same(left: Any, right: Any) -> bool:
    # bool is an int subclass; True must not equal 1.
    return type(left) is type(right) and bool(left == right)


def condition_keys(condition: Mapping[str, Any]) -> frozenset[str]:
    """Every context key a (valid) condition refers to, through all_of/any_of."""

    for combinator in ("all_of", "any_of"):
        if combinator in condition:
            keys: frozenset[str] = frozenset()
            for child in condition[combinator]:
                keys |= condition_keys(child)
            return keys
    return frozenset(condition)


def unsent_counter_conditions(counterconditions: Any, context: Context | None) -> int:
    """How many counter-conditions refer to a key the caller did not send.

    Such a counter-condition cannot match, so the record is served (#42);
    this count measures how often that happens.  Malformed values count 0.
    """

    if not isinstance(counterconditions, list):
        return 0
    sent = set(context or {})
    count = 0
    for item in counterconditions:
        if not isinstance(item, Mapping):
            continue
        try:
            keys = condition_keys(item)
        except (TypeError, ValueError, KeyError, AttributeError):
            continue  # malformed: counts 0 (such records are not served anyway)
        if keys - sent:
            count += 1
    return count


def describe(condition: Mapping[str, Any]) -> str:
    """A deterministic, human-readable rendering of one condition."""

    if "all_of" in condition:
        return "(" + " and ".join(describe(c) for c in condition["all_of"]) + ")"
    if "any_of" in condition:
        return "(" + " or ".join(describe(c) for c in condition["any_of"]) + ")"
    parts = []
    for key, term in condition.items():
        if isinstance(term, dict):
            parts.append(f"{key} in [{', '.join(_scalar(v) for v in term['in'])}]")
        else:
            parts.append(f"{key} = {_scalar(term)}")
    return " and ".join(parts)


def _scalar(value: Scalar) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)
