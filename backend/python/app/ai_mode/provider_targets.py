"""Where a provider's model client sends its requests, and whether a model entry is local.

The table (``provider-targets.json``, a byte-identical copy of ``contracts/ai-mode/provider-targets.json``; Node reads
its own copy the same way) names, per client builder and provider:

- ``"endpoint"``: requests go to that configuration field. The entry is local only when declared ``locality: "local"``
  and the address is private (``locality.endpoint_is_local``).
- ``"self"``: the model runs inside PipesHub, in this process or in PipesHub's own model server for that builder
  (``selfServers``: the deployment's address, never the entry's). Local without a declaration while that server's
  address is private. The entry's own ``endpoint``, if any, is never read: those clients do not read it.
- null, a provider missing from the table, or a model type with no builder: never local.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Mapping
from functools import cache
from pathlib import Path
from typing import Any, Final

from app.ai_mode.locality import endpoint_is_local

PROVIDER_TARGETS_PATH: Final = Path(__file__).with_name("provider-targets.json")
SELF: Final = "self"
# Fireworks embeddings fall back to the vendor's address for an endpoint that is not a full http(s) URL
# (``_fireworks_base_url`` in app/utils/aimodels.py), so only a full URL can keep them local.
_FULL_URL_ONLY: Final = frozenset({("embedding", "fireworks")})
_FULL_URL: Final = re.compile(r"https?://", re.IGNORECASE)


@cache
def _table() -> dict[str, Any]:
    return json.loads(PROVIDER_TARGETS_PATH.read_text(encoding="utf-8"))


def builder_for(model_type: str) -> str | None:
    """The client builder that serves ``model_type`` (``chat`` for llm, slm, reasoning and multiModal), or None."""
    for name, spec in _table()["builders"].items():
        if model_type in spec["modelTypes"]:
            return name
    return None


def target_field(model_type: str, provider: str) -> str | None:
    """``"endpoint"`` (the configuration field ``provider``'s client sends requests to), ``"self"`` (the model runs
    inside PipesHub), or None (a fixed vendor address, or not known)."""
    builder = builder_for(model_type)
    if builder is None:
        return None
    field = _table()["targets"][builder].get(provider)
    return field if isinstance(field, str) else None


def target_address(model_type: str, provider: object, configuration: object) -> object:
    """The address requests to this model go to, as configured; None when no field the admin sets decides it."""
    if not isinstance(provider, str) or not isinstance(configuration, Mapping):
        return None
    field = target_field(model_type, provider)
    if field is None or field == SELF:
        return None
    address = configuration.get(field)
    if (builder_for(model_type), provider) in _FULL_URL_ONLY and not (isinstance(address, str) and _FULL_URL.match(address)):
        return None
    return address


def self_server_is_local(model_type: str) -> bool:
    """Whether PipesHub's own model server for ``model_type``'s builder is at a private address; True when the builder
    runs its models in the calling process (no server is named)."""
    builder = builder_for(model_type)
    server = _table().get("selfServers", {}).get(builder or "")
    if server is None:
        return True
    return endpoint_is_local(os.getenv(server["env"]) or server["default"])


def entry_is_local(model_type: str, entry: object) -> bool:
    """Whether calls to this model entry stay local: a model that runs inside PipesHub while its server is private,
    or one declared ``locality: "local"`` whose provider sends requests to an address the admin set that is private."""
    if not isinstance(entry, Mapping):
        return False
    provider, configuration = entry.get("provider"), entry.get("configuration")
    if isinstance(provider, str) and target_field(model_type, provider) == SELF:
        return self_server_is_local(model_type)
    if entry.get("locality") != "local":
        return False
    address = target_address(model_type, provider, configuration)
    return isinstance(address, str) and endpoint_is_local(address)
