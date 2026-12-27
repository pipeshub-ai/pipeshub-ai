"""The per-project code-scheme keep-point: its key, its flat values, and when stored folders count as current."""
from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from app.connectors.sources.gitlab import code_scheme as cs
from app.modules.parsers.code_parser.path_policy import BUILTIN_RULES_VERSION

pytestmark = pytest.mark.anyio


def test_the_key_names_the_project() -> None:
    assert cs.code_scheme_key(42) == "gitlab-code-scheme/42"


async def test_a_write_keeps_the_point_across_a_platform_full_sync() -> None:
    sp = MagicMock(update_sync_point=AsyncMock())

    await cs.write_code_scheme(sp, 42, **cs.current_folder_policy())

    sp.update_sync_point.assert_awaited_once_with("gitlab-code-scheme/42", {
        "folderPolicy": cs.FOLDER_POLICY_VERSION, "builtinRules": BUILTIN_RULES_VERSION, "keepOnFullSync": True,
    })


@pytest.mark.parametrize("value", [{"a": 1}, [1, 2], None])
async def test_neo4j_refuses_maps_and_lists_so_the_helper_does_too(value: object) -> None:
    sp = MagicMock(update_sync_point=AsyncMock())

    with pytest.raises(TypeError):
        await cs.write_code_scheme(sp, 42, tip=value)

    sp.update_sync_point.assert_not_awaited()


async def test_a_missing_point_reads_empty_and_a_failed_read_raises() -> None:
    assert await cs.read_code_scheme(MagicMock(read_sync_point=AsyncMock(return_value=None)), 1) == {}
    with pytest.raises(RuntimeError):
        await cs.read_code_scheme(MagicMock(read_sync_point=AsyncMock(side_effect=RuntimeError("down"))), 1)


@pytest.mark.parametrize(("stored", "current"), [
    ({}, False),
    ({"folderPolicy": cs.FOLDER_POLICY_VERSION, "builtinRules": BUILTIN_RULES_VERSION}, True),
    ({"folderPolicy": cs.FOLDER_POLICY_VERSION, "builtinRules": BUILTIN_RULES_VERSION, "otherSliceField": "x"}, True),
    ({"folderPolicy": cs.FOLDER_POLICY_VERSION - 1, "builtinRules": BUILTIN_RULES_VERSION}, False),
    ({"folderPolicy": cs.FOLDER_POLICY_VERSION + 1, "builtinRules": BUILTIN_RULES_VERSION}, False),
    ({"folderPolicy": cs.FOLDER_POLICY_VERSION, "builtinRules": BUILTIN_RULES_VERSION - 1}, False),
    ({"folderPolicy": str(cs.FOLDER_POLICY_VERSION), "builtinRules": BUILTIN_RULES_VERSION}, False),
])
def test_stored_folders_are_current_only_under_exactly_these_rules(stored: dict, current: bool) -> None:
    assert cs.folder_policy_current(stored) is current
