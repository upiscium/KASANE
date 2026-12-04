"""OpenAI-compatible Embedding and Rerank adapters (#82).

``OpenAICompatibleEmbeddings`` implements ``EmbeddingProvider`` against
``POST <base_url>/embeddings`` and shares the bounded transport of the LLM
adapter (``http_json``).  Two dialects:

* ``openai`` (default): the plain OpenAI request.  The vector dimension must be
  configured, because a plain endpoint does not advertise it.
* ``tsumgi``: the TSUMGI gateway.  Every request must carry the input role
  (``x_tsumgi_input_type``) and the pinned embedding space
  (``x_tsumgi_embedding_space_id``); both the dimension and the batch limits
  come from ``GET <base_url>/embedding-spaces``.  The space id is part of the
  advertised model id, so a changed space changes the provider identity and the
  derived semantic index is rebuilt instead of mixing vector spaces.

Nothing is truncated silently: an input over the endpoint's limit raises
``EmbeddingValidationError`` (a ``ValueError``), which Level 1 reports as a
provider failure and falls back from.  Rerank is built on embeddings
(``EmbeddingReranker``); a native ``/rerank`` endpoint is used only when the
operator declares one (``OpenAICompatibleRerank``).
"""

from __future__ import annotations

import json
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from . import http_json
from .embeddings import (
    EmbeddingValidationError,
    EmbeddingVector,
    validate_embedding_vector,
    validate_provider_identity,
)
from .llm import LLMValidationError, validate_timeout
from .rerank import RerankCandidate, RerankedCandidate

CAPABILITY_EMBEDDINGS = "embeddings"
CAPABILITY_RERANK = "rerank"
DEFAULT_TIMEOUT_SECONDS = 30.0


def _timeout(value: float) -> float:
    try:
        return validate_timeout(value)
    except LLMValidationError as error:
        raise EmbeddingValidationError(str(error)) from error


DEFAULT_BATCH_ITEMS = 32

ENV_BASE_URL = "KASANE_EMBEDDING_BASE_URL"
ENV_MODEL = "KASANE_EMBEDDING_MODEL"
ENV_API_KEY = "KASANE_EMBEDDING_API_KEY"
ENV_DIALECT = "KASANE_EMBEDDING_DIALECT"
ENV_DIMENSION = "KASANE_EMBEDDING_DIMENSION"
ENV_SPACE_ID = "KASANE_EMBEDDING_SPACE_ID"
ENV_RERANK_DOCUMENT_BYTES = "KASANE_RERANK_DOCUMENT_BYTES"
ENV_RERANK_BASE_URL = "KASANE_RERANK_BASE_URL"
ENV_RERANK_MODEL = "KASANE_RERANK_MODEL"
ENV_RERANK_API_KEY = "KASANE_RERANK_API_KEY"


@dataclass(frozen=True)
class EmbeddingLimits:
    """What the endpoint accepts per request (``None`` = not declared).

    Batch size, item bytes and batch bytes are enforced before a request is
    sent.  The token limits are recorded for the operator but **not**
    pre-enforced: the tokenizer is the endpoint's, so an input within the byte
    limits can still be refused by it (HTTP 400, a provider failure).
    """

    batch_items: int = DEFAULT_BATCH_ITEMS
    item_bytes: int | None = None
    batch_bytes: int | None = None
    item_tokens: int | None = None
    aggregate_tokens: int | None = None


class OpenAICompatibleEmbeddings:
    """``POST {base_url}/embeddings`` with a declared, validated identity."""

    capabilities = frozenset({CAPABILITY_EMBEDDINGS})

    def __init__(
        self,
        base_url: str,
        model_id: str,
        *,
        dimension: int | None = None,
        api_key: str | None = None,
        dialect: str = "openai",
        space_id: str | None = None,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
        limits: EmbeddingLimits | None = None,
    ) -> None:
        if dialect not in ("openai", "tsumgi"):
            raise EmbeddingValidationError("dialect must be 'openai' or 'tsumgi'")
        try:
            self._endpoint = http_json.parse_base_url(base_url)
        except ValueError as error:
            raise EmbeddingValidationError(str(error)) from error
        self._timeout = _timeout(timeout_seconds)
        self._api_key = api_key or None
        self._dialect = dialect
        self._model = model_id
        self._space_id = space_id
        self.limits = limits or EmbeddingLimits()
        if dialect == "tsumgi":
            space = self._discover_space()
            self._space_id = space.space_id
            dimension = space.dimension if dimension is None else dimension
            if dimension != space.dimension:
                raise EmbeddingValidationError(
                    f"configured dimension {dimension} differs from the endpoint's "
                    f"{space.dimension}"
                )
            self.limits = limits or space.limits
            # The space id is part of the identity: another space, another index.
            advertised = f"{model_id}@{space.space_id}"
        else:
            advertised = model_id
        if dimension is None:
            raise EmbeddingValidationError(
                f"the vector dimension of an OpenAI endpoint must be configured "
                f"({ENV_DIMENSION})"
            )
        # The scheme is part of the identity: it is persisted with the derived
        # index, and http and https at one host may be different backends.
        self.provider_id = (
            f"openai-compatible-embeddings:"
            f"{self._endpoint.scheme}://{self._endpoint.authority}"
        )
        self.model_id = advertised
        self.embedding_dimension = dimension
        validate_provider_identity(self.provider_id, self.model_id, dimension)

    # -- EmbeddingProvider -------------------------------------------------------
    def embed_documents(self, texts: Sequence[str]) -> Sequence[EmbeddingVector]:
        vectors: list[EmbeddingVector] = []
        for batch in self._batches(texts):
            vectors.extend(self._embed(batch, "document"))
        return tuple(vectors)

    def embed_query(self, text: str) -> EmbeddingVector:
        self._check_item(text)
        return self._embed([text], "query")[0]

    # -- internals ---------------------------------------------------------------
    def _batches(self, texts: Sequence[str]) -> list[list[str]]:
        batches: list[list[str]] = []
        current: list[str] = []
        size = 0
        for text in texts:
            width = self._check_item(text)
            full = len(current) >= self.limits.batch_items or (
                self.limits.batch_bytes is not None
                and current
                and size + width > self.limits.batch_bytes
            )
            if full:
                batches.append(current)
                current, size = [], 0
            current.append(text)
            size += width
        if current:
            batches.append(current)
        return batches

    def _check_item(self, text: str) -> int:
        if not isinstance(text, str) or not text:
            raise EmbeddingValidationError("embedding input must be a non-empty string")
        width = len(text.encode("utf-8"))
        limit = self.limits.item_bytes
        if limit is not None and width > limit:
            # Never truncate silently: a cut document is a different document.
            raise EmbeddingValidationError(
                f"embedding input is {width} bytes; the endpoint accepts {limit}"
            )
        return width

    def _embed(self, texts: Sequence[str], role: str) -> list[EmbeddingVector]:
        body: dict[str, Any] = {
            "model": self._model,
            "input": list(texts),
            "encoding_format": "float",
        }
        if self._dialect == "tsumgi":
            body["x_tsumgi_input_type"] = role
            body["x_tsumgi_embedding_space_id"] = self._space_id
        payload = http_json.request(
            self._endpoint,
            "POST",
            "/embeddings",
            json.dumps(body).encode("utf-8"),
            api_key=self._api_key,
            timeout=self._timeout,
            label="Embedding provider",
        )
        return self._parse(payload, len(texts))

    def _parse(self, payload: bytes, count: int) -> list[EmbeddingVector]:
        try:
            items = json.loads(payload)["data"]
            ordered = sorted(items, key=lambda item: item["index"])
            raw = [item["embedding"] for item in ordered]
            indexes = [item["index"] for item in ordered]
        except (ValueError, KeyError, TypeError) as error:
            raise EmbeddingValidationError(
                "unexpected embedding response shape"
            ) from error
        if indexes != list(range(count)):
            raise EmbeddingValidationError(
                f"embedding response has {len(raw)} vectors for {count} inputs"
            )
        return [
            validate_embedding_vector(
                vector, self.embedding_dimension, label=f"embedding[{i}]"
            )
            for i, vector in enumerate(raw)
        ]

    def _discover_space(self) -> _Space:
        payload = http_json.request(
            self._endpoint,
            "GET",
            "/embedding-spaces",
            None,
            api_key=self._api_key,
            timeout=self._timeout,
            label="Embedding provider",
        )
        return _select_space(payload, self._model, self._space_id)


@dataclass(frozen=True)
class _Space:
    space_id: str
    dimension: int
    limits: EmbeddingLimits


def _select_space(payload: bytes, model: str, pinned: str | None) -> _Space:
    try:
        entries = json.loads(payload)["data"]
        entry = next(e for e in entries if e["id"] == model)
        info = entry["x_tsumgi"]
        space_id = info["embedding_space_id"]
        dimension = info["dimensions"]
        raw = info.get("effective_limits", {})
    except (ValueError, KeyError, TypeError, StopIteration) as error:
        raise EmbeddingValidationError(
            f"the endpoint does not list an embedding space named {model!r}"
        ) from error
    if not isinstance(space_id, str) or not space_id:
        raise EmbeddingValidationError("the endpoint returned no embedding space id")
    if pinned is not None and pinned != space_id:
        raise EmbeddingValidationError(
            "the configured embedding space id differs from the endpoint's"
        )

    def number(key: str) -> int | None:
        value = raw.get(key) if isinstance(raw, dict) else None
        ok = isinstance(value, int) and not isinstance(value, bool) and value > 0
        return value if ok else None

    return _Space(
        space_id,
        dimension,
        EmbeddingLimits(
            batch_items=number("batch_items") or DEFAULT_BATCH_ITEMS,
            item_bytes=number("item_bytes"),
            batch_bytes=number("batch_bytes"),
            item_tokens=number("item_tokens"),
            aggregate_tokens=number("aggregate_tokens"),
        ),
    )


class EmbeddingReranker:
    """Rerank by cosine similarity of query and document embeddings.

    Needs only the ``embeddings`` capability of the underlying provider, so any
    endpoint that can embed can rerank.  Scores are the cosine similarity;
    ties break by reference, so the order is deterministic.

    ``max_document_bytes`` shortens each candidate document (on a character
    boundary) before it is embedded, for endpoints whose per-item limit is
    smaller than Level 1's 2,048-byte rerank documents.  Only the rerank input
    is shortened; nothing else is.
    """

    capabilities = frozenset({CAPABILITY_RERANK})

    def __init__(
        self, embeddings: Any, *, max_document_bytes: int | None = None
    ) -> None:
        if max_document_bytes is not None and max_document_bytes < 1:
            raise EmbeddingValidationError("max_document_bytes must be positive")
        self._max_document_bytes = max_document_bytes
        self._embeddings = embeddings
        self.provider_id = f"embedding-rerank:{embeddings.provider_id}"
        self.model_id = embeddings.model_id

    def rerank(
        self, query: str, candidates: Sequence[RerankCandidate]
    ) -> tuple[RerankedCandidate, ...]:
        if not candidates:
            return ()
        limit = self._max_document_bytes
        documents = [
            c.document
            if limit is None
            else c.document.encode("utf-8")[:limit].decode("utf-8", "ignore")
            for c in candidates
        ]
        if not all(documents):
            raise EmbeddingValidationError(
                f"a rerank document is empty after shortening to {limit} bytes; "
                "the limit must exceed the width of its first character"
            )
        query_vector = self._embeddings.embed_query(query)
        vectors = self._embeddings.embed_documents(documents)
        scored = [
            RerankedCandidate(c.knowledge_ref, _cosine(query_vector, vector))
            for c, vector in zip(candidates, vectors, strict=True)
        ]
        return tuple(sorted(scored, key=lambda item: (-item.score, item.knowledge_ref)))


def _cosine(a: Sequence[float], b: Sequence[float]) -> float:
    norm = math.sqrt(sum(x * x for x in a)) * math.sqrt(sum(y * y for y in b))
    if norm == 0:
        return 0.0
    return sum(x * y for x, y in zip(a, b, strict=True)) / norm


class OpenAICompatibleRerank:
    """Native ``POST {base_url}/rerank`` (Cohere/Jina style), when declared.

    Used only when the operator configures a rerank endpoint: the capability is
    a declaration, never probed.
    """

    capabilities = frozenset({CAPABILITY_RERANK})

    def __init__(
        self,
        base_url: str,
        model_id: str,
        *,
        api_key: str | None = None,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    ) -> None:
        try:
            self._endpoint = http_json.parse_base_url(base_url)
        except ValueError as error:
            raise EmbeddingValidationError(str(error)) from error
        if not isinstance(model_id, str) or not model_id.strip():
            raise EmbeddingValidationError("model_id must be a non-empty string")
        self._timeout = _timeout(timeout_seconds)
        self._api_key = api_key or None
        self.provider_id = f"openai-compatible-rerank:{self._endpoint.authority}"
        self.model_id = model_id

    def rerank(
        self, query: str, candidates: Sequence[RerankCandidate]
    ) -> tuple[RerankedCandidate, ...]:
        if not candidates:
            return ()
        body = {
            "model": self.model_id,
            "query": query,
            "documents": [c.document for c in candidates],
        }
        payload = http_json.request(
            self._endpoint,
            "POST",
            "/rerank",
            json.dumps(body).encode("utf-8"),
            api_key=self._api_key,
            timeout=self._timeout,
            label="Rerank provider",
        )
        try:
            results = json.loads(payload)["results"]
            scores: dict[int, float] = {
                int(r["index"]): float(r["relevance_score"]) for r in results
            }
        except (ValueError, KeyError, TypeError) as error:
            raise EmbeddingValidationError(
                "unexpected rerank response shape"
            ) from error
        if set(scores) != set(range(len(candidates))) or not all(
            math.isfinite(s) for s in scores.values()
        ):
            raise EmbeddingValidationError(
                "rerank response must score every candidate exactly once"
            )
        scored = [
            RerankedCandidate(c.knowledge_ref, scores[i])
            for i, c in enumerate(candidates)
        ]
        return tuple(sorted(scored, key=lambda item: (-item.score, item.knowledge_ref)))


def level1_providers_from_env(
    environ: Mapping[str, str],
) -> tuple[OpenAICompatibleEmbeddings, Any] | None:
    """``(embeddings, reranker)`` from the environment, or ``None`` when off.

    Off unless ``KASANE_EMBEDDING_BASE_URL`` and ``KASANE_EMBEDDING_MODEL`` are
    set (together).  The reranker is the native one when
    ``KASANE_RERANK_BASE_URL``/``KASANE_RERANK_MODEL`` are set, otherwise the
    embedding-based one.  Capabilities are checked here, before Level 1 can use
    the providers.
    """

    base_url = environ.get(ENV_BASE_URL)
    model = environ.get(ENV_MODEL)
    if not base_url and not model:
        return None
    if not base_url or not model:
        raise EmbeddingValidationError(
            f"{ENV_BASE_URL} and {ENV_MODEL} must be set together"
        )
    dimension_text = environ.get(ENV_DIMENSION)
    try:
        dimension = int(dimension_text) if dimension_text else None
    except ValueError as error:
        raise EmbeddingValidationError(f"{ENV_DIMENSION} must be an integer") from error
    embeddings = OpenAICompatibleEmbeddings(
        base_url,
        model,
        dimension=dimension,
        api_key=environ.get(ENV_API_KEY),
        dialect=environ.get(ENV_DIALECT, "openai"),
        space_id=environ.get(ENV_SPACE_ID),
    )
    rerank_url = environ.get(ENV_RERANK_BASE_URL)
    rerank_model = environ.get(ENV_RERANK_MODEL)
    reranker: Any
    if rerank_url or rerank_model:
        if environ.get(ENV_RERANK_DOCUMENT_BYTES):
            raise EmbeddingValidationError(
                f"{ENV_RERANK_DOCUMENT_BYTES} applies only to the embedding-based "
                "reranker, not to a native rerank endpoint"
            )
        if not rerank_url or not rerank_model:
            raise EmbeddingValidationError(
                f"{ENV_RERANK_BASE_URL} and {ENV_RERANK_MODEL} must be set together"
            )
        reranker = OpenAICompatibleRerank(
            rerank_url, rerank_model, api_key=environ.get(ENV_RERANK_API_KEY)
        )
    else:
        document_bytes = environ.get(ENV_RERANK_DOCUMENT_BYTES)
        try:
            limit = int(document_bytes) if document_bytes else None
        except ValueError as error:
            raise EmbeddingValidationError(
                f"{ENV_RERANK_DOCUMENT_BYTES} must be an integer"
            ) from error
        reranker = EmbeddingReranker(embeddings, max_document_bytes=limit)
    require_capability(embeddings, CAPABILITY_EMBEDDINGS)
    require_capability(reranker, CAPABILITY_RERANK)
    return embeddings, reranker


def require_capability(provider: Any, capability: str) -> None:
    """Refuse a provider that declares capabilities but not this one.

    Providers that declare none (the deterministic test fakes) are accepted.
    """

    declared = getattr(provider, "capabilities", None)
    if declared is not None and capability not in declared:
        raise EmbeddingValidationError(
            f"provider {getattr(provider, 'provider_id', '?')!r} does not declare "
            f"the {capability!r} capability"
        )
