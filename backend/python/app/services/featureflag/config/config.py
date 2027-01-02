class CONFIG:
    """Feature flag configuration constants"""

    # Feature flags
    ENABLE_WORKFLOW_BUILDER = "ENABLE_WORKFLOW_BUILDER"
    ENABLE_BETA_CONNECTORS = "ENABLE_BETA_CONNECTORS"
    # Controls whether agents can load/use MCP (Model Context Protocol) servers
    # and whether MCP is shown anywhere in the UI.
    # Defaults to enabled; admins may opt out from Labs.
    ENABLE_MCP = "ENABLE_MCP"
    # Controls whether admins can add API Toolsets (tools compiled from an
    # OpenAPI spec of an internal REST API) and whether agents load them.
    # Defaults to disabled; admins must opt in from Labs.
    ENABLE_API_TOOLSETS = "ENABLE_API_TOOLSETS"
    # Controls whether agents can load/use toolset actions (connector
    # integrations) and whether Actions is shown anywhere in the UI.
    # Defaults to enabled; admins may opt out from Labs.
    ENABLE_ACTIONS = "ENABLE_ACTIONS"
    # Controls whether the admin vector-store cleanup (delete all embeddings)
    # and reindex operations are available. Defaults to disabled;
    # admins opt in from Labs.
    ENABLE_VECTOR_STORE_REBUILD = "ENABLE_VECTOR_STORE_REBUILD"
    # Controls whether users can create/import/manage Skills (SKILL.md
    # packages) and whether agents can load skill tools. Defaults to
    # enabled (Beta) — like ENABLE_ACTIONS, admins may opt out from Labs.
    ENABLE_SKILLS = "ENABLE_SKILLS"
    # Controls whether the default assistant / Universal Agent Mode injects
    # the current user's name, email, and organization into the system prompt.
    # Defaults to enabled; admins may opt out from Labs. Agent Builder agents
    # use their own per-agent `sendUserContext` field instead of this flag.
    ENABLE_USER_CONTEXT = "ENABLE_USER_CONTEXT"
    ENABLE_DEEP_RESEARCH = "ENABLE_DEEP_RESEARCH"
    ENABLE_KNOWLEDGE_PUBLICATIONS = "ENABLE_KNOWLEDGE_PUBLICATIONS"
    # The knowledge tab of the graph page. Defaults to disabled; admins turn it on in Labs.
    ENABLE_KNOWLEDGE_GRAPH_VIEW = "ENABLE_KNOWLEDGE_GRAPH_VIEW"
    # The dashboards page. Defaults to disabled and is not listed in Labs yet.
    ENABLE_DASHBOARDS = "ENABLE_DASHBOARDS"
    # The org's agent harness (ADR-OPS-08), with the server switch AGENT_HARNESS_WORKER_ENABLED: read only through
    # ``is_agent_harness_on``. Defaults to disabled; admins turn it on in Labs.
    ENABLE_AGENT_HARNESS = "ENABLE_AGENT_HARNESS"
    # Scheduled and triggered harness runs (P8a); the worker reads it only to offer ``schedule_create`` (ADR-SCH-01).
    ENABLE_SCHEDULED_RUNS = "ENABLE_SCHEDULED_RUNS"
    # Serves the knowledge hub's global listing (All records) from per-connector
    # scopes precomputed at each sync, instead of walking every connector's tree
    # on each request. Defaults to disabled; admins opt in from Labs.
    ENABLE_KH_SCOPE_LISTING = "ENABLE_KH_SCOPE_LISTING"
    # All Records on PostgreSQL counts every item, however many, instead of stopping at
    # "10,000+". Defaults to disabled; admins opt in from Labs.
    ENABLE_KH_EXACT_TOTALS = "ENABLE_KH_EXACT_TOTALS"
    # Deleting a record moves it to the trash (kept, hidden, vectors removed)
    # instead of removing it; a scheduled purge removes it later. Defaults to
    # disabled; admins opt in from Labs.
    ENABLE_SOFT_DELETE = "ENABLE_SOFT_DELETE"
    # Typed named-entity extraction during indexing. Defaults to disabled.
    ENABLE_NAMED_ENTITY_EXTRACTION = "ENABLE_NAMED_ENTITY_EXTRACTION"
    # A record is classified (summary, categories, topics) the first time a
    # search returns it, not right after it is indexed. Defaults to disabled.
    ENABLE_CLASSIFY_ON_FIRST_USE = "ENABLE_CLASSIFY_ON_FIRST_USE"
    # Indexing also stores each content revision as a directory of artifact
    # files beside the stored record. Nothing reads them yet. Defaults to disabled.
    ENABLE_ARTIFACT_WRITE = "ENABLE_ARTIFACT_WRITE"
    # Experimental. The knowledge-base push routes (application/blocks records and the
    # KB property schema) on the connectors service. Defaults to disabled; the routes
    # then answer 404 as if absent.
    ENABLE_KB_PUSH = "ENABLE_KB_PUSH"
    ENABLE_CUSTOM_SOURCES = "ENABLE_CUSTOM_SOURCES"
    # Experimental. The route the Claude Code plugin uploads sessions to. Defaults to
    # disabled; the route then answers 404.
    ENABLE_CODING_SESSIONS = "ENABLE_CODING_SESSIONS"
    # Query-side record reads also read the artifact set and compare it with the
    # stored record they serve. Defaults to disabled.
    ENABLE_ARTIFACT_READ_SHADOW = "ENABLE_ARTIFACT_READ_SHADOW"
    # Query-side record reads serve the artifact set, falling back to the stored
    # record per record; wins over the shadow flag. Defaults to disabled.
    ENABLE_ARTIFACT_READ = "ENABLE_ARTIFACT_READ"
    # The knowledge-graph entity tools (search_entities and the tools that take
    # its ids) and the Entities hint in the agent prompt. Defaults to enabled.
    KNOWLEDGE_GRAPH_TOOLS = "KNOWLEDGE_GRAPH_TOOLS"
    # People and companies (and extracted named entities) in those tools; off,
    # they cover taxonomy, record titles and record groups only. Defaults to enabled.
    KNOWLEDGE_GRAPH_PEOPLE_AND_COMPANIES = "KNOWLEDGE_GRAPH_PEOPLE_AND_COMPANIES"
    # find_records (exact filters, totals and groups over records) in place of
    # find_records_by_entity; see docs/record-query.md. Defaults to disabled.
    KNOWLEDGE_GRAPH_RECORD_QUERY = "KNOWLEDGE_GRAPH_RECORD_QUERY"
    # Outside the Private AI modes, chat and agent searches send their top passages to
    # the rerank service the deployment names (RERANKER_URL, RERANKER_MODEL) and use its
    # order; see docs/ai-models.md. Defaults to disabled.
    ENABLE_SEARCH_RERANK = "ENABLE_SEARCH_RERANK"
