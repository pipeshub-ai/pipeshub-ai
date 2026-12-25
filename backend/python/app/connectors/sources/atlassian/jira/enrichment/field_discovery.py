from __future__ import annotations

import time
from typing import Any

from app.connectors.sources.atlassian.jira.enrichment.field_registry import (
    CUSTOM_FIELD_SCHEMAS,
    SKIPPED_CUSTOM_SCHEMAS,
)
from app.config.constants.http_status_code import HttpStatusCode
from app.sources.external.jira.jira import JiraDataSource
from app.utils.logger import create_logger

logger = create_logger("jira_field_discovery")

# connector_id -> (monotonic time stored, ids). Entries expire so renamed or
# recreated fields are picked up without a restart.
_discovery_cache: dict[str, tuple[float, dict[str, list[str]]]] = {}
DISCOVERY_TTL_S = 24 * 3600.0


def _field_schema_custom(field_def: dict[str, Any]) -> str | None:
    schema = field_def.get("schema") or {}
    custom = schema.get("custom")
    return str(custom) if custom else None


def _matches_schema_rule(field_def: dict[str, Any], rule: str | dict[str, Any]) -> bool:
    if isinstance(rule, str):
        return _field_schema_custom(field_def) == rule
    schema_custom = rule.get("schema")
    if _field_schema_custom(field_def) != schema_custom:
        return False
    name_in = rule.get("name_in")
    if name_in:
        name = field_def.get("name") or field_def.get("untranslatedName") or ""
        return name in name_in
    return True


def _parse_fields_response(payload: Any) -> list[dict[str, Any]]:
    if isinstance(payload, list):
        return [f for f in payload if isinstance(f, dict)]
    return []


async def discover_custom_field_ids(
    data_source: JiraDataSource,
    *,
    is_cloud: bool,
    connector_id: str,
) -> dict[str, list[str]]:
    """Map CUSTOM_FIELD_SCHEMAS keys to every matching ``customfield_XXXXX`` id for this connector.

    ``filled_field_ids`` picks the one an issue fills."""
    cached = _discovery_cache.get(connector_id)
    if cached is not None and time.monotonic() - cached[0] < DISCOVERY_TTL_S:
        return cached[1]

    if is_cloud:
        response = await data_source.get_fields()
    else:
        response = await data_source.get_fields_v2()

    if response.status != HttpStatusCode.OK.value:
        logger.warning(
            "Jira field discovery failed for connector %s: HTTP %s",
            connector_id,
            response.status,
        )
        # Keep the stale mapping (timestamp untouched, so the next call retries).
        return cached[1] if cached is not None else {}

    fields_list = _parse_fields_response(response.json())
    discovered = custom_field_ids_by_key(fields_list)

    _discovery_cache[connector_id] = (time.monotonic(), discovered)
    return discovered


def custom_field_ids_by_key(
    fields_list: list[dict[str, Any]],
    keys: tuple[str, ...] | None = None,
) -> dict[str, list[str]]:
    """Every field matching each CUSTOM_FIELD_SCHEMAS key, in the order Jira lists them.

    A site can have more than one match (Story Points on company-managed projects
    and Story point estimate on team-managed ones), and an issue fills only one.
    """
    found: dict[str, list[str]] = {}
    for registry_key, rules in CUSTOM_FIELD_SCHEMAS.items():
        if keys is not None and registry_key not in keys:
            continue
        rule_list = rules if isinstance(rules, list) else [rules]
        for field_def in fields_list:
            if not isinstance(field_def, dict):
                continue
            schema_custom = _field_schema_custom(field_def)
            if not schema_custom or schema_custom in SKIPPED_CUSTOM_SCHEMAS:
                continue
            if any(_matches_schema_rule(field_def, rule) for rule in rule_list):
                field_id = field_def.get("id") or field_def.get("key")
                if field_id and str(field_id) not in found.get(registry_key, []):
                    found.setdefault(registry_key, []).append(str(field_id))
    return found


def filled_field_ids(issue: dict[str, Any], field_ids: dict[str, list[str]]) -> dict[str, str]:
    """For each registry key, the first of its fields that this issue fills, else the first.

    A site can have two fields of one name, one of them never used."""
    values = issue.get("fields") or {}
    return {
        key: next((i for i in ids if values.get(i) not in (None, "", [])), ids[0])
        for key, ids in field_ids.items() if ids
    }
