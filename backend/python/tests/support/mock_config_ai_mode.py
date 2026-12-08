"""The AI mode of a test whose configuration service is a mock or a placeholder: cloud, as a store with no ``aiMode``
saved reads.

The model funnel and every model client's request hook resolve the org's AI mode (``app/ai_mode/runtime.py``). A
mock configuration service is not a store the resolver can read (its change-feed clock is a mock), and an unreadable
store refuses every model call by design. Such a test gets the answer an empty store gives; a real service, and every
test of the AI mode itself, goes through the resolver as it is. Process-wide AI-mode state is reset after each test.
"""

import sys
from unittest.mock import NonCallableMock

import pytest


@pytest.fixture(autouse=True)
def _ai_mode_of_a_mock_config_is_cloud(monkeypatch):  # noqa: ANN202
    """Imports only ``app.ai_mode.runtime``, which loads nothing else at import."""
    from app.ai_mode import runtime

    real = runtime.resolve_for_call

    async def resolve_for_call(config_service, org_id=None):  # noqa: ANN202
        # A mock, or a placeholder a test passes where no configuration is read (it has no get_config).
        if isinstance(config_service, NonCallableMock) or not hasattr(config_service, "get_config"):
            from app.ai_mode.contract import CLOUD, load_contract
            from app.ai_mode.resolver import ResolvedMode

            contract = load_contract()
            return ResolvedMode(CLOUD, contract.policy(CLOUD), "default", False, None, contract.version, {})
        return await real(config_service, org_id)

    monkeypatch.setattr(runtime, "resolve_for_call", resolve_for_call)
    yield
    for name in ("app.ai_mode.runtime", "app.ai_mode.slots", "app.ai_mode.local_wire", "app.ai_mode.cache_params",
                 "app.ai_mode.caps"):
        module = sys.modules.get(name)
        if module is not None:
            module.reset_for_tests()
