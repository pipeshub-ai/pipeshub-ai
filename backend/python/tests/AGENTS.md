# Python test suite — agent guide

The pytest suite for the Python services: unit tests under `unit/`, and real-service tests under `integration/` and the other folders. On every pull request `unit-test.yml` runs `unit/` in shards and, in other jobs, the offline part of `integration/`, `evals/`, `harness_replay/`, `cohesion/` and `contracts/`; real-service runs have their own workflows. Read this before you add a test that touches module state, logs or `sys.modules`, add a shared fixture or helper, or change `conftest.py`, `pytest.ini` or `.coveragerc`.

Repo-wide rules are in the root [AGENTS.md](../../../AGENTS.md). Setup, shards, order independence and CI time limits are in [README.md](./README.md); this file adds what it does not say. Graph real-store tests are covered in [graph_db/AGENTS.md](../app/services/graph_db/AGENTS.md) ("Tests").

## How it fits

```mermaid
flowchart LR
  Conf["tests/conftest.py<br/>env, sys_modules_guard plugin,<br/>mocks for absent packages, autouse resets"] --> Unit["unit/ (+ unit/conftest.py)"]
  Unit -->|"unit_shards.py, -n logical --dist loadfile --timeout=60"| Shards["unit-test.yml python-unit shards"]
  Shards --> Cov["python-coverage<br/>--fail-under=89.8"]
  Conf --> PR["unit-test.yml, other jobs<br/>offline integration/, evals/,<br/>harness_replay/, cohesion/, contracts/"]
  Conf --> Int["integration/, permissions/, perf/, evals/"]
  Int --> Real["backend-matrix.yml, pg-runtime.yml,<br/>permission-conformance.yml, perf-*.yml, nightlies<br/>a skip fails the job"]
```

- `conftest.py` runs before any test module is collected. It registers `tests.support.sys_modules_guard` and `tests.support.search_route_guard` as plugins, blanks settings a checkout's `.env` could leak in, installs `_MockFinder` for optional packages that are not installed, and resets process-wide state around each test with autouse fixtures (backpressure coordinator, retry budget, `log_once`, lane assignments; `skill_blobs` gives each test in-memory skill file storage and drops the shipped pack index, `bundled_files._index`, after it).
- `conftest.py` also clears, before each test, what the model transports learned about how each endpoint ends a reply (`REPLY_ENDS`, `harness_core/models/transports/reply_end.py`).
- The marker on a test decides which job runs it (see "Markers").

## Files

| Path | What it holds |
| --- | --- |
| `conftest.py` | Environment, the guard plugin, mocks for absent packages, autouse resets, `mock_graph_provider`, `mock_vector_db_service`, `mock_config_service`, the `stress` skip, an autouse pin of `SEARCH_CONTAINER_FILTER` to the record-scoped default (whatever the shell exported), and `container_filter_on`/`container_filter_off` (which search route a test means; an integration test whose store serves containers must request one: `support/search_route_guard.py` fails it otherwise; `cohesion/test_search_scope_switch_declared.py` is a fast source-reading hint) |
| `unit/conftest.py` | Unit-only autouse fixtures (no table-model download, config epoch, the AI mode of a mock config, a shared connector rate budget that always grants without dialing Redis, the type generation floor of a connector's catalog scope kept in memory: `support/type_gen_floor.py`) |
| `support/mock_config_ai_mode.py` | A mock configuration service reads as cloud to the AI-mode resolver; resets the AI mode's process state after each test |
| `support/ai_mode_world.py`, `support/fake_llama.py` | A configuration service with a settable AI mode, and a fake llama.cpp (per-slot prompt cache) behind `httpx.MockTransport` |
| `support/sys_modules_guard.py` | Fails a test or a module import that leaves `sys.modules` changed |
| `support/search_route_guard.py` | Fails an integration test that runs a search (in a fixture's setup, the body or a fixture's teardown) where the store serves containers, unless it requests `container_filter_on`/`container_filter_off` or sets the module constant in its body; it reads a test double without calling it, so call counts and side-effect lists are untouched (registered by `conftest.py`; tested by `unit/test_search_route_guard.py`) |
| `support/fresh_module.py` | `fresh_copy(module)`: a private copy of a module, in place of `importlib.reload` |
| `support/log_capture.py` | `assert_not_logged`, `assert_text_free`, `failure_line`, `logged_line`, `assert_not_logged_mock` |
| `support/graph_read_errors.py` | Graph errors whose text carries a host, a query and content, and their `SENTINELS` |
| `support/eventually.py` | `until(predicate)` and `done_without_waiting(coro)`: wait without a fixed sleep |
| `support/descriptors.py` | `open_under(folder)`: this process's open descriptors under one folder, for a no-leak check (the whole process's count moves with other tests' threads) |
| `support/page_ocr_model.py`, `support/page_ocr_fixtures.py` | A configured multimodal model whose answer per page a test chooses (`ai_config`, `fake_vlm`), and the PDFs with pages without a text layer that the page OCR tests and the cost job use |
| `support/knowledge_fetch.py` | The knowledge-graph fetch suites' shared setup: stored records, a stand-in context (Cloud or cpu), the fetch run end to end, and readers of what it showed |
| `support/trash_store.py` | A graph store that keeps trashed records, under the real entities processor, and `RestoredItemContract`: what a connector does with an item deleted and then restored at the source. A connector suite whose fake deletes for good cannot see an item left in the trash |
| `support/` (the rest) | Shared fakes and worlds: graph, vector, Redis, Kafka, config, LLM server, storage |
| `hang_dump.py` | Keeps the `faulthandler_timeout` stack dump armed through a failed test's teardown |
| `unit/core/test_org_context_guards.py`, `org_context_baseline.json` | Per-file ratchet over all of `app/`: direct org reads and bare `create_task` |
| `unit/schema/` | Schema parity and no-new-field checks across the graph backends |
| `unit/test_sys_modules_guard.py`, `unit/test_log_capture_support.py`, `unit/test_fresh_module.py`, `unit/test_descriptors_support.py`, `unit/test_trash_store_support.py`, `unit/test_knowledge_fetch_support.py`, `unit/test_page_ocr_model_support.py`, `unit/modules/parsers/test_page_ocr_fixtures.py` | Tests of the helpers above |
| `integration/` | Real services; each folder's tests skip when their service is missing |
| `worldgen/` | The synthetic world generator: one org's seeded world built through the write paths, with a manifest of oracle facts (`python -m tests.worldgen`, its `README.md`) |
| `permissions/`, `perf/`, `evals/` | Permission conformance (`permission-conformance.yml`), benchmarks (`perf-*.yml`), answer-quality evals (`evals/README.md`) |

## Rules

**Leave `sys.modules` as you found it.** The guard fails a test, at teardown, that drops, stubs or replaces with a second copy any importable module, and fails a file whose import does so. A `patch.dict(sys.modules)` that drops modules first imported inside it fails at its own `with` line. Use `monkeypatch.setitem`/`delitem` on `sys.modules`, or patch the attribute the code reads (`patch("pkg.mod.name")`). Pinned by `unit/test_sys_modules_guard.py`.

**Test an import-time choice with `fresh_copy`, not `importlib.reload`.** A reload rebinds the shared module's globals for every later test in the worker, and no `sys.modules` check can see it. `fresh_copy` runs the file into a module object nobody else holds (not for packages).

**Only absent packages are mocked at import.** `_ensure_module` in `conftest.py` mocks a name in `_OPTIONAL_PACKAGES` only when it does not import. A name added to `_MOCK_PACKAGE_NAMES` directly (as `docling_parse` is) is a mock even when installed, which replaces its real behaviour for the whole suite; stubbing a package in a test trips the guard.

**Check logs with `tests/support/log_capture.py`, not hand-rolled string checks.** `failure_line(records, event, error_class, level, *values, handler=...)` checks a `log_failure` line is the only one, at the right class and level, with no error text or `exc_info`; with `handler` it also checks the failure was logged once. `assert_text_free` and `assert_not_logged` search the message, fields and stack, ignore case, and fail when nothing was logged. `logged_line(records, level, *values)` returns the one line at `level` that holds every value. Use `assert_not_logged_mock` for a `Mock` logger, and `graph_read_errors.SENTINELS` as the values for a graph read failure. Rules: [docs/logging.md, "Failures"](../../../docs/logging.md#failures) and ["Personal data"](../../../docs/logging.md#personal-data).

**Reset process-wide state you add.** A new module-level singleton, memo or budget that one test can change needs a reset, as the autouse fixtures in `conftest.py` do for theirs, or later tests on the same worker inherit it.

**Undo a test's own patches with `monkeypatch.context()`, not `monkeypatch.undo()`.** Autouse fixtures, in `conftest.py` and in the test's own module, patch through the same `monkeypatch` the test gets, so `undo()` also drops their patches: after it, a scope back-fill reached the real membership token store with nothing registered and failed (`test_scope_rewrite_stores.py`, held-up writer).

**Never give an `anyio`-marked test an async fixture.** `pytest.ini` sets `asyncio_mode = auto`, so pytest-asyncio and anyio can both run an async fixture, and which one does depends on the order the plugins are registered. That order is the order of the `dist-info` folders in `site-packages`, which differs between machines. When pytest-asyncio wins, the fixture runs on a different event loop from the test, and a server the fixture started (such as `git_sync_rig`'s host) never answers. Use plain pytest-asyncio (no `anyio` mark) for a test with an async fixture.

**A test that needs Node or a git ref must fail, not skip, where CI runs it.** The unit shards install no Node and check out one shallow commit, so a test that skips without them never runs on a pull request: two such skips hid broken tests on main. Skip without Node only when `PXH_REQUIRE_NODE` is not `1` (`node_server` in `unit/harness/test_node_journal_contract.py`, `node_commits.require_node`), and run the file in a job that installs Node and sets it (the `node_server` step of `contracts-codegen.yml`, which checks its skips with `assert_no_skips.py`; `cohesion/test_cpd0_ci.py` fails when a `node_server` file is not in it). A test that reads an old tree from git fails when the ref is missing, and every job that runs it fetches the ref from the public repo by URL, not `origin`, so a fork without the tag still works (the legacy skew test, CPD10-83, and `v1.3.0`).

**Wait on an event, never a fixed sleep.** Use `until(...)` or `done_without_waiting(...)` from `support/eventually.py`, a done callback or an `asyncio.Event`.

**Run the repo-wide checks before a pull request.** `unit/core/test_org_context_guards.py` scans every file under `app/` and fails when a per-file count rises, so a change anywhere can trip it. Record an intended change with `ORG_CONTEXT_UPDATE_BASELINE=1` and review the diff of `org_context_baseline.json`. `unit/schema/` checks that the graph schemas agree across backends and that the stored record schema gains no field.

**The Python coverage floor is 89.8% and only goes up.** It is the `python-coverage-threshold` default and the `|| 89.8` fallback in `unit-test.yml`, and the input and Slack text in `weekly-coverage.yml`; change them together. `.coveragerc` omits `app/services/graph_db/neo4j/*` and `postgres/*`, which the real-store jobs test.

### Markers

| Marker | Runs where |
| --- | --- |
| none | Unit shards on every pull request, under `--timeout=60` |
| `integration` | Needs services, skips without them; `backend-matrix.yml` runs `-m integration` on real servers and fails on a skip |
| `docker` | The `sandbox-live` job in `unit-test.yml` (`pytest -m docker`); skips elsewhere |
| `stress` | Skipped unless `-m stress` or `RUN_STRESS_TESTS=1` (`conftest.py`); `stress-nightly.yml` |
| `live_smoke` | Deselected in `python-spend-redis`; runs in `spend-nightly.yml` |
| `latency` | An absolute wall-clock budget of a real model: the advisory `latency` job of `local-cpu-models.yml` reports it and never fails; the blocking job runs `-m "not latency"`. Check behaviour under a time budget on a fake clock in a unit test instead |
| `arango_only`, `neo4j_only` | Collected for one graph backend only |
| `graph_free` | A GitLab simulator test with no `world` (set by `integration/gitlab_simulated/conftest.py`); the Neo4j `gitlab` jobs of `backend-matrix.yml` select it, the ArangoDB jobs do not (the jobs are sharded by file, `scripts/gitlab_shards.py`, so it runs once) |
| `redis_restart` | By hand; deselected in CI |

A test that needs longer than the shard's 60 s carries `@pytest.mark.timeout(N)`.

## Decisions

- **A `patch.dict(sys.modules)` that drops modules fails at its own line** (#5949). The lifespan tests dropped over 600 modules, and later tests re-imported them: metrics registered twice and two copies of classes and ContextVars coexisted.
- **Every test and module import is checked for `sys.modules` leaks** (#6054). Failures depended on which tests shared a worker. The guard puts the modules back before it fails, so one leak does not break the tests after it.
- **Private copies instead of reloads** (#6064). Reloading the shared parser module changed it for every later test.
- **One shared failure-line check** (#6069), in place of a per-test copy of the same assertions.

## Changing this code

### Adding a test

- [ ] Put it under `unit/` mirroring `app/`; a new directory needs no shard entry (README, "Which shard runs a test").
- [ ] Mark it if it needs services, Docker, or more than 60 s.
- [ ] Use `monkeypatch` for module state and env, `fresh_copy` for import-time choices, and the `log_capture` helpers for log lines.

### Adding a shared fixture or helper

- [ ] Look in `conftest.py` and `support/` first.
- [ ] A helper goes in `support/` with its own test; an autouse fixture in `conftest.py` affects every test, so keep it to resets of process-wide state.

### Editing `conftest.py`, the guard or `pytest.ini`

- [ ] Run `unit/test_sys_modules_guard.py` and the `unit/test_conftest_*.py` files.
- [ ] A new marker is registered in `pytest.ini` with the job that runs it.

### Removing a test, helper or marker

- [ ] Check no workflow selects it by path or `-m`, and that coverage stays above the floor.

## Tests

From `backend/python` with the venv active:

```bash
pytest tests/unit -n logical --dist loadfile --timeout=60          # the unit suite as CI runs it
pytest tests/unit/core tests/unit/schema                           # repo-wide checks
pytest tests/unit/test_sys_modules_guard.py tests/unit/test_log_capture_support.py tests/unit/test_fresh_module.py
pytest tests/unit -m stress                                       # what stress-nightly.yml runs
```

Service-backed folders and their environment variables are listed in the workflow that runs them (`backend-matrix.yml`, `pg-runtime.yml`, `permission-conformance.yml`).

The `python-ocr-tools` job of `unit-test.yml` runs two OCR lanes with the real engines installed (a job of its own: they would take a modules shard past its time limit):

- `tests/unit/modules/ocr/real_tools` with `PIPESHUB_REQUIRE_OCR_TOOLS=1`, so a missing tool fails instead of skipping; the repo-root `scripts/assert_no_skips.py` then checks each suite's test count.
- `tests/unit/modules/ocr/memory_limit` inside a real memory limit: `scripts/run_in_memory_limit.sh 1500` (repo root) starts a systemd scope (MemoryMax, no swap, OOMPolicy=continue so an OOM kill inside it ends only that process) as the runner's user, and the script refuses to run unless the limit, the swap cap and the uid hold. It runs with `--noconftest`, so nothing the shared conftest loads counts against the limit; the documents come from `python -m tests.unit.modules.ocr.memory_limit.test_ocr_under_a_memory_limit DIR`, made before the scope starts. A plain `pytest` run skips it.

The `dashboard-reference-worlds` job of `unit-test.yml` runs each night, and by hand (not on a pull request): `tests/unit/modules/dashboards/test_reference_equals_find_records.py` with `DASHBOARD_WORLDS=10000` and the run's id as `DASHBOARD_SEED`. A failure names the world's seed; `DASHBOARD_SEED=<it> DASHBOARD_WORLDS=1` repeats it. A second step answers the tiles of as many worlds as the service does (`test_tiles_against_reference.py`), with the same variables, answers 4,000 dashboards drawn at random with what a person cannot open left out or renamed (`test_noninterference.py`), fails every read of the store in turn (`test_outage.py`), for the first 1,000 worlds answers under each limit a chat can have (`test_run_scope.py`), and makes reports of generated dashboards (`test_report_sources.py`): every record a report shows is one of its sources, a reader it is given to learns nothing of what they cannot open, and no person's name or address is stored. The daily clean-up of those reports goes through as many histories drawn at random (`tests/unit/services/janitor/tasks/test_dashboard_reports_days.py`). A last step puts the Node API in front of the same routes (`tile_server.py`, `npm run test:dashboard-tiles` in `backend/nodejs/apps`): each reader of a shared dashboard is shown what they would see had they made it, and their copy names nothing hidden from them. A difference is a fault of the reference (`modules/retrieval/record_query_reference/`, whose `world.py` and `tiles.py` import nothing from `app/`) or of `find_records`; one not yet corrected is exempted by name and pinned by a strict expected failure in `test_find_records_known_differences.py`; the exemption and the expected failure go together (there is one now: a container the asker is not shown, named beside one they are). What the comparison cannot see: both sides read the grants and the nesting of containers from `world.py`, and a store held in memory (`memory_store.py`) decides which containers a person reaches and which records lie below one. A real store that decides either otherwise is caught by `integration/graph_db/test_record_query_real_backends.py` (`test_each_pushdown_equals_the_reference` with its `containers_*` cases, `test_a_shortcut_to_a_nested_group_does_not_hide_it`), `integration/graph_permissions/test_entity_access_walk.py` (the containers reached through inheritance) and `permissions/test_conformance_graph.py` (who may open what). On PostgreSQL the same worlds are also written to the real store and asked through the product's own access check: `integration/graph_db/postgres/test_record_query_reference_pg.py` (`PG_REFERENCE_WORLDS`, `PG_REFERENCE_SEED`).

## Keeping this file true

When you change `conftest.py`, a helper named here, a marker, the coverage floor, a workflow that runs these tests, or a rule, decision or checklist step here, update this file in the same PR. Cite files and symbols, not line numbers.
