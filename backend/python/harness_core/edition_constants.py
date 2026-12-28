"""Edition constants the harness core reads: an extension point, as ``app/edition.py`` is for the app, which the
harness core may not import. A build that differs replaces this one file; keep it import-free."""

# The provider prompt-cache retention sent when PIPESHUB_PROMPT_CACHE_RETENTION is unset. None: none is sent, and
# the provider keeps its standard in-memory window. A longer one keeps each request's cached prefix on the provider's
# side for longer, so it is an operator's opt-in (PIPESHUB_PROMPT_CACHE_RETENTION=24h), never the default.
PROMPT_CACHE_RETENTION_DEFAULT: str | None = None
