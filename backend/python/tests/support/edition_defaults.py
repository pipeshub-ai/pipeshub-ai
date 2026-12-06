"""Values the shared tests read here instead of hard-coding, where a build of the
product may differ. A build that differs replaces this one file."""

from types import SimpleNamespace

# The keys fetch_full_record gives a SQL table's foreign-key neighbours under.
FK_PARENT_FIELD = "fk_parent_record_ids"
FK_CHILD_FIELD = "fk_child_record_ids"

# The field a JSON log line names its level in, and how it writes a warning.
JSON_LOG_LEVEL = ("level", "warning")


def postgres_sync_state() -> dict[str, object]:
    """What PostgreSQLConnector keeps for the sync in progress, which its __init__ sets."""
    from app.connectors.sources.postgres.connector import SyncOutcome

    return {"sync_stats": SimpleNamespace(errors=0), "sync_outcome": SyncOutcome()}


def unit_test_fixtures() -> dict[str, object]:
    """Pytest fixtures, by name, that every unit test gets on top of ``tests/unit/conftest.py``.

    The unit conftest binds each one into its own namespace, so pytest finds them as if
    they were defined there; an autouse fixture applies to every unit test. A build that
    needs extra per-test setup or clean-up returns its fixtures here. Here there are none.
    """
    return {}


def worker_stages_extra() -> dict[str, bool]:
    """Labs flags this build pins beside the shared worker stages (Node's ``EDITION_WORKER_STAGES``), at the value
    a rig runs with: a legacy turn's resolved header carries them, so the turn reads none of them from the settings.
    Here there are none."""
    return {}


def agent_turn_live_settings_reads_extra() -> int:
    """How many more times an agent turn without a resolved header reads the settings document live in this build
    (its own flags, read where the shared ones are). Here none."""
    return 0


# The share of the code sandbox slots one org may hold (app.edition.sandbox_org_share).
SANDBOX_ORG_SHARE: float | None = None


def parser_identity_writers_extra() -> dict[tuple[str, str], str]:
    """Writers of ``hasIndexedCopy`` this build adds, ``(file under app/, function) -> why it writes no parser
    identity``, for ``tests/unit/modules/indexing/test_parser_identity_writers.py``. Here there are none."""
    return {}


def optional_plugin_packages() -> tuple[str, ...]:
    """Every package a build may leave out, relative to ``backend/python``: each plug-in and whatever exists only
    for one. The plug-in tests delete them all for the build with no plug-in, and let only them hold a client library."""
    return ("app/plugins/telemetry",)


def default_plugins() -> list[str]:
    """What the checked-in ``app/plugins_manifest.py`` lists."""
    return ["app.plugins.telemetry"]


def extra_platform_events() -> dict[str, object]:
    """Platform events this build's own modules announce besides ``app.platform_events.catalog``: name -> ``Event``.
    ``tests/unit/platform_events/test_catalog.py`` checks every emit against both."""
    return {}


def extra_platform_event_fields() -> dict[str, str]:
    """What the fields of those events mean, where ``catalog.FIELDS`` does not already say: field -> description."""
    return {}


# Catalogued events that no code in this tree announces.
PLATFORM_EVENTS_NOT_EMITTED_HERE: frozenset[str] = frozenset()


def allowed_usage_collection_mentions() -> dict[tuple[str, str], str]:
    """Lines that still say "telemetry" in a tree built with no plug-in, besides the shared ones in
    ``tests/unit/plugins/test_stripped_build.py``: (file, text on the line) -> why it stays."""
    return {}


def extension_routers() -> bool:
    """Whether the build mounts routes of its own beside the shared query and entity routers
    (``query_extension_router``, ``entity_extension_router`` in ``app.edition_config``). Here it does not."""
    return False


def graph_provider_dirs_extra() -> tuple[str, ...]:
    """Directories under ``app/`` (with a trailing slash) holding this build's graph providers, which
    ``tests/unit/services/permissions/test_permission_writers_bump.py`` leaves out as it does the shared ones. Here
    there are none."""
    return ()


def permission_edge_delete_exemptions_extra() -> dict[str, str]:
    """Functions only this build has that ``tests/unit/services/permissions/test_permission_writers_bump.py`` adds to
    ``NO_BUMP`` (``path::function`` under ``app/`` -> why it may delete edges there without bumping). Here there are
    none."""
    return {}


def chat_loop_dirs_extra() -> tuple[str, ...]:
    """Directories under ``app/`` holding this build's own agent modules and routes, where a chat run's tools also
    come from: ``tests/unit/modules/agents/privacy/test_every_tool_has_a_class.py`` checks that none of them imports
    a module whose tools no chat offers. Here there are none."""
    return ()


def model_call_dirs_extra() -> tuple[str, ...]:
    """Directories under ``app/`` (with a trailing slash) holding this build's own model calls, which
    ``tests/unit/modules/agents/privacy/test_model_call_inventory.py`` leaves out: the build classifies them in an
    inventory of its own, with a test of its own. Here there are none."""
    return ()


def query_instruction_users_extra() -> tuple[str, ...]:
    """Files under ``app/`` that this build adds to the query-side users of ``app.utils.query_instruction`` that
    ``tests/unit/utils/test_query_instruction.py`` allows. Each embeds a search query, never a document. Here there
    are none."""
    return ()


def agents_run_as_the_caller() -> bool:
    """Whether every agent, a service-account agent included, works with the identified person asking's own
    access: its tools list and run with that person's own credentials and its knowledge is searched as them. The
    run itself is that person's in every build (no service token starts one), so this asks only about access.
    Here not: a service-account agent keeps its own access, the connections stored on the agent and its bound
    service account, else its creator, for knowledge."""
    return False


async def verify_loop_caller(user: dict[str, object]) -> None:
    """What an agent-loop route verifies of the person asking before the loop runs, for a driver that calls the
    route handler or the loop below the route (``tests/contracts/golden_support.py``). Here nothing."""


def golden_contract_patches() -> tuple[tuple[str, object], ...]:
    """``(target, value)`` patches the contract recordings (``tests/contracts``) apply while they run a golden
    scenario, for a rule this build adds that the shared goldens do not record. Here none."""
    return ()


# Whether the parsing and extraction services read each requesting org's own settings. Here not: settings belong to the
# whole install.
WORKER_SETTINGS_PER_ORG = False
