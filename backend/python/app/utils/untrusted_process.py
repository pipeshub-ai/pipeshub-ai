"""How a program that opens untrusted files is started: without the service's environment."""
from __future__ import annotations

import os

# What Python, cairo, fontconfig and LibreOffice need, and never the service's secrets (database URIs, API keys).
_ENV_ALLOWLIST = frozenset({
    "PATH", "HOME", "TMPDIR", "TZ", "LANG", "LANGUAGE", "LD_LIBRARY_PATH",
    "FONTCONFIG_FILE", "FONTCONFIG_PATH", "XDG_CACHE_HOME", "XDG_CONFIG_HOME",
    "XDG_DATA_HOME", "XDG_DATA_DIRS",
    # The locale categories by name: a prefix would also pass LC_SECRET_TOKEN.
    "LC_ALL", "LC_CTYPE", "LC_COLLATE", "LC_MESSAGES", "LC_MONETARY", "LC_NUMERIC",
    "LC_TIME", "LC_ADDRESS", "LC_IDENTIFICATION", "LC_MEASUREMENT", "LC_NAME",
    "LC_PAPER", "LC_TELEPHONE",
})


def bare_environment(*also: str) -> dict[str, str]:
    """The variables of this process a program that reads hostile input may see; *also* names further ones it needs."""
    return {key: value for key, value in os.environ.items() if key in _ENV_ALLOWLIST or key in also}
