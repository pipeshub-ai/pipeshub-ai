"""
Module-level constants for the GitLab connector.

All numeric tuning knobs carry long explanatory comments because they encode
hard-won operational knowledge about real-world GitLab EE behaviour.  Do not
change them without reading those comments first.
"""

import re

from app.config import file_types

# ---------------------------------------------------------------------------
# Instance URLs
# ---------------------------------------------------------------------------

GITLAB_CLOUD_URL = "https://gitlab.com"

# ---------------------------------------------------------------------------
# Search behaviour
# ---------------------------------------------------------------------------

# GitLab's REST search= parameter only does substring (LIKE %term%) matching
# when the query is >= 3 characters.  Below this threshold we drop the server-
# side search and filter client-side instead.
GITLAB_SEARCH_MIN_PARTIAL_CHARS = 3

# Maximum number of diff entries shown per compare-commits call.  Anything
# beyond this is truncated to keep block payloads bounded.
GITLAB_COMPARE_DIFF_LIMIT = 1000

# ---------------------------------------------------------------------------
# Per-operation wall-clock budget
# ---------------------------------------------------------------------------

# Per-logical-call wall-clock budget (seconds).  GitLabClientViaToken already
# passes a per-HTTP-request timeout=30 to python-gitlab, but a single
# get_all=True materialisation fans out into many sequential HTTP calls; the
# per-request timeout does nothing to bound the *total* call duration.
# Without this ceiling, a misbehaving EE instance can keep the event loop
# blocked inside asyncio.to_thread for hours.  When the budget fires we return
# success=False and the caller's fallback (creator-only permissions,
# next-page retry, etc.) takes over.
_GITLAB_OP_DEFAULT_TIMEOUT_SECONDS = 300.0

# Turning a connector on starts it and then tests the connection, and the API gives up on both together after 60 s.
# python-gitlab's own ten retries wait 102 s for each, so an address nobody answers at was reported as a timeout. The
# start keeps more attempts than the test: it also runs when the service restarts, with nobody waiting. Neither waits a
# rate limit out: the test says so, and every run reads the account again. A token refresh on the way is not cut short:
# GitLab takes a refresh token once, so its answer has to be saved.
INIT_USER_RETRIES = 7  # 12.7 s of waits
INIT_USER_TIMEOUT_S = 25.0
CONNECTION_TEST_RETRIES = 5  # 3.1 s of waits
CONNECTION_TEST_TIMEOUT_S = 20.0

# Per-batch wall-clock budget for _paged_list.  _GITLAB_OP_DEFAULT_TIMEOUT_SECONDS
# wraps the *first* call that constructs the GitlabList iterator; every
# subsequent next() inside the drain loop fans out into a fresh HTTP request
# (one per page boundary).  Without a budget around each drain batch a single
# stuck page fetch leaves the worker thread blocked on recv() indefinitely.
#
# Sized for the default progress_every=500 against per_page=100 callers
# (5 page requests per batch) including python-gitlab's retry_transient_errors
# exponential backoff: ~30s per request best case, more under retry.  300s
# matches the precedent set by _GITLAB_OP_DEFAULT_TIMEOUT_SECONDS and leaves
# headroom for slow-but-functional EE deployments.
#
# CAVEAT: asyncio.wait_for cancels the awaiting coroutine but CANNOT interrupt
# the worker thread.  The orphaned thread is left to unwind via python-gitlab's
# per-request timeout=30 and is not joined.
_GITLAB_PAGE_BATCH_TIMEOUT_SECONDS = 300.0

# ---------------------------------------------------------------------------
# Thread-pool sizing
# ---------------------------------------------------------------------------

# Per-connector dedicated executor capacity.  Isolating GitLab on its own pool
# means a misbehaving instance can only stall its own connector, never the rest
# of the service.  8 workers keeps cross-connector concurrency bounded while
# leaving headroom for the enrichment fan-out.
_GITLAB_EXECUTOR_MAX_WORKERS = 8

# Concurrency cap for the per-user GET /users/:id enrichment fan-out.  Half of
# _GITLAB_EXECUTOR_MAX_WORKERS so picker requests, paged sweeps, and other
# GitLab calls still get half the pool while enrichment runs.
_GITLAB_USER_ENRICHMENT_CONCURRENCY = 4

# Concurrency cap for the post-sync commit-timestamp backfill.  Same rule as
# the enrichment cap: at or above _GITLAB_EXECUTOR_MAX_WORKERS the backfill
# owns every worker thread, so interactive requests (filter pickers) queue for
# a thread until their whole wall-clock budget burns — and when one throttled
# call stalls the pool, the entire fan-out's timers expire together, which is
# the "N identical 300s timeouts within milliseconds" log signature.
_GITLAB_BACKFILL_CONCURRENCY = 4

# Retry policy for one ``paginatedTree`` page during the full repository walk.
# A page at a deep cursor on a large repo can exceed the HTTP client timeout
# transiently; without a retry, one such failure aborts the whole walk, the
# checkpoint is withheld, and the next sync redoes the ENTIRE full sync — on a
# 100k-file repo that turns one flaky page into hours of rework. Transport
# failures (timeout, connection reset, truncated body) are retried with
# exponential backoff; semantic failures (a GraphQL ``errors`` payload) are
# not — they mean permissions or query shape, and retrying cannot change that.
_GITLAB_TREE_PAGE_MAX_ATTEMPTS = 3
_GITLAB_TREE_PAGE_RETRY_BACKOFF_SECONDS = 2.0

# ---------------------------------------------------------------------------
# Rate limits (RuntimeHelper.call_with_auth_retry)
# ---------------------------------------------------------------------------

# A 429 (or a 403 that names a rate limit) is waited out on the event loop for as
# long as GitLab asks (Retry-After, else until RateLimit-Reset), then the same call
# is sent again. python-gitlab is told not to sleep it out in the worker thread:
# that sleep (up to ten waits per request) ran past the per-attempt wall-clock
# budget and kept a pool worker asleep after the caller had given up.
#
# Inside a sync run nobody waits on the call, so one call may wait up to this long
# in all: an hour plus a minute. gitlab.com asks for anything from under a minute
# to about 40 minutes (Retry-After 2452 s was seen on a merge request listing);
# a capped retry inside that window is only refused again. Past this the call
# returns the 429 and the sync keeps what it has; the next run tries again.
_GITLAB_SYNC_RATE_LIMIT_MAX_WAIT_SECONDS = 3660.0
# Outside a sync run (a record's content stream, a filter picker) someone waits on
# the answer: a short wait, then the 429 goes back with its Retry-After.
_GITLAB_RATE_LIMIT_MAX_WAIT_SECONDS = 60.0
# A refusal that says nothing about when to come back: a minute, doubled each time.
_GITLAB_RATE_LIMIT_DEFAULT_WAIT_SECONDS = 60.0
# While a person waits for a filter list: a longer limit is told to them instead.
_GITLAB_PERSON_RATE_LIMIT_MAX_WAIT_SECONDS = 5.0
# When an answer says this few calls are left in the window, or a call is refused,
# new calls of the connector hold until the window resets, for at most
# _GITLAB_RATE_LIMIT_PACE_MAX_SECONDS, instead of each spending a request to be
# refused. Then each call asks again and waits its own Retry-After: gitlab.com
# limits some endpoints apart from the rest, so one long refusal must not stall
# every other kind of call for its whole length. The connector runs several calls
# at once, so the reserve is not 0.
_GITLAB_RATE_LIMIT_RESERVE = 10
_GITLAB_RATE_LIMIT_PACE_MAX_SECONDS = 120.0
# No rate-limit window lasts longer than this: a longer wait in a header (1e20, a millisecond epoch) is not a time.
_GITLAB_RATE_LIMIT_WINDOW_MAX_SECONDS = 3600.0


# ---------------------------------------------------------------------------
# Attachment / repo constants
# ---------------------------------------------------------------------------

PSEUDO_USER_GROUP_PREFIX = "[Pseudo-User]"

IMAGE_EXTENSIONS: frozenset[str] = frozenset(
    {"png", "jpg", "jpeg", "gif", "webp", "bmp", "svg"}
)

# Extensions for documents/media that the UI can render as a preview (i.e. not
# raw source code).  Anything outside this set is treated as a code file.
PREVIEW_RENDERABLE_EXTENSIONS: frozenset[str] = file_types.preview_extensions()

# Regex matching GitLab upload links embedded in Markdown.
# Examples:
#   ![screenshot](/uploads/abc123.../image.png)
#   [attachment](/uploads/abc123.../file.pdf)
UPLOAD_PATTERN = re.compile(
    r"""
    (?P<full>
        (?:!\[.*?\]|\[.*?\])      # Image or link markdown prefix
        \(
        (?P<href>
            /uploads/
            [a-f0-9]{32}/         # 32-char GitLab upload hash
            (?P<filename>[^)\s/\\?#]+) # one path segment: a "/" or "\" would climb out of /uploads/
        )
        \)
    )
    """,
    re.VERBOSE | re.IGNORECASE,
)

# Auth error markers for GitLabResponse.error strings (substring match).
# Used as a fallback when the original exception object is not in scope.
# When the original exception IS available, prefer
# isinstance(exc, GitlabAuthenticationError) instead.
_AUTH_ERROR_MARKERS: tuple[str, ...] = (
    "401",
    "unauthorized",
    "invalid_token",
    "invalid_grant",
    "authentication",
)

# Filter-options picker limits
_FILTER_OPTIONS_MAX_PER_PAGE = 100   # GitLab caps per_page at 100
_FILTER_OPTIONS_MAX_SCAN_PAGES = 20  # Stop local scanning after this many upstream pages

# ---------------------------------------------------------------------------
# Deleted-item check (deleted_work_items.py)
# ---------------------------------------------------------------------------
# Every number here bounds work per run and per day; none of them decides whether an item is removed (only
# a 404 for that item does). Tests change them on ``deleted_work_items`` itself.

DELETION_BATCH = 100            # stored iids asked about in one GraphQL read
DELETION_CALLS_RUN = 400        # GitLab calls per kind and project in one run (soft: a batch in progress finishes)
DELETION_BOOST_RUN = 300        # extra calls in a run the count hint says is worth it
DELETION_BOOST_DAY = 1500       # extra calls per kind and project in 24 h, the hard stop of the boost
DELETION_KIND_SECONDS = 450     # the check's own time budget per kind (soft by one call)
DELETION_BOOST_SECONDS = 150    # added to it for a boosted kind
# With a run deadline: the check ends this long before it. One call can take minutes under a rate budget
# (up to 879 s was measured), so the reserve is a margin and not a bound.
DELETION_RUN_RESERVE_S = 600
DELETION_MIN_LEFT_S = 660       # less than this left before the run deadline: the check is skipped
# Until the connector's rate-limit layer paces calls: the check's own pace, per (host, token account).
DELETION_PACE_GITLAB_COM_S = 1.4
DELETION_PACE_OTHER_S = 0.1
DELETION_RATE_WAIT_MAX_S = 60   # a 429 asking for longer than this ends the check for the run
DELETION_RATE_WAIT_TRIES = 3    # waits for one call
DELETION_LAG_S = 900            # a row changed within this of now is not looked up (replica lag); also the least time
                                # between the two 404s that remove an item
DELETION_WATCHDOG_MIN_S = 3 * 24 * 3600
DELETION_WATCHDOG_REPEAT_S = 24 * 3600
DELETION_RETRY_MAX = 200
DELETION_CONFIRM_MAX = 100      # items with one 404 waiting for the second (the state stores each with its time)
DELETION_ZERO_HOLD_S = 24 * 3600  # a count of 0 for stored items holds removals this long, then the per-item rule runs
DELETION_BAD_RUNS = 3
DELETION_WINDOWS_MIN = (5, 3)   # (D batches, R pages) per run at least
DELETION_WINDOWS_MAX = 180
DELETION_RPOS_MAX = 200
DELETION_CREATED_REMOVALS_RUN = 2000  # items outside the Created filter removed in one run (not a deletion: no 404)
DELETION_STATE_EVERY = 25       # steps between state writes
DELETION_COUNT_TIMEOUT_S = 20.0
DELETION_CALL_TIMEOUT_S = 60.0  # one deletion-check call, each attempt (the run's 600 s reserve covers one in flight)
DELETION_COUNT_BREAKER = 3
DELETION_COUNT_SKIP_S = 24 * 3600
DELETION_INDEX_ROWS_MAX = 2_000_000
DELETION_INDEX_MAX_AGE_S = 36 * 3600
DELETION_LADDER_PAGES = 10      # first:10 pages, then first:1 pages, each at most this many
DELETION_REST_WINDOW_SLACK = 10_000
