"""A config service as an org-scoped store presents it to one org: ``/services/...`` is stored at
``<org>/services/...``, a listing answers the stored keys, and a key that is already scoped passes through."""
from __future__ import annotations

from typing import Any


class OrgScopedConfig:
    def __init__(self, base: Any, org_id: str) -> None:  # noqa: ANN401
        self._base = base
        self._org_id = org_id

    def __getattr__(self, name: str) -> Any:  # noqa: ANN401
        method = getattr(self._base, name)

        def call(key: str, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401 - every store method takes the key first
            return method(f"{self._org_id}{key}" if key.startswith("/") else key, *args, **kwargs)

        return call
