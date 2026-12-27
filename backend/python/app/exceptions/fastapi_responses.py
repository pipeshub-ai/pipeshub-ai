from enum import Enum


class Status(Enum):
    SUCCESS = "success"
    ERROR = "error"
    ACCESSIBLE_RECORDS_NOT_FOUND = "accessible_records_not_found"
    VECTOR_DB_EMPTY = "vector_db_empty"
    VECTOR_DB_NOT_READY = "vector_db_not_ready"
    EMPTY_RESPONSE = "empty_response"
    # The graph could not say what this user may read. Distinct from
    # ACCESSIBLE_RECORDS_NOT_FOUND, which tells a user to go add content — the
    # wrong advice when their corpus is fine and verification is simply down.
    PERMISSION_CHECK_UNAVAILABLE = "permission_check_unavailable"
    # A filter the search cannot run as given: malformed, or matching too many records.
    INVALID_FILTER = "invalid_filter"
    # The record-scoped search's filter lists every record in its scope (what the user can open, narrowed by the sources
    # or filters it names), and the vector store takes fewer values in one search (OpenSearch: 200,000). No results are
    # returned (another collection may already have been searched); narrow the search, or an admin can set
    # SEARCH_CONTAINER_FILTER=on.
    RECORD_SCOPE_TOO_LARGE = "record_scope_too_large"
    # The vector store timed out or could not be reached, after a retry. Not
    # EMPTY_RESPONSE: nothing was searched, so nothing is known to be missing.
    SEARCH_INDEX_UNAVAILABLE = "search_index_unavailable"
    # The embedding model's provider account has no credit left, so the query could not be embedded. Not ERROR: the
    # reader is told what to fix, and trying again does not fix it.
    EMBEDDING_OUT_OF_CREDIT = "embedding_out_of_credit"
    # The embedding model's provider was rate limiting the query, after any retries. Unlike an empty balance,
    # trying again later fixes it.
    EMBEDDING_RATE_LIMITED = "embedding_rate_limited"
    # The embedding model's provider refused the query (a rejected key, an unknown model, input it does not take).
    # Trying the same search again does not fix it.
    EMBEDDING_REFUSED = "embedding_refused"
    # The embedding model did not answer the query in time (indexing can be keeping it busy). Trying again later fixes it.
    EMBEDDING_TIMED_OUT = "embedding_timed_out"
    # The embedding model could not serve the query: its server answered a 5xx (a local model that is not installed is
    # one) or could not be reached.
    EMBEDDING_UNAVAILABLE = "embedding_unavailable"
    # The search ran past its deadline (SEARCH_DEADLINE_SECONDS) outside the
    # vector store, and was stopped so its caller hears why instead of timing out.
    SEARCH_TIMED_OUT = "search_timed_out"
    # A selection below app level (record groups, folders, records) that
    # cannot be searched as asked: too many nodes, a source not yet prepared
    # for it, or nothing in it the user can read.
    SELECTION_TOO_LARGE = "selection_too_large"
    SELECTION_NOT_READY = "selection_not_ready"
    SELECTION_EMPTY = "selection_empty"
    # ``codeVectorScope: summary`` before the code files already indexed are marked for it (symbol_unit_kind): nothing was searched.
    CODE_VECTOR_SCOPE_NOT_READY = "code_vector_scope_not_ready"
    # Every match was left out because storage could not say whether its stored text exists: nothing could be read. Not
    # EMPTY_RESPONSE: nothing is known to be missing.
    STORAGE_UNAVAILABLE = "storage_unavailable"
