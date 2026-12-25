"""One conformance case per connector attribute adapter. A new adapter adds its case here; the guard test in
``test_adapter_conformance.py`` fails for any ``AttributeSource`` in ``app/`` without one."""

from __future__ import annotations

import copy
from typing import Any

from app.connectors.sources.atlassian.jira.custom_attributes import (
    SOURCE as JIRA_SOURCE,
)
from tests.unit.connectors.attributes.conformance import ConformanceCase, World
from tests.unit.connectors.attributes.fakes import fake_case
from tests.unit.connectors.sources.atlassian.jira.test_custom_attributes_golden import (
    FIELD_LIST,
    ISSUES,
)

_JIRA_ATTRIBUTE_IDS = frozenset({
    "customfield_10016", "customfield_10040", "customfield_10041", "customfield_10050", "customfield_10051",
    "customfield_10052", "customfield_10053", "customfield_10057", "customfield_10060", "customfield_10063",
    "customfield_10064", "customfield_10300", "customfield_x",
})


def _jira_renamed(definitions: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out = []
    for raw in definitions:
        d = dict(raw)
        for name in ("name", "untranslatedName"):
            if str(d.get(name) or "").strip():
                d[name] = f"{d[name]} (renamed)"
        out.append(d)
    return out


def _jira_other(value: Any) -> Any:  # noqa: ANN401
    if isinstance(value, dict):
        return {**value, "value": f"twin-{value.get('value') or value.get('name')}"}
    if isinstance(value, list):
        return [_jira_other(v) for v in value if v not in (None, "")] or ["twin"]
    if isinstance(value, (int, float)):
        return value + 1_000
    if isinstance(value, str) and value[:4].isdigit():
        return "1999-12-31"
    return f"twin-{value}" if value else value


def _jira_twin(world: World, field_ids: frozenset[str]) -> World:
    definitions, records = copy.deepcopy(world)
    for d in definitions:
        if d.get("id") in field_ids:
            d["name"] = f"Twin {d['id']} label"
    for i, record in enumerate(records):
        for fid in field_ids & set(record):
            if i == 0:
                del record[fid]
            else:
                record[fid] = _jira_other(record[fid])
    return definitions, records


JIRA = ConformanceCase(
    name="jira", source=JIRA_SOURCE, definitions=[f for f in FIELD_LIST if isinstance(f, dict)], records=ISSUES,
    attribute_ids=_JIRA_ATTRIBUTE_IDS, renamed=_jira_renamed, twin=_jira_twin, connector_id="jira-site-1",
    connector_name="JIRA",
)

#: Every adapter in ``app/`` by its class name, plus the test fake that shows the suite passes on two audiences.
CASES: dict[str, ConformanceCase] = {
    "JiraAttributeSource": JIRA,
    "FakeTicketsSource": fake_case(),
}
