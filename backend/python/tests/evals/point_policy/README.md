# Point policy eval: can `EMBED_POINT_POLICY` default to something cheaper than A?

The eval compares any policies given to `--policies` (baseline first): A, B, C and W. W is A with at most
`EMBED_SENTENCE_POINTS_PER_BLOCK` sentence points a block (see `docs/indexing-service.md`); set that
variable in the eval's environment to try another budget.
The summary prints, per kind, the paired change in hit@1, hit@10 and MRR@10 against the baseline.

Under A, a record gets a point for each sentence of a block over `EMBED_SENTENCE_MIN_WORDS` words, one
point per block and one per table row. Under C it gets one point per block, plus one point for every
`EMBED_TABLE_ROWS_PER_POINT` rows (see `docs/indexing-service.md`). Staging holds about 223 points per
record, so C would cut vector RAM and disk several times over. The risk is precision: a query that
matched one sentence of a long block, or one row, now has to match the whole block or a group of rows.

This eval indexes one sample of real records under both policies and searches each with the same
queries. It then reports, per query kind, the cost per policy (points and memory) and how much
retrieval each policy loses.

## Results on staging (300 records, `text-embedding-3-small`, November 2026)

A has 513 points per record here (median 20): 85% are sentence points, median 33 characters, from blocks
with a median of 62 of them. Hit@1 per kind, and points against A (memory follows points):

| Policy | Points | sentence_long (240) | sentence_short (171) | row_phrase (195) | row_cell (34) |
| --- | --- | --- | --- | --- | --- |
| A | 153,875 | 0.904–0.908 | 0.836 | 0.918 | 0.735–0.765 |
| W, 32 sentence points a block | 69,056 (2.2x fewer) | 0.850 (−5.4, CI −10.0 to −1.3) | 0.836 | 0.933 | 0.765 |
| Windows of 300 characters everywhere (rejected) | 56,435 (2.7x) | 0.746 (−16.3) | 0.842 | 0.938 | 0.765 |
| C | 27,795 (5.5x) | 0.550 (−35.8) | 0.871 | 0.836 | 0.853 |

A's two figures are its two runs (each run builds its queries against the policies it compares). Hit@10
stays at 0.99–1.00 under W. No policy that cuts points 2x keeps sentence_long hit@1 within one point:
those queries are verbatim pieces of one sentence, which a point per sentence matches best, and 61% of
them come from sentences under 80 characters, the ones any packing merges. W stays opt-in.
`--embedding-cache DIR` reuses document vectors across runs, so trying another W budget only embeds its
new windows.

## How it works

| Step | Code | Production path used |
| --- | --- | --- |
| Points | `points.py` | `VectorStore.index_documents`, which classifies blocks and builds text, row and table documents (row groups under C). Only the embed/write step `_create_embeddings` is replaced, by a capture. Point ids and payloads come from `deterministic_point_id` and `vector_point_payload`. Sparse text is built the way `_embed_and_upsert_documents` builds it. |
| Embedding | `providers.py` | `get_embedding_model("openAICompatible", …)` reading `EVAL_EMBED_*`, or `HashEmbeddings` (offline). Documents are batched as the indexer batches them (`_batch_documents_by_size`), and each text is embedded once across both policies. |
| Storage | `run.py` | `QdrantService.create_collection` with the indexer's `CollectionConfig` (int8 scalar quantization, BM25 with IDF, on-disk). Indexes come from `PAYLOAD_KEYWORD_INDEXES`. There is one scratch collection per policy (`point_policy_eval_<run>_<policy>`), deleted at the end unless you pass `--keep-collections`. |
| Search | `run.py` | `HybridSearchRequest` (dense via `instruct_query` + `aembed_query`, sparse via `SparseEmbedder.embed_query`, RRF, `orgId` filter, `limit` 20 = `search_with_filters` default) through `QdrantService.query_nearest_points`. |
| Memory | `sizing.py` | `memory_sizing.collection_footprint` over the scratch collection's own info, scaled to `--extrapolate-records` (default 26,000). |

Things the eval leaves out, because they are the same under both policies: the record summary point,
permission filters beyond `orgId`, the record cut, re-ranking and lexical title hits.

### Queries (no hand labels, `queries.py`)

| Kind | Text | Target |
| --- | --- | --- |
| `sentence_long` | A window of about 70% of a sentence's words, taken from a block over 100 words. Under A these blocks have sentence points; under C they do not. **This is the kind that decides the question.** | the block |
| `sentence_short` | The same, from a shorter block. Both policies store these blocks as one point, so this kind is reported but not judged. | the block |
| `row_cell` | `Column value` for a cell whose value occurs in exactly one row of the sample. | the row |
| `row_phrase` | A window of a prose row's text. | the row |
| `question` | Optional (`--generate-questions`, `EVAL_LLM_*`): a question a chat model wrote for a long block. A question that copies 6 or more consecutive words of its block is dropped. | the block |

A query is held out from the stored points: it is a window, not a whole sentence, with punctuation
dropped. A query whose words occur in more than one block of the sample is dropped, and so is one that
equals any stored point's text.

### Scores (`metrics.py`)

Points are ranked into block units. All of a block's sentence points count as one rank, and a C row
group counts as one rank holding all of its rows. From that ranking the eval reports hit@1/5/10,
MRR@10 and the hit rate for the target record. It also reports the context the top 10 units hand to
the reader (`mean_context_blocks@10`, `mean_context_chars@10`); that is the cost of C's coarser
units.

For C minus A, the eval reports paired per-query deltas with 95% bootstrap intervals. A kind is
**non-inferior** when two things hold: the low end of the hit@10 interval is above −`--margin` (0.02),
and the low end of the MRR@10 interval is above −`--mrr-margin` (0.03). **`switch_ok`** holds when:

- every kind with at least `--min-queries` (30) queries, other than `sentence_short`, is non-inferior;
- and `sentence_long` was one of the judged kinds.

On a small sample, hit@10 saturates, so a lost sentence point shows up first in MRR. That is why both
margins apply.

## Running it

All commands below run from `backend/python`.

```bash
# Plan only: points, tokens, calls and memory per policy. No provider and no Qdrant are touched.
python -m tests.evals.point_policy.run --blocks-dir DIR --dry-run

# Offline harness check against a scratch Qdrant
python -m tests.evals.point_policy.run --synthetic 12 --embedder hash --qdrant-host HOST

# Tests: the unit ones need nothing; the smoke test needs QDRANT_HOST set to a throwaway Qdrant
pytest tests/evals/point_policy -q
QDRANT_HOST=... pytest tests/evals/point_policy/test_smoke_qdrant.py -m integration
```

Hard caps: `--max-records` (100), `--max-embed-calls` (2000), `--max-llm-calls` (100; it only applies
with `--generate-questions`). A run whose plan goes over a cap refuses to start. Calls are charged
before they are sent, so a run can never make a call past its cap. The eval refuses any Qdrant host
whose name starts with `pipeshub-`.

## A real run (needs the user's approval)

1. **Export a sample (read-only, on the deployment).** Run `export_sample.py` where the indexing
   service runs, for example inside its container. It needs that service's configuration (KV store,
   graph and blob storage) and reads only record keys and the stored processed record
   (`record_<vrid>.json`, the same blob the backfills read). It writes nothing to any store.

   ```bash
   python -m tests.evals.point_policy.export_sample --org-id ORG --sample 100 --out /tmp/policy-sample
   ```

   Copy the directory out. It holds customer content, so treat it like the data it is and delete it
   afterwards.
2. **Start a scratch Qdrant** that is not the deployment's, for example a container named `qa-f-*`
   running `qdrant/qdrant:v1.20.2`, with `--cpus 1 --memory 2g`, on its own network.
3. **Dry run** with the export, to read the exact counts and costs:

   ```bash
   python -m tests.evals.point_policy.run --blocks-dir /tmp/policy-sample --dry-run
   ```

4. **Real run.** Set `EVAL_EMBED_ENDPOINT`, `EVAL_EMBED_MODEL`, `EVAL_EMBED_API_KEY` and, for a model
   with an MRL size, `EVAL_EMBED_DIMENSIONS`. Use the model staging indexes with, or the numbers will
   not describe staging. For questions, also set `EVAL_LLM_ENDPOINT`, `EVAL_LLM_MODEL` and
   `EVAL_LLM_API_KEY`.

   ```bash
   python -m tests.evals.point_policy.run --blocks-dir /tmp/policy-sample \
     --embedder openai-compatible --qdrant-host <scratch> --out report.json [--generate-questions]
   ```

   If the staging model is the local embedding server, point `EVAL_EMBED_ENDPOINT` at a separate
   instance, not at staging's own: the eval would compete with live indexing for its CPU.

### Cost per 100 records (estimate; the dry run prints the exact figures)

These figures assume staging's shape: about 223 points per record under A, with a median point of
about 110 characters.

- **Texts to embed:** about 22k unique texts across both policies, roughly 1.0 to 1.5M tokens. C adds
  only its row-group texts to what A already needs.
- **Embedding requests:** about 450 document batches (50 texts each), plus one request per query (at
  most 7 per record, so up to about 700). That is about 1,200 requests, inside the default cap of
  2000.
- **Money:** at OpenAI `text-embedding-3-small` list pricing ($0.02 per 1M tokens), about $0.03. At
  `text-embedding-3-large` ($0.13 per 1M tokens), about $0.20. Check current prices.
- **Questions (`--generate-questions`):** at most 100 LLM calls, each about 600 tokens in and 30 out.
- **Local resources:** the scratch Qdrant holds about 22k (A) plus about 5k (C) points; well under
  1 GB.

The sample is much smaller than staging, so the absolute hit rates come out optimistic: there are far
fewer distracting blocks. The comparison between policies is the result to read. Also check the
sample's A points per record against staging's 223. If it is far off, the sample does not look like
staging.
