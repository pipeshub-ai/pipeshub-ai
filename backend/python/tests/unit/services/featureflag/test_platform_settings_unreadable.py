"""Platform settings that cannot be read (a changed SECRET_KEY): every flag is enforced as its registry safe value, so an
admin's opt-out is never undone, and the admin pages gated on a flag answer 503 (unavailable) with recovery reachable."""

import re
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException

from app.agents.mcp.service import is_mcp_enabled
from app.config.configuration_service import ConfigStoreUnavailable
from app.config.secret_key_registry_data import REGISTRY
from app.services.featureflag import platform_settings as ps
from app.services.featureflag.config.config import CONFIG
from app.utils.encryption.encryption_service import SecretUnavailable

BACKEND = Path(__file__).resolve().parents[5]


def _unreadable_settings() -> MagicMock:
    service = MagicMock()
    service.get_config = AsyncMock(side_effect=SecretUnavailable("/services/platform/settings", "tag_failure"))
    return service


def _all_flag_names() -> set[str]:
    names = {value for name, value in vars(CONFIG).items() if name.startswith("ENABLE_") and isinstance(value, str)}
    node = BACKEND / "nodejs" / "apps" / "src"
    for file in (node / "modules/configuration_manager/constants/constants.ts",
                 node / "modules/projects/utils/projects-feature.ts"):
        if file.exists():
            names |= set(re.findall(r"\b(ENABLE_[A-Z_]+)\b", file.read_text()))
    return names - {"ENABLE_METRIC_COLLECTION"}  # a metrics-collection field, not a platform flag


def test_every_platform_flag_declares_its_safe_value() -> None:
    missing = sorted(_all_flag_names() - set(REGISTRY["featureFlags"]))
    assert missing == []
    assert all(entry["safe"] in (True, False, "refuse") for entry in REGISTRY["featureFlags"].values())


def _shared_code_texts() -> list[str]:
    """Every shared Python and Node source file (no edition directory, no generated registry copy)."""
    skip = {"secret_key_registry_data.py", "secretKeyRegistry.generated.ts"}
    texts = []
    for root, pattern in ((BACKEND / "python" / "app", "*.py"), (BACKEND / "nodejs" / "apps" / "src", "*.ts")):
        for path in root.rglob(pattern):
            rel = path.relative_to(root).parts
            if "node_modules" in rel or rel[0] == "ee" or path.name in skip:
                continue
            texts.append(path.read_text(encoding="utf-8", errors="replace"))
    return texts


def test_the_shared_registry_lists_only_flags_the_shared_code_defines() -> None:
    """A flag only one build defines goes through that build's edition seam, never into the shared registry."""
    texts = _shared_code_texts()
    unused = sorted(
        flag for flag in REGISTRY["featureFlags"] if not any(re.search(rf"\b{flag}\b", text) for text in texts)
    )
    assert unused == []


def test_a_flag_from_the_edition_seam_is_merged_and_may_not_repeat_a_shared_one(monkeypatch) -> None:
    from app import edition

    ps.feature_flag_safe_values.cache_clear()
    try:
        monkeypatch.setattr(edition, "extra_feature_flag_safe_values", lambda: {"ENABLE_BUILD_ONLY": {"safe": True}})
        assert ps.flag_safe_value("enable_build_only") is True
        assert ps.flag_safe_value("ENABLE_ACTIONS") is False
        assert ps.flag_safe_value("ENABLE_NOT_LISTED_ANYWHERE") == "refuse"

        ps.feature_flag_safe_values.cache_clear()
        monkeypatch.setattr(edition, "extra_feature_flag_safe_values", lambda: {"ENABLE_ACTIONS": {"safe": True}})
        with pytest.raises(RuntimeError, match="ENABLE_ACTIONS"):
            ps.flag_safe_value("ENABLE_ACTIONS")
    finally:
        ps.feature_flag_safe_values.cache_clear()


@pytest.mark.parametrize(
    "gate",
    [ps.is_actions_enabled, ps.is_skills_enabled, ps.is_api_toolsets_enabled, ps.is_user_context_enabled,
     ps.is_named_entity_extraction_enabled, ps.is_kb_push_enabled, ps.is_artifact_write_enabled,
     ps.is_classify_on_first_use_enabled, ps.is_kh_scope_listing_enabled, ps.is_kh_exact_totals_enabled],
    ids=lambda gate: gate.__name__,
)
async def test_a_capability_stays_off_while_the_settings_cannot_be_read(gate, monkeypatch) -> None:
    monkeypatch.setattr(ps, "high_accuracy_mode", lambda: False)
    assert await gate(_unreadable_settings()) is False


async def test_mcp_is_enforced_off_but_its_admin_gate_says_unavailable() -> None:
    assert await is_mcp_enabled(_unreadable_settings()) is False
    with pytest.raises(SecretUnavailable):
        await is_mcp_enabled(_unreadable_settings(), on_unreadable="raise")


async def test_soft_delete_refuses_either_way_while_the_settings_cannot_be_read() -> None:
    """Both answers protect something (keep data / honour a hard-delete choice), so a delete answers 503."""
    with pytest.raises(SecretUnavailable):
        await ps.is_soft_delete_enabled(_unreadable_settings())


async def test_the_artifact_read_mode_is_legacy_while_the_settings_cannot_be_read() -> None:
    service = MagicMock()
    service.get_config = AsyncMock(side_effect=SecretUnavailable("/services/platform/settings", "tag_failure"))
    assert await ps.artifact_read_mode(service) == "legacy"
    assert (await ps.artifact_settings(service)).layout == "in_place"


async def test_a_store_outage_answers_the_safe_value_of_an_on_by_default_flag() -> None:
    service = MagicMock()
    service.get_config = AsyncMock(side_effect=ConnectionError("down"))
    assert await ps.is_actions_enabled(service) is False  # an outage never undoes an admin's opt-out
    assert await ps.is_skills_enabled(service) is False
    assert await is_mcp_enabled(service) is False


async def test_the_mcp_routes_answer_503_but_delete_unreadable_stays_reachable_for_an_admin() -> None:
    from app.api.routes import mcp_servers
    from app.config.replace_unreadable import ReplaceUnreadableGrant, _grant

    request = MagicMock()
    request.app.state.config_service = _unreadable_settings()
    request.scope = {"route": MagicMock(endpoint=object())}  # any other MCP route
    with pytest.raises(HTTPException) as raised:
        await mcp_servers._require_mcp_enabled(request)
    assert raised.value.status_code == 503

    request.scope = {"route": MagicMock(endpoint=mcp_servers.delete_unreadable_instances)}
    with pytest.raises(HTTPException) as raised:
        await mcp_servers._require_mcp_enabled(request)  # no grant: still 503
    assert raised.value.status_code == 503
    token = _grant.set(ReplaceUnreadableGrant(org_id="org1", user_id="admin1"))
    try:
        assert await mcp_servers._require_mcp_enabled(request) is None
    finally:
        _grant.reset(token)


# A store that cannot be reached is "unavailable" on an admin page, not "the flag is off".
def _store_down() -> MagicMock:
    service = MagicMock()
    service.get_config = AsyncMock(side_effect=ConfigStoreUnavailable("/services/platform/settings", read=True))
    return service


async def test_the_mcp_admin_routes_answer_503_not_disabled_while_the_store_is_down() -> None:
    from app.api.routes import mcp_servers

    request = MagicMock()
    request.app.state.config_service = _store_down()
    request.scope = {"route": MagicMock(endpoint=object())}
    with pytest.raises(HTTPException) as raised:
        await mcp_servers._require_mcp_enabled(request)
    assert raised.value.status_code == 503  # was 403 "MCP servers are disabled for this organization."


async def test_a_page_gate_re_raises_a_raw_connection_error_as_503() -> None:
    service = MagicMock()
    service.get_config = AsyncMock(side_effect=ConnectionError("connection refused"))
    with pytest.raises(ConfigStoreUnavailable):
        await is_mcp_enabled(service, on_unreadable="raise")


@pytest.mark.parametrize(("on_unreadable", "use_cache"), [("raise", False), ("safe", True)])
async def test_a_page_gate_asks_the_store_and_enforcement_may_use_the_cache(on_unreadable: str, use_cache: bool) -> None:
    service = MagicMock(get_config=AsyncMock(return_value={}))
    await is_mcp_enabled(service, on_unreadable=on_unreadable)
    assert service.get_config.await_args.kwargs["use_cache"] is use_cache


async def test_enforcement_still_answers_the_safe_value_while_the_store_is_down() -> None:
    # The agent runtime must never turn MCP back on for an org that turned it off.
    assert await is_mcp_enabled(_store_down()) is False


def _store_down_unless_raising() -> MagicMock:
    """As ConfigurationService.get_config: an outage answers the default unless the caller reads raising."""

    async def get_config(key: str, default: object = None, use_cache: bool = False, *, raise_on_error: bool = False,
                         **_kwargs: object) -> object:
        if raise_on_error:
            raise ConfigStoreUnavailable(key, read=True)
        return default

    service = MagicMock()
    service.get_config = get_config
    return service


async def test_the_api_toolset_routes_answer_503_not_disabled_while_the_store_is_down() -> None:
    from app.api.routes import api_toolsets

    request = MagicMock()
    request.app.state.config_service = _store_down_unless_raising()
    with pytest.raises(HTTPException) as raised:
        await api_toolsets._require_enabled(request)
    assert raised.value.status_code == 503  # was 403 "API Toolsets are disabled for this organization."
    # The agent runtime still answers the safe value: off.
    assert await ps.is_api_toolsets_enabled(_store_down_unless_raising()) is False
