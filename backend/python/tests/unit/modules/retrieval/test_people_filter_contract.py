"""The people filter is held to the same numbers and names in OpenAPI, Node and Python."""

import re
from pathlib import Path

from app.modules.retrieval import filter_schema
from app.modules.retrieval.person_roles import ROLE_NAMES
from tests.support.openapi_spec import openapi_spec

_NODE_SRC = Path(__file__).resolve().parents[4].parent / "nodejs" / "apps" / "src"
_REQUEST_FILTERS = (_NODE_SRC / "libs" / "validators" / "request-filters.ts").read_text(encoding="utf-8")


def _node_number(name: str) -> int:
    match = re.search(rf"^(?:export )?const {name} = (\d+);", _REQUEST_FILTERS, re.M)
    assert match is not None, name
    return int(match.group(1))


def _node_list(file: str, name: str) -> list[str]:
    source = (_NODE_SRC / "libs" / "validators" / file).read_text(encoding="utf-8")
    block = re.search(rf"export const {name} = \[(.*?)\] as const;", source, re.S)
    assert block is not None
    return re.findall(r"'([a-z_]+)'", block.group(1))


def test_openapi_enums_equal_the_registries() -> None:
    schemas = openapi_spec()["components"]["schemas"]
    assert schemas["PeopleFilterClause"]["properties"]["roles"]["items"]["enum"] == _node_list("person-roles.ts", "PERSON_ROLES")
    assert schemas["PeopleFilterClause"]["properties"]["roles"]["items"]["enum"] == list(ROLE_NAMES)


def _request_filters() -> str:
    # The chat routes and a durable run's input share this schema.
    return (_NODE_SRC / "libs" / "validators" / "request-filters.ts").read_text(encoding="utf-8")


def test_applied_filters_people_equal_the_registry_and_limits() -> None:
    # The replay copy of a people clause (appliedFilters) is generated into the SDKs as well, so it is pinned too.
    applied = openapi_spec()["components"]["schemas"]["AppliedFilters"]["properties"]["people"]
    clause = applied["items"]["properties"]
    assert clause["roles"]["items"]["enum"] == list(ROLE_NAMES), "AppliedFilters.people[].roles enum is stale"
    assert clause["roles"]["maxItems"] == len(ROLE_NAMES)
    assert applied["maxItems"] == filter_schema.MAX_PEOPLE_CLAUSES
    assert clause["ids"]["maxItems"] == filter_schema.MAX_CLAUSE_ENTRIES
    assert clause["ids"]["items"]["maxLength"] == filter_schema.MAX_PERSON_ID_LENGTH
    node = re.search(r"const appliedPeopleClauseSchema = z\.object\(\{(.*?)\}\);", _request_filters(), re.S)
    assert node is not None
    assert "z.enum(PERSON_ROLES)).max(PERSON_ROLES.length)" in node.group(1)
    assert "z.string().min(1).max(MAX_PERSON_ID_LENGTH)" in node.group(1)


def test_openapi_limits_equal_the_code() -> None:
    spec = openapi_spec()["components"]["schemas"]
    clause = spec["PeopleFilterClause"]["properties"]
    people = spec["Filters"]["properties"]["people"]

    assert people["maxItems"] == _node_number("MAX_PEOPLE_CLAUSES") == filter_schema.MAX_PEOPLE_CLAUSES == 5
    assert people["minItems"] == clause["roles"]["minItems"] == 1
    assert clause["roles"]["maxItems"] == len(ROLE_NAMES) == 12
    assert clause["ids"]["maxItems"] == clause["emails"]["maxItems"] == _node_number("MAX_CLAUSE_ENTRIES") == filter_schema.MAX_CLAUSE_ENTRIES == 20
    assert clause["ids"]["items"]["maxLength"] == _node_number("MAX_PERSON_ID_LENGTH") == filter_schema.MAX_PERSON_ID_LENGTH == 256
    assert clause["emails"]["items"]["maxLength"] == _node_number("MAX_EMAIL_LENGTH") == filter_schema.MAX_EMAIL_LENGTH == 320
    assert re.search(r"MAX_ROLES = PERSON_ROLES\.length", _REQUEST_FILTERS)


def test_the_id_cap_is_the_same_in_node_and_python() -> None:
    assert _node_number("MAX_FILTER_IDS") == filter_schema.MAX_FILTER_IDS == 200
