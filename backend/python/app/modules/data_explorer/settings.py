"""The switch and the limits of the data explorer, all read from the environment."""
from __future__ import annotations

import os

ENABLED_ENV = "DATA_EXPLORER_ENABLED"
SESSION_MAX_ENV = "DATA_EXPLORER_SESSION_MAX_MINUTES"

SESSION_DEFAULT_MINUTES = 30
SESSION_MAX_DEFAULT = 120
SESSION_MAX_CEILING = 480
COUNT_CAP = 100_000          # a collection count stops here: "100,000 or more"
EDGE_COUNT_CAP = 100_000
SEARCH_MAX = 500
NEIGHBOURS_MAX = 200
READ_TIMEOUT_S = 15.0
READ_ON_S = 5.0              # reading on past hits that are not shown; well inside READ_TIMEOUT_S

REASONS = ("debugging", "incident", "support", "development")


def enabled() -> bool:
    """Off unless the operator turned it on: the explorer shows an admin every stored row of their org."""
    return os.getenv(ENABLED_ENV, "").strip().lower() in ("1", "true", "yes", "on")


def session_max_minutes() -> int:
    try:
        value = int(os.getenv(SESSION_MAX_ENV, "") or SESSION_MAX_DEFAULT)
    except ValueError:
        value = SESSION_MAX_DEFAULT
    return max(5, min(value, SESSION_MAX_CEILING))
