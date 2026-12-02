"""OpenAI-compatible chat-completions adapter for ``LLMProvider`` (#68).

Standard library only.  Deliberately conservative: redirects are not followed,
the response size is bounded, the API key comes from the environment and is
never logged or placed in an exception, and provider failures map onto the
exception types retrieval already treats as provider failures
(``TimeoutError``, ``ConnectionError``, ``RuntimeError``).
"""

from __future__ import annotations

import http.client
import json
import ssl
from collections.abc import Mapping
from typing import Any
from urllib.parse import urlsplit

from .llm import (
    CAPABILITY_CHAT,
    CAPABILITY_JSON,
    LLMRequest,
    LLMResponse,
    LLMValidationError,
    validate_timeout,
)

MAX_RESPONSE_BYTES = 1_048_576
ENV_BASE_URL = "KASANE_LLM_BASE_URL"
ENV_MODEL = "KASANE_LLM_MODEL"
ENV_API_KEY = "KASANE_LLM_API_KEY"
ENV_JSON_MODE = "KASANE_LLM_JSON_MODE"


class OpenAICompatibleLLM:
    """``POST {base_url}/chat/completions`` with a declared identity."""

    def __init__(
        self,
        base_url: str,
        model_id: str,
        *,
        api_key: str | None = None,
        json_mode: bool = True,
    ) -> None:
        parts = urlsplit(base_url)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            raise LLMValidationError("base_url must be an http(s) URL")
        if parts.username or parts.password or parts.query or parts.fragment:
            raise LLMValidationError(
                "base_url must not carry credentials, a query or a fragment"
            )
        if not isinstance(model_id, str) or not model_id.strip():
            raise LLMValidationError("model_id must be a non-empty string")
        self._scheme = parts.scheme
        self._host = parts.hostname
        self._port = parts.port
        self._path = parts.path.rstrip("/") + "/chat/completions"
        self._api_key = api_key or None
        self._json_mode = json_mode
        self.provider_id = f"openai-compatible:{parts.hostname}"
        self.model_id = model_id
        self.capabilities = frozenset(
            {CAPABILITY_CHAT, CAPABILITY_JSON} if json_mode else {CAPABILITY_CHAT}
        )

    def complete(self, request: LLMRequest, *, timeout_seconds: float) -> LLMResponse:
        timeout = validate_timeout(timeout_seconds)
        body: dict[str, Any] = {
            "model": self.model_id,
            "messages": [
                {"role": m.role, "content": m.content} for m in request.messages
            ],
            "max_tokens": request.max_output_tokens,
            "temperature": 0,
            "stream": False,
        }
        if request.response_format == "json_object" and self._json_mode:
            body["response_format"] = {"type": "json_object"}
        payload = self._post(json.dumps(body).encode("utf-8"), timeout)
        return self._parse(payload)

    def _post(self, body: bytes, timeout: float) -> bytes:
        connection: http.client.HTTPConnection
        if self._scheme == "https":
            connection = http.client.HTTPSConnection(
                self._host,
                self._port,
                timeout=timeout,
                context=ssl.create_default_context(),
            )
        else:
            connection = http.client.HTTPConnection(
                self._host, self._port, timeout=timeout
            )
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"
        try:
            connection.request("POST", self._path, body=body, headers=headers)
            response = connection.getresponse()
            data = response.read(MAX_RESPONSE_BYTES + 1)
            status = response.status
        except TimeoutError as error:
            raise TimeoutError("LLM provider timed out") from error
        except (OSError, http.client.HTTPException) as error:
            raise ConnectionError("LLM provider unreachable") from error
        finally:
            connection.close()
        if len(data) > MAX_RESPONSE_BYTES:
            raise RuntimeError("LLM provider response exceeds the size bound")
        if 300 <= status < 400:
            raise RuntimeError(f"LLM provider redirected (HTTP {status}); not followed")
        if status >= 400:
            # The body is not echoed: it may repeat the prompt or a credential.
            raise RuntimeError(f"LLM provider returned HTTP {status}")
        return data

    @staticmethod
    def _parse(payload: bytes) -> LLMResponse:
        try:
            value = json.loads(payload)
            choice = value["choices"][0]
            text = choice["message"]["content"]
            finish = choice["finish_reason"]
        except (ValueError, KeyError, IndexError, TypeError) as error:
            raise LLMValidationError("unexpected provider response shape") from error
        if not isinstance(text, str):
            raise LLMValidationError("provider returned no text content")
        if finish not in ("stop", "length"):
            raise RuntimeError(f"provider finished with {finish!r}")
        usage = value.get("usage") if isinstance(value, dict) else None
        usage = usage if isinstance(usage, dict) else {}
        return LLMResponse(
            text=text,
            finish_reason=finish,
            input_tokens=_count(usage.get("prompt_tokens")),
            output_tokens=_count(usage.get("completion_tokens")),
        )


def _count(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def llm_provider_from_env(
    environ: Mapping[str, str],
) -> OpenAICompatibleLLM | None:
    """The configured provider, or ``None`` when no endpoint is configured.

    ``KASANE_LLM_BASE_URL`` and ``KASANE_LLM_MODEL`` must be set together;
    ``KASANE_LLM_API_KEY`` is optional; ``KASANE_LLM_JSON_MODE=0`` turns off the
    ``response_format`` parameter for endpoints that reject it.
    """

    base_url = environ.get(ENV_BASE_URL)
    model = environ.get(ENV_MODEL)
    if not base_url and not model:
        return None
    if not base_url or not model:
        raise LLMValidationError(f"{ENV_BASE_URL} and {ENV_MODEL} must be set together")
    return OpenAICompatibleLLM(
        base_url,
        model,
        api_key=environ.get(ENV_API_KEY),
        json_mode=environ.get(ENV_JSON_MODE, "1") != "0",
    )
