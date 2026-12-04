# LLM provider (OpenAI-compatible)

`kasane.retrieval.openai_llm.OpenAICompatibleLLM` implements the `LLMProvider` boundary ([`level-2-librarian.md`](level-2-librarian.md)) against any endpoint that serves `POST <base_url>/chat/completions`. Nothing in retrieval calls it yet; Level 2 will.

## Configuration

| Environment | Meaning |
| --- | --- |
| `KASANE_LLM_BASE_URL` | e.g. `http://localhost:11434/v1` or `https://host/v1` (no credentials, query or fragment) |
| `KASANE_LLM_MODEL` | model id sent as `model` (set together with the base URL) |
| `KASANE_LLM_API_KEY` | optional; sent as `Authorization: Bearer ...`, never logged or put in an error |
| `KASANE_LLM_JSON_MODE` | `0` omits the `response_format` parameter for endpoints that reject it (default `1`); the provider then declares only `chat_completions`. Level 2 does not require `json_mode`: it validates JSON itself |

`llm_provider_from_env(os.environ)` returns the provider, or `None` when no endpoint is configured (Level 2 then stays off).

## Behaviour

- Requests: `temperature 0`, `stream false`, `max_tokens` from the request, `response_format: json_object` only when the request asks for JSON **and** JSON mode is on. JSON output is validated by `validate_llm_response` whether or not the endpoint enforces it.
- Failures map onto the types retrieval already treats as provider failures: unreachable -> `ConnectionError`, timeout (including a slow trickle of bytes: the deadline covers the whole read) -> `TimeoutError`, HTTP >= 400, redirects (not followed) or oversize (> 1 MiB) -> `RuntimeError`; a malformed body or a `finish_reason` other than `stop`/`length` (for example `content_filter`, `tool_calls`) -> `LLMValidationError`. Response bodies are not echoed into errors.
- `finish_reason: length` is reported as such; the caller decides (`validate_llm_response` rejects it unless truncation is allowed).
- The endpoint receives whatever text Level 2 sends it, which can include private knowledge: whether an endpoint is acceptable for that is the operator's call ([`level-2-librarian.md`](level-2-librarian.md), "Privacy and responsibility").

## Smoke run (2026-12-02)

Endpoint: the maintainer's TSUMGI gateway (`https://tsumgi.arc.upiscium.dev/v1`), model `qwen3.8-27b`. Three identical short prompts (a synthetic query, no knowledge text):

- The gateway **rejects `response_format`** (`unsupported_field`, HTTP 400), so it needs `KASANE_LLM_JSON_MODE=0`.
- With JSON mode off all three calls returned the expected JSON object with `finish_reason: stop`.
- Latency per call was **1.2 s, 7.0 s and 14.0 s** (the gateway serves one request at a time per model profile, so calls queue behind other sessions). With Level 2's 30 s whole-request deadline and up to 3 calls this is tight; the deadline logic must treat a slow provider as a normal fallback (`level2_deadline`).
- Not exercised: the `Authorization` header against a real key, and long prompts.

## Level 2 end-to-end smoke run (2026-12-03)

`Level1RetrievalService(..., llm_provider=OpenAICompatibleLLM(..., json_mode=False), level2_policy="always")` in mode `thorough` on the caller-load corpus (`evaluation/caller-load/`), same gateway, model `qwen3-4b-instruct-2507` (a small, fast model offered for this purpose; no `response_format`). One run per task, no averaging:

| Task | Total time | Capsule | Claims | Fact retention |
| --- | ---: | --- | ---: | ---: |
| t01 rotate keys (ambiguous, TLS task) | 9.9 s | level 2 `[0,2]`, degraded | 3 | 0.33 |
| t03 rotate DB credentials | 7.5 s | complete | 3 | 1.00 |
| t05 retry policy | 5.9 s | complete | 2 | 1.00 |
| t12 conflicting cache TTLs | 4.8 s | complete | 2 | 1.00 |
| t16 incident runbook (long body) | 5.4 s | complete | 1 | 0.25 |
| t17 migration runbook (long body) | 5.8 s | complete | 2 | 0.25 |

Findings from the first real run, all fixed in this change: the model sometimes appends a stray quote after the JSON object (now tolerated, see `extract_json_object`); a Level 2 capsule was always `degraded` because candidates the model did not cite counted as lost evidence (now the cited evidence is shown first); fallbacks lost the call counts (now kept).

Open (measured by the A/B, not fixed here): the model only sees a 512-character window per record, so facts buried deep in long bodies (t16, t17) are not retained (0.25, the same as Level 0); the ambiguous query t01 needs the task text (the A/B question).

## Not covered yet

Embedding and rerank adapters: see [`embedding-provider.md`](embedding-provider.md) (Issue #82).
