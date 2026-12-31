# PipesHub Changelog

All notable changes to [PipesHub](https://github.com/pipeshub-ai/pipeshub-ai) — the workplace AI platform for enterprise search and agent workflows — documented in one place, newest first.

This file is the release registry: each entry is a condensed summary linking to the detailed per-release changelog in [`changelog/`](changelog/) (full PR-level accounting and author credits) and to the raw GitHub release. Versioning follows semver; **Stable** releases are recommended for production, **Beta/Alpha** channels preview the next stable.

| Version | Date | Channel | Theme |
|---|---|---|---|
| [1.0.0](#100--2026-10-27) | Oct 27, 2026 | Stable | Code graph, permissions on one check, sign-in changes |
| [0.10.0](#0100--2026-10-12) | Oct 12, 2026 | Stable | Trash, knowledge-graph entity tools, security sweep |
| [0.9.1](#091--2026-09-28) | Sep 28, 2026 | Stable | OAuth and PKCE hardening, Kafka fix, SDK 1.7.0 |
| [0.9.0](#090--2026-09-28) | Sep 28, 2026 | Stable | Projects, service accounts, SMB and Drupal Wiki connectors |
| [0.8.0](#080--2026-09-14) | Sep 14, 2026 | Stable | Fair connector scheduling, indexing under load, Redis Cluster |
| [0.7.0](#070--2026-08-26) | Aug 26, 2026 | Stable | PATs, GitHub connector, Bedrock, one-command installer |
| [0.6.0](#060--2026-08-10) | Aug 10, 2026 | Stable | New agent loop ships stable; query service ~1.8× faster |
| [0.6.0-beta](#060-beta--2026-08-01) | Aug 1, 2026 | Beta | New agent loop, standalone parsing & extraction, OpenSearch |
| [0.5.0](#050--2026-07-01) | Jul 1, 2026 | Stable | Atlassian Data Center, agent action tools, open model layer |
| [0.4.5](#045--2026-05-20) | May 20, 2026 | Stable | GitLab self-managed (EE), slimmer deployments |
| [0.4.4](#044--2026-05-18) | May 18, 2026 | Stable | Jira & Confluence Data Center connectors |
| [0.4.3](#043--2026-05-16) | May 16, 2026 | Stable | Production Helm chart, chat attachments, Vertex AI |
| [0.4.0](#040--2026-05-05) | May 5, 2026 | Stable | Next.js frontend; GitLab, Salesforce, Zoom connectors |
| [0.4.0-beta.2](#040-beta2--2026-05-02) | May 2, 2026 | Beta | Preview of the 0.4.0 cycle |
| [0.3.0](#030--2026-03-20) | Mar 20, 2026 | Stable | Agent toolsets, MCP server, Slack bot platform, Neo4j |
| [0.2.0](#020--2026-02-11) | Feb 11, 2026 | Stable | 15+ new connectors, multi-instance, OAuth2 provider |
| [0.1.0](#010--2025-12-23) | Dec 23, 2025 | Stable | First stable release |
| [0.1.0-beta](#010-beta--2025-12-09) | Dec 9, 2025 | Beta | Connector filters, five new sources, security sweep |
| [0.1.2-alpha](#012-alpha--2025-12-02) | Dec 2, 2025 | Alpha | Confluence & SharePoint connectors, Azure AI models |
| [0.1.1-alpha](#011-alpha--2025-11-05) | Nov 5, 2025 | Alpha | BookStack & ServiceNow connectors, SAML JIT |
| [0.1.0-alpha](#010-alpha--2025-10-28) | Oct 28, 2025 | Alpha | Founding release |

---

## Unreleased

Changes merged to `main` since the last release: [`v1.0.0...HEAD`](https://github.com/pipeshub-ai/pipeshub-ai/compare/v1.0.0...HEAD).

### Breaking changes & upgrade notes
- **ArangoDB is planned to be removed as a graph database in 3.0.** The installer no longer offers it to a new install: PostgreSQL is the default, and an evaluation install or one that chooses the classic stores gets Neo4j. An install on ArangoDB keeps working on every 2.x release, with fixes for security, permissions and data loss only, and sees a notice when the installer installs or upgrades it. `scripts/move-arangodb-to-postgres.sh` moves a Docker Compose install to PostgreSQL in one command: it checks, backs up, copies, compares and then switches. The Helm chart cannot put the graph on PostgreSQL yet. Do not switch `DATA_STORE` yourself, which copies nothing. See [ArangoDB is being retired](deployment/docker-compose/ADVANCED_DEPLOYMENT.md#arangodb-is-being-retired).
- **There is no way back from 2.0 to a 1.x release without a backup.** The upgrade converts the search data to a newer Qdrant, and the older one of 1.x opens it without an error, so search could be wrong unnoticed. `./rollback.sh`, `./install.sh --version` and the one-line installer now refuse to go from 2.0 to 1.x, and an upgrade from 1.x says so before it converts anything. Copy the volumes and the install folder first: [Going back to 1.x](deployment/docker-compose/ADVANCED_DEPLOYMENT.md#going-back-to-1x). Going back between 2.x releases is unchanged.
- **Creating the first organisation needs a setup token.** `POST /api/v1/org` on a new install must send `setupToken`; without it, or with a wrong one, it answers 403, and it allows 10 attempts a minute per address (429). The Docker installer and the Helm chart set the token and show how to read it; elsewhere set `PIPESHUB_SETUP_TOKEN` (16 to 256 printable ASCII characters; use letters, digits, `-` and `_`, as Compose changes `$`, ` #` and quotes in a `.env` file), or read the one the app logs at every start until then (`Setup token`). Scripts that create the first organisation must send it, and a Compose file you keep yourself must pass `PIPESHUB_SETUP_TOKEN` to the app. An install that already has an organisation is not affected.
- **API: a local repository with some failed files reports `ready`, not `partial`.** `GET /api/v1/local-repos`, `GET /api/v1/local-repos/{repoKey}` and the PUT answer: read `indexing.failed` (or `note`) to know whether files are missing; `failedFiles` on the single GET lists up to 50 with their reasons. A failed file stays failed until "Reindex failed", so a repository with one never reached `ready`.
- **API: a request that conflicts with the target's current state answers 409, not 400.** Archiving a conversation, agent conversation or search that is already archived, or unarchiving one that is not (SDK `archiveConversation`, `unarchiveConversation`, `archiveAgentConversation`, `unarchiveAgentConversation`, `archiveSearch`, `unarchiveSearch`), suspending a suspended or activating an active OAuth app (SDK `suspendOAuthApp`, `activateOAuthApp`), pausing a paused crawling schedule or resuming one that is not paused, a duplicate Slack bot, and a document stored on another storage vendor answer 409 `HTTP_CONFLICT` with the same message. Scheduling a one-time crawling run while the previous one is still running answers 409 instead of 500. Pausing a connector with no schedule answers 404. Sending a crawling schedule with `isEnabled: false` removes it and answers 200 `{ success: true, message: "Schedule turned off", data: null }` instead of 400, so a client that reads `data.jobId` on success must allow `data: null`. A gated chat turn the agent harness does not serve answers 409 `HTTP_AGENT_HARNESS_GATES_NEED_RUNTIME` instead of 400 `gates_need_harness`.
- **API: a non-streaming chat whose run ends on an error answer answers that error's status, not 201/200.** When the model provider fails partway (or the run's spending limit stops it), `POST /api/v1/conversations/create`, `POST /api/v1/conversations/{conversationId}/messages`, their agent twins (SDK `createConversation`, `addMessage`, `createAgentConversation`, `addAgentConversationMessage`) and the scoped-token `/api/v1/conversations/internal/create` and `…/internal/{conversationId}/messages` answer 429 (rate limit, quota, spending limit, `budget_exceeded`), 403 (`model_access_denied`: no access to the selected model), 409 (`needs_reconciliation`), 400, 413, 422, 424, 502 or 504. A 4xx carries the answer's words as the error message; a 5xx carries a generic message unless the words are on the reader-safety allowlist (messages PipesHub wrote for the reader), and the words stay in the saved conversation either way. The conversation is saved as before (status `Failed`, the error answer as its last message, with its `errorCode`), and `X-Conversation-Id` names it. A 5xx from the AI service on these routes is 502 instead of 500, with 501, 503 and 504 kept. Clients that read a success body and checked `answerMatchType: "Error"` must handle the error status instead.
- **API: three refusals to a signed-in caller are no longer 401**, which clients read as a bad token. A signed-in password change (`POST /api/v1/userAccount/password/reset`, SDK `resetPassword`) answers 400 for a wrong current password or a failed CAPTCHA; resending an invite to a user outside the caller's organization answers 404 "User not found"; the Slack identity routes on a deployment with several organizations answer 403. SDK users who caught 401 from `resetPassword` catch 400 ([#6995](https://github.com/pipeshub-ai/pipeshub-ai/pull/6995)).
- **PostgreSQL store: going back to an older release after using custom sources.** The older release works on the new schema. In an organisation that has used a custom source it cannot bring back a removed or deactivated account: the request fails with "A value broke a database rule" and the account stays as it was. Bring such accounts back with this release. Organisations that never had a custom source are not affected, nor is a rolling upgrade.
- **Helm: a first install no longer puts the privileged Docker sidecar in the app pod by default.** With `sandbox.dind.enabled=true` (the EKS preset) and neither `hardened=true` nor `config.sandboxMode` set, `helm install` now stops and asks for a choice: `hardened=true` or `config.sandboxMode=broker` runs the daemon in its own pod, `config.sandboxMode=docker` keeps it in the app pod. Upgrades are unchanged. `helm template` and GitOps tools that render without the cluster cannot be checked and render as before: set `config.sandboxMode` explicitly there.
- **Qdrant: new collections store dense vectors as float16.** The full-precision vectors take half the disk, which made the whole collection about 40% smaller at 3072 dimensions; search results did not change measurably. `QDRANT_DENSE_DATATYPE=float32` (Helm `vectorDb.qdrantDenseDatatype`) keeps float32. Existing collections keep the datatype they were created with until they are created again ([vector-db-sizing.md](docs/deployment/vector-db-sizing.md#dense-vector-datatype)).
- **Qdrant: a new `entities` collection gets an 8 MB write-ahead log instead of 32 MB** (the smaller of 8 and `QDRANT_WAL_CAPACITY_MB`). Its writes are batches of at most 64 points; at 3,350 entity points, once Qdrant has flushed, the log on disk went from 40.9 to 10.5 MB and the collection from 73.7 to 42.8 MB. During a write burst the log peaks at about 107-110 MB either way. An existing `entities` collection keeps its log size until it is created again ([vector-db-sizing.md](docs/deployment/vector-db-sizing.md#write-ahead-log)).
- **Qdrant: new collections cap segments at 300000 KB of vectors and create keyword payload indexes on disk.** On a 4 CPU / 4 GiB Qdrant, merges into large segments no longer read their vectors back from disk over and over (15-23 GiB per test run before, 0.1 GiB after; top-10 search results identical for 92 of 100 test queries), and a new collection's keyword indexes no longer take about 0.6 GiB of process memory on a 1M-point collection. A collection has more, smaller segments. `QDRANT_MAX_SEGMENT_SIZE_KB` (Helm `vectorDb.qdrantMaxSegmentSizeKb`) sets another cap, `0` leaves it to Qdrant for new collections (it does not remove an existing cap). Existing collections get the cap from the storage reconcile (`VECTOR_STORAGE_RECONCILE_ENABLED`); their payload indexes keep their placement ([qdrant-search-tuning.md](docs/deployment/qdrant-search-tuning.md)).

### Added
- **Agent harness: durable agent runs and coding engines, with the engine versions this release supports. Off unless the operator turns it on.** `AGENT_HARNESS_WORKER_ENABLED=true` (Compose `.env`, `PIPESHUB_AGENT_HARNESS=on ./install.sh`, Helm `agentHarness.enabled=true`) is its one switch. Off, the default, no harness process, route, Labs flag or screen exists and every chat runs as before; `install.sh --upgrade` keeps an install's choice ([what it covers](docs/agent-harness-v2/guides/HARNESS-OFF.md)). With it on, agent chat runs on the durable harness (runs survive restarts, approvals and questions wait in the chat, every step is journaled), and an org can hand long work to a coding engine that runs in a sandbox behind PipesHub's Model and Tool Gateways. Supported engine versions, as pinned in `backend/python/harness_engines/allowlist.json`: **opencode 1.18.34** (`pxh-opencode-tools:1.18.34-ph7`), **Codex 0.160.0** (`pxh-codex-tools:0.160.0-ph7`), **Claude Code 2.1.319** (`pxh-claude-code-tools:2.1.319-ph7`, an image the admin builds from their own copy), **ACP-opencode 1.18.34** (on the opencode image), **Gemini CLI 0.63.0** (`acp-gemini`, `pxh-gemini-tools:0.63.0-ph7`) and, optional, **Goose 1.57.0** (`acp-goose`, `pxh-goose-tools:1.57.0-ph7`; never an org's default, and it normalises Unicode in its output), **Qwen Code 0.26.5** (`acp-qwen`, `pxh-qwen-tools:0.26.5-ph7`) and **DeepSeek Harness 0.2.2-rc.1** (`acp-dsh`, `pxh-dsh-tools:0.2.2-rc.1-l4-ph7`; a developer preview, never an org's default). The ACP engines (ACP-opencode, Gemini CLI, Goose, Qwen Code, DeepSeek Harness) run only for an org whose engine profile names them, and their profiles are not yet signed for production. Coding engines are off until the operator sets `HARNESS_ENGINE_RUNS=true`, and in production they need gVisor (`./install.sh --install-gvisor`). Operators: the [operator guide](docs/agent-harness-v2/guides/operator-guide.md) covers sizing, backup and restore, air-gapped installs, upgrades and the runbooks (incident, stuck session, exhausted pool, gateway 5xx, CVE response, credential rotation, approval backlog).
- **Question card replies name the options they picked by id.** A reply sends `answers` (`[{questionUuid, optionIds, text?}]`) beside its `User selections:` text on the add-message routes; the server checks the ids against the card it saved. Clients that send only the text work as before. The Slack bot lists a card's options by number and takes a number or a label as the answer.
- **A question card shows each reader only the choices they can open.** A choice that names a document is shown, by its current name, only to a reader whose access check admits it. When that check fails or times out, the choices it could not check are hidden and the chat, and Slack, say "Some choices are hidden because access can't be checked right now" (the chat offers Try again); the conversation read carries `recordAccessUnchecked: true`. A choice the reader may not open is hidden with no notice.
- **An answer can offer a block of choices under it.** An answer that used only read-only tools can end with a few choices (for example another copy of a document). Picking one answers the same question again with read-only tools, once per block. Each reader sees only the choices whose document they can open. On a durable run the block is `answerChoices` beside `followups` on the follow-ups routes; `followups` is unchanged, and a worker sends the block only to a Node that names the `run_answer_choices` feature.
- **A chat can ask which document to use before it runs, and keep the choice for the conversation.** A deployment's extension can put one question to the person before a turn runs ("Several documents match. Which one should I use?"), with options taken only from records its own search admitted. The records a person chose are derived on the server and carried to every durable run and child run of the conversation (`x.pipeshub.chosenRecordIds`). When they can't be loaded, nothing is filtered by them and the answer says so (`chosenRecordsUnavailable`, run notice `chosen_records_unavailable`). A request that needed a review that could not complete carries a notice too. This build supplies no extension, so nothing changes until one is installed.

### Improvements
- **Installer:** `./rollback.sh`, `./install.sh` and the one-line installer refuse to go from 2.0 to a 1.x release. See the upgrade note above.
- **Vector memory report: indexing is judged on its own.** `GET /api/v1/health/vector-db/memory` and the indexing log's `vector_db.memory_report` add `writeNeededBytes`, `writeStatus` and `recommendation` (the Services page still shows the search verdict only). Indexing needs the search figure plus the page cache the largest segment merge reads; on a 4 GiB Qdrant with uncapped segments that was 4.4 GiB and merges thrashed. When the segment cap (`QDRANT_MAX_SEGMENT_SIZE_KB`, [#7478](https://github.com/pipeshub-ai/pipeshub-ai/pull/7478)) would make it fit, `recommendation` is `cap_segments`. The search verdict keeps its rules, but its figure now counts points deleted and not yet vacuumed for the quantized copy and graph, so it can read `insufficient` sooner while many wait for vacuum. New log events `vector_db.memory_insufficient_for_writes` / `vector_db.memory_recovered_for_writes` and gauges `pipeshub_vector_db_memory_write_needed_bytes` / `_write_insufficient` ([vector-db-sizing.md](docs/deployment/vector-db-sizing.md#memory-for-indexing)).

### Bug fixes
- **Question cards: a reply is matched to its card by question id.** Two options with the same label, or two cards asking the same question, are no longer confused when a reply sends its option ids.
- **Local repositories:** a repository with some failed files reports `ready`, with a note, instead of staying `partial` for good. See the upgrade note above ([#7737](https://github.com/pipeshub-ai/pipeshub-ai/pull/7737)).
- **Indexing:** with a Cohere embedding model on Amazon Bedrock, documents are now embedded as `search_document` instead of `search_query`, which gives better retrieval quality. Chunks indexed before this release keep their old vectors and still retrieve; re-index a knowledge base to get the full benefit. Nothing re-indexes on its own.
- **Indexing:** a copy a re-index or an updated file leaves behind is now released by one awaited step that removes its vectors, then its stored content, then its mapping row, instead of a background task that raced the rewrite. A copy with stored content but no mapping row gets a row first, so a failed purge is retried by the orphan sweep. On Neo4j and PostgreSQL the mapping row of an abandoned copy is now removed too (it was matched by a key those stores do not use), and `remove_nodes_by_field` refuses `_key`, `_id` and `id` on every store.
- **Indexing:** a parse cut by the parsing service's own shutdown (a rollout or scale-in) no longer costs the record an attempt. A parse still running when the service is told to stop is answered "stopping, send it again" (`PARSING_DRAIN_ANSWER_SECONDS`, 60 s by default; Helm sets it to the grace period less 20 s) and the indexer sends it once more; if that cannot be done, the record is handed back, up to `PARSE_DRAIN_REQUEUE_LIMIT` (3) times per revision, after 30 s when the last failure found no parsing pod listening and 5 s otherwise. With a single parsing replica, a delivery that still finds no pod is counted as before, so a pod that stays down for more than about 2 minutes still fails the record. A parse cut by anything else, such as a file that kills the pod, still costs one attempt. With `maxSurge: 0` and `maxUnavailable: 1` (the EKS values) parsing pods drain one at a time, so a rollout takes about the grace period times the replica count; with a positive `maxSurge` more than one can drain at once. On Compose the separate parsing service (`docker-compose.parsing.yml`, `PARSING_STOP_GRACE_PERIOD`, 120 s) already has the grace period the answer needs.
- **Indexing:** when an embedding provider returns fewer vectors than the texts it was sent (some OpenAI-compatible servers skip empty inputs), the batch is embedded one text at a time instead of pairing the vectors with the wrong chunks, and a text the provider still cannot embed fails the attempt with its position. Chunks with no text are no longer sent for embedding.
- **Entity search:** companies, products, places and other named things found by name come back after "Clean up embeddings", an embedding model change or an entity index emptied from outside, without reindexing every record: while named-entity extraction is on, the entity index rebuild restores their points from the graph, and its daily sweep removes the points of merged, deleted or other orgs' entities. Turning extraction on or off reruns each org's pass once ([entity-resolution.md](docs/entity-resolution.md#named-entities-in-the-rebuild)).
- **Search & chat:** a non-streaming chat that ends on an error answer answers that error's status (429, 403, 409, 502 and others) instead of 201/200. See the upgrade note above ([#7167](https://github.com/pipeshub-ai/pipeshub-ai/pull/7167)).
- **Entity search:** a named entity (a company, product or place a record mentions) is found by the search passes for the user's own connectors and record groups, not only by the org-wide pass, so in a large org a readable entity is no longer crowded out by look-alike names the user cannot read. Its point carries the connectors and groups of the records that mention it, from the next time a record mentioning it is indexed. Deleting a connector no longer deletes the point of a named entity that other connectors' records still mention. Nobody sees more than before: every hit is still checked against the graph.

### Security fixes

- **A shared conversation no longer shows a question card reply to readers who do not own it.** Other readers see that the card was answered, never the reply's text or the options it picked.
- Creating the first organisation needs a setup token, so nobody else can claim a new instance (see the upgrade note above).

### Performance & reliability
- **Qdrant: segment cap and on-disk keyword indexes for new collections, so indexing holds up at 4 GiB.** Merges no longer re-read their vectors from disk over and over, and a new collection's keyword indexes leave process memory. See the upgrade note above.


### Upgrade notes (every install, harness on or off)
**An upgrade from 1.0.0 behaves as 1.0.0 did; a fresh install starts hardened.** One switch,
`PIPESHUB_HARDENED`, decides the security profile ([ADR-OPS-07](docs/agent-harness-v2/adr/ADR-OPS-07-compatibility-profile-for-upgrades.md);
the table of what it changes is in [HARNESS-OFF.md](docs/agent-harness-v2/guides/HARNESS-OFF.md), "Security profile").
- **Upgrading changes nothing your users or clients see.** `./install.sh --upgrade` writes `PIPESHUB_HARDENED=false`
  for an `.env` from 1.0.0 and says so; a plain `docker compose up` with that `.env` reads the same. The stores start
  as before when a credential is missing, a weak `SECRET_KEY` is accepted with a warning, the app port stays published
  on every interface, code execution stays on the Docker API proxy, bearer refresh tokens do not rotate, the app may
  be framed, `/api/v1/health` answers the full report, org deletion accepts the request without `confirmName`, and a
  deleted chat is soft-deleted as before. The installer still generates missing store credentials and creates
  MongoDB's root user when its password was empty (nothing changes for clients; each store reads them at start).
- **Going back** to 1.0.0 needs a backup from before the upgrade, on either profile:
  [Going back to 1.x](deployment/docker-compose/ADVANCED_DEPLOYMENT.md#going-back-to-1x).
- **Adopting the hardened profile**: back up `.env` and the KV store, then `PIPESHUB_HARDENED=true ./install.sh --upgrade`
  (Helm: `--set hardened=true`). It turns on, in one step: required store credentials, the `SECRET_KEY` floor (a weak
  key is rotated without losing data), new configuration under the HKDF key, the app port on 127.0.0.1 unless a public
  URL is set, code execution through the sandbox broker, refresh-token rotation for every client, `frame-ancestors
  'none'` and an enforced CSP, the trimmed health answer, `confirmName` on org deletion with erasure, conversation
  erasure, strict boolean flags and, on Helm, the namespace default-deny and non-root stores. **Risks you accept by
  staying on compatibility**, each a flaw 1.0.0 also has: stores reachable without a password on the Compose network
  if the installer has not run, a guessable `SECRET_KEY` if yours is weak, the app port reachable from other machines,
  clickjacking of the sign-in page, a copied refresh token usable until it expires, service names and versions on
  the public health answer. After opting in, a rollback to 1.0.0 cannot read configuration written since: restore the
  backup.
- **Embedding PipesHub in a frame** on the hardened profile: set `CSP_FRAME_ANCESTORS`.
- **API clients** that refresh with a bearer token may opt in to rotation with `X-PipesHub-Refresh-Rotation: 1`; they
  must then keep the `refreshToken` each refresh returns.

### Deprecations & removals
- **ArangoDB as a graph database is deprecated,** and is planned to be removed in 3.0; see the upgrade note above.

---

## 1.0.0 — 2026-10-27

**Code graphs, deeper retrieval and agent tools, and stricter permission enforcement** · Stable · [`v1.0.0`](https://github.com/pipeshub-ai/pipeshub-ai/releases/tag/v1.0.0) · [Full changelog](changelog/1.0.0.md)

The largest release so far, 719 PRs since 0.10.0: code repositories get a code graph, retrieval gains focused reading and timeline search, agents can call an organization's REST APIs, and permissions move onto one access check. SAML and generic OAuth sign-in are removed and the graph database is migrated one way, so read the upgrade notes first.

### Breaking changes & upgrade notes
- **Back up the graph database first.** Permissions and the Knowledge Hub use a reworked graph model, migrated one way when the connector service starts; run a full sync of each connector afterwards. Some access results change, Collection `ORGANIZER` / `FILEORGANIZER` roles read as `READER`, Knowledge Hub listings page by cursor, and five unused connector-service record routes are removed ([#4255](https://github.com/pipeshub-ai/pipeshub-ai/pull/4255)). Details in the [full changelog](changelog/1.0.0.md#breaking-changes--upgrade-notes).
- **A saved agent whose knowledge source lists `filters.recordGroups` or `filters.records` now searches only those nodes** ([#4255](https://github.com/pipeshub-ai/pipeshub-ai/pull/4255)).
- **SAML and generic OAuth sign-in are removed, and Azure AD sign-in is now Microsoft sign-in.** Affected workspaces move to password sign-in on first start ([#4217](https://github.com/pipeshub-ai/pipeshub-ai/pull/4217)).
- **New `client_credentials` applications must name the service account they act as;** administrators can bind existing ones ([#4517](https://github.com/pipeshub-ai/pipeshub-ai/pull/4517), [#4538](https://github.com/pipeshub-ai/pipeshub-ai/pull/4538)).
- **Code-graph routes and MCP tools need the new `code:read` scope;** add it to an explicit `MCP_SCOPES`. "Index Test Files" is off by default on GitHub and GitLab ([#3841](https://github.com/pipeshub-ai/pipeshub-ai/pull/3841)).
- **Classification and named-entity extraction run as their own stages on new `pipeline.classify` and `pipeline.entities` topics;** create them first where Kafka forbids topic creation. `DEFER_EXTRACTION` is removed ([#3270](https://github.com/pipeshub-ai/pipeshub-ai/pull/3270)).
- **The Helm chart requires a real `qdrant.apiKey`** ([#3893](https://github.com/pipeshub-ai/pipeshub-ai/pull/3893)).
- **Focused reading, timeline search, MCP servers and atomic Neo4j writes are on by default** ([#4343](https://github.com/pipeshub-ai/pipeshub-ai/pull/4343), [#4349](https://github.com/pipeshub-ai/pipeshub-ai/pull/4349), [#4430](https://github.com/pipeshub-ai/pipeshub-ai/pull/4430), [#4484](https://github.com/pipeshub-ai/pipeshub-ai/pull/4484)).
- **`POST /connectors/:connectorId/filters` is deprecated** ([#4263](https://github.com/pipeshub-ai/pipeshub-ai/pull/4263)).

### New features
- **Code graph:** index repositories into a navigable graph with agent exploration and impact-analysis tools ([#3841](https://github.com/pipeshub-ai/pipeshub-ai/pull/3841), [#4809](https://github.com/pipeshub-ai/pipeshub-ai/pull/4809)).
- **Custom API actions:** connect REST APIs from an OpenAPI specification, including personal actions and actions from chat ([#4435](https://github.com/pipeshub-ai/pipeshub-ai/pull/4435), [#4324](https://github.com/pipeshub-ai/pipeshub-ai/pull/4324)).
- **Zendesk connector:** sync tickets, Help Center content, users, groups and organizations ([#2836](https://github.com/pipeshub-ai/pipeshub-ai/pull/2836)).
- **Retrieval:** focused reading of a record, period-by-period timeline search, scoping a chat to any part of the hierarchy, and `POST /api/v1/retrieve` ([#4291](https://github.com/pipeshub-ai/pipeshub-ai/pull/4291), [#4373](https://github.com/pipeshub-ai/pipeshub-ai/pull/4373), [#4255](https://github.com/pipeshub-ai/pipeshub-ai/pull/4255), [#4732](https://github.com/pipeshub-ai/pipeshub-ai/pull/4732)).
- **Staged indexing:** classification and entity extraction run as separate stages after a record is searchable. See the upgrade note above ([#3270](https://github.com/pipeshub-ai/pipeshub-ai/pull/3270), [#4467](https://github.com/pipeshub-ai/pipeshub-ai/pull/4467)).

### Improvements
- **Permissions:** one access check decides search, record open, the Knowledge Hub and agent tools. See the upgrade note above ([#4255](https://github.com/pipeshub-ai/pipeshub-ai/pull/4255)).
- **Agents:** a more resilient loop with model-sized context budgets, compaction and better prompt caching ([#4083](https://github.com/pipeshub-ai/pipeshub-ai/pull/4083), [#4442](https://github.com/pipeshub-ai/pipeshub-ai/pull/4442), [#4533](https://github.com/pipeshub-ai/pipeshub-ai/pull/4533)).

### Bug fixes
- **Connectors:** Jira issue-security levels, SharePoint/OneDrive sharing and stored access rules are enforced correctly, and an audit of nearly every connector fixes pagination, deletion and access sync ([#4738](https://github.com/pipeshub-ai/pipeshub-ai/pull/4738), [#4350](https://github.com/pipeshub-ai/pipeshub-ai/pull/4350), [#4767](https://github.com/pipeshub-ai/pipeshub-ai/pull/4767)).

### Security fixes
- **Sign-in and OAuth:** SAML and generic OAuth sign-in removed; granular consent, atomic refresh-token rotation, single-use authorization codes and logout session termination ([#4217](https://github.com/pipeshub-ai/pipeshub-ai/pull/4217), [#4451](https://github.com/pipeshub-ai/pipeshub-ai/pull/4451), [#4777](https://github.com/pipeshub-ai/pipeshub-ai/pull/4777), [#4790](https://github.com/pipeshub-ai/pipeshub-ai/pull/4790)).
- **Isolation:** organization and connected-app isolation across search, chat, storage, jobs and tools ([#4492](https://github.com/pipeshub-ai/pipeshub-ai/pull/4492), [#4703](https://github.com/pipeshub-ai/pipeshub-ai/pull/4703), [#4475](https://github.com/pipeshub-ai/pipeshub-ai/pull/4475)).

### Performance & reliability
- **Indexing:** token-based embedding batches, crash-record termination and parser-worker memory fixes ([#4197](https://github.com/pipeshub-ai/pipeshub-ai/pull/4197), [#4666](https://github.com/pipeshub-ai/pipeshub-ai/pull/4666), [#4832](https://github.com/pipeshub-ai/pipeshub-ai/pull/4832)).

### Deprecations & removals
- **`POST /connectors/:connectorId/filters` is deprecated,** and the deep-research control leaves the chat composer ([#4263](https://github.com/pipeshub-ai/pipeshub-ai/pull/4263), [#4615](https://github.com/pipeshub-ai/pipeshub-ai/pull/4615)).

---

## 0.10.0 — 2026-10-12

**Deleted records go to the trash, agents search the knowledge graph, and a broad security sweep** · Stable · [`v0.10.0`](https://github.com/pipeshub-ai/pipeshub-ai/releases/tag/v0.10.0) · [Full changelog](changelog/0.10.0.md)

A large release, 373 PRs since 0.9.1. It adds recoverable trash, knowledge-graph tools for agents, AI model discovery and prompt caching, and a security sweep that locks down the code sandbox and MCP.

### Breaking changes & upgrade notes
- `SANDBOX_MODE` must be set. `local` needs `SANDBOX_ALLOW_LOCAL=true`, and `SANDBOX_ALLOW_NETWORK` now defaults to `false`. In Helm these are `config.sandboxMode`, `config.sandboxAllowLocal` and `config.sandboxAllowNetwork` ([#3725](https://github.com/pipeshub-ai/pipeshub-ai/pull/3725), [#3803](https://github.com/pipeshub-ai/pipeshub-ai/pull/3803), [#3780](https://github.com/pipeshub-ai/pipeshub-ai/pull/3780))
- Custom STDIO MCP servers need `MCP_ALLOW_CUSTOM_STDIO=true` (Helm: `config.mcpAllowCustomStdio: true`) ([#3887](https://github.com/pipeshub-ai/pipeshub-ai/pull/3887))
- The parsing and extraction services require a service token, and the query and connector services drop wildcard credentialed CORS ([#3818](https://github.com/pipeshub-ai/pipeshub-ai/pull/3818), [#3890](https://github.com/pipeshub-ai/pipeshub-ai/pull/3890))
- `FAIR_SCHEDULING_LANE_ASSIGNMENT` (Helm `messageBroker.laneAssignment`) defaults to `assigned` on Redis. Set it to `hash` to go back ([#3982](https://github.com/pipeshub-ai/pipeshub-ai/pull/3982))
- Some status codes and fields change, for example `403` for member calls to admin routes and `blockedRecordId` on restore refusals. The full list is in the [full changelog](changelog/0.10.0.md#breaking-changes--upgrade-notes)

### New features
- Deleted records can go to the trash, be restored, and are purged after the retention period, behind the Labs setting `ENABLE_SOFT_DELETE` ([#3718](https://github.com/pipeshub-ai/pipeshub-ai/pull/3718), [#3799](https://github.com/pipeshub-ai/pipeshub-ai/pull/3799), [#3847](https://github.com/pipeshub-ai/pipeshub-ai/pull/3847))
- Agents get knowledge-graph entity tools, backed by a new permission-checked entity index ([#3308](https://github.com/pipeshub-ai/pipeshub-ai/pull/3308))
- AI models can be discovered from a provider and added several at a time, and configured models are listed at `GET /v1/models` ([#4012](https://github.com/pipeshub-ai/pipeshub-ai/pull/4012))
- Provider prompt caching for the agent loop's prompt and tool definitions ([#4038](https://github.com/pipeshub-ai/pipeshub-ai/pull/4038))
- An All Artifacts (Beta) gallery ([#3427](https://github.com/pipeshub-ai/pipeshub-ai/pull/3427))

### Improvements
- Invite emails are queued through the message broker and sent in the background ([#2906](https://github.com/pipeshub-ai/pipeshub-ai/pull/2906))

### Bug fixes
- Nine connector families (BookStack, Confluence, Zammad, Nextcloud, object stores, Drive Workspace, Web, Jira, Snowflake) now remove items deleted at the source or left out by a narrowed filter ([#3705](https://github.com/pipeshub-ai/pipeshub-ai/pull/3705), [#3709](https://github.com/pipeshub-ai/pipeshub-ai/pull/3709), [#3708](https://github.com/pipeshub-ai/pipeshub-ai/pull/3708))

### Security fixes
- The code sandbox reaches Docker only through a policy proxy, its network is off by default, and the app runs as non-root ([#3782](https://github.com/pipeshub-ai/pipeshub-ai/pull/3782), [#3780](https://github.com/pipeshub-ai/pipeshub-ai/pull/3780))
- Three GitHub security advisories are fixed: signed download URLs, `SANDBOX_MODE` fail-closed, and id encoding in service URLs ([#3723](https://github.com/pipeshub-ai/pipeshub-ai/pull/3723), [#3725](https://github.com/pipeshub-ai/pipeshub-ai/pull/3725), [#3728](https://github.com/pipeshub-ai/pipeshub-ai/pull/3728))

### Performance & reliability
- Each connector is given the least-loaded Redis Streams indexing lane and keeps it, instead of hashing onto one ([#3982](https://github.com/pipeshub-ai/pipeshub-ai/pull/3982))

---

## 0.9.1 — 2026-09-28

**OAuth and PKCE hardening, a path-traversal fix, a Kafka consumer that stops losing messages, and SDK 1.7.0** · Stable · [`v0.9.1`](https://github.com/pipeshub-ai/pipeshub-ai/releases/tag/v0.9.1) · [Full changelog](changelog/0.9.1.md)

A 20-PR security and reliability patch on top of 0.9.0, published the same day. The 1.7.0 SDKs, released on October 12, 2026, are compatible with 0.9.1. Upgrade from 0.9.0 is recommended.

### Breaking changes & upgrade notes
- OAuth access tokens and personal access tokens get `403` on the OAuth app, PAT, consent and device-flow routes ([#3626](https://github.com/pipeshub-ai/pipeshub-ai/pull/3626))
- PKCE `plain` is rejected, and public clients must send an `S256` challenge on the consent `POST` ([#3630](https://github.com/pipeshub-ai/pipeshub-ai/pull/3630))
- **SDK 1.7.0 is a minor version with breaking changes** for TypeScript, Python and Go. The fix for each change, in each language, is in the [full changelog](changelog/0.9.1.md#sdks--170-typescript-python-go)

### Bug fixes
- The Kafka consumer used by the connectors and query services no longer loses messages after a temporary failure ([#3515](https://github.com/pipeshub-ai/pipeshub-ai/pull/3515))

### Security fixes
- Graph enrichment permission-checks the related records it adds to a chat prompt ([#3590](https://github.com/pipeshub-ai/pipeshub-ai/pull/3590))
- OAuth app, personal access token, consent and device-flow routes require a user's sign-in session ([#3626](https://github.com/pipeshub-ai/pipeshub-ai/pull/3626))
- PKCE is enforced where the authorization code is issued and redeemed; only `S256` is accepted ([#3630](https://github.com/pipeshub-ai/pipeshub-ai/pull/3630))
- The record convert API no longer writes files outside its temp folder ([#3628](https://github.com/pipeshub-ai/pipeshub-ai/pull/3628))

---

## 0.9.0 — 2026-09-28

**Projects, service accounts and device-code login arrive, with SMB and Drupal Wiki connectors** · Stable · [`v0.9.0`](https://github.com/pipeshub-ai/pipeshub-ai/releases/tag/v0.9.0) · [Full changelog](changelog/0.9.0.md)

About 290 PRs since 0.8.0. Projects, identities for automation and three new connectors arrive; the rest makes failures visible instead of silent.

### Breaking changes & upgrade notes
- Each GitHub and GitLab connector instance syncs exactly one repository; split an instance that syncs several ([#3251](https://github.com/pipeshub-ai/pipeshub-ai/pull/3251))
- Each organization is limited to 5 admins, counting pending invites ([#3284](https://github.com/pipeshub-ai/pipeshub-ai/pull/3284))
- Sign-in no longer reveals whether an email has an account; clients that matched on the old answers need to change ([#3529](https://github.com/pipeshub-ai/pipeshub-ai/pull/3529))

### New features
- **Projects**: a shared workspace for chats with members, its own knowledge base, pinning and archiving ([#3304](https://github.com/pipeshub-ai/pipeshub-ai/pull/3304), [#3426](https://github.com/pipeshub-ai/pipeshub-ai/pull/3426))
- **Service accounts and service tokens**, so automation reads with its own permissions, and a **device-code login** for coding agents ([#3420](https://github.com/pipeshub-ai/pipeshub-ai/pull/3420), [#3422](https://github.com/pipeshub-ai/pipeshub-ai/pull/3422), [#3197](https://github.com/pipeshub-ai/pipeshub-ai/pull/3197))
- **SMB 2/3, SMB1/CIFS and Drupal Wiki connectors**; PAT setup for GitHub Teams and GitLab; a "Folders" filter for the object stores ([#3533](https://github.com/pipeshub-ai/pipeshub-ai/pull/3533), [#3466](https://github.com/pipeshub-ai/pipeshub-ai/pull/3466), [#3325](https://github.com/pipeshub-ai/pipeshub-ai/pull/3325), [#3340](https://github.com/pipeshub-ai/pipeshub-ai/pull/3340))

### Improvements
- BM25 keyword scoring applies IDF ([#3488](https://github.com/pipeshub-ai/pipeshub-ai/pull/3488))

### Bug fixes
- A failed read is no longer treated as "nothing there", so a database restart cannot look like a deletion ([#3444](https://github.com/pipeshub-ai/pipeshub-ai/pull/3444), [#3474](https://github.com/pipeshub-ai/pipeshub-ai/pull/3474), [#3521](https://github.com/pipeshub-ai/pipeshub-ai/pull/3521))

### Performance & reliability
- Search filters on the user's accessible containers inside the vector query instead of listing every visible record ([#3230](https://github.com/pipeshub-ai/pipeshub-ai/pull/3230))
- Domain events go through an outbox, so a broker outage delays them instead of losing them ([#3445](https://github.com/pipeshub-ai/pipeshub-ai/pull/3445))

---

## 0.8.0 — 2026-09-14

**Fair scheduling across connectors, an indexing pipeline that holds up under load, and Redis Cluster readiness** · Stable · [`v0.8.0`](https://github.com/pipeshub-ai/pipeshub-ai/releases/tag/v0.8.0) · [Full changelog](changelog/0.8.0.md)

103 PRs since 0.7.0, centred on the indexing pipeline and on Redis. Several Redis, TLS and vector-store settings now fail at startup instead of being ignored.

### Breaking changes & upgrade notes
- Redis TLS is enforced in every client, TLS values parse strictly, `REDIS_DB` is deprecated, and the crawling queue moves to the `{crawling}` prefix ([#3155](https://github.com/pipeshub-ai/pipeshub-ai/pull/3155))
- MD5 deduplication is per organization, so content shared across orgs re-indexes once per org ([#3112](https://github.com/pipeshub-ai/pipeshub-ai/pull/3112))
- Python services accept scoped-secret tokens only as service tokens with service scopes ([#3283](https://github.com/pipeshub-ai/pipeshub-ai/pull/3283))

### New features
- Fair scheduling: each connector is hashed onto one of a pool of lanes, so one connector's backlog no longer blocks the others ([#3126](https://github.com/pipeshub-ai/pipeshub-ai/pull/3126))
- One Redis connection provider per backend, with Redis Cluster and AWS MemoryDB support ([#3155](https://github.com/pipeshub-ai/pipeshub-ai/pull/3155), [#3254](https://github.com/pipeshub-ai/pipeshub-ai/pull/3254))
- `VECTOR_COLLECTION_STRATEGY`, and S3 authentication with an instance IAM role ([#3112](https://github.com/pipeshub-ai/pipeshub-ai/pull/3112), [#3143](https://github.com/pipeshub-ai/pipeshub-ai/pull/3143))

### Improvements
- Chat messages move into their own collections through a one-time migration ([#3148](https://github.com/pipeshub-ai/pipeshub-ai/pull/3148))

### Bug fixes
- Records no longer stay in `QUEUED` forever when their event is lost or abandoned ([#3163](https://github.com/pipeshub-ai/pipeshub-ai/pull/3163), [#3140](https://github.com/pipeshub-ai/pipeshub-ai/pull/3140))

### Performance & reliability
- Indexing concurrency follows what downstream services can take, and backs off when they struggle ([#3170](https://github.com/pipeshub-ai/pipeshub-ai/pull/3170), [#3174](https://github.com/pipeshub-ai/pipeshub-ai/pull/3174))

---

## 0.7.0 — 2026-08-26

**Personal access tokens, a GitHub connector, AWS Bedrock, and a one-command installer** · Stable · [`v0.7.0`](https://github.com/pipeshub-ai/pipeshub-ai/releases/tag/v0.7.0) · [Full changelog](changelog/0.7.0.md)

~100 PRs since 0.6.0. PipesHub opens up to external tooling: scoped personal access tokens for the API and MCP server, an MCP server on the new agent loop, and a one-command Docker installer for self-hosting, alongside a GitHub teams connector, a code parser, multimodal embeddings, and AWS Bedrock.

### Breaking changes & upgrade notes
- Admin privilege migrates from admin user groups to `User.role` on first boot; users without a role in their JWT must re-login ([#2939](https://github.com/pipeshub-ai/pipeshub-ai/pull/2939)). A storage-record `orgId` backfill also runs at startup ([#3059](https://github.com/pipeshub-ai/pipeshub-ai/pull/3059)).
- Compose containers are recreated and renamed to `{project}-{service}-1`; `docker exec pipeshub-ai` becomes `docker compose -p pipeshub-ai exec -T pipeshub-ai …` ([#2634](https://github.com/pipeshub-ai/pipeshub-ai/pull/2634)).
- MCP is toggled from Labs only (`PIPESHUB_ENABLE_MCP` removed), code execution is env-only, and Actions sit behind a new `ENABLE_ACTIONS` flag ([#3044](https://github.com/pipeshub-ai/pipeshub-ai/pull/3044), [#3045](https://github.com/pipeshub-ai/pipeshub-ai/pull/3045)). Legacy Docling PDF/block endpoints were removed ([#2950](https://github.com/pipeshub-ai/pipeshub-ai/pull/2950)).

### New features
- Personal access tokens: scoped, revocable, `phpat_`-prefixed credentials any member can mint for MCP and API access ([#2933](https://github.com/pipeshub-ai/pipeshub-ai/pull/2933), [#2971](https://github.com/pipeshub-ai/pipeshub-ai/pull/2971)).
- GitHub teams connector ([#2989](https://github.com/pipeshub-ai/pipeshub-ai/pull/2989)), HackerNews datasource ([#3060](https://github.com/pipeshub-ai/pipeshub-ai/pull/3060)), and a code parser with correct citations into source files ([#3014](https://github.com/pipeshub-ai/pipeshub-ai/pull/3014)).
- Multimodal embeddings and an EPUB parser ([#2919](https://github.com/pipeshub-ai/pipeshub-ai/pull/2919)), AWS Bedrock as a model provider ([#3062](https://github.com/pipeshub-ai/pipeshub-ai/pull/3062)), and pasted text as a chat attachment ([#2889](https://github.com/pipeshub-ai/pipeshub-ai/pull/2889)).
- One-command Docker installer (`curl | bash` or `./install.sh`) with image refresh, host checks, and clearer first-run failures ([#2634](https://github.com/pipeshub-ai/pipeshub-ai/pull/2634)).

### Improvements
- MCP server runs on the new agent loop ([#2830](https://github.com/pipeshub-ai/pipeshub-ai/pull/2830)); Docling processing split into stateless services with adaptive parsing ([#2950](https://github.com/pipeshub-ai/pipeshub-ai/pull/2950), [#2980](https://github.com/pipeshub-ai/pipeshub-ai/pull/2980)).

### Bug fixes
- Vector cleanup no longer lost on record delete when the broker publish fails ([#3013](https://github.com/pipeshub-ai/pipeshub-ai/pull/3013)); Drive/Gmail record streaming covers all permissioned users ([#2965](https://github.com/pipeshub-ai/pipeshub-ai/pull/2965)); Gmail shared-mailbox links point at the right account ([#3011](https://github.com/pipeshub-ai/pipeshub-ai/pull/3011)).
- Notion reindexing and API resilience, MCP tool-argument schema loss, streamed-table flicker, and a long tail of parsing and UI fixes.

### Security fixes
- `x-is-admin` header injection closed; admin status derives from the JWT role ([#2985](https://github.com/pipeshub-ai/pipeshub-ai/pull/2985)).
- Prompt-injection guard on sub-agent execution ([#2987](https://github.com/pipeshub-ai/pipeshub-ai/pull/2987)).

### Performance & reliability
- Query service throughput phase two: cached accessible-record IDs, batched graph/storage lookups, optional direct provider transports; p50 turn latency 34.4 s → 27.9 s, Node gateway p50 2,738 ms → 573 ms ([#2963](https://github.com/pipeshub-ai/pipeshub-ai/pull/2963)).

---

## 0.6.0 — 2026-08-10

**The new agent loop ships stable, and the query service gets ~1.8× faster** · Stable · [`v0.6.0`](https://github.com/pipeshub-ai/pipeshub-ai/releases/tag/v0.6.0) · [Full changelog](changelog/0.6.0.md)

Finalizes [0.6.0-beta](#060-beta--2026-08-01) with ~50 additional hardening PRs (~195 total since 0.5.0). The rewritten agent runtime becomes the sole execution mode, and a query-service performance overhaul roughly doubles chat throughput.

### Breaking changes & upgrade notes
- Knowledge-base record groups migrate to connectors on upgrade ([#2650](https://github.com/pipeshub-ai/pipeshub-ai/pull/2650)).
- Parsing and extraction run as separate flag-gated services ([#2541](https://github.com/pipeshub-ai/pipeshub-ai/pull/2541), [#2734](https://github.com/pipeshub-ai/pipeshub-ai/pull/2734)).
- `GRAPH_DB_TYPE` removed; Helm chart defaults the message broker to Redis with Kafka/ZooKeeper conditional ([#2887](https://github.com/pipeshub-ai/pipeshub-ai/pull/2887)).
- Atlassian site URL removed from connector configuration ([#2693](https://github.com/pipeshub-ai/pipeshub-ai/pull/2693)); Docker image RAM limit raised ([#2853](https://github.com/pipeshub-ai/pipeshub-ai/pull/2853)).

### New features
- The new agent loop is now the only agent execution mode ([#2702](https://github.com/pipeshub-ai/pipeshub-ai/pull/2702), [#2879](https://github.com/pipeshub-ai/pipeshub-ai/pull/2879)), with tuned prompts, the Slack bot migrated onto it, and its navigate/lookup tools exposed over HTTP for MCP ([#2937](https://github.com/pipeshub-ai/pipeshub-ai/pull/2937)). Reasoning-effort support runs through agents, indexing, and the OpenAPI spec.
- Omnigent integration for the PipesHub MCP server under `integrations/omnigent/` ([#2902](https://github.com/pipeshub-ai/pipeshub-ai/pull/2902)); MCP server updated to v2.2.0.
- DOCX and CSV chat attachments ([#2894](https://github.com/pipeshub-ai/pipeshub-ai/pull/2894)); bulk user invites from CSV/Excel now include a pre-send review step ([#2912](https://github.com/pipeshub-ai/pipeshub-ai/pull/2912)).

### Bug fixes
- Redis Streams producer no longer gets permanently poisoned after a `disconnect()` — the client is recreated on reconnect ([#2867](https://github.com/pipeshub-ai/pipeshub-ai/pull/2867)).
- OpenAI Responses API compatibility: correct token-limit truncation detection and normalization of structured responses ([#2876](https://github.com/pipeshub-ai/pipeshub-ai/pull/2876), [#2917](https://github.com/pipeshub-ai/pipeshub-ai/pull/2917)).
- GitLab connector fixes, AQL `coalesce` → `not_null`, chat markdown with `$` signs, citation popover, artifact creation, and a long tail of UI and indexing fixes.

### Performance & reliability
- Query-service performance overhaul: ~1.8× throughput, p50 turn latency halved (36 s → 17.8 s), SSE traffic down 28× ([#2872](https://github.com/pipeshub-ai/pipeshub-ai/pull/2872)).

---

## 0.6.0-beta — 2026-08-01

**New agent loop, standalone parsing & extraction services, OpenSearch arrives** · Beta · [`v0.6.0-beta`](https://github.com/pipeshub-ai/pipeshub-ai/releases/tag/v0.6.0-beta) · [Full changelog](changelog/0.6.0-beta.md) · *Finalized as [0.6.0](#060--2026-08-10)*

Roughly 140 PRs reworking two core engines: the agent runtime gets its new loop implementation, and document parsing/data extraction split out of indexing into their own services.

### New features
- New agent loop implementation ([#2702](https://github.com/pipeshub-ai/pipeshub-ai/pull/2702)).
- Standalone parsing and extraction services behind a deployment flag ([#2541](https://github.com/pipeshub-ai/pipeshub-ai/pull/2541)), with health checks, concurrency hardening, and base64-free PDF transport to Docling.
- OpenSearch as a supported search backend ([#2547](https://github.com/pipeshub-ai/pipeshub-ai/pull/2547)); web connectors rebuilt on crawl4ai ([#2641](https://github.com/pipeshub-ai/pipeshub-ai/pull/2641)).
- Bulk user invites via CSV/Excel upload ([#2715](https://github.com/pipeshub-ai/pipeshub-ai/pull/2715)); Slack personal connector ([#2801](https://github.com/pipeshub-ai/pipeshub-ai/pull/2801)); Box shared-files sync; Google Drive shared-drive and folder filters.
- Jira DC and Confluence DC agent toolsets ([#2661](https://github.com/pipeshub-ai/pipeshub-ai/pull/2661), [#2667](https://github.com/pipeshub-ai/pipeshub-ai/pull/2667)).

### Improvements
- Docling is the default PDF parser with OCR fallback ([#2724](https://github.com/pipeshub-ai/pipeshub-ai/pull/2724), [#2672](https://github.com/pipeshub-ai/pipeshub-ai/pull/2672)); OCR page caps, per-call VLM-OCR instances, memory/latency optimizations, and batched table-indexing LLM calls.
- Retrieval context enriched with related records from graph edges (parent/child/attachment metadata) ([#2596](https://github.com/pipeshub-ai/pipeshub-ai/pull/2596)).

### Bug fixes
- Indexing failures propagate to MD5 duplicates, and PPT/PPTX previews render reliably with CJK fonts.

### Performance & reliability
- MongoDB deployment stability, message-broker retry support, EMFILE file-descriptor limits, and Outlook long-lived-connection transport.

---

## 0.5.0 — 2026-07-01

**Jira & Confluence go Data Center, agents get real tools, model providers open up** · Stable · [`v0.5.0`](https://github.com/pipeshub-ai/pipeshub-ai/releases/tag/v0.5.0) · [Full changelog](changelog/0.5.0.md)

A large stable release: 230+ PRs since 0.4.5. Enterprise self-hosted reach, agents that act rather than just answer, and an open model layer.

### New features
- Full Jira and Confluence **Data Center** support — roles, groups, permissions, comments, attachments, audit logs, retries ([#2435](https://github.com/pipeshub-ai/pipeshub-ai/pull/2435), [#2528](https://github.com/pipeshub-ai/pipeshub-ai/pull/2528)).
- Agent action tools: Salesforce (e.g. pricebook updates), Google Drive files, upload/fetch storage, and an ask-user-question tool for mid-run clarification ([#2223](https://github.com/pipeshub-ai/pipeshub-ai/pull/2223), [#2210](https://github.com/pipeshub-ai/pipeshub-ai/pull/2210), [#2299](https://github.com/pipeshub-ai/pipeshub-ai/pull/2299), [#2238](https://github.com/pipeshub-ai/pipeshub-ai/pull/2238)).
- First-class OpenRouter, LiteLLM proxy, and LM Studio providers ([#2621](https://github.com/pipeshub-ai/pipeshub-ai/pull/2621), [#2628](https://github.com/pipeshub-ai/pipeshub-ai/pull/2628)); per-function model roles; a dedicated local embedding service ([#2466](https://github.com/pipeshub-ai/pipeshub-ai/pull/2466)).
- New parsers: MarkItDown, pdfplumber, selectolax; code-file indexing from knowledge bases; an in-app notification service over Kafka → Node.js → WebSockets ([#2431](https://github.com/pipeshub-ai/pipeshub-ai/pull/2431)).
- One-command installation script for self-hosting ([#2590](https://github.com/pipeshub-ai/pipeshub-ai/pull/2590)); Linear API-token auth.

### Improvements
- Confluence content pipeline rebuilt on ADF → blocks (comments included) instead of raw HTML pass-through ([#2497](https://github.com/pipeshub-ai/pipeshub-ai/pull/2497)).
- GitLab connector matured: incremental sync, repo-tree pagination, batch code-file fetching, and a major sync speedup ([#2438](https://github.com/pipeshub-ai/pipeshub-ai/pull/2438), [#2443](https://github.com/pipeshub-ai/pipeshub-ai/pull/2443)).

### Bug fixes
- OAuth errors now surface to the frontend.

### Performance & reliability
- Memory leaks across services ([#2408](https://github.com/pipeshub-ai/pipeshub-ai/pull/2408)); new ArangoDB indexes; Qdrant delete-points API for embedding deletion; Redis deadlock on unparseable messages; etcd watcher leak.

---

## 0.4.5 — 2026-05-20

**GitLab self-managed (EE) support and slimmer deployments** · Stable · [`v0.4.5`](https://github.com/pipeshub-ai/pipeshub-ai/releases/tag/v0.4.5) · [Full changelog](changelog/0.4.5.md)

A ~20-PR patch release.

### New features
- GitLab connector support for self-managed Enterprise Edition instances ([#2337](https://github.com/pipeshub-ai/pipeshub-ai/pull/2337)).
- Multiple authentication mechanisms per org side by side ([#2341](https://github.com/pipeshub-ai/pipeshub-ai/pull/2341)).

### Improvements
- Slimmer Docker image ([#2325](https://github.com/pipeshub-ai/pipeshub-ai/pull/2325)).

### Bug fixes
- SAML JIT provisioning, Arango cleanup on connector-instance deletion, and deep-agent conversation bleed.

### Performance & reliability
- Redis consumers drop unparsable messages instead of retrying them forever ([#2335](https://github.com/pipeshub-ai/pipeshub-ai/pull/2335)).

### Deprecations & removals
- Port 3001 exposed directly and the separate connector public URL removed ([#2326](https://github.com/pipeshub-ai/pipeshub-ai/pull/2326)).

---

## 0.4.4 — 2026-05-18

**Jira and Confluence Data Center connectors** · Stable · [`v0.4.4`](https://github.com/pipeshub-ai/pipeshub-ai/releases/tag/v0.4.4) · [Full changelog](changelog/0.4.4.md)

A quick ~20-PR patch bringing on-prem Atlassian into PipesHub search.

### New features
- Confluence Data Center connector ([#2302](https://github.com/pipeshub-ai/pipeshub-ai/pull/2302)) and Jira Data Center connector ([#2303](https://github.com/pipeshub-ai/pipeshub-ai/pull/2303)).

### Improvements
- Docker image optimized for size and build time ([#2304](https://github.com/pipeshub-ai/pipeshub-ai/pull/2304)).

### Bug fixes
- PPTX format detection, Mermaid rendering, chat image overflow, forgot-password error display, and connector-filter pruning.

---

## 0.4.3 — 2026-05-16

**Production-ready Kubernetes deploys, chat attachments, and Vertex AI** · Stable · [`v0.4.3`](https://github.com/pipeshub-ai/pipeshub-ai/releases/tag/v0.4.3) · [Full changelog](changelog/0.4.3.md)

First patch series on 0.4.x, ~90 PRs.

### New features
- Production-grade Helm chart: StatefulSets, horizontal pod autoscaling, Kind-based dev flow ([#2179](https://github.com/pipeshub-ai/pipeshub-ai/pull/2179)).
- Chat attachments (PDF/JPG/PNG) from the UI and Slack ([#2190](https://github.com/pipeshub-ai/pipeshub-ai/pull/2190)); Google Vertex AI provider ([#2279](https://github.com/pipeshub-ai/pipeshub-ai/pull/2279)); Exa web-search engine ([#2241](https://github.com/pipeshub-ai/pipeshub-ai/pull/2241)).
- PipesHub CLI for environment setup and configuration ([#1772](https://github.com/pipeshub-ai/pipeshub-ai/pull/1772)); SharePoint toolset.

### Improvements
- Search and conversation APIs made SDK-ready with an OpenAPI spec cleaned up to match reality ([#2267](https://github.com/pipeshub-ai/pipeshub-ai/pull/2267)).

### Bug fixes
- Deletion guards for models/connectors that agents depend on; proactive token refresh; knowledge-hub memory-exceed fix; broad connector, citation, and UI fixes.

### Security fixes
- Secrets masked in configuration API responses ([#2293](https://github.com/pipeshub-ai/pipeshub-ai/pull/2293)).

---

## 0.4.0 — 2026-05-05

**Next.js frontend replaces the React UI; GitLab, Salesforce, and Zoom connectors land** · Stable · [`v0.4.0`](https://github.com/pipeshub-ai/pipeshub-ai/releases/tag/v0.4.0) · [Full changelog](changelog/0.4.0.md)

A very large release — 380+ PRs since 0.3.0.

### Breaking changes & upgrade notes
- Legacy React frontend removed — Next.js is the only UI ([#2169](https://github.com/pipeshub-ai/pipeshub-ai/pull/2169)).
- Python services moved to Python 3.12 ([#1755](https://github.com/pipeshub-ai/pipeshub-ai/pull/1755)); single backend URL; SMTP step removed from onboarding; backend switched to the new custom MCP server ([#2185](https://github.com/pipeshub-ai/pipeshub-ai/pull/2185)); dev compose defaults to Neo4j.

### New features
- Coding sandbox with artifacts and an image-generation model type ([#2031](https://github.com/pipeshub-ai/pipeshub-ai/pull/2031)); speech-to-text and text-to-speech model types; web search for the assistant ([#1903](https://github.com/pipeshub-ai/pipeshub-ai/pull/1903)); deep-agent critic + reflector loop ([#1739](https://github.com/pipeshub-ai/pipeshub-ai/pull/1739)).
- Connectors: GitLab v1 ([#1857](https://github.com/pipeshub-ai/pipeshub-ai/pull/1857)), Salesforce connector + toolset ([#1787](https://github.com/pipeshub-ai/pipeshub-ai/pull/1787), [#1862](https://github.com/pipeshub-ai/pipeshub-ai/pull/1862)), Zoom connector + toolset, personal Outlook ([#1756](https://github.com/pipeshub-ai/pipeshub-ai/pull/1756)).
- First-class toolset pages plus Redshift, OneDrive, and Lumos toolsets; developer-settings page for OAuth 2.0 apps ([#1913](https://github.com/pipeshub-ai/pipeshub-ai/pull/1913)).
- Indexing reconciliation and SQL connectors ([#1568](https://github.com/pipeshub-ai/pipeshub-ai/pull/1568)); MiniMax provider; agent service accounts.
- Deployment: Redis as an optional Kafka replacement ([#1823](https://github.com/pipeshub-ai/pipeshub-ai/pull/1823)), Windows support, hot-reloading dev composes, log rotation, S3-compatible internal blob storage.

### Improvements
- The React SPA was rewritten as a Next.js application ([#1882](https://github.com/pipeshub-ai/pipeshub-ai/pull/1882)).
- Word-by-word answer streaming replaces large chunks ([#2141](https://github.com/pipeshub-ai/pipeshub-ai/pull/2141)); config reads no longer served from cache.

### Bug fixes
- Hundreds of UI, citation, and connector fixes.

### Security fixes
- Reset-password hardened against account enumeration ([#2041](https://github.com/pipeshub-ai/pipeshub-ai/pull/2041)); blocked-user cooling period.

### Performance & reliability
- Indexing throughput improved in two rounds; ArangoDB deadlock retries; frontend OOM prevention.

---

## 0.4.0-beta.2 — 2026-05-02

**Next.js frontend previews; GitLab, Salesforce, and Zoom connectors arrive** · Beta · [`v0.4.0-beta.2`](https://github.com/pipeshub-ai/pipeshub-ai/releases/tag/v0.4.0-beta.2) · [Full changelog](changelog/0.4.0-beta.2.md) · *Finalized as [0.4.0](#040--2026-05-05)*

The pre-release cut of the 0.4.0 cycle (350+ PRs). Previews the Next.js frontend alongside the legacy UI (removed in stable) and carries the same connector, sandbox, web-search, and deployment additions finalized in 0.4.0 above.

---

## 0.3.0 — 2026-03-20

**Agents get toolsets and MCP, Slack becomes a real bot platform, Neo4j joins as a graph option** · Stable · [`v0.3.0`](https://github.com/pipeshub-ai/pipeshub-ai/releases/tag/v0.3.0) · [Full changelog](changelog/0.3.0.md)

150+ PRs; squarely an AI-platform release.

### Breaking changes & upgrade notes
- Deprecated endpoints and the signed-URL download route removed ([#1470](https://github.com/pipeshub-ai/pipeshub-ai/pull/1470)); `connector_disabled`/`paused` indexing statuses removed; manual-sync connectors no longer sync on startup.

### New features
- Agent toolsets — Jira, ClickUp, MariaDB, Microsoft Teams, Outlook, GitHub — and a deep-agent mode ([#1506](https://github.com/pipeshub-ai/pipeshub-ai/pull/1506), [#1642](https://github.com/pipeshub-ai/pipeshub-ai/pull/1642)).
- MCP server bundled with the main service ([#1611](https://github.com/pipeshub-ai/pipeshub-ai/pull/1611)) on a matured OAuth2 stack (RFC 9728 resource metadata, developer settings, Cursor support).
- Neo4j as an alternative graph database alongside ArangoDB, including optional Helm support ([#1427](https://github.com/pipeshub-ai/pipeshub-ai/pull/1427)).
- Seven new datasources: RSS, ClickHouse, Lattice, Databricks, Lumos, ClickUp, personal GitHub.
- JIT SAML SSO ([#1502](https://github.com/pipeshub-ai/pipeshub-ai/pull/1502)); AWS Bedrock IAM-role credentials from EC2; OpenCV + PyMuPDF parser.

### Improvements
- Slack bot: streamed answers via the chat stream API, multiple bots per deployment, multi-user threads with @mention resolution ([#1526](https://github.com/pipeshub-ai/pipeshub-ai/pull/1526), [#1538](https://github.com/pipeshub-ai/pipeshub-ai/pull/1538), [#1593](https://github.com/pipeshub-ai/pipeshub-ai/pull/1593)).
- Web connector reliability overhaul: generator-based crawling, retries, domain scoping, better HTML cleaning.

### Bug fixes
- Async connector-instance deletion; SharePoint Graph API pagination.

### Security fixes
- Cross-connector record leakage from identical `virtualId`s ([#1699](https://github.com/pipeshub-ai/pipeshub-ai/pull/1699)).

### Performance & reliability
- Knowledge Hub search/filter latency.

---

## 0.2.0 — 2026-02-11

**The connector fleet goes wide: 15+ new sources, multi-instance connectors, and a built-in OAuth2 provider** · Stable · [`v0.2.0`](https://github.com/pipeshub-ai/pipeshub-ai/releases/tag/v0.2.0) · [Full changelog](changelog/0.2.0.md)

260+ PRs turning the connector layer into a real platform.

### Breaking changes & upgrade notes
- KB → connector migration runs on upgrade; "Public connector URL" setting removed; individual account creation removed; new env vars for rate limiting and token lifetimes.

### New features
- 15+ connectors/datasources: Jira, Box, S3, MinIO, GCS, Azure Blob, Azure Files, Nextcloud, Notion, Linear, Zammad, Zoom, dedicated Google Drive personal/enterprise, plus Monday, Snowflake, and Salesforce clients.
- Multi-instance connectors with per-instance credentials and sync filters ([#1151](https://github.com/pipeshub-ai/pipeshub-ai/pull/1151)).
- PipesHub as an OAuth2.0 provider with JIT account provisioning ([#1321](https://github.com/pipeshub-ai/pipeshub-ai/pull/1321), [#1347](https://github.com/pipeshub-ai/pipeshub-ai/pull/1347)).
- Knowledge Hub API unifying browse and search ([#1232](https://github.com/pipeshub-ai/pipeshub-ai/pull/1232)); VLM-based OCR; LLM header detection for spreadsheets; Helm chart; Kafka SASL; Redis TLS.

### Improvements
- Knowledge bases re-architected as connectors (renamed "Collections") with automated migration ([#1371](https://github.com/pipeshub-ai/pipeshub-ai/pull/1371)).
- New graph-database abstraction layer: `IGraphDBProvider`, fully async ArangoDB, Node.js API's direct Arango dependency removed ([#1145](https://github.com/pipeshub-ai/pipeshub-ai/pull/1145), [#1455](https://github.com/pipeshub-ai/pipeshub-ai/pull/1455)).
- Citations overhauled: filenames, grouping, and correct numbering across streaming and overflow cases.

### Security fixes
- Token invalidation on logout, captcha on auth flows, user-enumeration fix, and the MongoDB "Mongobleed" CVE-2025-14847 fix ([#1252](https://github.com/pipeshub-ai/pipeshub-ai/pull/1252)).

---

## 0.1.0 — 2025-12-23

**First stable release: security hardening and connector filters mature** · Stable · [`0.1.0`](https://github.com/pipeshub-ai/pipeshub-ai/releases/tag/0.1.0) · [Full changelog](changelog/0.1.0.md)

Finalizes the beta and alpha series; 23 PRs on top of the beta, focused on production readiness.

### New features
- Connector filters extended to Outlook and Confluence with manually triggered filtered syncs ([#1122](https://github.com/pipeshub-ai/pipeshub-ai/pull/1122), [#1132](https://github.com/pipeshub-ai/pipeshub-ai/pull/1132)).
- SharePoint page indexing ([#1129](https://github.com/pipeshub-ai/pipeshub-ai/pull/1129)); Google Slides/Docs/Sheets on the unified blocks pipeline ([#1130](https://github.com/pipeshub-ai/pipeshub-ai/pull/1130)); Trello datasource.

### Security fixes
- Configurable JWT expiry, stack traces stripped from API responses, stricter validation middleware ([#1153](https://github.com/pipeshub-ai/pipeshub-ai/pull/1153), [#1155](https://github.com/pipeshub-ai/pipeshub-ai/pull/1155), [#1157](https://github.com/pipeshub-ai/pipeshub-ai/pull/1157)).

---

## 0.1.0-beta — 2025-12-09

**Connector filters, five new data sources, and a security hardening sweep** · Beta · [`0.1.0-beta`](https://github.com/pipeshub-ai/pipeshub-ai/releases/tag/0.1.0-beta) · [Full changelog](changelog/0.1.0-beta.md) · *Finalized as [0.1.0](#010--2025-12-23)*

40 PRs pushing toward stable.

### New features
- Connector filters scoping what gets synced ([#1058](https://github.com/pipeshub-ai/pipeshub-ai/pull/1058)); Dropbox, NextCloud, Trello, Bitbucket, and Workday data sources; MD5-checksum file version control ([#1091](https://github.com/pipeshub-ai/pipeshub-ai/pull/1091)); team management UI; Opik LLM observability.

### Bug fixes
- HTTP connections no longer die after ~a day of uptime ([#1099](https://github.com/pipeshub-ai/pipeshub-ai/pull/1099)).

### Security fixes
- A sustained dependency-security sweep.

---

## 0.1.2-alpha — 2025-12-02

**Confluence and SharePoint connectors land, Azure AI models, indexing pipeline overhaul** · Alpha · [`0.1.2-alpha`](https://github.com/pipeshub-ai/pipeshub-ai/releases/tag/0.1.2-alpha) · [Full changelog](changelog/0.1.2-alpha.md)

The largest point release of the alpha line (72 PRs).

### New features
- Confluence ([#1017](https://github.com/pipeshub-ai/pipeshub-ai/pull/1017)) and SharePoint ([#1018](https://github.com/pipeshub-ai/pipeshub-ai/pull/1018)) connectors; Azure-hosted OpenAI/Claude/Grok/DeepSeek models ([#1048](https://github.com/pipeshub-ai/pipeshub-ai/pull/1048)); OpenAI-compatible embedding endpoints; platform settings page.

### Improvements
- Indexing pipeline overhauled: reordered stages, batched embedding writes, faster Qdrant operations, more formats on the blocks schema ([#975](https://github.com/pipeshub-ai/pipeshub-ai/pull/975), [#996](https://github.com/pipeshub-ai/pipeshub-ai/pull/996)).

---

## 0.1.1-alpha — 2025-11-05

**BookStack and ServiceNow connectors arrive, SAML gets JIT provisioning** · Alpha · [`v0.1.1-alpha`](https://github.com/pipeshub-ai/pipeshub-ai/releases/tag/v0.1.1-alpha) · [Full changelog](changelog/0.1.1-alpha.md)

27 PRs one week after the founding release.

### New features
- BookStack ([#887](https://github.com/pipeshub-ai/pipeshub-ai/pull/887)) and ServiceNow Knowledge Base ([#894](https://github.com/pipeshub-ai/pipeshub-ai/pull/894)) connectors; SAML just-in-time user provisioning ([#959](https://github.com/pipeshub-ai/pipeshub-ai/pull/959)); modality-aware LLM health checks.

---

## 0.1.0-alpha — 2025-10-28

**The founding release: enterprise search platform, RAG pipeline, and a fleet of connectors from zero** · Alpha · [`v0.1.0-alpha`](https://github.com/pipeshub-ai/pipeshub-ai/releases/tag/v0.1.0-alpha) · [Full changelog](changelog/0.1.0-alpha.md)

PipesHub's first public release — nearly 700 PRs standing up the entire platform: a Node.js Express API (auth, users, knowledge bases), Python FastAPI microservices (connectors, indexing, query/RAG), a React frontend, and a stateful backbone of ArangoDB, Qdrant, MongoDB, Redis, Kafka, and etcd, shipped as self-hostable Docker Compose under Apache 2.0.

Highlights: a full RAG pipeline with token-level streaming and normalized citations; 10+ LLM and embedding providers (bring-your-own-model); 25+ connectors and datasources with an OpenAPI-driven client generator and connector registry; a unified blocks parsing schema with Docling for complex PDFs; the first agent tools and no-code agent builder; SAML SSO; and per-org knowledge bases with in-app viewers and citation highlighting.

---

*Maintained with the `release-changelog` skill (`.claude/skills/release-changelog/SKILL.md`). Detailed per-release changelogs live in [`changelog/`](changelog/).*
