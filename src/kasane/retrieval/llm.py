"""LLM provider boundary for the Level 2 Agentic Librarian (#67).

This module defines the provider contract and validation only.  It contains no
HTTP adapter (see the provider-adapter Issue) and no retrieval behaviour:
nothing in retrieval calls it yet.  The Librarian never gains Knowledge
authority; a provider only turns bounded text into bounded text.
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Literal, Protocol

LLMRole = Literal["system", "user"]
FinishReason = Literal["stop", "length"]
ResponseFormat = Literal["text", "json_object"]

# Capability names follow the OpenAI-compatible surface named in Issue #3.
CAPABILITY_CHAT = "chat_completions"
CAPABILITY_JSON = "json_mode"
# "responses" is reserved for a future adapter: it cannot be the only capability
# (chat_completions is required), so no provider satisfies it on its own yet.
KNOWN_CAPABILITIES = frozenset({CAPABILITY_CHAT, CAPABILITY_JSON, "responses"})

# Bounds are in UTF-8 bytes, like the sibling embedding and rerank boundaries.
MAX_MESSAGES = 8
MAX_MESSAGE_BYTES = 131_072
MAX_OUTPUT_TOKENS = 8_192
MAX_OUTPUT_BYTES = 131_072
MAX_TIMEOUT_SECONDS = 600.0


class LLMValidationError(ValueError):
    """Provider identity, request or response is not usable."""


@dataclass(frozen=True)
class LLMMessage:
    role: LLMRole
    content: str

    def __post_init__(self) -> None:
        if self.role not in ("system", "user"):
            raise LLMValidationError("message role must be 'system' or 'user'")
        if not isinstance(self.content, str) or not self.content:
            raise LLMValidationError("message content must be a non-empty string")
        if len(self.content.encode("utf-8")) > MAX_MESSAGE_BYTES:
            raise LLMValidationError("message content exceeds the size bound")


@dataclass(frozen=True)
class LLMRequest:
    messages: tuple[LLMMessage, ...]
    max_output_tokens: int
    response_format: ResponseFormat = "json_object"

    def __post_init__(self) -> None:
        if not self.messages or len(self.messages) > MAX_MESSAGES:
            raise LLMValidationError(f"messages must hold 1..{MAX_MESSAGES} items")
        if self.messages[0].role != "system":
            raise LLMValidationError("the first message must be the system message")
        if (
            isinstance(self.max_output_tokens, bool)
            or not isinstance(self.max_output_tokens, int)
            or not 1 <= self.max_output_tokens <= MAX_OUTPUT_TOKENS
        ):
            raise LLMValidationError(
                f"max_output_tokens must be an integer in 1..{MAX_OUTPUT_TOKENS}"
            )
        if self.response_format not in ("text", "json_object"):
            raise LLMValidationError("unsupported response_format")


@dataclass(frozen=True)
class LLMResponse:
    text: str
    finish_reason: FinishReason
    input_tokens: int | None = None
    output_tokens: int | None = None


class LLMProvider(Protocol):
    """A chat-completion service with a declared identity and capabilities."""

    provider_id: str
    model_id: str
    capabilities: frozenset[str]

    def complete(
        self, request: LLMRequest, *, timeout_seconds: float
    ) -> LLMResponse: ...


@dataclass(frozen=True)
class LLMProviderIdentity:
    provider_id: str
    model_id: str
    capabilities: frozenset[str]


def validate_llm_provider(provider: LLMProvider) -> LLMProviderIdentity:
    """Validate and snapshot a provider's advertised identity and capabilities."""

    try:
        provider_id = provider.provider_id
        model_id = provider.model_id
        capabilities = provider.capabilities
    except AttributeError as error:
        raise LLMValidationError(
            "provider must advertise provider_id, model_id and capabilities"
        ) from error
    for label, value in (("provider_id", provider_id), ("model_id", model_id)):
        if not isinstance(value, str) or not value.strip():
            raise LLMValidationError(f"{label} must be a non-empty string")
    if not isinstance(capabilities, (set, frozenset)) or not capabilities:
        raise LLMValidationError("capabilities must be a non-empty set")
    unknown = set(capabilities) - KNOWN_CAPABILITIES
    if unknown:
        raise LLMValidationError(f"unknown capabilities: {sorted(unknown)}")
    if CAPABILITY_CHAT not in capabilities:
        raise LLMValidationError("provider must declare chat_completions")
    if not callable(getattr(provider, "complete", None)):
        raise LLMValidationError("provider must implement complete")
    return LLMProviderIdentity(provider_id, model_id, frozenset(capabilities))


def require_capabilities(identity: LLMProviderIdentity, needed: Sequence[str]) -> None:
    """Fail before a level is attempted when a needed capability is missing."""

    missing = [name for name in needed if name not in identity.capabilities]
    if missing:
        raise LLMValidationError(f"provider lacks capabilities: {missing}")


def validate_timeout(timeout_seconds: float) -> float:
    """A call deadline must be a finite positive number of seconds (bounded).

    Adapters must enforce it; callers validate it before every call.
    """

    if (
        isinstance(timeout_seconds, bool)
        or not isinstance(timeout_seconds, (int, float))
        or not math.isfinite(timeout_seconds)
        or not 0 < timeout_seconds <= MAX_TIMEOUT_SECONDS
    ):
        raise LLMValidationError(
            f"timeout_seconds must be a finite number in (0, {MAX_TIMEOUT_SECONDS}]"
        )
    return float(timeout_seconds)


def validate_llm_response(
    response: LLMResponse,
    request: LLMRequest,
    *,
    max_bytes: int = MAX_OUTPUT_BYTES,
    allow_truncated: bool = False,
) -> LLMResponse:
    """Check a provider response is well formed and within bounds.

    A response cut off by the output limit (``finish_reason == "length"``) is
    rejected unless the caller explicitly accepts truncation for that step.
    """

    if not isinstance(response, LLMResponse):
        raise LLMValidationError("provider must return an LLMResponse")
    if not isinstance(response.text, str):
        raise LLMValidationError("response text must be a string")
    if len(response.text.encode("utf-8")) > max_bytes:
        raise LLMValidationError("response text exceeds the size bound")
    if not response.text.strip():
        raise LLMValidationError("response text is empty")
    if response.finish_reason not in ("stop", "length"):
        raise LLMValidationError("unsupported finish_reason")
    if response.finish_reason == "length" and not allow_truncated:
        raise LLMValidationError("response was truncated by the output limit")
    for label, value in (
        ("input_tokens", response.input_tokens),
        ("output_tokens", response.output_tokens),
    ):
        if value is None:
            continue
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise LLMValidationError(f"{label} must be a non-negative integer")
    if (
        response.output_tokens is not None
        and response.output_tokens > request.max_output_tokens
    ):
        raise LLMValidationError("provider exceeded max_output_tokens")
    if request.response_format == "json_object" and not _is_json_object(response.text):
        raise LLMValidationError("response is not a JSON object")
    return response


_FENCE = re.compile(r"^```[A-Za-z0-9_-]*[ \t]*\n?")
_TRAILING_NOISE = frozenset("\"'`; \t\r\n")
MAX_TRAILING_NOISE = 8


def extract_json_object(text: str) -> dict[str, Any]:
    """The single JSON object in a model reply (raises ``LLMValidationError``).

    Models often wrap JSON in a code fence or add a stray quote.  Those are
    tolerated (a leading fence, and up to eight trailing quote, backtick,
    semicolon or whitespace characters); a second value, other trailing text,
    ``NaN`` and non-objects are rejected.  The object itself is then validated
    strictly by the caller.
    """

    stripped = text.strip()
    stripped = _FENCE.sub("", stripped, count=1)
    decoder = json.JSONDecoder(parse_constant=_reject_constant)
    try:
        value, end = decoder.raw_decode(stripped)
    except (ValueError, RecursionError) as error:
        raise LLMValidationError("reply is not a JSON object") from error
    rest = stripped[end:]
    if not isinstance(value, dict):
        raise LLMValidationError("reply is not a JSON object")
    if len(rest) > MAX_TRAILING_NOISE or not set(rest) <= _TRAILING_NOISE:
        raise LLMValidationError("reply has text after the JSON object")
    return value


def _is_json_object(text: str) -> bool:
    try:
        extract_json_object(text)
    except LLMValidationError:
        return False
    return True


def _reject_constant(name: str) -> float:
    raise ValueError(f"non-finite JSON constant {name}")
