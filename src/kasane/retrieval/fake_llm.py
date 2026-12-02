"""Deterministic LLM provider for tests and offline use (#67)."""

from __future__ import annotations

from collections.abc import Sequence

from .llm import (
    CAPABILITY_CHAT,
    CAPABILITY_JSON,
    LLMRequest,
    LLMResponse,
    validate_timeout,
)


class ScriptedLLMProvider:
    """Returns scripted responses in order and records every request.

    An ``Exception`` instance in the script is raised instead of returned,
    which lets tests inject the provider failures Level 1 already handles
    (``TimeoutError``, ``ConnectionError``, ``RuntimeError``).
    """

    provider_id = "test:scripted-llm"
    model_id = "test:scripted-v1"
    capabilities = frozenset({CAPABILITY_CHAT, CAPABILITY_JSON})

    def __init__(self, script: Sequence[str | LLMResponse | Exception]) -> None:
        self._script = list(script)
        self.requests: list[LLMRequest] = []
        self.timeouts: list[float] = []

    def complete(self, request: LLMRequest, *, timeout_seconds: float) -> LLMResponse:
        timeout_seconds = validate_timeout(timeout_seconds)
        self.requests.append(request)
        self.timeouts.append(timeout_seconds)
        if not self._script:
            raise RuntimeError("scripted provider has no response left")
        item = self._script.pop(0)
        if isinstance(item, Exception):
            raise item
        if isinstance(item, str):
            return LLMResponse(text=item, finish_reason="stop")
        return item
