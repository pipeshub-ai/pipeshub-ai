"""Connector log lines hold no email or person's name (docs/logging.md, "Personal data")."""

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[5]
APP = ROOT / "backend/python/app"

# Clean at every level; elsewhere DEBUG lines still hold some.
CLEAN_AT_DEBUG = {
    "connectors/core/base/data_processor/data_source_entities_processor.py",
    "connectors/sources/atlassian/confluence_cloud/connector.py",
    "connectors/sources/atlassian/jira_cloud/connector.py",
    "connectors/sources/atlassian/jira_data_center/connector.py",
    "connectors/sources/google/drive/team/connector.py",
    "connectors/sources/microsoft/outlook_individual/connector.py",
    "connectors/sources/nextcloud/connector.py",
}


def test_connector_lines_name_nobody_at_info_and_above(monkeypatch) -> None:
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    monkeypatch.delitem(sys.modules, "log_pii", raising=False)
    import log_pii

    files = [f for d in ("connectors", "ee/permission_sync") for f in (APP / d).rglob("*.py")]
    assert files
    found = [
        f"{file.relative_to(APP)}:{hit['line']} {hit['expr']}"
        for file in files
        for hit in log_pii.scan(file.read_text(encoding="utf-8"))
        if hit["cls"] in log_pii.GATED and not hit["ok"]
        and (hit["level"] != "debug" or str(file.relative_to(APP)) in CLEAN_AT_DEBUG)
    ]
    assert found == []
