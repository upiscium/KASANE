"""LLMProvider contract, validation and the scripted fake (#67)."""

from __future__ import annotations

import json
from typing import Any

import pytest

from kasane.retrieval.fake_llm import ScriptedLLMProvider
from kasane.retrieval.llm import (
    CAPABILITY_CHAT,
    CAPABILITY_JSON,
    LLMMessage,
    LLMProviderIdentity,
    LLMRequest,
    LLMResponse,
    LLMValidationError,
    require_capabilities,
    validate_llm_provider,
    validate_llm_response,
    validate_timeout,
)


def request(**fields: Any) -> LLMRequest:
    base: dict[str, Any] = {
        "messages": (LLMMessage("system", "rules"), LLMMessage("user", "question")),
        "max_output_tokens": 100,
    }
    base.update(fields)
    return LLMRequest(**base)


def test_valid_provider_is_snapshotted() -> None:
    identity = validate_llm_provider(ScriptedLLMProvider([]))

    assert identity == LLMProviderIdentity(
        "test:scripted-llm",
        "test:scripted-v1",
        frozenset({CAPABILITY_CHAT, CAPABILITY_JSON}),
    )


@pytest.mark.parametrize(
    "mutate",
    [
        lambda p: setattr(p, "provider_id", " "),
        lambda p: setattr(p, "model_id", ""),
        lambda p: setattr(p, "capabilities", frozenset()),
        lambda p: setattr(p, "capabilities", frozenset({"telepathy", CAPABILITY_CHAT})),
        lambda p: setattr(p, "capabilities", frozenset({CAPABILITY_JSON})),
        lambda p: setattr(p, "complete", None),
    ],
)
def test_invalid_provider_identity_is_rejected(mutate: Any) -> None:
    provider = ScriptedLLMProvider([])
    mutate(provider)

    with pytest.raises(LLMValidationError):
        validate_llm_provider(provider)


def test_missing_attributes_are_rejected() -> None:
    class Bare:
        pass

    with pytest.raises(LLMValidationError):
        validate_llm_provider(Bare())  # type: ignore[arg-type]


def test_capability_check_fails_before_use() -> None:
    identity = validate_llm_provider(ScriptedLLMProvider([]))
    require_capabilities(identity, [CAPABILITY_CHAT])

    with pytest.raises(LLMValidationError):
        require_capabilities(identity, ["responses"])


@pytest.mark.parametrize(
    "fields",
    [
        {"messages": ()},
        {"messages": (LLMMessage("user", "no system first"),)},
        {"max_output_tokens": 0},
        {"max_output_tokens": 10**6},
        {"max_output_tokens": True},
        {"response_format": "xml"},
    ],
)
def test_invalid_requests_are_rejected(fields: dict[str, Any]) -> None:
    with pytest.raises(LLMValidationError):
        request(**fields)


def test_message_bounds() -> None:
    with pytest.raises(LLMValidationError):
        LLMMessage("system", "")
    with pytest.raises(LLMValidationError):
        LLMMessage("assistant", "x")  # type: ignore[arg-type]
    with pytest.raises(LLMValidationError):
        LLMMessage("user", "x" * 140_000)


def test_valid_json_response_passes() -> None:
    req = request()
    response = LLMResponse(json.dumps({"ok": True}), "stop", 10, 5)

    assert validate_llm_response(response, req) is response


@pytest.mark.parametrize(
    "response",
    [
        LLMResponse("not json", "stop"),
        LLMResponse("[1, 2]", "stop"),
        LLMResponse('{"x": NaN}', "stop"),
        LLMResponse("{}", "stop", output_tokens=101),
        LLMResponse("{}", "stop", input_tokens=-1),
        LLMResponse("{}", "stop", output_tokens=True),  # type: ignore[arg-type]
        LLMResponse("{}", "error"),  # type: ignore[arg-type]
        LLMResponse("{" + " " * 140_000 + "}", "stop"),
        LLMResponse('{"a": 1} {"b": 2}', "stop"),
        LLMResponse('{"a": 1} trailing', "stop"),
        LLMResponse("{}", "length"),
        LLMResponse("   ", "stop"),
    ],
)
def test_malformed_responses_are_rejected(response: LLMResponse) -> None:
    with pytest.raises(LLMValidationError):
        validate_llm_response(response, request())


def test_text_format_does_not_require_json() -> None:
    req = request(response_format="text")

    validate_llm_response(LLMResponse("plain words", "stop"), req)


def test_non_response_objects_are_rejected() -> None:
    with pytest.raises(LLMValidationError):
        validate_llm_response("text", request())  # type: ignore[arg-type]


def test_scripted_provider_returns_in_order_and_records_requests() -> None:
    provider = ScriptedLLMProvider(["{}", LLMResponse('{"a": 1}', "length")])
    req = request()

    first = provider.complete(req, timeout_seconds=3.0)
    second = provider.complete(req, timeout_seconds=4.0)

    assert (first.text, first.finish_reason) == ("{}", "stop")
    assert (second.text, second.finish_reason) == ('{"a": 1}', "length")
    assert provider.requests == [req, req]
    assert provider.timeouts == [3.0, 4.0]


def test_scripted_provider_injects_failures_and_runs_out() -> None:
    provider = ScriptedLLMProvider([TimeoutError("slow")])

    with pytest.raises(TimeoutError):
        provider.complete(request(), timeout_seconds=1.0)
    with pytest.raises(RuntimeError):
        provider.complete(request(), timeout_seconds=1.0)


def test_truncated_response_is_accepted_only_when_the_caller_allows_it() -> None:
    req = request(response_format="text")
    truncated = LLMResponse("cut off mid sent", "length")

    with pytest.raises(LLMValidationError):
        validate_llm_response(truncated, req)
    assert validate_llm_response(truncated, req, allow_truncated=True) is truncated


def test_multibyte_text_is_bounded_in_bytes() -> None:
    with pytest.raises(LLMValidationError):
        LLMMessage("user", "あ" * 50_000)  # 150,000 bytes
    LLMMessage("user", "あ" * 10_000)


@pytest.mark.parametrize("value", [0, -1.0, float("nan"), float("inf"), True, 601, "5"])
def test_invalid_timeouts_are_rejected(value: Any) -> None:
    with pytest.raises(LLMValidationError):
        validate_timeout(value)
    with pytest.raises(LLMValidationError):
        ScriptedLLMProvider(["{}"]).complete(request(), timeout_seconds=value)


def test_valid_timeout_is_normalised() -> None:
    assert validate_timeout(30) == 30.0
