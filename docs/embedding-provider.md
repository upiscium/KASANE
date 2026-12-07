# Embedding and Rerank providers (OpenAI-compatible)

`kasane.retrieval.openai_embeddings` gives Level 1 real providers behind the existing `EmbeddingProvider` and `RerankProvider` boundaries (see also [`level-2-librarian.md`](level-2-librarian.md)). Both use the same bounded transport as the LLM adapter (`kasane.retrieval.http_json`): no redirects, response size bound, a total deadline, the API key only in the `Authorization` header, no response body in errors. They are **off unless configured**; without configuration the server behaves exactly as before.

## Configuration

| Environment | Meaning |
| --- | --- |
| `KASANE_EMBEDDING_BASE_URL` / `KASANE_EMBEDDING_MODEL` | endpoint (`http(s)`, no credentials, query or fragment) and model id; set together |
| `KASANE_EMBEDDING_API_KEY` | optional bearer key |
| `KASANE_EMBEDDING_DIMENSION` | vector size; **required** for the `openai` dialect (a plain endpoint does not advertise it) |
| `KASANE_EMBEDDING_DIALECT` | `openai` (default) or `tsumgi` |
| `KASANE_EMBEDDING_SPACE_ID` | optional pin for the `tsumgi` dialect; refused if the endpoint's space differs |
| `KASANE_RERANK_BASE_URL` / `KASANE_RERANK_MODEL` / `KASANE_RERANK_API_KEY` | a **native** `/rerank` endpoint; used only when declared here, never probed |
| `KASANE_RERANK_DOCUMENT_BYTES` | shorten each rerank document to this many bytes (default: Level 1's 2,048) for endpoints with a smaller per-item limit |

With the embedding variables set, `kasane-mcp` builds a Level 1 capable service (modes `auto` and `thorough` can reach Level 1; with `KASANE_LLM_*` also set they continue to Level 2) and prints the endpoints at startup. **Level 1 sends knowledge text, including private knowledge, to these endpoints**; whether an endpoint is acceptable is the operator's call. An invalid or unreachable configuration stops the server at startup with exit code 2 rather than starting half-enabled.

## Behaviour

- **Embeddings:** `POST <base>/embeddings` with `encoding_format: float`. Inputs are split into batches within the endpoint's limits and the vectors are put back in input order; the response must contain exactly one vector of the declared dimension per input, all finite.
- **Limits:** batch size, item bytes and batch bytes are enforced before a request is sent. The endpoint's *token* limits (TSUMGI declares them) are recorded but **not** pre-enforced, because the tokenizer is the endpoint's: an input within the byte limits can still be refused by it (HTTP 400, reported as `level1_provider_failure`). `KASANE_RERANK_DOCUMENT_BYTES` is the operator's way to stay under a token limit; it applies only to the embedding-based reranker (setting it together with a native rerank endpoint is refused), and a document that shortens to nothing is an explicit error.
- **Nothing is cut silently:** an input over the endpoint's item limit raises `EmbeddingValidationError`, which Level 1 reports as `level1_provider_failure` and falls back from. (The one deliberate shortening is `KASANE_RERANK_DOCUMENT_BYTES`, an operator setting that applies to the rerank input only.)
- **Rerank:** by default the cosine similarity of the query and document embeddings (`EmbeddingReranker`, any endpoint that can embed can rerank); ties break by reference. A native `/rerank` endpoint (`results[{index, relevance_score}]`) is used only when configured; its answer must score every candidate exactly once.
- **Semantic policy (#103):** providers built from the environment run Level 1 with `semantic_policy="reorder"`: the reranker only reorders the candidates the lexical stage found (with the first 400 characters of the caller's task text added to the rerank query; the query is never shortened, so one longer than the endpoint's item limit is a provider failure and Level 1 falls back), nothing is added by similarity, and when the lexical stage finds nothing Level 0 answers (`level1_no_lexical_candidates`). Reason: a real embedding gives unrelated text a positive similarity, so admitting semantic hits made Level 1 return unrelated records and never "no match" (#99). Library users choose with `Level1RetrievalService(..., semantic_policy="admit" | "reorder")`; `admit` (the default there) suits providers whose score is 0 for unrelated text, such as the test fakes. Measured on the caller-load corpus: [`evaluation/caller-load/README.md`](../evaluation/caller-load/README.md).
- **Capabilities:** providers declare `embeddings` / `rerank`; `Level1RetrievalService` and the environment factory refuse a provider that declares capabilities without the needed one, before Level 1 can use it. Providers that declare none (the deterministic test fakes) are accepted.
- **Failure:** transport and validation failures map onto the types Level 1 already treats as provider failures (explicit fallback marker, the Level 0 result; no silent substitution).

## Cost and timing

One Level 1 retrieval can issue many requests: the derived semantic index embeds the records (up to 256) in batches of the endpoint's batch size, and the embedding-based reranker embeds the query plus up to 32 candidate documents again (the rerank text differs from the indexed text). With a 3-item batch limit that is roughly 85 plus 11 requests on a first, cold index and 11 per retrieval afterwards. The deadline is per request (30 s default); a server that stalls mid-body can hold one request for up to about twice that, so the worst case of a degraded endpoint is long: budget against the endpoint's rate limits accordingly.

## TSUMGI dialect

The TSUMGI gateway's `/v1/embeddings` is **not** a plain OpenAI endpoint: every request must carry the input role (`x_tsumgi_input_type`: `query` or `document`) and the pinned embedding space (`x_tsumgi_embedding_space_id`), or it is refused. With `KASANE_EMBEDDING_DIALECT=tsumgi` the adapter reads `GET <base>/embedding-spaces` at startup, takes the dimension and the limits (`batch_items`, `item_bytes`, `batch_bytes`) from it, sends both fields, and puts the space id into the advertised model id (`<model>@<space id>`); the provider id carries the scheme and host (`http` and `https` at one host do not share an index): a changed space (model, quantization, tokenizer, pooling, adapter) changes the provider identity, so the derived semantic index is rebuilt instead of mixing vector spaces. The request `model` stays the profile name.

## Smoke run (2026-12-05)

Endpoint: the maintainer's TSUMGI gateway, embedding space `dual-notes-v1` (1024 dimensions, last-token pooling, L2-normalised), dialect `tsumgi`. Synthetic texts and the caller-load corpus (no private knowledge):

- Discovery: dimension 1024; limits per request **3 items, 2,048 bytes and 128 tokens per item, 6,144 bytes and 256 tokens in total**.
- Embedding the 19 corpus documents (214-417 bytes each) in batches: works.
- Cosine rerank of three short sentences for "how often do we renew certificates": the certificate-rotation sentence ranked first (0.66, against 0.57 and 0.37).
- An input of 3,000 bytes: refused by the adapter with an explicit error before any request.
- **Level 1 through the whole service** (`thorough`, three caller-load tasks): with the default 2,048-byte rerank documents every task fell back to Level 0 with `level1_provider_failure` (HTTP 400 from the gateway: the 128-token item limit is smaller than the rerank documents). With `KASANE_RERANK_DOCUMENT_BYTES=300` all three reached Level 1 (path `[0,1]`, 3.3-6.1 s each).
- Quality of Level 1 against Level 0 on the caller-load corpus was measured afterwards (#99, `evaluation/caller-load/README.md`): **not better** (retention 0.77 against 0.82, recall 0.79 against 0.96, and no "no match" answers, because real cosine scores of unrelated text are positive). With the reorder policy (#103) Level 1 matches or beats Level 0 on that corpus.
- **Not verified:** the `Authorization` header against a real key; the native `/rerank` adapter against a real endpoint (the gateway has no `/rerank`: HTTP 404, so the embedding-based reranker is the one in use); long-running behaviour and the gateway's queueing under load.
- The TSUMGI per-item limit (128 tokens) is a catalog setting of that gateway, not part of its protocol; raising it is the gateway operator's decision. Until then, Level 1 on TSUMGI needs `KASANE_RERANK_DOCUMENT_BYTES`.
