# Integration Tests

Full lifecycle integration tests for all supported Pipeshub storage connectors (S3, GCS, Azure Blob, Azure Files). Tests run against either:

- **Remote:** shared test environment (`https://test.pipeshub.com`) and remote Neo4j Aura — no local services required.
- **Local:** your local backend (e.g. `localhost:3000`) and local or remote Neo4j — for development and debugging.

---

## Table of contents

- [Integration Tests](#integration-tests)
  - [Table of contents](#table-of-contents)
  - [Prerequisites](#prerequisites)
  - [Quick start (remote)](#quick-start-remote)
  - [Environment variables reference](#environment-variables-reference)
    - [Where to put them](#where-to-put-them)
    - [Core (required for all runs)](#core-required-for-all-runs)
    - [Authentication (Pipeshub API)](#authentication-pipeshub-api)
    - [Neo4j (graph validation)](#neo4j-graph-validation)
    - [Storage credentials (per connector)](#storage-credentials-per-connector)
    - [Sample data (optional)](#sample-data-optional)
  - [Setup: step-by-step](#setup-step-by-step)
    - [1. Clone and enter the repo](#1-clone-and-enter-the-repo)
    - [2. Create virtualenv and install deps](#2-create-virtualenv-and-install-deps)
    - [3. Create env files](#3-create-env-files)
    - [4. Run tests](#4-run-tests)
  - [Running tests](#running-tests)
  - [Test lifecycle](#test-lifecycle)
  - [Pattern-match storage](#pattern-match-storage)
  - [Local runs](#local-runs)
  - [Sample data](#sample-data)
  - [Key files](#key-files)
  - [Troubleshooting](#troubleshooting)

---

## Prerequisites

- **Python 3.12+**
- **Git** (for cloning the sample data repo)
- **Network access** to:
  - Pipeshub (test.pipeshub.com or your local backend)
  - Neo4j (Aura or local)
  - Storage APIs (AWS, GCP, Azure) for the connectors you want to test

---

## Quick start (remote)

Run against `https://test.pipeshub.com` and remote Neo4j Aura:

```bash
cd integration-tests
uv sync --locked            # .venv from uv.lock, every file hash-checked; fails if uv.lock is stale
source .venv/bin/activate   # Windows: .venv\Scripts\activate
```

1. Set **`.env`** to choose the environment: `PIPESHUB_TEST_ENV=prod` (or `local` for local backend).
2. Create **`.env.prod`** from `.env.prod.example` and fill in: `PIPESHUB_BASE_URL=https://test.pipeshub.com`, `CLIENT_ID`, `CLIENT_SECRET`, `TEST_NEO4J_*`, and storage credentials for the connectors you run (see [Environment variables reference](#environment-variables-reference)).

Then:

```bash
pytest -m integration -v
```

---

## Environment variables reference

### Where to put them

**`.env`** holds only the environment selector (no secrets):

- `PIPESHUB_TEST_ENV=local` → load **`.env.local`** (all credentials for local backend)
- `PIPESHUB_TEST_ENV=prod`  → load **`.env.prod`** (all credentials for test.pipeshub.com)

| File              | When used  | Purpose |
|-------------------|------------|---------|
| `.env`            | Always first | Only `PIPESHUB_TEST_ENV=local` or `prod`. |
| `.env.local`      | When `PIPESHUB_TEST_ENV=local` | Base URL, auth, graph DB vars, storage creds for local runs. |
| `.env.prod`       | When `PIPESHUB_TEST_ENV=prod`  | Base URL, auth, graph DB vars, storage creds for remote (test.pipeshub.com). |

Do not commit `.env.local` or `.env.prod` — they contain secrets. Use `.env.local.example` and `.env.prod.example` as templates.

---

### Core (required for all runs)

| Variable              | Required | Purpose |
|-----------------------|----------|---------|
| `PIPESHUB_BASE_URL`   | Yes      | Pipeshub API base URL. Remote: `https://test.pipeshub.com`. Local: e.g. `http://localhost:3000`. No trailing slash. |
| `TEST_GRAPH_DB_TYPE`  | No       | Graph database type: `neo4j` (default) or `arango`. Determines which graph database the tests will validate against. |

---

### Authentication (Pipeshub API)

| Variable                      | Required when        | Purpose |
|------------------------------|----------------------|---------|
| `CLIENT_ID`                   | Prod (remote)        | OAuth2 client ID for client_credentials grant. |
| `CLIENT_SECRET`               | Prod (remote)        | OAuth2 client secret. |
| `PIPESHUB_TEST_USER_EMAIL`    | Local (when not using pre-set client creds) | Org admin email. The suite signs in as this user, and creates an OAuth app bound to a new service account for the client_credentials tests. |
| `PIPESHUB_TEST_USER_PASSWORD` | Local (when not using pre-set client creds) | Org admin password. |

- **Prod (remote):** Use **CLIENT_ID** and **CLIENT_SECRET** from the test org’s OAuth app. The client gets an access token via `POST /api/v1/oauth2/token`.
- **Local:** Use **PIPESHUB_TEST_USER_EMAIL** and **PIPESHUB_TEST_USER_PASSWORD** (org admin). `PipeshubClient` signs in as that user with its login session. The suite also creates a service account and an OAuth app bound to it, and sets CLIENT_ID/CLIENT_SECRET for the tests that exercise client_credentials: an app with that grant must act as a service account, and a service account is never an admin. Alternatively, set CLIENT_ID and CLIENT_SECRET in `.env.local` and leave email/password empty.

---

### Graph Database (graph validation)

Choose one of Neo4j or ArangoDB via `TEST_GRAPH_DB_TYPE` (defaults to `neo4j`).

#### Neo4j

| Variable               | Required | Purpose |
|------------------------|----------|---------|
| `TEST_NEO4J_URI`       | Yes      | Neo4j URI (e.g. `neo4j+s://xxxx.databases.neo4j.io` for Aura, or `bolt://localhost:7687` for local). |
| `TEST_NEO4J_USERNAME`  | Yes      | Neo4j user. |
| `TEST_NEO4J_PASSWORD`  | Yes      | Neo4j password. |
| `TEST_NEO4J_DATABASE`  | No       | Database name (default: `neo4j`). |

Use `TEST_NEO4J_*` in both `.env.local` and `.env.prod`; the Neo4j driver fixture reads these directly.

#### ArangoDB

| Variable                | Required | Purpose |
|-------------------------|----------|---------|
| `TEST_ARANGO_URL`       | Yes      | ArangoDB HTTP URL (e.g. `http://localhost:8529` for local, or cloud URL). |
| `TEST_ARANGO_USERNAME`  | No       | ArangoDB user (default: `root`). |
| `TEST_ARANGO_PASSWORD`  | Yes      | ArangoDB password. |
| `TEST_ARANGO_DB_NAME`   | No       | Database name (default: `es`). |

Use `TEST_ARANGO_*` in both `.env.local` and `.env.prod`; the ArangoDB HTTP client reads these directly.

**Example configuration:**

```bash
# Use Neo4j (default)
TEST_GRAPH_DB_TYPE=neo4j
TEST_NEO4J_URI=neo4j+s://xxxx.databases.neo4j.io
TEST_NEO4J_USERNAME=neo4j
TEST_NEO4J_PASSWORD=your-password
```

```bash
# Use ArangoDB
TEST_GRAPH_DB_TYPE=arango
TEST_ARANGO_URL=http://localhost:8529
TEST_ARANGO_USERNAME=root
TEST_ARANGO_PASSWORD=your-password
TEST_ARANGO_DB_NAME=es
```

---

### Storage credentials (per connector)

Only needed for the connectors you actually run. If a credential is missing, that connector’s tests are skipped.

| Variable                         | Used by      | Purpose |
|----------------------------------|-------------|---------|
| `SCOPED_JWT_SECRET`              | `storage/`, `security/` | The deployment's scoped JWT secret. Storage routes accept only storage service tokens, so the suite mints its own. The integration compose files start the stack with `pipeshub-integration-scoped-jwt-secret-test-only` unless you set another value, and the nightly passes the same value to pytest. Without it the suite is skipped locally and fails on the nightly. |
| `JWT_SECRET`                     | `security/` | The deployment's session-signing secret, so the expired-session test can sign a token that has already expired. The integration compose files start the stack with `pipeshub-integration-jwt-secret-test-only` unless you set another value, and the nightly passes the same value to pytest. Like `SCOPED_JWT_SECRET`, the stack reads it only on its first boot. Without it that test is skipped locally and fails on the nightly. |
| `MAILPIT_URL`                    | `response-validation/auth/` | Mailpit's web API, where the emailed sign-in tests read the reset link and sign-in code. Default `http://localhost:8025`, which the integration compose publishes. |
| `PIPESHUB_CONNECTOR_URL`         | `security/` | The connector service, for the checks that an ended session is refused by the Python services too. Default: the host of `PIPESHUB_BASE_URL` on port 8088. Skipped when unreachable. |
| `S3_ACCESS_KEY`                  | S3          | AWS access key for test bucket. |
| `S3_SECRET_KEY`                  | S3          | AWS secret key. |
| `S3_REGION`                      | S3          | Optional; default `us-east-1`. |
| `GCS_SERVICE_ACCOUNT_JSON`       | GCS         | Full JSON key for a GCP service account (single line or multiline string). |
| `AZURE_BLOB_CONNECTION_STRING`   | Azure Blob  | Connection string of a real storage account, to run the suite against one. CI runs it against the simulator (`connectors/azure_blob_sim.env`). |
| `AZURE_FILES_CONNECTION_STRING`  | Azure Files | Connection string of a real storage account, to run the suite against one. CI runs it against the simulator (`connectors/azure_files_sim.env`). |

---

### Sample data (optional)

| Variable                             | Purpose |
|--------------------------------------|---------|
| `PIPESHUB_INTEGRATION_TEST_REPO_URL` | Override GitHub repo URL for sample data (default: `https://github.com/pipeshub-ai/integration-test.git`). |
| `PIPESHUB_INTEGRATION_TEST_CACHE_DIR` | Override directory for cloning the repo (default: repo root’s `.integration-test-cache`). |

---

## Setup: step-by-step

### 1. Clone and enter the repo

```bash
cd /path/to/pipeshub-ai
cd integration-tests
```

### 2. Create virtualenv and install deps

```bash
uv sync --locked            # .venv from uv.lock, every file hash-checked; fails if uv.lock is stale
source .venv/bin/activate   # Windows: .venv\Scripts\activate
```

uv comes from `backend/python/requirements/install.sh tools` (hash-pinned) or your own install.

### 3. Create env files

- **`.env`** — copy `.env.example` to `.env` and set **only**:
  - `PIPESHUB_TEST_ENV=prod` for test.pipeshub.com, or
  - `PIPESHUB_TEST_ENV=local` for local backend  
  (No secrets in `.env`.)

**Prod (test.pipeshub.com):**

- Copy `.env.prod.example` to `.env.prod` and set:
  - `PIPESHUB_BASE_URL=https://test.pipeshub.com`
  - `CLIENT_ID`, `CLIENT_SECRET` (required for prod)
  - `TEST_NEO4J_URI`, `TEST_NEO4J_USERNAME`, `TEST_NEO4J_PASSWORD` (and `TEST_NEO4J_DATABASE` if needed)
  - Storage credentials for each connector you run (see tables above).

**Local:**

- Copy `.env.local.example` to `.env.local` and set:
  - `PIPESHUB_BASE_URL=http://localhost:3000` (or your backend URL)
  - Either `CLIENT_ID` and `CLIENT_SECRET`, or `PIPESHUB_TEST_USER_EMAIL` and `PIPESHUB_TEST_USER_PASSWORD` (org admin).
  - `TEST_NEO4J_URI`, `TEST_NEO4J_USERNAME`, `TEST_NEO4J_PASSWORD` (and `TEST_NEO4J_DATABASE` if needed).
  - Same storage variables for the connectors you run.

Do not commit `.env.local` or `.env.prod`.

### 4. Run tests

```bash
pytest -m integration -v
```

Environment is chosen by `PIPESHUB_TEST_ENV` in `.env` (local or prod).

---

## Running tests

```bash
pytest -m integration -v
```

**By connector:**

```bash
pytest -m s3 -v
pytest -m gcs -v
pytest -m azure_blob -v
pytest -m azure_files -v
```

**MCP server surface** (`response-validation/mcp/`): connects an MCP client to `{PIPESHUB_BASE_URL}/mcp` with an OAuth token (authorization_code + PKCE, obtained with API calls) and compares the served instructions, tool descriptions, input schemas, annotations, and prompts with `response-validation/mcp/golden/mcp_surface_<version>.json`. `<version>` is the `@pipeshub-ai/mcp` pin in `backend/nodejs/apps/package.json`. After bumping that pin, review the served text and regenerate the golden:

```bash
pytest -m mcp -v                                     # compare with the golden
pytest response-validation/mcp --update-mcp-golden   # rewrite the golden from the live server
```

**MCP tools** (`response-validation/mcp/integration_test_mcp_tools.py`): calls every tool on `/mcp` with an authorization_code + PKCE token for the test user from the same OAuth app, and checks each answer against a document indexed for the run in a collection of its own and an agent with that collection as its knowledge. It needs the AI model credentials that indexing needs, and `pipeshub_chat` makes two model calls. It runs with `pytest -m mcp`.

**Storage backends** (`storage/`): drives upload, download, versioning, rollback and metadata through the running product, against each configured backend. These repoint the whole deployment's storage while they run, so they never join a plain `pytest` or `-m integration` session — ask for them by name:

```bash
pytest -m storage -v
```

**Other options:**

```bash
pytest -m integration -v -k "test_full_lifecycle"   # single test
pytest -m integration -v --tb=long                 # longer tracebacks
pytest -m "integration and not slow" -v             # exclude slow
```

**How CI splits this suite.** The nightly run does not run the whole suite in one
job: `.github/workflows/integration-tests.yml` divides the connector suites across
six shards (`CONN_SHARD_1` … `CONN_SHARD_6`), and a seventh `core` shard runs
everything those six do not name, plus the browser tests. An eighth `demo` shard
runs only the Acme Corp demo questions (`-m demo`) on a stack nothing else has
indexed into, because the demo's answers are prompted differently once a
workspace has data of its own; `core` leaves the `demo` marker out. A ninth
`ai_agents` shard runs `ai_agents/` (AI model settings, Agent Builder agents
calling tools, MCP, and the agent harness's skills, coding tool and artifacts)
against a real model. Every test there costs model calls, so that shard runs on
the nightly and on a full manual run, never on a pull request, and `core` leaves
its marker out. The model-settings part (`-m ai_models`) also runs weekly
against a local Ollama model in `integration-tests-ollama.yml`. Each shard
brings up its own stack and runs both graph databases, so a shard's wall clock is
roughly the sum of its two legs, and has to stay under the job's 300-minute timeout.

Adding a connector means adding its marker to one of the `CONN_SHARD_*` lines.
Put it on the shard with the most room that starts what the suite needs: the
comment above those lines says which suites must stay on which shard. Connector
tests are also marked `integration`, so a marker in none of them is not skipped —
it falls into `core`, which makes that shard longer and undoes the balance. A
`CONN_SHARD_N` with no matching `connectors-N` job in the matrix is the case that
does skip tests: `core` excludes them and no job selects them. After adding or
growing a suite:

```bash
python3 scripts/shard_balance.py --check
```

It lists each shard's measured minutes and fails when a connector is unassigned,
is in two shards, when a shard names something that is not a single connector's
marker, when a shard list and the job matrix disagree, when the `demo` job and
`core` would both run the demo (or neither would), or when one shard drifts
well past the others. The measurements
live in `scripts/shard_durations.json`; refresh them from a recent nightly's
`reports-neo4j-<shard>` and `reports-arango-<shard>` artifacts (`*-results.xml`) when they look stale. The same
check runs in CI through `python3 scripts/run_script_tests.py`.

Some suites are in no shard and run only when you pick their marker in *Run workflow*
(`HELD_OUT_CONNECTORS` in `scripts/shard_balance.py`, left out of `core` by name). Eight of them, `servicenow`,
`gitlab`, `zendesk`, `github`, `github_teams`, `linear`, `sharepoint` and `google_drive_individual`, test against a
live vendor account, and one that lapses fails every test of the suite with no change of ours. The nightly covers all
but the last against simulators instead (`servicenow_sim`, `gitlab_sim`, `zendesk_sim`, `linear_sim`,
`sharepoint_sim`, and `github_teams_sim` for both GitHub connectors); run the live ones by hand when you change how we
call the vendor. Only they notice what the vendor changes on its side: a retired endpoint, a renamed scope, a sign-in
rule.
A connector whose only suite is held out counts as uncovered in `scripts/connector_coverage.py`, today Google
Drive personal.

**Which shards a pull request runs.** A pull request runs only the shards its
changed files can affect. `scripts/pr_changes.py` decides, and the `changes`
job's summary lists each shard with the file that started it:

- A connector's own code (its folder under `backend/python/app/connectors/sources/`,
  `app/sources/client/` or `app/sources/external/`) runs the shards that hold that
  connector's markers, plus `core`, which starts every connector.
- A connector's tests (`connectors/<name>/`) run that connector's shard.
- Tests that only `core` runs (`security/`, `permissions/`, `cleanup/` and the
  other folders in `IT_CORE`) and the frontend run `core`.
- Unit tests, docs, other workflows and the helper unit tests (`unit/`) run no
  shard and need no approval. When `integration-tests/` changed, the helper unit
  tests run in the `it-fork` job instead.
- Anything else, such as the Node API or shared Python code, runs all seven.

The `it-all` label runs all seven anyway. A push, the schedule and a manual run
always run every shard. A new connector's marker goes in `CONNECTOR_SHARDS` in
`scripts/pr_changes.py` as well as in `CONN_SHARD_N`; `python3 -m unittest
discover -s scripts` fails until the two agree. A new connector code folder runs
every shard until it is added to `CONNECTOR_CODE_MARKERS`.

**Pull requests and secrets.** `integration-tests.yml` runs on `pull_request`.
For a branch in this repository, the shards it picks run with the connector and
model secrets once a maintainer approves the `integration-test-dev` environment. A pull
request from a fork never gets those secrets: it runs the `it-fork` job instead,
which runs only the helper unit tests (`pytest unit/`) on a GitHub-hosted runner.
To run the full suite on a fork's change, a maintainer reviews the pull request
and then dispatches the workflow on that exact commit:

```bash
gh workflow run integration-tests.yml -f commit_hash=<full 40-character SHA you reviewed> -f connectors=integration
```

That runs every shard. A suite that runs by hand only (see above) is in none of them, so it
needs its own dispatch on the same commit, with `-f connectors=<marker>`.

The environment approval still applies. `commit_hash` must be a full SHA, so the
run cannot pick up a commit pushed after the review. Review everything that runs,
not only the tests: `conftest.py`, `pyproject.toml`, `package.json` scripts,
Dockerfiles and compose files all execute with the secrets.

After each run, an **HTML** report is written to `integration-tests/reports/` with a graph-DB-tagged, timestamped filename, e.g. `INTEGRATION_TEST_REPORT_neo4j_2025-03-09_14-30-45.html`. Open it when debugging: verdict summary, pass/fail/skip counts, **parsed root cause** per failure, **cascade hints** when a later ordered test fails because shared state was never set (e.g. `KeyError: connector_id`), **full tracebacks**, optional captured stdout/stderr, and tables of all results by suite with durations. Keep multiple runs to compare over time.

---

## Test lifecycle

Each connector test class runs an **ordered 11-step lifecycle**:

| Step | Action | How |
|------|--------|-----|
| 1 | Create bucket/container/share | Storage SDK |
| 2 | Upload sample data from GitHub | Storage SDK |
| 3 | Create connector instance | Pipeshub API |
| 4 | Enable sync (init + test connection) | Pipeshub API |
| 5 | Full sync → graph validation | Neo4j: records, groups, edges, orphan check |
| 6 | Incremental sync → graph check | Neo4j: count ≥ previous |
| 7 | Rename file → graph validation | Storage SDK + sync + Neo4j |
| 8 | Move file → graph validation | Storage SDK + sync + Neo4j |
| 9 | Disable connector | Pipeshub API |
| 10 | Delete connector → graph clean | Pipeshub API + Neo4j: zero records/groups/edges |
| 11 | Cleanup bucket/container/share | Storage SDK |

---

## Pattern-match storage

Indexing files each record's processed content under
`<orgId>/PipesHub/records/<connectorId>/<groups>/<parents>/<name>/<docId>/record_<vrid>.json`
(plus `metadata_<vrid>.json`), so pattern-match search can grep it by place.
`pattern_match/` (marker `pattern_match`, runs in the core shard) checks that
MongoDB, blob storage and the graph agree on where that is:

| File | What it covers |
|------|----------------|
| `test_internal_storage_routes.py` | The storage service's `move-tree`, record listings and connector delete, called directly. Needs no model. |
| `test_kb_storage.py` | Knowledge-base content lands at the expected path, follows file and folder renames and moves, and leaves nothing behind when deleted. |
| `test_shared_content.py` | Identical files in two knowledge bases share one copy that stays readable through renames and deletes. |

`helper/storage_layout.py` does the looking. `assert_stored_at` and
`assert_nothing_under` check one record or folder; `assert_connector_consistent`
checks a whole connector (every indexed record filed where the graph puts it, no
orphan rows or files, no flat-layout leftovers, no segment over 255 bytes).
Content of a record in the trash is no orphan until the purge is overdue. The
connector scenario matrix ends its add, edit, rename, move, delete, full-sync
and filter scenarios with that check, so every connector with a matrix gets it; a
connector opts out with `STORAGE_LAYOUT_EXEMPT = "<reason>"`.

Two matrix scenarios move things at the source: `incr_move` moves an item into
another folder and `incr_rename_folder` renames the folder an item sits in. Each
checks that the record survives, its content is filed under the new folder, and
nothing is left at the old path. A connector runs them once its adapter
implements `move_item` and `rename_folder` and its test class sets
`TREE_MOVES = True`: today S3, MinIO, GCS, Azure Blob, Azure Files, SMB,
Nextcloud, BookStack, Confluence and Google Drive Workspace.

`expected_segment` in the helper is the folder-naming rule written out
independently of the app; `unit/test_storage_layout.py` compares the two.

The blob checks read local storage through `docker exec`; set
`PIPESHUB_APP_CONTAINER` when more than one stack runs on the machine.

---

## Items a sync removes

An item a sync no longer finds goes to the trash: its record keeps its node, edges, vectors and
stored content, hidden from everyone, until the purge removes it from every store.

- The graph provider's record lookups and counts leave the trash out. Pass `include_trashed=True`
  where nothing at all may be left, as after a connector or a collection is deleted.
- `helper/source_removal.py` has the checks: `assert_in_trash` and `assert_hidden` right after the
  sync (with `assert_reachable` before it), `group_removed` for a removed container, `wait_purged`
  for the purge.
- The purge takes minutes even on the integration stack, where the compose files shorten it to
  240 s. Wait for it once per suite, last (as `test_matrix_purge` does), never in each test and never
  before a test that restores the item. It needs `PIPESHUB_IT_TRASH_PURGE_TIMEOUT_SEC`, which CI
  sets; without it such a test is skipped.

---

## Local runs

To run against your **local backend** (e.g. `localhost:3000`):

1. **`.env`:** Set `PIPESHUB_TEST_ENV=local` so the suite loads `.env.local`.
2. **`.env.local`:** Fill from `.env.local.example` (see [Environment variables reference](#environment-variables-reference) and [Setup step 3](#3-create-env-files)).
3. **Backend:** Start the backend so it is reachable at `PIPESHUB_BASE_URL` from `.env.local`.
4. **Neo4j:** Set `TEST_NEO4J_*` in `.env.local` (local or remote instance).
5. **Auth:** Either set `CLIENT_ID` and `CLIENT_SECRET` in `.env.local`, or leave them empty and set `PIPESHUB_TEST_USER_EMAIL` and `PIPESHUB_TEST_USER_PASSWORD`; the suite signs in as that user.

Run: `pytest -m integration -v` (same command; `.env` with `PIPESHUB_TEST_ENV=local` selects local).

### The licence

The licence is always enforced: without one, a company-wide connector is limited to the person who created it. The
integration stacks (`docker-compose.integration.neo4j.yml` and `.arango.yml`) trust the key behind
[`helper/test_license.json`](helper/test_license.json), and the suite installs that licence at the start of a local run
that has `PIPESHUB_TEST_USER_EMAIL` and `PIPESHUB_TEST_USER_PASSWORD`. A run with only `CLIENT_ID` and `CLIENT_SECRET` uses
the licence its stack already has. The test licence turns on permission sync only, not SAML sign-in or live updates.

To use it in a stack built from source (`docker-compose.build.neo4j.yml`, or the API run on its own), set the same public
key in that stack's environment, start it again (with Compose, `docker compose ... up -d`; `restart` keeps the old
environment), and paste the file's contents on **Workspace > License**:

```bash
PIPESHUB_LICENSE_PUBLIC_KEY=MCowBQYDK2VwAyEA0ZrEl5svKHzCtKDRh2JQBkOCI4kphPYVe0w+M+RYu5U=
```

Release images ignore this variable: they accept only keys from PipesHub.

---

## Sample data

Tests clone the [pipeshub-ai/integration-test](https://github.com/pipeshub-ai/integration-test) repo and use files under `sample-data/entities/files/`. Clone is done on demand. Override URL or cache dir with:

- `PIPESHUB_INTEGRATION_TEST_REPO_URL`
- `PIPESHUB_INTEGRATION_TEST_CACHE_DIR`

---

## Key files

| File | Purpose |
|------|---------|
| `.env.example` | Template for `.env` (only `PIPESHUB_TEST_ENV=local` or `prod`). |
| `.env.local.example` | Template for `.env.local` (all vars for local). |
| `.env.prod.example`  | Template for `.env.prod` (all vars for prod). |
| `conftest.py`        | Loads `.env` then `.env.local` or `.env.prod`, exports Neo4j env, local OAuth fixture. |
| `helper/local_auth.py` | Gets OAuth client creds from local backend (initAuth → authenticate → create app). `obtain_user_session_token` also handles the enterprise `auth/token/switch` step. |
| `helper/mcp_oauth.py` | Registers a full-access OAuth app and mints tokens (authorization_code + PKCE, client_credentials) with API calls only. |
| `helper/mcp_client.py` | Reads the `/mcp` surface (initialize, tools, prompts) with `fastmcp` as plain JSON, and calls a tool (`call_mcp_tool`). |
| `helper/mcp_pin.py` | Reads the `@pipeshub-ai/mcp` pin from `backend/nodejs/apps/package.json`. |
| `response-validation/mcp/` | MCP surface tests, the per-version golden files, and the tool tests. |
| `helper/pipeshub_client.py` | HTTP client for Pipeshub connector API (login session locally, client_credentials against a remote instance). |
| `helper/graph_provider.py` | `GraphProviderProtocol` — common graph test helper interface. |
| `helper/graph_provider_utils.py` | Shared polling helpers (`wait_until_graph_condition`, etc.). |
| `helper/shared_bucket.py` | Compares records with a shared bucket while other suites write to it: what stayed unchanged is checked, what another suite's run folder changed is not. |
| `helper/source_removal.py` | What an item removed by a sync looks like: in the trash, hidden, purged later. |
| `helper/neo4j_integration/test_neo4j_provider.py` | `TestNeo4jProvider` — extends backend `Neo4jProvider` with graph validation helpers. |
| `helper/arango/test_arango_provider.py` | `TestArangoHTTPProvider` — extends backend `ArangoHTTPProvider` with AQL helpers (uses `CollectionNames`). |
| `helper/connector_lifecycle.py` | Shared connector constructor/destructor (upload, sync wait, teardown). |
| `connectors/<provider>/*_storage_helper.py` | Per-provider storage SDK wrappers (S3, GCS, Azure Blob, Azure Files). |
| `connectors/<provider>/conftest.py` | Session storage fixture + module connector lifecycle for that provider. |
| `sample-data/sample_data.py` | Clones sample-data repo and returns path to files. |
| `conftest.py` (package root) | Env load, HTML report hooks, session fixtures: Pipeshub client, Neo4j, sample_data_root. |
| `connectors/*/` | Per-connector lifecycle test modules. |
| `validation/schemas/*.yaml` | The fields each graph entity may carry; a connector graph check rejects any other. A field added to a model in `app/models/entities.py` gets its entry here in the same change, or `unit/test_graph_entity_schemas.py` fails. |
| `helper/integration_report.py` | Builds the HTML report (root cause parsing, cascade hints, full tracebacks). |
| `reports/INTEGRATION_TEST_REPORT_<graph_db>_<timestamp>.html` | HTML report per run (only report artifact). |

---

## Troubleshooting

- **Missing env vars:** At session start, `conftest.py` emits a warning listing missing variables. Fix the listed vars in `.env`, `.env.local`, or `.env.prod`.
- **Skipped connector:** If a storage credential is missing (e.g. `GCS_SERVICE_ACCOUNT_JSON`), that connector’s tests are skipped. Add the credential to run them.
- **Neo4j skip:** If `TEST_NEO4J_URI` / `TEST_NEO4J_USERNAME` / `TEST_NEO4J_PASSWORD` are not set, connector tests that need Neo4j are skipped.
- **Local auth failure:** For local runs with email/password, ensure the user is an org admin and the backend is up at `PIPESHUB_BASE_URL`. Check `helper/local_auth.py` and backend logs.
- **Sample data clone failure:** Ensure `git` is on PATH and the repo URL is reachable. Override with `PIPESHUB_INTEGRATION_TEST_REPO_URL` or use a mirror.
