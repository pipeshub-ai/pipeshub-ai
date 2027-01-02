"""One conformance case per connector attribute adapter. A new adapter adds its case here; the guard test in
``test_adapter_conformance.py`` fails for any ``AttributeSource`` in ``app/`` without one."""

from __future__ import annotations

import copy
from typing import Any

from app.connectors.sources.atlassian.jira.custom_attributes import (
    SOURCE as JIRA_SOURCE,
)
from app.connectors.sources.github.issue_labels import SOURCE as GITHUB_SOURCE
from app.connectors.sources.google.common.drive_label_attributes import (
    SOURCE as DRIVE_LABELS_SOURCE,
)
from app.connectors.sources.linear.label_groups import (
    GUEST,
    MEMBER,
    group_definitions,
)
from app.connectors.sources.linear.label_groups import SOURCE as LINEAR_SOURCE
from app.connectors.sources.notion.property_attributes import (
    SOURCE as NOTION_SOURCE,
)
from app.connectors.sources.salesforce.custom_fields import SOURCE as SALESFORCE_SOURCE
from app.connectors.sources.zendesk.custom_fields import SOURCE as ZENDESK_SOURCE
from tests.unit.connectors.attributes import (
    drive_labels_world,
    github_world,
    notion_world,
    salesforce_world,
    zendesk_world,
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


def _linear_label(label_id: str, name: str, *, parent: str = "", team: str = "", group: bool = False) -> dict[str, Any]:
    return {"id": label_id, "name": name, "isGroup": group, "archivedAt": None,
            "parent": {"id": parent} if parent else None, "team": {"id": team} if team else None}


def _linear_renamed(definitions: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [{**d, "name": f"{d['name']} (renamed)",
             "options": [{**o, "name": f"{o['name']} (renamed)"} for o in d["options"]]} for d in definitions]


def _linear_twin(world: World, field_ids: frozenset[str]) -> World:
    definitions, records = copy.deepcopy(world)
    for d in definitions:
        if d["id"] in field_ids:
            d["name"] = f"Twin {d['id']} label"
            d["options"] = [{**o, "id": f"twin-{o['id']}", "name": f"Twin {o['name']}"} for o in d["options"]]
    for i, record in enumerate(records):
        for fid in field_ids & set(record):
            if i == 0:
                del record[fid]
            else:
                record[fid] = [f"twin-{v}" for v in record[fid]]
    return definitions, records


#: Shown to a team's readers, so not known to be shown to every reader of the connector.
_LINEAR_HIDDEN = frozenset({"g-team", "g-mixed", "g-same-name"})

LINEAR = ConformanceCase(
    name="linear", source=LINEAR_SOURCE,
    definitions=group_definitions([
        _linear_label("g-severity", "Severity", group=True), _linear_label("s1", "S1", parent="g-severity"),
        _linear_label("s2", "S2", parent="g-severity"), _linear_label("g-area", "Area", group=True),
        _linear_label("web", "Web", parent="g-area"), _linear_label("g-empty", "Unused", group=True),
        _linear_label("g-team", "Rollout", team="team-1", group=True),
        _linear_label("beta", "Beta", parent="g-team", team="team-1"),
        _linear_label("g-mixed", "Risk", group=True), _linear_label("high", "High", parent="g-mixed", team="team-1"),
        # one name on two ids: a team's own group beside the workspace's
        _linear_label("g-same-name", "Severity", team="team-1", group=True),
        _linear_label("s1-team", "S1", parent="g-same-name", team="team-1"), _linear_label("plain", "Plain"),
    ]),
    # An issue's labels by group, as ``label_groups.issue_groups`` gives them.
    records=[
        {"g-severity": ["s1"], "g-team": ["beta"], "g-mixed": ["high"], "g-same-name": ["s1-team"]},
        {"g-severity": ["s1", "s2"], "g-area": ["web"], "g-team": ["beta"], "g-mixed": ["high"]},
        {},
    ],
    attribute_ids=frozenset({"g-severity", "g-area", "g-empty"}) | _LINEAR_HIDDEN,
    renamed=_linear_renamed, twin=_linear_twin, hidden={MEMBER: _LINEAR_HIDDEN, GUEST: _LINEAR_HIDDEN},
    connector_id="linear-workspace-1", connector_name="LINEAR",
)

GITHUB = ConformanceCase(
    name="github", source=GITHUB_SOURCE, definitions=github_world.REPOSITORIES, records=github_world.ISSUES,
    attribute_ids=github_world.ATTRIBUTE_IDS, renamed=github_world.renamed, twin=github_world.twin,
    hidden=github_world.HIDDEN, connector_id="github-personal-1", connector_name="GITHUB",
)

SALESFORCE = ConformanceCase(
    name="salesforce", source=SALESFORCE_SOURCE, definitions=salesforce_world.DESCRIBE_FIELDS,
    records=salesforce_world.ROWS, attribute_ids=salesforce_world.ATTRIBUTE_IDS, renamed=salesforce_world.renamed,
    twin=salesforce_world.twin, hidden=salesforce_world.HIDDEN, connector_id="salesforce-org-1",
    connector_name="SALESFORCE", every_field_restricted=True,
)

NOTION = ConformanceCase(
    name="notion", source=NOTION_SOURCE, definitions=notion_world.DEFINITIONS, records=notion_world.ROWS,
    attribute_ids=notion_world.ATTRIBUTE_IDS, renamed=notion_world.renamed, twin=notion_world.twin,
    hidden=notion_world.HIDDEN, connector_id="notion-workspace-1", connector_name="NOTION", every_field_restricted=True,
)

DRIVE_LABELS = ConformanceCase(
    name="drive_labels", source=DRIVE_LABELS_SOURCE, definitions=drive_labels_world.DEFINITIONS,
    records=drive_labels_world.FILES, attribute_ids=drive_labels_world.ATTRIBUTE_IDS,
    renamed=drive_labels_world.renamed, twin=drive_labels_world.twin, hidden=drive_labels_world.HIDDEN,
    connector_id="drive-1", connector_name="DRIVE WORKSPACE", every_field_restricted=True,
)

ZENDESK = ConformanceCase(
    name="zendesk", source=ZENDESK_SOURCE, definitions=zendesk_world.TICKET_FIELDS, records=zendesk_world.TICKETS,
    attribute_ids=zendesk_world.ATTRIBUTE_IDS, renamed=zendesk_world.renamed, twin=zendesk_world.twin,
    hidden=zendesk_world.HIDDEN, connector_id="zendesk-account-1", connector_name="ZENDESK",
)

#: Every adapter in ``app/`` by its class name, plus the test fake that shows the suite passes on two audiences.
CASES: dict[str, ConformanceCase] = {
    "JiraAttributeSource": JIRA,
    "LinearAttributeSource": LINEAR,
    "GitHubLabelsSource": GITHUB,
    "SalesforceAttributeSource": SALESFORCE,
    "NotionAttributeSource": NOTION,
    "ZendeskAttributeSource": ZENDESK,
    "DriveLabelAttributeSource": DRIVE_LABELS,
    "FakeTicketsSource": fake_case(),
}
