# AI models

How an organization configures chat, embedding, image, speech-to-text, and text-to-speech models, and how those models are discovered and listed.

## High level

```mermaid
flowchart LR
  subgraph fe [Dashboard]
    Dialog[Model config dialog]
  end
  subgraph node [Node configuration manager]
    Routes[ai-models routes]
    Repo[AiModelsConfigRepository]
    KV[("KV /services/aiModels")]
  end
  subgraph py [Query service]
    Registry["GET /api/v1/ai-models/registry"]
    Discover["POST /api/v1/ai-models/discover"]
    Health["POST /api/v1/health-check/{type}"]
    Catalog["GET /v1/models"]
  end
  Provider[Provider model list]
  Dialog --> Routes
  Routes --> Repo
  Repo --> KV
  Routes --> Discover
  Routes --> Health
  Discover --> Provider
  Catalog --> KV
```

The dashboard never stores provider credentials. Node keeps one encrypted document. Each saved model is its own entry. Models added together share a `connectionId` and a copy of the credentials, so rotating the key updates every model in that connection in one compare-and-set write.

## Low level

```mermaid
flowchart TD
  Fetch[Fetch models] --> Discover
  Discover --> Strategy[Provider strategy]
  Strategy --> Classify[Classifier]
  Classify --> Picker[Model picker]
  Picker --> Batch["POST /ai-models/providers/batch"]
  Batch --> Health
  Health -->|healthy| CAS[compare-and-set append]
  Health -->|failed| SSE[SSE progress failed]
  CAS --> SSE2[SSE progress healthy]
```

Discovery strategies call the provider's list endpoint (OpenAI-compatible servers use `GET {base}/v1/models`). The classifier keeps provider metadata, then the catalog, then id rules. Unknown models stay `other` and the picker hides them until "Show other types" is on.

Providers without a list endpoint (`discovery.mode: manual`) skip the Fetch button. The admin types a model in the form; typing a second id in "Custom model id" moves both into the selected list.

Once at least one model is selected, each row owns its friendly name, context length, Reasoning, and Multimodal. The form hides those fields so there is one place to set them. A row starts from what the provider reported, and falls back to the form values when the provider said nothing. With one model and no selected list, the form saves through the single-model path as before.

A batch save health-checks up to three models at a time. Healthy models are written one compare-and-set at a time. A failed model is not saved and stays selected. Saved models leave the list. Retry sends only the failed model with the `connectionId` from the first run, so it joins the same connection. The server rejects a `connectionId` that does not belong to a saved entry of the same provider. A shared `configuration.modelFriendlyName` is dropped; friendly names are per model. If the type had no models, the first one saved becomes default even when the chosen default failed. One configured event is published after the batch if anything was saved.

Legacy comma-separated `configuration.model` values stay readable. New saves write one model name per entry.

## Data flow

```mermaid
sequenceDiagram
  participant UI
  participant Node
  participant KV
  participant Query
  participant Provider
  UI->>Node: POST /ai-models/discover
  Node->>KV: read stored credentials when modelKey is set
  Node->>Query: POST /api/v1/ai-models/discover
  Query->>Provider: list models
  Query-->>UI: models, no secrets
  UI->>Node: POST /ai-models/providers/batch
  loop each selected model
    Node->>Query: POST /api/v1/health-check/{type}
    Node->>KV: compare-and-set one entry
    Node-->>UI: SSE progress
  end
```

`GET /v1/models` and `GET /api/v1/models` on the query service, and the same paths on the Node app, list configured models in the OpenAI model-list shape. The payload has ids and a `task`. It does not include API keys or endpoints. Both ask for `config:read` on an OAuth or personal access token, and refuse service tokens.

## Reasoning effort

`_reasoning_effort_kwargs` (`app/utils/aimodels.py`) turns the platform's low, medium, high and max into the value a provider takes. The effort is the one chosen in chat, else the agent's, else the model's own (`configuration.defaultReasoningEffort`, "Default reasoning effort" in the dialog), else high.

Its maps are first guesses: which values a model takes is up to the server in front of it. Qwen 3.8 takes none, low, medium and high on Groq, but only low, medium and xhigh from the chat template its open weights ship with (vLLM, SGLang). When a server refuses a value on `/chat/completions` in words that name the reasoning effort, `app/utils/refused_effort.py` sends the request again with the nearest value the server lists, or a neighbouring one when it lists none, at most three times. What worked is remembered for that address and model for a day, in each process. It works on the `send` of the model's HTTP clients, so chat, indexing and the settings check share it. Requests to the Responses API are not sent again, nor are refusals in other words, except when `none` was sent: then an answer that thinking cannot be disabled, or that the request has an unknown field, is retried too (see below). A model that takes no effort at all still fails with the server's first message: untick Reasoning for it. Cohere, Groq, Mistral and Together get no effort from us, so the dialog does not offer a default for them (Groq's OpenAI-compatible address, added as an OpenAI-compatible model, does get one).

An admin can also choose "Custom" there and type the value (`configuration.customReasoningEffort`), for a server whose values are not our levels. It ranks where the model's own level does, and a model has one or the other: the API refuses both together, and setting one on an update removes the other. It is a key of its own because the level is a closed list in the public API, and because a typed `max` is not our max, which goes to OpenAI as `xhigh`. It is 1 to 32 letters, digits, dots, dashes or underscores, and never `none`, which makes some models call tools wrongly. It skips every map and is sent as typed. Chats, agents and schedules keep the fixed levels.

Saving a model with a custom effort sends `checkReasoningEffort` to the settings check. The value is then not replaced when the server refuses it: the save fails, naming the value and those the server lists. A value that would not be sent as typed is refused before that (`custom_effort_problem`): on a local model, on a provider or model that takes no effort, and where the Claude or Gemini client knows only a fixed list. Chats, and the checks of a key rotation, a change of default model or an update that does not send the effort, still replace a value the server has stopped taking, if it is one `refused_effort.py` knows (minimal to max). A server's own word has no neighbours, so its refusal is shown instead. Indexing keeps asking for `none` or `low`, whatever is typed here.

Gemini 3 and later take the effort as a thinking level. Gemini 2.5 takes a token budget instead: 1,024 for low, 8,192 for medium, 24,576 for high and max, [Google's own values](https://ai.google.dev/gemini-api/docs/openai#thinking). It is sent only when someone chose an effort; otherwise the model sets its own budget. Older Gemini models get nothing.

Claude before 4.6 (except Opus 4.5) and DeepSeek R1 on Bedrock get no effort either: Claude refuses the setting, and R1 always reasons. The dialog cannot hide the field for them, since an Azure deployment or a Bedrock inference profile need not name its model, so its hint says that such models ignore it. For the same reason it says "Platform default", not "High": without a choice Gemini 2.5 sets its own budget, and a local model does not think.

With Reasoning unticked, chat sends no effort and the model does what its server does by default. Indexing and helper calls (`background_settings`) ask an OpenAI-compatible server for no thinking (`none`), since a model that thinks by default would otherwise think on every document. A model that cannot stop thinking gets low, and a server without the setting is asked again without it.

## Decision models

A decision model answers typed questions about an input with calibrated probabilities instead of generated text: yes/no (`predicate`), one option out of a set (`choice`), or a position on an ordered scale (`score`). They are stored in the `decision` bucket of `/services/aiModels`, like any other model type.

The **For Decisions** tab in Workspace → AI Models is hidden until a feature uses decision models (`'decision'` is commented out of `CAPABILITY_SECTION_ORDER` in `frontend/app/(main)/workspace/ai-models/types.ts`). Until then, add one through the configuration API (`$NODE_URL` is the Node app's address, for example `http://localhost:3000`):

```bash
curl -X POST "$NODE_URL/api/v1/configurationManager/ai-models/providers" \
  -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"modelType": "decision", "provider": "openAI", "isDefault": true,
       "configuration": {"model": "gpt-6-luna", "apiKey": "sk-..."}}'
```

| Provider | Models | Endpoint |
| --- | --- | --- |
| OpenAI | `gpt-6-luna` | `POST {base}/decisions` (default base `https://api.openai.com/v1`) |
| Azure OpenAI (Microsoft Foundry) | a `Microsoft-Decision-1` deployment, addressed by deployment name | `POST {endpoint}/providers/microsoft/v1/systemone` (System One format), `api-key` header |
| TypeSafe | `jev-latest`, `jev-preview`, `jev-1.14.0`, `jev-1.13.0` | `POST {base}/v1/systemone` (default base `https://api.typesafe.ai`) |
| OpenRouter | `typesafe/jev-1.13` and other decision models OpenRouter serves | `POST https://openrouter.ai/api/alpha/decisions` (System One format). Its chat completions endpoint refuses decision models |
| LiteLLM Proxy | a decision model in the proxy's `model_list`, by its alias | `POST {endpoint}/decisions` (OpenAI format); LiteLLM translates for TypeSafe, OpenRouter and Azure |
| OpenAI Compatible | any model a server serves on the OpenAI Decisions API | `POST {endpoint}/decisions` |

Saving a model runs one yes/no question against it. Model discovery (`POST .../ai-models/discover` with `capability: "decision"`) lists TypeSafe's Jev models, `gpt-6-luna` on OpenAI, and `Microsoft-Decision-1` on Azure OpenAI, which is then no longer offered as a chat model. The gateways don't say which of their models are decision models, so on OpenRouter, LiteLLM Proxy and OpenAI Compatible you type the model name. Code uses the default decision model through `get_decision_model_instance` (`app/utils/llm.py`), which returns `None` when none is configured:

```python
from app.services.ai_models.decision import ChoiceQuestion, DecisionOption
from app.utils.llm import get_decision_model_instance

built = await get_decision_model_instance(config_service)
if built:
    model, _config = built
    result = await model.decide("I was charged twice.", [
        ChoiceQuestion(name="team", instructions="Which team should handle this?", options=[
            DecisionOption(value="payments", description="Payments and refunds"),
            DecisionOption(value="technical", description="Problems using the product"),
        ]),
    ])
    answer = result.answers["team"]  # .choice, .probabilities, .confidence, .refused
```

All questions in one `decide` call share the input; a question that depends on an earlier answer needs a second call. An answer the provider declines comes back with `refused=True`; one the response does not contain comes back with `missing=True` (usually a wrong endpoint or format). Failures raise `DecisionModelError`. Rate limits and overload (429, 500, 502, 503, 504, 529) are retried up to twice, unless the provider asks to wait more than 5 seconds.

## Ollama output dimensions on upgrade

Ollama output dimensions now reach the embedding API. Previously, the saved
setting was ignored and collections used the model's native width. Existing
record and entity collections keep their current width for both indexing and
search; the saved setting is left unchanged. New installations use the saved
dimension. No collection is automatically dropped or reindexed by this change.

To apply a different dimension to existing data, run the explicit embedding
rebuild (the vector collection cleanup). It requests the saved dimension rather
than the width of the collections it is about to drop, recreates every records
collection at that width, and resets the entity index to the same width; the
entity index is refilled from the graph afterwards. Until the rebuild runs, the
entity index also keeps its current width.

Embedding clients cached before a rebuild are replaced without a restart: the
indexing and query services compare the width of the existing records
collections (re-read at most every 30 seconds) with the one their client was
built with, and entity stores do the same with the entity index. Keep indexing
and queries stopped during the migration, so no document is written while the
collections are being recreated, and for at least 30 seconds after it: until
then another process can still embed at the old width. All record
collections must agree on their dimension; conflicting widths require
completing the migration before indexing or querying can resume. A collection
whose width cannot be read is left out of that comparison while another one is
readable; if none can be read, the error is raised instead of assuming the saved
dimension.

## Local embedding model memory

The bundled embedding server (`app/embedding_main.py`) holds a local model in memory only while something uses it.

**Model with none saved.** While no embedding model is saved (or the saved entry names none), the app embeds with the built-in provider's fallback, `fallback_embedding_model()` in `app/config/constants/ai_models.py`: `BAAI/bge-m3` when `PIPESHUB_AI_MODE` holds the install to a Private mode (`cpu`, `gpu_small`, `gpu_large`), else `BAAI/bge-large-en-v1.5`, the model existing indexes were built with. Indexing, search, the entity index, the embedding server's warm-up and `/v1/models`, and the Private-mode prefetch all take it from there (`embedder_in_use`); Node's agent harness mirrors it. The mode an admin picks in the settings does not change it: only the deployment's `PIPESHUB_AI_MODE` does, so switching the mode never changes the model an index was built with. An index built with the other model (for example a cloud install later held to a Private mode with `install.sh --ai-mode`) is refused on write and on search with the embedder-mismatch error, never searched with the wrong vectors; save the model it was built with, or reindex. An index whose manifest entry names no model (written before models were recorded, or an entry that lost its model) is judged by its vectors, not by a guess. At start-up the query service re-embeds a random sample of up to 128 of its stored chunks with the configured embedder and names that model on the entry only when every sampled chunk matches (median cosine at least 0.95, 5th percentile at least 0.90, none below 0.50) and the collection's epoch is bound to no other model (`CollectionRegistry.heal_unnamed_entries`, `app/services/vector_db/embed_probe.py`); the scan of each collection stops at 100,000 points or 30 seconds, and a collection that reaches that bound is left to the repair command (nothing is fetched or embedded for it); one that does not is then sampled and its chunks re-embedded, which the bound does not cover. A heal that a failed read skipped is tried twice more, 30 s and 120 s later; a refused entry is probed again at the next start, not remembered as refused. Until then, on a cloud install its next write names it, as before. Under a Private `PIPESHUB_AI_MODE`, once it holds vectors, it counts as built with `BAAI/bge-large-en-v1.5`, the only fallback before Private modes: with that model configured it is searched and its next write names it, as before; with any other model every search is refused with a sentence that says the index is missing its embedding-model label, and every write fails with the same reason (an empty or missing collection, as on a fresh install before anything is indexed, is searched and answers no results). An admin runs `python -m app.services.vector_db.manifest_repair`: it shows every source of the model and the probe over the whole collection; `--apply --model M` writes M only on a pass, and `--force` writes over an inconclusive probe and skips the epoch check (logged), but never writes over a probe that failed. When the probe fails, the index was built with another model (for example `BAAI/bge-large-en-v1.5`, the only fallback before Private modes): save that model, or reindex. A collection the manifest does not list at all still counts, under a Private mode, as built with `BAAI/bge-large-en-v1.5`, so bge-m3 is refused on it rather than relabelling it. A `PIPESHUB_AI_MODE` that names no mode is refused: the embedding server answers `/health` and `/v1/models` with 503 and the reason, and `python -m app.ai_mode.prefetch` exits 1 with it.

- **Startup.** It reads the saved embedding settings and warms the default local model only when the default entry (else the first) uses a local provider (`default`, `huggingFace`, `sentenceTransformers`), or when no embedding model is saved. With a hosted provider, or when the settings cannot be read, it skips the warm-up and loads the model on the first request that needs it (the first request pays the load, a few seconds for the default model).
- **Reranker.** When `PIPESHUB_AI_MODE` is a mode that reranks on this server (`cpu`), the server loads the reranker and scores one tiny pair before it starts listening, so `/health` (which the process monitor waits on) answers only once the reranker is warm and the first chat after a start is reranked. A reranker that fails to load (a model missing from the cache) leaves the server up: `/health` reports `reranker.state` `unavailable` and a rerank call tries the load again and fails as before. Otherwise the reranker loads on first use, in the background: a `/v1/rerank` call that finds it loading gets 503 with `X-Reranker-State: loading` at once, and the evidence stage goes on without scores (`evidence.rerank_skipped`, reason `reranker_loading`) instead of spending its rerank time on the load.
- **Idle unload.** A model unused for `EMBEDDING_SERVER_MODEL_IDLE_SECONDS` (default 900, or 0 when `PIPESHUB_AI_MODE` is a Private mode; `0` keeps it loaded) is dropped, then `gc` and `malloc_trim` hand the memory back. A request in flight keeps its model; the next request reloads it. With the Private-mode default (no value set), only the model used last stays loaded for good; any other (one the organization moved off, or the fallback warmed before an embedding model was saved) is dropped after 900 s unused. `/health` reports `healthy` whenever the server is up; `loaded_models` lists what is resident.
- **Weight precision.** `EMBEDDING_SERVER_PRECISION=int8` is an explicit opt-in (`auto`, the default, keeps the usual 32-bit floating-point weights, called fp32). It stores the large weight matrices of the transformer as 8-bit integers in a file that is memory-mapped: about 0.85 GiB less memory in use for `BAAI/bge-large-en-v1.5` (1.27 GiB against 2.13 GiB after encoding, no higher peak) and about 12 percent slower encoding (14.4 s against 12.8 s for one batch). Search stays close to fp32 but is not identical: the top result is the same as fp32 for 96.4 to 98.4 percent of queries (about 3.5 percent get another first result), top-10 overlap is 0.97 to 0.98, and accuracy on near-duplicate hard negatives is within noise. An index remembers the precision it was built with: while the embedding server and the index disagree, events that write vectors wait (nothing fails), and the Services page says so. To switch, set the value, restart the embedding server, then in Workspace > Connectors run "Clean up embeddings" and "Reindex embeddings"; the cleanup deletes the whole search index, and search finds nothing until the reindex has finished. To go back, set the old value again and the waiting events continue within ten minutes. Stop indexing instances of an older version before opting in: they do not check. See [indexing-service.md](./indexing-service.md#414-embedding-weight-precision).
- **One copy per model.** The cache is keyed by model name alone, so `trust_remote_code` never loads the same weights twice. Requests that set it are still refused with 403 unless `EMBEDDING_SERVER_ALLOW_REMOTE_CODE=true`.

## Reranking search results outside the Private modes (experimental, off by default)

Outside the Private AI modes, search merges keyword and vector results and does not rerank them. An admin can turn on a reranking step that sends the top passages to a hosted reranking service and uses the order it returns. It is off by default, and an install that does not turn it on behaves exactly as before.

**Two things must both be set.**

1. The deployment names the service in its environment. Without a URL and a model, nothing is reranked even when the flag is on.

   | Variable | Meaning |
   |---|---|
   | `RERANKER_URL` | The full address of the rerank endpoint, for example `https://api.cohere.com/v2/rerank`. Use `https://`; `http://` is accepted only for a local or private host (see below). |
   | `RERANKER_MODEL` | The model name sent to it, for example `rerank-v3.5`. |
   | `RERANKER_API_KEY` | Optional. Sent as `Authorization: Bearer <key>`. Never logged and never part of an error. |
   | `RERANKER_WIRE_FORMAT` | `cohere` (default; also what Jina, LiteLLM, vLLM and Infinity speak) or `voyage`. Any other value means no service is configured. |

   With Helm, set `config.reranker.url`, `config.reranker.model` and, if needed, `config.reranker.wireFormat`. The key comes from a Secret you create, named in `config.reranker.apiKeySecret.name` and `.key`. If `networkPolicy` is on, check that the app may reach the service ([chart README](../deployment/helm/pipeshub-ai/README.md#search-reranker-and-other-app-settings)).

2. An admin turns on **Rerank Search Results** in Workspace → Labs (advanced flags; `ENABLE_SEARCH_RERANK`).

**What leaves the deployment.** For each search, the question and the text of up to 64 passages (each cut to 1,600 characters, with its record's name) are sent to the service at `RERANKER_URL`. Only passages the asker may read are sent: the step runs after the permission filter, as in the Private modes. Point the URL at a service inside your network if passages must not leave it.

**Encryption in transit.** Over `http://` the question, the passages, the record names and the key travel unencrypted, so an `http://` address is accepted only when it is this machine or a private network: a loopback or private IP address, `localhost`, a single-label name (a Compose or Kubernetes service such as `http://tei:8080/rerank`), or a name ending in `.internal`, `.local`, `.lan` or `.home.arpa` (`endpoint_is_local`, `app/ai_mode/locality.py`). It must be reached directly, not through `HTTP_PROXY`, and each connection is made only if the name resolves to private addresses alone. Any other `http://` address counts as no service configured: search is not reranked, and one warning in the log names the host. An `https://` address is always accepted.

**Where it applies.**

- The first-turn search of a chat and the agents' search tool (`evidence_for` in `RetrievalService.search_with_filters`, consumed by `KnowledgeContextBuilder`). When a record is too long to show whole, the passages kept are the ones the reranker put first.
- The search API: `POST /search`, which the MCP server's search tool and the public search endpoint call, and `POST /retrieve` (`_reranked` in `app/api/routes/search.py`).
  - On `/search` a ranked search is reranked. A timeline search is not: its limit is per period and its order is by date. A record whose name is the typed text still comes first, and the suggestions from outside the asked dates keep the search's order.
  - On `/retrieve` the candidates are reranked before `maxChunksPerRecord` is applied and the page is cut.
  - After a rerank the cut to the number asked for follows the reranker's order alone. Without one (the flag is off, or the rerank failed, timed out, was refused or was skipped) the cut keeps a passage holding the typed words ahead of one that does not, as it always did.
  - The reranker reads the query as typed, never the model's rewrites of it (`rewriteQuery`).
  - Each passage's `score` stays the search's own score, raised just enough that sorting by score gives the reranker's order. The reranker's own score is not returned.

Not reranked: an agent search that names several connectors, or several knowledge bases, at once. It runs one search per source, and each source keeps its own results. An agent search that names one connector and one knowledge base is a single search and is reranked like any other.

**What it changes.** The search fetches a first stage of at least 50 readable passages (`FIRST_STAGE_PASSAGES`), the service scores them in one call, and the caller gets the number of results it asked for, best first. Queries in any language are reranked. None of the Private modes' cuts apply: no score floor, no token budget, and no "nothing relevant" answer without the model (`EvidencePlan.hosted`, `app/modules/retrieval/context/evidence.py`).

**When the service fails.** A timeout (1.8 seconds for the call), an HTTP error, an answer that is not the expected JSON, or a refusal by the organization's placement rule leaves the results in the search's own order and the count asked for. They are the best of the deeper first stage, so they can differ slightly from the same search with the flag off, which reads fewer candidates. On the search API the call gets at most the time the request's deadline (`SEARCH_DEADLINE_SECONDS`) can spare, and is not started when that is nothing; the request's timing line shows it as `rerank=<ms>`. Every search logs one `evidence.selected` line with `rerank_documents`, `rerank_scored`, `rerank_timeouts`, `rerank_errors` and `rerank_ms`; a failure also logs `evidence.rerank_failed` with the error's class and no text.

**Private modes.** An organization in a Private mode keeps its own plan and never calls this service, and its `/search` and `/retrieve` answers are unchanged: the plan is not built for it, the placement check refuses a reranker that is not local, and the client's request guard refuses the request (`standard_reranker`, `app/modules/reranker/factory.py`).

## Query instruction (BGE, experimental, off by default)

Set `EMBEDDING_QUERY_INSTRUCTION=true` to enable; unset, queries are sent unchanged. Ranking evidence is mixed (dense gains, hybrid neutral, one slice regressed), so it stays opt-in. When on, BGE v1/v1.5 English embedding models (`bge-small|base|large[-en][-v1.5]`, local or hosted, by the configured model id) expect `Represent this sentence for searching relevant passages: ` in front of search *queries*. `app/utils/query_instruction.py` (`instruct_query`) adds it on the dense query embedding in chunk search (`retrieval_service.py`), entity search and the skill index. Passages and chunks are embedded as-is at index time, so stored vectors are unchanged, and the sparse (BM25) query is never prefixed. bge-m3 and the zh models are left alone, as is every non-BGE model. New query-embedding paths should call `instruct_query`.

## Model-call placement (MG-15)

Whether an org's model calls may go to a given model is an extension point that refuses nothing in this build. Every model call PipesHub makes for an org asks it first: agent runs, classic chat and search, the Slack bot (which streams the chat and agent routes), indexing and extraction (table and image descriptions, VLM OCR, classification, entities), embeddings at index and query time, image generation, speech and the decision model.

**The extension points.**

- `ModelPlacementPort` (`backend/python/app/utils/model_placement.py`): the verdict `app/utils/llm.py` asks (`require_placement`, `require_embeddings_placement`) before it builds any model or embedding client (`build_chat_model`, `build_embeddings`, `get_llm`, `get_llm_for_role`, …). A holder of a built embedding client asks again before each use. Default `ALLOW_EVERY_MODEL`: every call is allowed and its region is not known.
- `RunModelPlacement` (`backend/python/app/harness/run_policy/ports.py`): what a run's resolved model policy is handed through before its routes are used. Default `NO_RUN_MODEL_PLACEMENT`: the policy is handed out as is.
- `ModelRegions` (`backend/python/harness_core/models/placement.py`): where a route's calls are served and which region pins an org's narrowing holds, asked by the model gateway's guard. Default `NO_MODEL_REGIONS`: no region, no pin.
- `ModelPlacementSource` (Node, `backend/nodejs/apps/src/modules/agent-harness/ports/model-access.ts`, bound to `AGENT_HARNESS_MODEL_PLACEMENT`): what the model picker shows beyond each choice's own members. Unbound: nothing more.

`backend/python/tests/unit/harness/policy/test_placement_ports.py` (RSP-1..RSP-5) holds the defaults. `tests/cohesion/test_mg15_one_model_funnel.py` fails when a model client is built anywhere but `app/utils/llm.py`, and `tests/cohesion/test_mg15_one_placement_funnel.py` when a run's model route is built outside the placement funnel; the admin's model health checks (`app/api/routes/health.py`, a fixed probe with no org content) are the named exception.

**When a call is refused.** `require_placement` raises `ModelNotAllowedError` with the error code the verdict names: chat and the Slack bot say nothing was sent to the model and to pick another or ask a workspace admin; background work says the file was not processed and an admin can choose another model. Rules that cannot be read send nothing: the call fails as a provider outage (`LLMUnavailableError`) and is retried.

## Private AI modes at the model funnel

**Which mode.** `cpu` is for evaluation and proofs of concept: answers are slower and only a few people can ask at once (two model slots). Use `gpu_small` or `gpu_large` in production; they serve more people at once and answer faster.

In a Private AI mode (`cpu`, `gpu_small`, `gpu_large`; `backend/python/app/ai_mode/`) a model call leaves only for a model that is local: an entry declared `locality: "local"` whose address is private, or a model that runs inside PipesHub (`provider_targets.entry_is_local`). Cloud mode, and an install with no mode saved and no deployment floor (`PIPESHUB_AI_MODE`), send every request exactly as before; with a Private floor and no mode saved, the floor is the mode.

- **When a model is built.** `require_placement` (`app/utils/llm.py`) asks the placement port, then `ai_mode/funnel.require_local_in_private_mode` beside it (never as the port). A model that is not local raises `ModelNotLocalError` (code `AI_MODE_PLACEMENT_REFUSED`, a `ModelNotAllowedError`); a mode that cannot be read refuses as an outage. The harness's run model (`run_policy/pinned.py`) and the model gateway's routes (`access/configured.py`, on every resolve) ask the same check. The admin's health check refuses a model that is not local with a 400 whose `details.error_code` is `AI_MODE_MODEL_NOT_LOCAL`, which Node relays as `error.reasonCode`. In chat, a built agent's turn in a mode without agents is a 400 with `detail.code` `AI_MODE_AGENTS_OFF` (relayed as the `RUN_ERROR` code), and a model the mode refuses ends the run with `code` `AI_MODE_PLACEMENT_REFUSED`.
- **On every request.** A client built before a switch (a long-lived service keeps its model) meets `ai_mode/guard.py`: a request hook, first among the client's hooks, resolves the org's mode and refuses a request to a model that is not local, a proxied route, and every Private request when the deployment has no `SECRET_KEY`. Nothing is sent. A local model's client also gets a dial guard: it resolves the name when a connection opens and refuses any address outside this machine or a private network. `_decorate_chat_model` and `_decorate_embeddings` (`app/utils/aimodels.py`) install them on every chat and embeddings model; the embedding-server client installs them itself; other model HTTP clients (rerank, OCR) call `guard_http_client`. A model with no client to hook is refused in a Private mode.
- **Reading the mode.** Every reader (the funnel, chat, retrieval, the indexing gate, OCR) takes the process's one resolver, `ai_mode/runtime.shared_resolver(config_service)`, and sizes calls with `budget_for(resolved, model_key, CapsBudgetProbe(config_service))`, so a probed endpoint's smaller context bounds every call. `tests/unit/ai_mode/test_one_mode_reader.py` fails on a second resolver or an unprobed budget. Refusals that name their own words (OCR's `OcrModelNotLocalError`) subclass `ModelNotLocalError`.
- **The local wire.** A local chat model's async client sends through `ai_mode/local_wire.LocalRuntimeTransport`. In a Private mode it lowers the output limit to the call's budget (`ai_mode/budget.budget_for`), ends the call at `call_timeout_s` if no answer has started by then (one deadline per call: the OpenAI SDK's retries share it, and a retry past it is never sent; once the first bytes of a streamed answer come, the call may run until its output limit, thinking included, written at `ANSWER_FLOOR_TOKENS_PER_S` would end, and its slot lease is held that long, so an answer still being written is not cut off), and adds the conversation salt: `<conversation id=…/>` first in the first user message sent, so one conversation never reuses another's cached prompt past the shared system prefix. The salt is stable (an HMAC under a key derived from `SECRET_KEY`) only for a conversation's main answer call with a bound org, conversation and user; every other call gets a random one. It is added on the wire, after every callback, and never stored or logged. On llama.cpp the call also takes a slot lease (`ai_mode/slots.py`: at most one call per slot in the process, a conversation back on its slot, chat before background work) and sends `id_slot` and `cache_prompt`. Each call logs `ai_mode.local_call` with the server's `prompt_n` and `cache_n` (counts only); a call new to its slot that reuses more than the shared prefix logs `ai_mode.cache_reuse_suspect`. Free slots are warmed with the shared prefix and a random nonce when a new prefix is seen, after a probe, and after a server restart.
- **Endpoint probe.** After a healthy check of a local chat model, and in the background when the stored answer is missing or older than 15 minutes, `ai_mode/probe.py` reads `/props` (else `/v1/models`) with the server's key, never `/slots`, and stores the server kind, context per slot and slot count under `/services/aiEndpointCaps` (Python-owned; never `/services/aiModels`). Budgets fit the slot (`CapsBudgetProbe`), and the resolver lowers a mode no probed endpoint can serve (`caps.StoredCapsReader`). A chat call reads only the stored answer.
- **The bundled server.** `install.sh --ai-mode cpu` runs llama.cpp in the Compose profile `local-ai` (service `local-llm`, pinned by digest, on an internal network, with a key only the app holds: `PIPESHUB_LOCAL_LLM_URL`, `PIPESHUB_LOCAL_LLM_API_KEY`). Its flags keep caches apart (`--cache-ram 0 --no-cache-idle-slots --cache-reuse 0 --no-kv-unified --no-slots`); never add `--slot-save-path`, `--props`, `-lv` or `--swa-full`. Its weights stay in memory: they load into anonymous memory (`-lm none`, no mmap), and the service gets no swap (`memswap_limit` equals `LOCAL_LLM_MEMORY_LIMIT`, default 12G). With Docker's systemd cgroup driver and runc older than 1.6.0, a systemd reload can lift that limit while it runs. The server logs `model_server.swapped` once part of the model is actually in swap, not when the limit is lifted, so no warning does not prove the limit holds; a restart applies the limit again (`deployment/model-server/README.md`). `LOCAL_LLM_MEMORY_LIMIT=0` is the exception: Compose reads it as no limit, so the weights may be swapped out, and `install.sh` warns instead of refusing it. Every token reads all the weights, so a host that swapped some of them out slowed answers to about 0.2 tokens a second; no `--mlock`, memlock limit or capability is needed. Gemma 4 E4B Q4_0 with 2 × 8K slots holds about 5.6 GiB, and `install.sh` refuses a limit below 6G or above the machine's RAM. Thinking is off on the server (`--reasoning off`, `--reasoning-format deepseek`) and turned on per request (`chat_template_kwargs.enable_thinking`), capped on the server by `thinking_budget_tokens` (cpu 256 tokens, gpu_small 1,024, gpu_large the effort's budget) on top of the answer's own limit (`app/ai_mode/local_wire.py`). In `cpu` and `gpu_small` (`reasoning: "off"`) a chat turn thinks only when the asker picked a reasoning effort; in `gpu_large` (`reasoning: "on"`) a turn with no effort picked thinks at the `high` effort (`ChatProfile.reasoning_effort`), and an asker can still pick another, or `none`. A model server you run yourself should start with thinking off too. The wire turns thinking on and caps it only on llama.cpp; another OpenAI-compatible server gets no thinking from it, since its cap could not be held, while an Ollama model thinks as the chosen effort and its own settings say, without that cap. On a new install (no `.env` yet) it also picks the CPU embedder: `EMBEDDING_SERVER_RUNTIME=openvino` (int8 weights), `EMBEDDING_SERVER_MAX_SEQ_LENGTH=384` and `EMBEDDING_SERVER_RERANK_THREADS=4`, which Compose passes to the app. An existing install keeps its embedder: changing the runtime on an existing install means re-indexing, because the stored vectors were made with the old one.
- **The model server on its own machine.** `deployment/model-server` runs the same server, with the same flags, on a machine of its own (`install-model-server.sh --mode …`); the PipesHub host points at it with `install.sh --ai-mode <mode> --model-url http://<private address>/v1 --model-key-file <file>`. Its README covers ports, the firewall, key rotation and TLS behind a private reverse proxy. The URL must be private, at install and on every connection.

**When a model call times out or its stream closes early.** A chat answer whose model call failed this way keeps a code of its own, which the web app words in the reader's language: `model_timeout` (no answer started within the call's `call_timeout_s`), `answer_cut_off` (the model stopped mid-answer; the saved answer is the text it had shown and the notice is drawn under it), `model_busy` (every llama.cpp slot stayed busy past the time limit; the wire raises `local_wire.ModelSlotsBusy`) and `model_unreachable` (the connection to the model's server never opened). The chat model's transport decides the class from the exception's types and status, never its text (`error_classification.model_call_failure_kind`, set as the failure's code); a server that answered with a status is never one of these, and a timeout that is not the model call reads as the generic failure. A stream that closes in good order before the reply ended raises nothing: only the end mark (`finish_reason`, `stop_reason`, …) is missing. Some compatible servers never send one, so a missing mark counts only for an endpoint that has sent one with a text reply before, in the same process (`harness_core/models/transports/reply_end.py`). Such an answer is `answer_cut_off`, is not sent again by itself, and does not count towards the notice that tells admins a provider keeps failing. In the `cpu` mode the first three end in `_cpu` and their words point at a GPU deployment. No exception text, address or key reaches the answer. A cut-off answer's text is sanitized as a finished answer is (model-written markers, a half-written confidence trailer) and lives only in its message row, which is checked per record; the session's `failReason` and Slack say only that it was cut off (`cut-off-answer.ts`), and the Markdown export puts the notice under the partial text.

## Where to change it

| Concern | Location |
| --- | --- |
| Provider form fields | `backend/python/app/config/ai_models/providers/` |
| List-model strategies | `backend/python/app/services/ai_models/discovery/` |
| Runtime model construction | `backend/python/app/utils/aimodels.py`, built only through `backend/python/app/utils/llm.py` (placement check) |
| Reasoning effort a server refuses | `backend/python/app/utils/refused_effort.py` |
| Stored document and batch save | `backend/nodejs/apps/src/modules/configuration_manager/` |
| Picker and onboarding | `frontend/app/(main)/workspace/ai-models/` |
| Decision model clients | `backend/python/app/services/ai_models/decision/` |
| Identity forwarded to an LLM gateway (user, groups, service identity) | `backend/python/app/services/model_identity/`; see [llm-gateway-identity.md](./llm-gateway-identity.md) |
| Private AI modes: locality, the local wire, probes, budgets | `backend/python/app/ai_mode/` (`funnel.py`, `guard.py`, `local_wire.py`, `probe.py`, `slots.py`) |
