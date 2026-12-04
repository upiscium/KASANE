"""The OpenAI-compatible LLM adapter against a local fake server (#68)."""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Callable, Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest

from kasane.retrieval.http_json import MAX_RESPONSE_BYTES
from kasane.retrieval.llm import (
    LLMMessage,
    LLMRequest,
    LLMValidationError,
    validate_llm_provider,
    validate_llm_response,
)
from kasane.retrieval.openai_llm import (
    OpenAICompatibleLLM,
    llm_provider_from_env,
)


class Fake:
    """A scripted chat-completions endpoint that records what it receives."""

    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []
        self.headers: list[dict[str, str]] = []
        self.paths: list[str] = []
        self.respond: Callable[[BaseHTTPRequestHandler], None] = ok_json("{}")
        self.url = ""


def completion(content: Any, finish: str = "stop", usage: Any = None) -> bytes:
    body: dict[str, Any] = {
        "choices": [{"message": {"content": content}, "finish_reason": finish}]
    }
    if usage is not None:
        body["usage"] = usage
    return json.dumps(body).encode()


def ok_json(
    content: str, finish: str = "stop", usage: Any = None
) -> Callable[[BaseHTTPRequestHandler], None]:
    def respond(handler: BaseHTTPRequestHandler) -> None:
        send(handler, 200, completion(content, finish, usage))

    return respond


def send(
    handler: BaseHTTPRequestHandler,
    status: int,
    body: bytes,
    headers: dict[str, str] | None = None,
) -> None:
    handler.send_response(status)
    handler.send_header("Content-Length", str(len(body)))
    for key, value in (headers or {}).items():
        handler.send_header(key, value)
    handler.end_headers()
    handler.wfile.write(body)


@pytest.fixture
def fake() -> Iterator[Fake]:
    state = Fake()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args: Any) -> None:
            pass

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            state.requests.append(json.loads(self.rfile.read(length)))
            state.headers.append({k.lower(): v for k, v in self.headers.items()})
            state.paths.append(self.path)
            state.respond(self)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    state.url = f"http://127.0.0.1:{server.server_address[1]}/v1"
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield state
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def request(**fields: Any) -> LLMRequest:
    base: dict[str, Any] = {
        "messages": (LLMMessage("system", "rules"), LLMMessage("user", "question")),
        "max_output_tokens": 64,
    }
    base.update(fields)
    return LLMRequest(**base)


def test_successful_completion_round_trips_and_validates(fake: Fake) -> None:
    fake.respond = ok_json(
        '{"a": 1}', usage={"prompt_tokens": 12, "completion_tokens": 5}
    )
    llm = OpenAICompatibleLLM(fake.url, "qwen-test")
    validate_llm_provider(llm)
    req = request()

    response = validate_llm_response(llm.complete(req, timeout_seconds=5), req)

    assert (response.text, response.finish_reason) == ('{"a": 1}', "stop")
    assert (response.input_tokens, response.output_tokens) == (12, 5)
    body = fake.requests[0]
    assert fake.paths == ["/v1/chat/completions"]
    assert body["model"] == "qwen-test"
    assert body["max_tokens"] == 64 and body["temperature"] == 0
    assert body["stream"] is False
    assert body["response_format"] == {"type": "json_object"}
    assert [m["role"] for m in body["messages"]] == ["system", "user"]


def test_identity_and_capabilities_are_declared() -> None:
    on = OpenAICompatibleLLM("http://llm.internal:8080/v1", "m")
    off = OpenAICompatibleLLM("http://llm.internal:8080/v1", "m", json_mode=False)

    assert on.provider_id == "openai-compatible:llm.internal:8080"
    assert on.capabilities == {"chat_completions", "json_mode"}
    assert off.capabilities == {"chat_completions"}


def test_json_mode_off_omits_response_format(fake: Fake) -> None:
    llm = OpenAICompatibleLLM(fake.url, "m", json_mode=False)

    llm.complete(request(), timeout_seconds=5)
    llm.complete(request(response_format="text"), timeout_seconds=5)

    assert all("response_format" not in body for body in fake.requests)


def test_text_format_omits_response_format_even_when_json_mode_is_on(
    fake: Fake,
) -> None:
    OpenAICompatibleLLM(fake.url, "m").complete(
        request(response_format="text"), timeout_seconds=5
    )

    assert "response_format" not in fake.requests[0]


def test_api_key_is_sent_only_when_configured(fake: Fake) -> None:
    OpenAICompatibleLLM(fake.url, "m").complete(request(), timeout_seconds=5)
    OpenAICompatibleLLM(fake.url, "m", api_key="sk-test").complete(
        request(), timeout_seconds=5
    )

    assert "authorization" not in fake.headers[0]
    assert fake.headers[1]["authorization"] == "Bearer sk-test"


def test_api_key_never_appears_in_errors(fake: Fake) -> None:
    fake.respond = lambda h: send(h, 401, b'{"error": "bad key sk-test"}')
    llm = OpenAICompatibleLLM(fake.url, "m", api_key="sk-test")

    with pytest.raises(RuntimeError) as error:
        llm.complete(request(), timeout_seconds=5)

    assert "401" in str(error.value)
    assert "sk-test" not in str(error.value)
    assert "sk-test" not in repr(llm.__dict__.get("provider_id"))


def test_http_errors_are_provider_failures_without_the_body(fake: Fake) -> None:
    fake.respond = lambda h: send(h, 500, b"prompt echo: secret-text")

    with pytest.raises(RuntimeError) as error:
        OpenAICompatibleLLM(fake.url, "m").complete(request(), timeout_seconds=5)

    assert "HTTP 500" in str(error.value)
    assert "secret-text" not in str(error.value)


def test_redirects_are_not_followed(fake: Fake) -> None:
    fake.respond = lambda h: send(h, 307, b"", {"Location": "http://example.invalid/x"})

    with pytest.raises(RuntimeError, match="redirected"):
        OpenAICompatibleLLM(fake.url, "m").complete(request(), timeout_seconds=5)
    assert len(fake.requests) == 1


def test_timeout_maps_to_timeout_error(fake: Fake) -> None:
    def slow(handler: BaseHTTPRequestHandler) -> None:
        time.sleep(1.0)
        send(handler, 200, completion("{}"))

    fake.respond = slow

    with pytest.raises(TimeoutError):
        OpenAICompatibleLLM(fake.url, "m").complete(request(), timeout_seconds=0.2)


def test_unreachable_endpoint_maps_to_connection_error() -> None:
    llm = OpenAICompatibleLLM("http://127.0.0.1:1/v1", "m")

    with pytest.raises(ConnectionError):
        llm.complete(request(), timeout_seconds=2)


def test_oversize_response_is_rejected(fake: Fake) -> None:
    fake.respond = lambda h: send(h, 200, b"x" * (MAX_RESPONSE_BYTES + 10))

    with pytest.raises(RuntimeError, match="size bound"):
        OpenAICompatibleLLM(fake.url, "m").complete(request(), timeout_seconds=5)


@pytest.mark.parametrize(
    "body",
    [b"not json", b"{}", b'{"choices": []}', completion(None), completion(12)],
)
def test_unexpected_shapes_are_validation_errors(fake: Fake, body: bytes) -> None:
    fake.respond = lambda h: send(h, 200, body)

    with pytest.raises(LLMValidationError):
        OpenAICompatibleLLM(fake.url, "m").complete(request(), timeout_seconds=5)


def test_length_is_reported_and_other_finish_reasons_are_failures(fake: Fake) -> None:
    fake.respond = ok_json("{}", "length")
    response = OpenAICompatibleLLM(fake.url, "m").complete(request(), timeout_seconds=5)
    assert response.finish_reason == "length"

    fake.respond = ok_json("{}", "content_filter")
    with pytest.raises(LLMValidationError, match="content_filter"):
        OpenAICompatibleLLM(fake.url, "m").complete(request(), timeout_seconds=5)


def test_invalid_usage_is_ignored(fake: Fake) -> None:
    fake.respond = ok_json("{}", usage={"prompt_tokens": -3, "completion_tokens": "x"})

    response = OpenAICompatibleLLM(fake.url, "m").complete(request(), timeout_seconds=5)

    assert (response.input_tokens, response.output_tokens) == (None, None)


def test_invalid_timeout_is_rejected_before_connecting() -> None:
    llm = OpenAICompatibleLLM("http://127.0.0.1:1/v1", "m")

    with pytest.raises(LLMValidationError):
        llm.complete(request(), timeout_seconds=0)


@pytest.mark.parametrize(
    "url",
    [
        "ftp://x/v1",
        "http:///v1",
        "http://user:pw@host/v1",
        "http://host/v1?key=1",
        "http://host/v1#frag",
        "not a url",
    ],
)
def test_invalid_base_urls_are_rejected(url: str) -> None:
    with pytest.raises(LLMValidationError):
        OpenAICompatibleLLM(url, "m")


def test_blank_model_is_rejected() -> None:
    with pytest.raises(LLMValidationError):
        OpenAICompatibleLLM("http://host/v1", " ")


def test_from_env() -> None:
    assert llm_provider_from_env({}) is None
    with pytest.raises(LLMValidationError):
        llm_provider_from_env({"KASANE_LLM_BASE_URL": "http://h/v1"})
    with pytest.raises(LLMValidationError):
        llm_provider_from_env({"KASANE_LLM_MODEL": "m"})
    provider = llm_provider_from_env(
        {
            "KASANE_LLM_BASE_URL": "http://h/v1",
            "KASANE_LLM_MODEL": "m",
            "KASANE_LLM_JSON_MODE": "0",
        }
    )
    assert provider is not None
    assert provider.capabilities == {"chat_completions"}


def test_provider_id_distinguishes_ports_and_defaults_to_the_host() -> None:
    assert (
        OpenAICompatibleLLM("http://h:1/v1", "m").provider_id
        != OpenAICompatibleLLM("http://h:2/v1", "m").provider_id
    )
    assert OpenAICompatibleLLM("https://h/v1", "m").provider_id == "openai-compatible:h"


def test_from_env_defaults_to_json_mode_on() -> None:
    env = {"KASANE_LLM_BASE_URL": "http://h/v1", "KASANE_LLM_MODEL": "m"}

    default = llm_provider_from_env(env)
    explicit = llm_provider_from_env({**env, "KASANE_LLM_JSON_MODE": "1"})

    assert default is not None and explicit is not None
    assert default.capabilities == {"chat_completions", "json_mode"}
    assert explicit.capabilities == default.capabilities


def test_a_server_that_trickles_bytes_hits_the_total_deadline(fake: Fake) -> None:
    def trickle(handler: BaseHTTPRequestHandler) -> None:
        handler.send_response(200)
        handler.send_header("Content-Length", "100000")
        handler.end_headers()
        for _ in range(20):
            handler.wfile.write(b"x" * 10)
            handler.wfile.flush()
            time.sleep(0.15)

    fake.respond = trickle

    started = time.monotonic()
    with pytest.raises(TimeoutError):
        OpenAICompatibleLLM(fake.url, "m").complete(request(), timeout_seconds=0.5)
    assert time.monotonic() - started < 2.0
