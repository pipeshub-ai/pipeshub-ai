"""Where the storage search looks for local storage: the folder Node's local provider writes to.

On Helm HOME is an emptyDir, so the chart sets PIPESHUB_LOCAL_STORAGE_DIR to a folder on the data volume. Node
(``localMountPath``) and this module (``_resolve_mount_root``) must resolve the same folder, so both read one table of
cases: backend/nodejs/apps/tests/modules/storage/providers/local-mount-path.cases.json.
"""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.agents.actions.storage_search import storage_search as ss

CASES_FILE = (
    Path(__file__).resolve().parents[5]
    / "nodejs/apps/tests/modules/storage/providers/local-mount-path.cases.json"
)
CASES = json.loads(CASES_FILE.read_text())["cases"]
# 400 generated cases and the answers Node gives (see its "about").
GENERATED = json.loads(CASES_FILE.with_name("local-mount-path.generated.json").read_text())["cases"]
# Node's process.platform as Python's platform.system() names it.
SYSTEM = {"linux": "Linux", "darwin": "Darwin", "win32": "Windows"}


@pytest.mark.parametrize("case", CASES, ids=[c["name"] for c in CASES])
def test_the_same_folder_as_node(case, monkeypatch) -> None:
    if case["env"] is None:
        monkeypatch.delenv(ss.LOCAL_STORAGE_DIR_ENV, raising=False)
    else:
        monkeypatch.setenv(ss.LOCAL_STORAGE_DIR_ENV, case["env"])
    monkeypatch.setenv("HOME", case["home"])
    with patch("platform.system", return_value=SYSTEM[case["platform"]]):
        if case["expected"] is None:
            with pytest.raises(ValueError, match=case.get("error", ss.LOCAL_STORAGE_DIR_ENV)):
                ss._resolve_mount_root(case["mountName"])
        else:
            assert ss._resolve_mount_root(case["mountName"]) == case["expected"]


def test_every_generated_case_is_answered_as_node_does(monkeypatch) -> None:
    assert len(GENERATED) == 400
    wrong = []
    for case in GENERATED:
        if case["env"] is None:
            monkeypatch.delenv(ss.LOCAL_STORAGE_DIR_ENV, raising=False)
        else:
            monkeypatch.setenv(ss.LOCAL_STORAGE_DIR_ENV, case["env"])
        monkeypatch.setenv("HOME", case["home"])
        with patch("platform.system", return_value=SYSTEM[case["platform"]]):
            try:
                got = ss._resolve_mount_root(case["mountName"])
            except ValueError:
                got = None
        if got != case["expected"]:
            wrong.append(f"{case['name']}: {case['env']!r} + {case['mountName']!r} gave {got!r}, not {case['expected']!r}")
    assert wrong == []


async def test_a_relative_folder_is_an_answer_not_a_crash(monkeypatch) -> None:
    monkeypatch.setenv(ss.LOCAL_STORAGE_DIR_ENV, "local-storage")
    config = MagicMock()
    config.get_config = AsyncMock(return_value={"storageType": "local", "mountName": "PipesHub"})
    tool = ss.StoragePatternMatch.__new__(ss.StoragePatternMatch)
    tool.state = {"config_service": config, "org_id": "org1"}
    records_dir, error = await tool._read_records_root()
    assert records_dir is None
    assert error == f"Error: {ss.LOCAL_STORAGE_DIR_ENV} must be an absolute path"
