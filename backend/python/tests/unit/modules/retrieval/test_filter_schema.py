import copy
import json
import re
from pathlib import Path

import pytest
from pydantic import ValidationError

import app.edition_config  # noqa: F401  (loads the route modules in an order that avoids their import cycle)
from app.api.routes.chatbot import ChatQuery
from app.api.routes.search import SearchQuery
from app.modules.retrieval.filter_schema import (
    ALLOWED_REQUEST_FILTER_KEYS,
    PUBLIC_REQUEST_FILTER_KEYS,
    SERVER_SET_REQUEST_FILTER_KEYS,
    validate_people_clauses,
    validate_request_filters,
)
from tests.support.openapi_spec import SPEC, openapi_spec


def test_known_keys_pass_unchanged() -> None:
    filters = {"apps": ["a"], "kb": [], "departments": ["Finance"], "entityFilters": {"name": "x"}, "topics": None}
    assert validate_request_filters(filters) is filters
    assert validate_request_filters(None) is None


def test_unknown_key_lists_allowed_keys() -> None:
    with pytest.raises(ValueError) as exc:
        validate_request_filters({"status": ["open"], "connectors": [], "apps": []})
    message = str(exc.value)
    assert "Unknown filter key(s): connectors, status" in message
    assert all(key in message for key in ALLOWED_REQUEST_FILTER_KEYS)


@pytest.mark.parametrize("filters", [{"apps": "a"}, {"departments": [1]}, {"entityFilters": ["x"]}])
def test_wrong_type_is_refused(filters) -> None:
    with pytest.raises(ValueError, match="must be"):
        validate_request_filters(filters)


@pytest.mark.parametrize("model", [ChatQuery, SearchQuery])
def test_request_models_refuse_unknown_filter(model) -> None:
    with pytest.raises(ValidationError, match="Allowed keys"):
        model(query="q", filters={"connectors": ["x"]})
    assert model(query="q", filters={"apps": ["a"]}).filters == {"apps": ["a"]}


def test_keys_match_openapi_filters_schema() -> None:
    if not SPEC.exists():
        pytest.skip("OpenAPI spec not in this checkout")
    spec = openapi_spec()
    documented = set(spec["components"]["schemas"]["Filters"]["properties"]) - {"where"}
    assert documented == set(PUBLIC_REQUEST_FILTER_KEYS)
    assert set(PUBLIC_REQUEST_FILTER_KEYS) <= set(ALLOWED_REQUEST_FILTER_KEYS)


def test_server_injected_keys_ride_outside_client_filters() -> None:
    # Node sends project bounds as top-level fields; strictScope also rides at the top level.
    query = ChatQuery(query="q", filters={"apps": []}, strictScope=True, allowedFilters={"projectApps": ["a"]})
    assert query.allowedFilters == {"projectApps": ["a"]}


def test_strict_scope_is_an_internal_boolean_key() -> None:
    # The service puts it into the filters of its own follow-up searches (an "outside dates" search), so its
    # own validator must accept it; it is not a public key, and only a boolean is accepted.
    filters = {"apps": ["a"], "strictScope": True}
    assert validate_request_filters(filters) is filters
    assert "strictScope" not in PUBLIC_REQUEST_FILTER_KEYS
    with pytest.raises(ValueError, match="strictScope"):
        validate_request_filters({"strictScope": "yes"})
    assert SearchQuery(query="q", filters=filters).filters == filters


def test_server_set_bounds_are_accepted_so_the_route_can_drop_them() -> None:
    # A client that sends a bound the server sets itself is not refused; the retrieval entry points drop it.
    filters = {"apps": ["a"], "connectionApps": ["x"], "allowedApps": ["y"], "selectionApps": ["z"]}
    assert validate_request_filters(filters) is filters
    assert not set(SERVER_SET_REQUEST_FILTER_KEYS) & set(ALLOWED_REQUEST_FILTER_KEYS)
    with pytest.raises(ValueError, match="must be"):
        validate_request_filters({"connectionApps": "x"})


_CASES = json.loads(
    (Path(__file__).resolve().parents[4].parent / "nodejs" / "apps" / "tests" / "contract" / "people-filter-cases.json")
    .read_text(encoding="utf-8")
)


def test_people_case_table_is_large_enough() -> None:
    assert len(_CASES) >= 30
    assert len({c["name"] for c in _CASES}) == len(_CASES)


@pytest.mark.parametrize("case", _CASES, ids=[c["name"] for c in _CASES])
def test_people_cases_match_shared_table(case: dict) -> None:
    filters = copy.deepcopy(case["filters"])
    # A row the two services rule on differently on purpose carries the query service's verdict and a note.
    if case.get("pythonValid", case["valid"]):
        result = validate_request_filters(filters)
        if "normalized" in case and "pythonValid" not in case:
            assert result == case["normalized"]
        return
    with pytest.raises(ValueError) as exc:
        validate_request_filters(filters)
    message = str(exc.value)
    assert re.match(re.escape(case["field"]) + r"( |:|$)", message), message
    if "mustNotContain" in case:
        assert case["mustNotContain"] not in message


def test_rows_that_differ_on_purpose_say_why() -> None:
    for case in _CASES:
        if "pythonValid" in case:
            assert case["pythonValid"] != case["valid"] and case.get("note"), case["name"]


def test_refusal_never_echoes_the_value() -> None:
    for filters in (
        {"people": [{"roles": ["author"], "emails": ["SECRET-VALUE"]}]},
        {"people": [{"roles": ["SECRET-ROLE"], "self": True}]},
        {"people": [{"roles": ["author"], "self": True, "SECRET-KEY": 1}]},
    ):
        with pytest.raises(ValueError) as exc:
            validate_request_filters(filters)
        assert "SECRET" not in str(exc.value)


def test_a_projects_200_sources_and_a_person_are_not_refused() -> None:
    # A project may list 200 sources, which the gateway adds to a chat or search in it after counting what the caller
    # picked (a person here): the two are not counted together.
    project = {"apps": [f"a{i}" for i in range(150)], "records": [f"r{i}" for i in range(50)], "strictScope": True}
    filters = {**project, "people": [{"roles": ["author"], "ids": ["p1"]}]}
    assert validate_request_filters(filters) is filters


def test_self_is_a_boolean_only() -> None:
    for value in ("u-123", "true", 1, 0, None, {}, []):
        with pytest.raises(ValueError, match=r"filters\.people\[0\]\.self"):
            validate_people_clauses([{"roles": ["author"], "self": value}])
    assert validate_people_clauses([{"roles": ["author"], "self": True}]) == [{"roles": ["author"], "self": True}]


def test_standalone_validators_normalise() -> None:
    assert validate_people_clauses([{"roles": ["Author"], "emails": [" A@X.io "]}]) == [
        {"roles": ["author"], "emails": ["a@x.io"]}
    ]


def test_people_reach_the_request_models_normalised() -> None:
    filters = {"people": [{"roles": ["Author"], "self": True}]}
    expected = {"people": [{"roles": ["author"], "self": True}]}
    for model in (ChatQuery, SearchQuery):
        assert model(query="q", filters=copy.deepcopy(filters)).filters == expected
    with pytest.raises(ValidationError, match=r"filters\.people\[0\]\.roles"):
        SearchQuery(query="q", filters={"people": [{"roles": [], "self": True}]})


def test_agent_and_grep_request_models_take_people() -> None:
    from app.api.routes.agent import ChatQuery as AgentChatQuery
    from app.api.routes.knowledge_search import GrepQuery

    filters = {"people": [{"roles": ["Author"], "emails": [" A@X.io "]}]}
    expected = {"people": [{"roles": ["author"], "emails": ["a@x.io"]}]}
    assert AgentChatQuery(query="q", filters=copy.deepcopy(filters)).filters == expected
    assert GrepQuery(pattern="x", filters=copy.deepcopy(filters)).filters == expected
    for model, extra in ((AgentChatQuery, {"query": "q"}), (GrepQuery, {"pattern": "x"})):
        with pytest.raises(ValidationError, match=r"filters\.people\[0\]"):
            model(**extra, filters={"people": [{"roles": ["author"]}]})
        # ``types`` is not a filter key.
        with pytest.raises(ValidationError, match="Unknown filter key"):
            model(**extra, filters={"types": ["pdf"]})
