"""Edition constants that must stay import-free.

Read by file path from ``backend/db``, and at import time by plug-ins that pick
their behaviour before anything else loads; ``app.edition_config`` pulls in
routers, so neither can import that.
"""

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:  # annotations only: nothing is imported at run time
    from collections.abc import Callable

    from app.config.configuration_service import ConfigurationService
    from app.config.providers.postgres_store import PostgresKeyValueStore

# Whether usage data collection is on when the deployment's flag is unset.
USAGE_DATA_DEFAULT_ENABLED = True

# Whether usage data is always collected, whatever the deployment's flag says.
USAGE_DATA_ALWAYS_ON = False

# The admin's Data Collection switch before an admin has set it.
METRICS_CONSENT_DEFAULT = True

# Whether recording waits for the admin's Data Collection switch as well as the flag.
COLLECTION_NEEDS_CONSENT = False

# Where usage data is pushed when the stored settings name no other place.
DEFAULT_METRICS_PUSH_URL = "https://metrics-collector.intellysense.com/collect-metrics"

# The admin's Data Collection switch before an admin has set it.
METRICS_CONSENT_DEFAULT = True

# Whether recording waits for the admin's Data Collection switch as well as the flag. Off here: recording happens
# whenever the flag allows it, and the switch only decides whether the pusher sends. When on, it covers everything
# recorded through ``METRICS_BACKEND`` and the event buffer, operational counters such as
# ``pipeshub_org_context_violations_total`` included; the operators' ``/metrics`` (the plug-in's ``ops_exporter``)
# keeps its own registry and is not affected.
COLLECTION_NEEDS_CONSENT = False

# The most characters of a tool call's arguments the chat transcript keeps; the live stream sends the
# same preview as ``argsPreview``, which the chat shows as it is.
TOOL_ARGS_PREVIEW_CHARS = 2000

# Request filter keys a build adds besides the standard ones. Like the selection keys they keep their case, are never
# read as metadata terms, and reach ``extra_request_scopes`` as the request carried them. None here.
EXTRA_REQUEST_FILTER_KEYS: tuple[str, ...] = ()

# Extra migration module directories, relative to ``backend/`` (e.g. ``"db/extra/usage"``), added to the
# ones under ``backend/db/versions/``. Read by ``backend/db`` by file path: keep this module import-free.
EXTRA_MIGRATION_LOCATIONS: list[str] = []

# One more family of server-set bounds, ANDed on every hit like a saved agent's, a project's and a connected app's.
# Filter key -> what it lists (``apps``, ``recordGroups`` or ``records``); the family is the keys of one build. None here.
EXTRA_BOUND_FILTER_KEYS: dict[str, str] = {}

# Service-token scopes the knowledge hub's two browse routes admit, for a build whose Node server lists the hub as
# another identity on an administrator's behalf. None here: those routes refuse every service token.
KNOWLEDGE_HUB_BROWSE_SERVICE_SCOPES: tuple[str, ...] = ()


def structured_logging_provider() -> object:
    """Logging provider override, or ``None`` for the default text logging.

    A function rather than a constant so that resolving a provider never runs at
    import time; see ``app.utils.structured_logging.get_provider``. Typed
    ``object`` so this module stays import-free; ``get_provider`` checks it.
    """
    return None


def sandbox_org_share() -> float | None:
    """Share of the code sandbox slots one org may hold at once, or ``None``
    for no per-org cap (one org may use every slot).

    ``SANDBOX_MAX_PER_ORG`` wins when set. Otherwise the cap is this share of
    the current limit, and never below 2 slots.
    """
    return None


def db_org_limits() -> object:
    """The org limits hook every ``KernelDB`` of this process gets (``app.core.db.uow.OrgLimitsHook``): an async function of
    an org id that returns ``OrgLimits``, which can only lower the statement class defaults. ``None`` for the class defaults.
    Typed ``object`` so this module stays import-free. Here there is none."""
    return None


def settings_kept_per_org() -> bool:
    """Whether this build keeps an org's settings under a key prefix of its own. A job that has no org bound cannot list such
    settings across orgs, so it must find its orgs another way. Here settings belong to the whole install."""
    return False


def kv_key_binds_org(key: str) -> bool:
    """Whether the PostgreSQL key-value store binds the ambient org (``app.org_id``) while it reads or writes ``key`` (for a
    listing, the prefix it lists). This build's keys belong to the whole install, so it binds none."""
    return False


def check_runtime_settings() -> None:
    """Raise to refuse, at service start, a combination of settings this build does not run.

    Every Python service main calls it at load, before it builds its container
    or app, so it holds whatever ``edition_services`` supplies. OSS runs every
    combination, so it refuses nothing.
    """


def extra_file_types() -> "dict[str, Callable[[bytes], str]]":
    """Files a build indexes besides the ones ``app/config/file_types.py`` lists: extension -> what writes such a file as
    Markdown, which is then indexed like any .md. It runs in a worker thread, and raises ``UnsupportedFormatError`` with the
    sentence people read for a file it does not take. An extension that table already reads stops the start. None here.
    """
    return {}


def extra_edge_schemas() -> dict[str, dict[str, Any]]:
    """ArangoDB schemas (collection name -> schema) of edge collections this build adds to the shared edge registry in
    ``app.schema.node_schema_registry`` and to the edge collections ``ensure_schema`` creates. Here there are none.

    This covers ArangoDB only: the Neo4j and PostgreSQL stores have no matching hook."""
    return {}


def extra_node_collections() -> dict[str, tuple[tuple[str, ...], ...]]:
    """Document collections this build adds to the graph schema: name -> indexes, each a tuple of field names.
    ``ensure_schema`` creates them on ArangoDB (each collection and its persistent indexes) and on Neo4j (a unique
    ``id`` constraint per collection, which keeps ``MERGE`` an index seek, and each declared index; a node keeps its
    key as ``id`` there, so a declared ``_key`` is indexed as ``id``). Here there are none."""
    return {}


def extra_record_describing_nodes() -> dict[str, tuple[tuple[str, ...], str]]:
    """Document collections this build adds whose nodes only describe records, as the taxonomy's do: name -> (the edge
    collections that run from such a node to its records, the key of their count in the answer of
    ``delete_connector_instance``). A connector's delete takes the ones that describe no record any more. Here there are none."""
    return {}


def extra_feature_flag_safe_values() -> dict[str, dict]:
    """Platform feature flags this build defines beyond the shared registry's ``featureFlags``, each with its safe
    value (the value enforcement uses while the stored platform settings cannot be read). Merged by
    ``app.services.featureflag.platform_settings.flag_safe_value``; a flag the shared registry lists is refused there.
    Here there are none."""
    return {}


def extra_unencrypted_keys() -> tuple[str, ...]:
    """Configuration keys this build stores as plain JSON beyond the shared registry's ``unencryptedKeys`` (exact unscoped
    paths). Merged into ``app.config.secret_keys.UNENCRYPTED_KEYS``; a key the shared registry already classifies is refused
    there. Here there are none."""
    return ()


def kv_key_org(key: str) -> str | None:
    """The org a key-value entry belongs to, or ``None`` for an entry of the whole install. Tools that copy or rewrite entries
    outside a request (``app.scripts.kv_redis_to_postgres``) bind this org for each entry's writes. This build's keys belong to
    the whole install, so none."""
    return None


def migration_scope(arg: str | None) -> object:
    """The ``MigrationScope`` a store move (``app.migrations.store_migrate``) covers, from its ``--scope`` value (``None``: none
    given). This build moves the whole install, so any value is refused. Typed ``object`` so this module stays import-free."""
    from app.migrations.store_migrate.scope import INSTALL, ScopeNotSupported

    if arg is not None:
        raise ScopeNotSupported("this build moves the whole install: --scope takes no value here")
    return INSTALL


async def kv_list_keys(store: "PostgresKeyValueStore[bytes]", directory: str) -> list[str]:
    """Every key the PostgreSQL key-value store holds under ``directory``, for a tool that compares the whole store with another
    (``app.scripts.kv_redis_to_postgres``). This build's keys all show to one listing."""
    return await store.list_keys_in_directory(directory)


async def kv_copy_prepare(store: "PostgresKeyValueStore[bytes]", key: str, value: bytes) -> None:
    """Runs before ``app.scripts.kv_redis_to_postgres`` writes ``value`` to ``key`` (and before its rolled-back check of that write),
    bound to the org ``kv_key_org`` names. This build's store admits every entry the login may write, so it does nothing."""


async def save_config_record(
    config_service: "ConfigurationService", key: str, value: object, *, keep_in_cache: bool = False,
) -> bool:
    """Saves a config record with no lifetime that is written again whenever it changes (a person's or an instance's
    tool rules, ``app.agents.agent_loop.tool_approvals``). ``True`` once it is stored. Here it is replaced whole, through
    ``update_config``, so a stored record that cannot be read raises instead of being overwritten. ``keep_in_cache``: see
    ``ConfigurationService.get_config``."""
    return bool(await config_service.update_config(key, lambda _current: value, keep_in_cache=keep_in_cache))


def extra_embed_call_sites() -> tuple[tuple[str, str, str, str | None], ...]:
    """Embedding call sites this build adds to ``embed_call_sites.CALL_SITES``: ``(site, kind, reason, debit_kind)``, the site
    named ``<path under app/>::<qualified function>``, the kind ``"admit"``, ``"debit"`` or ``"exempt"``, and ``debit_kind``
    (``"index"`` or ``"query"``) for a debit, else ``None``. Plain tuples so this module stays import-free. Here there are none."""
    return ()


def worker_config_service(base: object) -> object:
    """The configuration service the parsing and extraction services read settings through, built on ``base`` (their
    ``ConfigurationService``). These services answer requests for an org, so a build whose settings are kept per org
    returns a service that reads the requesting org's. Typed ``object`` so this module stays import-free. Here settings
    belong to the whole install, so it is ``base``."""
    return base


def container_utils() -> object:
    """The ``ContainerUtils`` the agent-harness worker opens its stores with: the class the service containers in
    ``app.edition_containers`` build with. The worker imports none of those containers (each pulls in its whole
    service), so it asks here. Typed ``object`` so this module stays import-free."""
    # Lazy: the module imports every parser and the indexing pipeline, which a worker pays for on its first run.
    from app.containers.utils.utils import ContainerUtils

    return ContainerUtils()


def extra_reason_writers() -> tuple[tuple[str, str, str, int], ...]:
    """Writers of a record's ``reason`` that this build has besides the shared ones listed in
    ``tests/unit/test_wait_reason_writers.py``: (file under ``app/``, form, value written, how many). None here."""
    return ()


def extra_platform_flag_defaults() -> dict[str, bool]:
    """Release defaults of the platform feature flags this build reads beyond the shared tables in
    ``app.services.featureflag.platform_settings`` (flag name in upper case -> default), read by ``platform_flag_default``
    for a flag those tables do not list. Here there are none."""
    return {}
