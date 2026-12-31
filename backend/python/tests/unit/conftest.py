"""Unit-test defaults for the whole tree."""

from __future__ import annotations

import contextlib
import gc
import os
import shutil
import sys
import tempfile
from typing import TYPE_CHECKING

import pytest

from app.sandbox.roots import SANDBOX_ROOT_ENV
from tests.support.edition_defaults import unit_test_fixtures
from tests.support.mock_config_ai_mode import (
    _ai_mode_of_a_mock_config_is_cloud,  # noqa: F401  (autouse)
)
from tests.support.mock_config_epoch import (
    _epoch_of_a_collection_whose_config_is_a_mock,  # noqa: F401  (autouse)
)

if TYPE_CHECKING:
    from collections.abc import Iterator


@pytest.fixture(autouse=True)
def _no_table_model(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every PDF parse runs the rule-based table path. The learned detector downloads its model from the Hub in a
    worker thread: a stalled download outlived the test's timeout and kept the pytest worker from exiting."""
    monkeypatch.setenv("PDF_TABLE_MODEL", "off")


@pytest.fixture(autouse=True)
def _record_and_org_deletes_do_not_reach_storage(monkeypatch: pytest.MonkeyPatch) -> None:
    """The delete handlers purge a record's (or org's) stored model outputs through the storage service; a unit
    test of them must not open a connection. Tests of the purge itself bind their own cache over the same name."""
    from app.services.paid_cache import access
    from app.services.paid_cache.cache import NullPaidResultCache

    monkeypatch.setattr(access, "paid_cache_for", lambda *_a, **_k: NullPaidResultCache())


@pytest.fixture(autouse=True)
def _shared_rate_budget_does_not_reach_redis(monkeypatch: pytest.MonkeyPatch) -> None:
    """A connector call takes a token from the process's shared rate budget, which lives in Redis. A unit test gets one
    that always grants, as the real one does while Redis is down, without dialing it. The real one's outage window is
    process state: whichever later test came after it closed paid the reconnect, and one that bounds a call at 5 s
    failed when that took 7 s (test_outlook_sync_behaviour.py, the open attachment). A Redis on the host would also
    pace the tests. Tests of the budget set their own."""
    from app.services.rate_budget import budget

    class AlwaysGrants(budget.IRateBudget):
        async def take(
            self, account: budget.RateAccount, limits: budget.BudgetLimits, priority: budget.RatePriority
        ) -> float:
            return 0.0

        async def pause(self, account: budget.RateAccount, seconds: float) -> None:
            return None

    monkeypatch.setattr(budget._Process, "budget", AlwaysGrants())


@pytest.fixture(autouse=True)
def _type_gen_floor_in_memory(monkeypatch: pytest.MonkeyPatch) -> None:
    """A claim-writing connector saves its catalog scope with a type generation floor kept in its sync points. A unit
    test's data store is usually a mock, which cannot hold one: the floor is kept in memory for the test instead."""
    from app.connectors.core.attributes import type_gen_floor
    from tests.support.type_gen_floor import in_memory_sync_points

    monkeypatch.setattr(type_gen_floor, "SyncPoint", in_memory_sync_points({}))


@pytest.fixture(autouse=True)
def _no_neo4j_restart_check(monkeypatch: pytest.MonkeyPatch) -> None:
    """A knowledge-hub listing on Neo4j first reads the server's start time (`_kh_server_restarted`); unit tests script
    and count the statements a client is sent, so the read is off unless a test turns it on."""
    neo4j_provider = sys.modules.get("app.services.graph_db.neo4j.neo4j_provider")
    if neo4j_provider is not None:
        monkeypatch.setattr(neo4j_provider.Neo4jProvider, "_KH_SERVER_CHECK_S", 0)


@pytest.fixture(autouse=True)
def _fresh_connector_name_cache() -> None:
    """Connector names are cached per process; a test must not see another's."""
    chat_helpers = sys.modules.get("app.utils.chat_helpers")
    if chat_helpers is not None:
        chat_helpers._connector_name_cache.clear()
        chat_helpers._connector_name_misses.clear()


@pytest.fixture(autouse=True)
def _fresh_generated_code_switch_cache() -> None:
    """The indexer's 30 s memory of each connector's "Index Generated Code" switch starts empty in every test."""
    flags = sys.modules.get("app.connectors.core.registry.code_indexing_flags")
    if flags is not None:
        flags._generated_on.clear()


@pytest.fixture(autouse=True)
def _fresh_model_queries() -> None:
    """The search route keeps a model's versions of a query per process; a test must not search with another's."""
    search = sys.modules.get("app.api.routes.search")
    if search is not None:
        search._model_queries.clear()


@pytest.fixture(autouse=True)
def _no_last_read_knowledge_graph_flags() -> None:
    """A failed settings read answers the org's last good read (``knowledge_graph_flags``); a test must not see another's."""
    platform_settings = sys.modules.get("app.services.featureflag.platform_settings")
    if platform_settings is not None:
        platform_settings.reset_last_read_knowledge_graph_flags()


@pytest.fixture(autouse=True)
def _a_state_that_decided_no_knowledge_graph_policy_gets_the_default_one(monkeypatch: pytest.MonkeyPatch) -> None:
    """A request that decided no knowledge-graph policy is served the closed one (``CLOSED_POLICY``: no entity tools,
    no record query). Most knowledge-graph tests build a bare state and assert what the tools do with the defaults, so
    they get those; the test of the closed policy itself reads it from a private copy of the module."""
    policy = sys.modules.get("app.agents.agent_loop.knowledge_graph_policy")
    if policy is not None:
        monkeypatch.setattr(policy, "CLOSED_POLICY", policy.KnowledgeGraphPolicy())


@pytest.fixture(autouse=True)
def _fresh_libreoffice_probe_state(monkeypatch: pytest.MonkeyPatch) -> None:
    """A LibreOffice probe's answer, its task and the sample it made are kept per process (``libreoffice_convert``);
    a test must not see another's. A real odt probe left a finished task that a later "starts no probe" check counted,
    and a sample a fake run made would stand in for the one a later profile probe makes."""
    libreoffice_convert = sys.modules.get("app.utils.libreoffice_convert")
    if libreoffice_convert is not None:
        monkeypatch.setattr(libreoffice_convert, "_format_probe_results", {})
        monkeypatch.setattr(libreoffice_convert, "_probes_in_flight", {})
        monkeypatch.setattr(libreoffice_convert, "_probe_samples", {})


@pytest.fixture(autouse=True)
def _no_registered_caller_node_ensurer() -> None:
    """Building the entity message handler registers its caller-node ensurer process-wide; a test must not see
    another's (a mocked one would answer every missing-user lookup)."""
    user_lookup = sys.modules.get("app.utils.user_lookup")
    if user_lookup is not None:
        user_lookup._ensurer.clear()


@pytest.fixture(autouse=True)
def _toolset_registry_as_found() -> Iterator[None]:
    """The toolset registry is one per process. A test that discovered toolsets into it (a service's lifespan, a
    token refresh reading the real registry) left them all there, and an agent built later in the worker then held
    every toolset: past the lazy-tools threshold, so the tools it showed depended on which files ran before it. What a
    test adds or swaps is put back; what was registered while the suite was collected stays."""
    module = sys.modules.get("app.agents.registry.toolset_registry")
    registry = module.ToolsetRegistry._instance if module is not None else None
    toolsets = dict(registry._toolsets) if registry is not None else None
    yield
    # What labels kept from the registry of this test is asked again.
    labels = sys.modules.get("app.harness.labels")
    if labels is not None:
        labels.derived_output.cache_clear()
    module = sys.modules.get("app.agents.registry.toolset_registry")
    if module is None:
        return
    module.ToolsetRegistry._instance = registry
    if registry is not None:
        registry._toolsets.clear()
        registry._toolsets.update(toolsets)


@pytest.fixture(autouse=True)
def _connector_classes_as_found() -> Iterator[None]:
    """The connector classes are one registry per process. A test that ran the connector service's registry setup
    applied the build's overrides to it (a subclass swapped in, or a connector removed), and a later test then looked
    a connector up and found another class or none. It is put back after each test."""
    module = sys.modules.get("app.connectors.core.factory.connector_factory")
    classes = dict(module.ConnectorFactory._connector_registry) if module is not None else None
    yield
    module = sys.modules.get("app.connectors.core.factory.connector_factory")
    if module is not None and classes is not None:
        module.ConnectorFactory._connector_registry.clear()
        module.ConnectorFactory._connector_registry.update(classes)


@pytest.fixture(autouse=True)
def _scope_generation_as_found() -> Iterator[None]:
    """The scope generation is resolved once per process, as a service starts. A test that ran a service's lifespan
    against a mocked config resolved it as unavailable (-2), and every stamp written later in the worker was then
    untrusted. It is put back after each test."""
    module = sys.modules.get("app.services.permissions.scope_fields")
    previous = module._resolved["generation"] if module is not None else None
    yield
    module = sys.modules.get("app.services.permissions.scope_fields")
    if module is not None:
        module.set_resolved_generation(previous)


@pytest.fixture(autouse=True)
def _service_container_leaves_no_wiring() -> Iterator[None]:
    """Unwire the connector service's containers after each test.

    Importing ``app.connectors_main`` builds its container, and building it wires the
    router, the signed-URL module and the others in its ``wiring_config`` (it wires again
    on first use). A wired route function takes its injected arguments itself, so a test
    that calls it directly with ``config_service=...`` fails with "got multiple values
    for argument" (or reads an unset provider), and which tests failed depended on
    whether an earlier file in the process had imported the service. Wiring is process
    state, so it is undone here: before a test too, for a module imported at collection.
    """
    _unwire_connector_service()
    yield
    _unwire_connector_service()


def _unwire_connector_service() -> None:
    # The Knowledge Hub read service builds a connector container of its own at import, wiring the same modules.
    for module in ("app.connectors_main", "app.kh_read_main"):
        container = getattr(sys.modules.get(module), "container", None)
        if container is not None:
            container.unwire()


@pytest.fixture
def frozen_heap() -> Iterator[None]:
    """Keep a full GC pass over the suite's large heap out of the measurement.

    A generation-2 collection holds the GIL for as long as the heap is big, whichever
    thread triggers it; that is a property of the test process, not of the code under test.
    The heap is frozen without collecting it first: late in a shard that collection alone
    takes about a second.
    """
    gc.freeze()
    yield
    gc.unfreeze()


@pytest.fixture(autouse=True)
def _heap_left_unfrozen() -> Iterator[None]:
    """A service lifespan freezes the process's heap for good (``freeze_startup_heap``). In a test worker that would keep
    every later test's garbage of that moment out of collection, so a test that froze more is followed by an unfreeze."""
    was_frozen = gc.get_freeze_count()
    yield
    if gc.get_freeze_count() > was_frozen:
        gc.unfreeze()


_LEAK_PREFIX = "pipeshub_"


@pytest.fixture(scope="session", autouse=True)
def _private_temp_dir(tmp_path_factory: pytest.TempPathFactory) -> Iterator[str]:
    """Give each pytest process (each xdist worker) its own ``tempfile`` directory.

    Product code writes ``pipeshub_*`` scratch files with ``tempfile``. In the shared
    system temp dir a test could pass or fail on what other runs left there, and a leak
    could not be told from a concurrent process. A private directory removes both.
    """
    # pytest places its base temp dir on first use, under tempfile's directory: fix it
    # first, or tmp_path would land in the private dir and be removed with it, losing
    # the directories pytest keeps from failed tests.
    tmp_path_factory.getbasetemp()
    previous = tempfile.tempdir
    # Short and directly under the system temp dir (not under pytest's basetemp), so
    # AF_UNIX socket paths that tests build below it keep their headroom (107 chars).
    private = tempfile.mkdtemp(prefix="pt")
    tempfile.tempdir = private
    # run_code's executors keep a lasting ``pipeshub_sandbox*`` root under the temp folder by design (R13-ROOT);
    # an operator root keeps those out of the leak check without hiding what a run leaves in them.
    sandbox_root_set = SANDBOX_ROOT_ENV in os.environ
    if not sandbox_root_set:
        os.environ[SANDBOX_ROOT_ENV] = os.path.join(private, "sandbox-roots")
    try:
        yield private
    finally:
        if not sandbox_root_set:
            os.environ.pop(SANDBOX_ROOT_ENV, None)
        tempfile.tempdir = previous
        shutil.rmtree(private, ignore_errors=True)


@pytest.fixture(autouse=True)
def _no_leaked_pipeshub_temp_files(_private_temp_dir: str) -> Iterator[None]:
    """Fail a test that leaves a ``pipeshub_*`` file or directory in the temp directory.

    Tests in one process run one at a time, so any new entry is this test's. The leak is
    removed so it does not fail the tests after it.
    """
    before = set(os.listdir(_private_temp_dir))
    yield
    leaked = sorted(
        name
        for name in set(os.listdir(_private_temp_dir)) - before
        if name.startswith(_LEAK_PREFIX)
    )
    for name in leaked:
        path = os.path.join(_private_temp_dir, name)
        if os.path.isdir(path) and not os.path.islink(path):
            shutil.rmtree(path, ignore_errors=True)
        else:
            with contextlib.suppress(OSError):
                os.remove(path)
    assert not leaked, (
        f"test left temp files behind: {leaked}. Remove them in the test "
        "(or fix the code that creates them)."
    )


# Where ``@pytest.fixture`` keeps its marker: pytest >= 8.4 uses the first, older pytest
# the second. Both markers carry the ``name=`` the decorator was given.
_FIXTURE_MARKER_ATTRIBUTES = ("_fixture_function_marker", "_pytestfixturefunction")


def _registered_name(attribute: str, value: object) -> str | None:
    """The name pytest registers ``value`` under when it finds it as ``attribute``; None if no fixture."""
    for marker_attribute in _FIXTURE_MARKER_ATTRIBUTES:
        marker = getattr(value, marker_attribute, None)
        if marker is not None:
            return marker.name or attribute
    return None


def _bind_unit_test_fixtures() -> None:
    fixtures = unit_test_fixtures()
    registered = {
        name
        for attribute, value in globals().items()
        if (name := _registered_name(attribute, value))
    }
    added = [
        name
        for attribute, value in fixtures.items()
        if (name := _registered_name(attribute, value))
    ]
    # A second fixture of one name silently replaces the first for every test; so does
    # binding over a name defined above. ``name=`` sets the name, not the mapping key.
    clashes = sorted(
        (fixtures.keys() & globals().keys())
        | (registered & set(added))
        | {name for name in added if added.count(name) > 1}
    )
    assert not clashes, (
        f"unit_test_fixtures() redefines names in this conftest: {clashes}"
    )
    globals().update(fixtures)


_bind_unit_test_fixtures()


@pytest.fixture(autouse=True)
def _fresh_waiting_backfill_state() -> None:
    """The sweep keeps the waiting-marker backfill's progress per organisation in the module: a test starts with none."""
    # Only when a test imported it: importing the service loads its plug-ins, which would leave their listeners on the
    # event bus for every later test. Not imported, it holds no progress.
    im = sys.modules.get("app.indexing_main")
    if im is not None:
        im._BACKFILL_STATES.clear()
        im._BACKFILL_CLEAN_CYCLES.clear()


@pytest.fixture
def finished_copies_are_of_the_content(monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest) -> Iterator[None]:
    """For a test whose finished duplicate has no stored copy to read: the premise that its copy names the checksum of its content.

    Only the copies the module names in ``FINISHED_COPIES`` (organisation, id) may be asked about, and a test that asks about none does not
    need the premise: it fails. ``test_finished_copy_not_shown.py``,
    ``test_copy_checksum.py`` and ``finished_copy_of_other_content_contract.py`` test the question itself."""
    from app.events import events

    async def yes(_sink: object, org_id: str | None, virtual_record_id: str, _md5: object) -> bool:
        asked.append((org_id, virtual_record_id))
        assert asked[-1] in request.module.FINISHED_COPIES
        return True

    asked: list[tuple[str | None, str]] = []
    monkeypatch.setattr(events, "copy_is_of", yes)
    yield
    assert asked, "no stored copy was asked about: this test does not need finished_copies_are_of_the_content"
