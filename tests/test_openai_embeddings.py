"""OpenAI-compatible Embedding and Rerank adapters against a fake server (#82)."""

from __future__ import annotations

import argparse
import json
import threading
from collections.abc import Callable, Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from kasane.mcp_server.__main__ import _retrieval_backend
from kasane.retrieval import Level1RetrievalService
from kasane.retrieval.embeddings import (
    EmbeddingValidationError,
    embed_documents,
    embed_query,
    validate_embedding_provider,
)
from kasane.retrieval.fake_embeddings import DeterministicEmbeddingProvider
from kasane.retrieval.openai_embeddings import (
    EmbeddingReranker,
    OpenAICompatibleEmbeddings,
    OpenAICompatibleRerank,
    level1_providers_from_env,
    require_capability,
)
from kasane.retrieval.rerank import RerankCandidate
from kasane.retrieval.service import Level0RetrievalService
from kasane.vault.repository import VaultRepository

SPACE = "sha256:" + "ab" * 32


class Fake:
    def __init__(self) -> None:
        self.posts: list[dict[str, Any]] = []
        self.gets: list[str] = []
        self.headers: list[dict[str, str]] = []
        self.paths: list[str] = []
        self.dimension = 3
        self.space_limits: dict[str, int] = {"batch_items": 2, "item_bytes": 40}
        self.post_response: Callable[[dict[str, Any]], tuple[int, bytes]] = self.embed
        self.url = ""

    def embed(self, body: dict[str, Any]) -> tuple[int, bytes]:
        data = [
            {
                "index": i,
                "embedding": [float(len(text)), float(i), 1.0][: self.dimension],
            }
            for i, text in enumerate(body["input"])
        ]
        return 200, json.dumps({"data": data}).encode()

    def spaces(self) -> bytes:
        return json.dumps(
            {
                "data": [
                    {
                        "id": "dual-notes-v1",
                        "x_tsumgi": {
                            "embedding_space_id": SPACE,
                            "dimensions": self.dimension,
                            "effective_limits": self.space_limits,
                        },
                    }
                ]
            }
        ).encode()


@pytest.fixture
def fake() -> Iterator[Fake]:
    state = Fake()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args: Any) -> None:
            pass

        def _send(self, status: int, body: bytes) -> None:
            self.send_response(status)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:
            state.gets.append(self.path)
            state.headers.append({k.lower(): v for k, v in self.headers.items()})
            self._send(200, state.spaces())

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length))
            state.posts.append(body)
            state.paths.append(self.path)
            state.headers.append({k.lower(): v for k, v in self.headers.items()})
            status, payload = state.post_response(body)
            self._send(status, payload)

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


def plain(fake: Fake, **kwargs: Any) -> OpenAICompatibleEmbeddings:
    return OpenAICompatibleEmbeddings(fake.url, "m", dimension=3, **kwargs)


# -- plain OpenAI dialect ------------------------------------------------------
def test_the_plain_provider_passes_the_existing_provider_validation(fake: Fake) -> None:
    provider = plain(fake)

    identity = validate_embedding_provider(provider)

    assert identity.embedding_dimension == 3 and identity.model_id == "m"
    assert provider.provider_id.startswith(
        "openai-compatible-embeddings:http://127.0.0.1"
    )
    assert embed_documents(provider, ["a", "bb"]) == ((1.0, 0.0, 1.0), (2.0, 1.0, 1.0))
    assert embed_query(provider, "xyz") == (3.0, 0.0, 1.0)
    request = fake.posts[0]
    assert request["model"] == "m" and request["encoding_format"] == "float"
    assert "x_tsumgi_input_type" not in request  # no vendor fields on a plain endpoint
    assert fake.paths[0] == "/v1/embeddings"


def test_the_api_key_is_sent_only_as_a_bearer_header(fake: Fake) -> None:
    provider = plain(fake, api_key="s3cret")

    provider.embed_query("q")

    assert fake.headers[0]["authorization"] == "Bearer s3cret"
    assert "s3cret" not in json.dumps(fake.posts)


def test_a_plain_endpoint_needs_a_configured_dimension(fake: Fake) -> None:
    with pytest.raises(EmbeddingValidationError, match="dimension"):
        OpenAICompatibleEmbeddings(fake.url, "m")


def test_large_inputs_are_split_into_batches_in_order(fake: Fake) -> None:
    provider = plain(fake, limits=_limits(batch_items=2))

    vectors = provider.embed_documents(["a", "bb", "ccc", "dddd", "e"])

    assert [v[0] for v in vectors] == [1.0, 2.0, 3.0, 4.0, 1.0]
    assert [len(p["input"]) for p in fake.posts] == [2, 2, 1]


def test_batches_also_respect_the_byte_limit(fake: Fake) -> None:
    provider = plain(fake, limits=_limits(batch_items=10, batch_bytes=8))

    provider.embed_documents(["aaaaa", "bbbbb", "ccccc"])

    assert [len(p["input"]) for p in fake.posts] == [1, 1, 1]


def test_an_input_over_the_item_limit_is_an_error_not_a_truncation(fake: Fake) -> None:
    provider = plain(fake, limits=_limits(item_bytes=10))

    with pytest.raises(EmbeddingValidationError, match="11 bytes"):
        provider.embed_documents(["fine", "x" * 11])
    with pytest.raises(EmbeddingValidationError):
        provider.embed_query("y" * 11)

    assert fake.posts == []  # nothing was sent


def test_a_wrong_dimension_a_missing_vector_and_bad_json_are_rejected(
    fake: Fake,
) -> None:
    provider = plain(fake)
    fake.dimension = 2
    with pytest.raises(EmbeddingValidationError, match="dimension"):
        provider.embed_query("q")
    fake.dimension = 3

    fake.post_response = lambda body: (
        200,
        json.dumps({"data": [{"index": 0, "embedding": [1, 2, 3]}]}).encode(),
    )
    with pytest.raises(EmbeddingValidationError, match="1 vectors for 2 inputs"):
        provider.embed_documents(["a", "b"])

    fake.post_response = lambda body: (200, b"not json")
    with pytest.raises(EmbeddingValidationError, match="response shape"):
        provider.embed_query("q")

    fake.post_response = lambda body: (
        200,
        json.dumps({"data": [{"index": 0, "embedding": [1, "x", 3]}]}).encode(),
    )
    with pytest.raises(EmbeddingValidationError):
        provider.embed_query("q")


def test_out_of_order_items_are_put_back_by_index(fake: Fake) -> None:
    provider = plain(fake)
    fake.post_response = lambda body: (
        200,
        json.dumps(
            {
                "data": [
                    {"index": 1, "embedding": [2, 2, 2]},
                    {"index": 0, "embedding": [1, 1, 1]},
                ]
            }
        ).encode(),
    )

    assert provider.embed_documents(["a", "b"]) == ((1.0, 1.0, 1.0), (2.0, 2.0, 2.0))


def test_transport_failures_are_provider_failures_without_the_body(fake: Fake) -> None:
    provider = plain(fake)
    fake.post_response = lambda body: (500, b"the prompt was: " + b"secret text")
    with pytest.raises(RuntimeError, match="HTTP 500") as error:
        provider.embed_query("q")
    assert "secret" not in str(error.value)

    dead = OpenAICompatibleEmbeddings("http://127.0.0.1:1/v1", "m", dimension=3)
    with pytest.raises(ConnectionError):
        dead.embed_query("q")


@pytest.mark.parametrize(
    "url", ["ftp://h/v1", "http:///v1", "http://u:p@h/v1", "http://h/v1?k=1"]
)
def test_unsafe_base_urls_are_refused(url: str) -> None:
    with pytest.raises(EmbeddingValidationError):
        OpenAICompatibleEmbeddings(url, "m", dimension=3)


# -- TSUMGI dialect ------------------------------------------------------------
def test_the_tsumgi_dialect_discovers_the_space_and_pins_it(fake: Fake) -> None:
    provider = OpenAICompatibleEmbeddings(fake.url, "dual-notes-v1", dialect="tsumgi")

    assert fake.gets == ["/v1/embedding-spaces"]
    assert provider.embedding_dimension == 3
    assert provider.model_id == f"dual-notes-v1@{SPACE}"  # the space is the identity
    provider.embed_documents(["a"])
    provider.embed_query("q")
    assert fake.posts[0]["x_tsumgi_input_type"] == "document"
    assert fake.posts[1]["x_tsumgi_input_type"] == "query"
    assert all(p["x_tsumgi_embedding_space_id"] == SPACE for p in fake.posts)
    assert all(p["model"] == "dual-notes-v1" for p in fake.posts)  # not the identity


def test_the_tsumgi_dialect_takes_its_limits_from_the_endpoint(fake: Fake) -> None:
    provider = OpenAICompatibleEmbeddings(fake.url, "dual-notes-v1", dialect="tsumgi")

    assert provider.limits.batch_items == 2 and provider.limits.item_bytes == 40
    provider.embed_documents(["a", "b", "c"])
    assert [len(p["input"]) for p in fake.posts] == [2, 1]
    with pytest.raises(EmbeddingValidationError, match="accepts 40"):
        provider.embed_query("x" * 41)


def test_the_tsumgi_dialect_refuses_unknown_models_and_mismatched_pins(
    fake: Fake,
) -> None:
    with pytest.raises(EmbeddingValidationError, match="does not list"):
        OpenAICompatibleEmbeddings(fake.url, "nope", dialect="tsumgi")
    with pytest.raises(EmbeddingValidationError, match="space id"):
        OpenAICompatibleEmbeddings(
            fake.url, "dual-notes-v1", dialect="tsumgi", space_id="sha256:other"
        )
    with pytest.raises(EmbeddingValidationError, match="dimension"):
        OpenAICompatibleEmbeddings(
            fake.url, "dual-notes-v1", dialect="tsumgi", dimension=7
        )
    with pytest.raises(EmbeddingValidationError, match="dialect"):
        OpenAICompatibleEmbeddings(fake.url, "m", dimension=3, dialect="other")


def test_a_changed_space_changes_the_identity_so_the_index_is_rebuilt(
    fake: Fake,
) -> None:
    first = OpenAICompatibleEmbeddings(fake.url, "dual-notes-v1", dialect="tsumgi")
    global SPACE
    original = SPACE
    SPACE = "sha256:" + "cd" * 32
    try:
        second = OpenAICompatibleEmbeddings(fake.url, "dual-notes-v1", dialect="tsumgi")
    finally:
        SPACE = original

    assert first.model_id != second.model_id


# -- Rerank --------------------------------------------------------------------
def candidates(*docs: str) -> list[RerankCandidate]:
    return [RerankCandidate(f"vault://r/{i}", doc) for i, doc in enumerate(docs)]


def test_the_embedding_reranker_orders_by_cosine_and_declares_rerank(
    fake: Fake,
) -> None:
    provider = plain(fake)
    reranker = EmbeddingReranker(provider)
    fake.post_response = _vectors({"q": [1, 0, 0], "a": [0, 1, 0], "b": [1, 0.1, 0]})

    ranked = reranker.rerank("q", candidates("a", "b"))

    assert [r.knowledge_ref for r in ranked] == ["vault://r/1", "vault://r/0"]
    assert ranked[0].score > ranked[1].score
    assert reranker.capabilities == frozenset({"rerank"})
    assert reranker.model_id == provider.model_id
    assert reranker.rerank("q", []) == ()


def test_a_zero_vector_scores_zero(fake: Fake) -> None:
    reranker = EmbeddingReranker(plain(fake))
    fake.post_response = _vectors({"q": [1, 0, 0], "a": [0, 0, 0]})

    (only,) = reranker.rerank("q", candidates("a"))

    assert only.score == 0.0


def test_native_rerank_scores_every_candidate_once(fake: Fake) -> None:
    reranker = OpenAICompatibleRerank(fake.url, "rr", api_key="k")
    fake.post_response = lambda body: (
        200,
        json.dumps(
            {
                "results": [
                    {"index": 1, "relevance_score": 0.9},
                    {"index": 0, "relevance_score": 0.1},
                ]
            }
        ).encode(),
    )

    ranked = reranker.rerank("query", candidates("a", "b"))

    assert [r.knowledge_ref for r in ranked] == ["vault://r/1", "vault://r/0"]
    assert fake.paths == ["/v1/rerank"]
    assert fake.posts[0] == {"model": "rr", "query": "query", "documents": ["a", "b"]}
    assert fake.headers[0]["authorization"] == "Bearer k"


@pytest.mark.parametrize(
    "results",
    [
        [{"index": 0, "relevance_score": 1}],  # candidate 1 not scored
        [
            {"index": 0, "relevance_score": 1},
            {"index": 0, "relevance_score": 2},
        ],  # duplicate
        [
            {"index": 0, "relevance_score": 1},
            {"index": 1, "relevance_score": float("nan")},
        ],
        [{"index": 0, "relevance_score": 1}, {"index": 5, "relevance_score": 1}],
    ],
)
def test_a_native_rerank_response_must_cover_every_candidate(
    fake: Fake, results: list[dict[str, Any]]
) -> None:
    reranker = OpenAICompatibleRerank(fake.url, "rr")
    fake.post_response = lambda body: (
        200,
        json.dumps({"results": results}).encode(),
    )

    with pytest.raises(EmbeddingValidationError):
        reranker.rerank("q", candidates("a", "b"))


def test_a_native_rerank_404_is_a_provider_failure(fake: Fake) -> None:
    reranker = OpenAICompatibleRerank(fake.url, "rr")
    fake.post_response = lambda body: (404, b'{"detail":"Not Found"}')

    with pytest.raises(RuntimeError, match="HTTP 404"):
        reranker.rerank("q", candidates("a"))


# -- capabilities and configuration -------------------------------------------
class NoEmbeddings:
    provider_id = "p"
    model_id = "m"
    capabilities = frozenset({"chat_completions"})


def test_a_provider_that_declares_other_capabilities_is_refused() -> None:
    with pytest.raises(EmbeddingValidationError, match="'embeddings' capability"):
        require_capability(NoEmbeddings(), "embeddings")
    require_capability(DeterministicEmbeddingProvider(), "embeddings")  # undeclared: ok


def test_level1_refuses_a_provider_without_the_needed_capability(
    tmp_path: Path,
) -> None:
    repository = VaultRepository(tmp_path / "vault.db")

    with pytest.raises(EmbeddingValidationError):
        Level1RetrievalService(repository, embedding_provider=NoEmbeddings())
    with pytest.raises(EmbeddingValidationError):
        Level1RetrievalService(repository, rerank_provider=NoEmbeddings())


def test_the_environment_selects_the_providers_and_is_off_by_default(
    fake: Fake,
) -> None:
    assert level1_providers_from_env({}) is None
    embeddings, reranker = level1_providers_from_env(
        {
            "KASANE_EMBEDDING_BASE_URL": fake.url,
            "KASANE_EMBEDDING_MODEL": "m",
            "KASANE_EMBEDDING_DIMENSION": "3",
        }
    )  # type: ignore[misc]
    assert isinstance(embeddings, OpenAICompatibleEmbeddings)
    assert isinstance(reranker, EmbeddingReranker)

    _, native = level1_providers_from_env(  # type: ignore[misc]
        {
            "KASANE_EMBEDDING_BASE_URL": fake.url,
            "KASANE_EMBEDDING_MODEL": "m",
            "KASANE_EMBEDDING_DIMENSION": "3",
            "KASANE_RERANK_BASE_URL": fake.url,
            "KASANE_RERANK_MODEL": "rr",
        }
    )
    assert isinstance(native, OpenAICompatibleRerank)


@pytest.mark.parametrize(
    "env",
    [
        {"KASANE_EMBEDDING_BASE_URL": "http://h/v1"},
        {"KASANE_EMBEDDING_MODEL": "m"},
        {
            "KASANE_EMBEDDING_BASE_URL": "http://h/v1",
            "KASANE_EMBEDDING_MODEL": "m",
            "KASANE_EMBEDDING_DIMENSION": "three",
        },
        {
            "KASANE_EMBEDDING_BASE_URL": "http://h/v1",
            "KASANE_EMBEDDING_MODEL": "m",
            "KASANE_EMBEDDING_DIMENSION": "3",
            "KASANE_RERANK_BASE_URL": "http://h/v1",
        },
    ],
)
def test_half_configured_environments_are_errors(env: dict[str, str]) -> None:
    with pytest.raises(EmbeddingValidationError):
        level1_providers_from_env(env)


def test_the_mcp_backend_enables_level1_from_the_environment_alone(
    fake: Fake, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    level0 = Level0RetrievalService(VaultRepository(tmp_path / "vault.db"))
    env = {
        "KASANE_EMBEDDING_BASE_URL": fake.url,
        "KASANE_EMBEDDING_MODEL": "m",
        "KASANE_EMBEDDING_DIMENSION": "3",
    }

    off = _retrieval_backend(argparse.ArgumentParser(), level0, {})
    on = _retrieval_backend(argparse.ArgumentParser(), level0, env)

    assert off is level0
    assert isinstance(on, Level1RetrievalService)
    assert on.semantic_service is not None and on.llm_provider is None
    assert "Level 1 enabled" in capsys.readouterr().err


def test_the_mcp_backend_exits_cleanly_on_a_bad_embedding_configuration(
    tmp_path: Path,
) -> None:
    level0 = Level0RetrievalService(VaultRepository(tmp_path / "vault.db"))
    env = {
        "KASANE_EMBEDDING_BASE_URL": "http://127.0.0.1:1/v1",
        "KASANE_EMBEDDING_MODEL": "m",
    }

    with pytest.raises(SystemExit) as exit_info:
        _retrieval_backend(argparse.ArgumentParser(), level0, env)

    assert exit_info.value.code == 2

    with pytest.raises(SystemExit) as exit_info:
        _retrieval_backend(
            argparse.ArgumentParser(),
            level0,
            {**env, "KASANE_EMBEDDING_DIALECT": "tsumgi"},  # discovery: unreachable
        )
    assert exit_info.value.code == 2


# -- helpers -------------------------------------------------------------------
def _limits(**kwargs: Any) -> Any:
    from kasane.retrieval.openai_embeddings import EmbeddingLimits

    return EmbeddingLimits(**kwargs)


def _vectors(
    table: dict[str, list[float]],
) -> Callable[[dict[str, Any]], tuple[int, bytes]]:
    def respond(body: dict[str, Any]) -> tuple[int, bytes]:
        data = [
            {"index": i, "embedding": table[text]}
            for i, text in enumerate(body["input"])
        ]
        return 200, json.dumps({"data": data}).encode()

    return respond


def test_the_reranker_can_shorten_documents_to_the_endpoints_item_limit(
    fake: Fake,
) -> None:
    provider = plain(fake)
    seen: list[list[str]] = []

    def record(body: dict[str, Any]) -> tuple[int, bytes]:
        seen.append(body["input"])
        return fake.embed(body)

    fake.post_response = record
    reranker = EmbeddingReranker(provider, max_document_bytes=4)

    reranker.rerank("q", candidates("abcdefgh", "あい"))  # 'あ' is 3 bytes

    assert seen[1] == ["abcd", "あ"]  # cut on a character boundary, never mid-character
    with pytest.raises(EmbeddingValidationError):
        EmbeddingReranker(provider, max_document_bytes=0)


def test_the_environment_can_set_the_rerank_document_size(fake: Fake) -> None:
    _, reranker = level1_providers_from_env(  # type: ignore[misc]
        {
            "KASANE_EMBEDDING_BASE_URL": fake.url,
            "KASANE_EMBEDDING_MODEL": "m",
            "KASANE_EMBEDDING_DIMENSION": "3",
            "KASANE_RERANK_DOCUMENT_BYTES": "300",
        }
    )
    assert reranker._max_document_bytes == 300
    with pytest.raises(EmbeddingValidationError):
        level1_providers_from_env(
            {
                "KASANE_EMBEDDING_BASE_URL": fake.url,
                "KASANE_EMBEDDING_MODEL": "m",
                "KASANE_EMBEDDING_DIMENSION": "3",
                "KASANE_RERANK_DOCUMENT_BYTES": "lots",
            }
        )


def test_http_and_https_endpoints_have_different_identities() -> None:
    a = OpenAICompatibleEmbeddings("http://gw.example/v1", "m", dimension=3)
    b = OpenAICompatibleEmbeddings("https://gw.example/v1", "m", dimension=3)

    assert a.provider_id != b.provider_id  # the derived index is not shared


def test_a_document_that_shortens_to_nothing_is_a_clear_error(fake: Fake) -> None:
    reranker = EmbeddingReranker(plain(fake), max_document_bytes=1)

    with pytest.raises(EmbeddingValidationError, match="empty after shortening"):
        reranker.rerank("q", candidates("あい"))
    assert fake.posts == []


def test_the_document_limit_with_a_native_endpoint_is_refused(fake: Fake) -> None:
    with pytest.raises(EmbeddingValidationError, match="embedding-based reranker"):
        level1_providers_from_env(
            {
                "KASANE_EMBEDDING_BASE_URL": fake.url,
                "KASANE_EMBEDDING_MODEL": "m",
                "KASANE_EMBEDDING_DIMENSION": "3",
                "KASANE_RERANK_BASE_URL": fake.url,
                "KASANE_RERANK_MODEL": "rr",
                "KASANE_RERANK_DOCUMENT_BYTES": "300",
            }
        )


def test_a_bad_timeout_is_an_embedding_validation_error(fake: Fake) -> None:
    with pytest.raises(EmbeddingValidationError):
        plain(fake, timeout_seconds=0)
