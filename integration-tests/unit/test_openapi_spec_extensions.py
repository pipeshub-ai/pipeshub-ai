"""The spec a body is checked against takes a downstream build's spec files, merged as the app merges them, and no
extension may reopen an object the shared spec closes (response-validation/helper/openapi_schema_validator.py)."""

from __future__ import annotations

import copy
import sys
import textwrap
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "response-validation" / "helper") not in sys.path:
    sys.path.insert(0, str(ROOT / "response-validation" / "helper"))

import openapi_schema_validator as validator

from helper import suite_extensions

pytestmark = pytest.mark.unit

# A createAgent body as the shared agent service returns it (backend/python app/modules/agents/service).
CREATED = {
    "status": "success",
    "message": "Agent created successfully",
    "agent": {
        "_key": "108fab95-b95f-4e3a-ae35-29f87da4790d",
        "name": "Offer drafter",
        "description": "AI agent for task automation",
        "startMessage": "Hello! How can I help you today?",
        "systemPrompt": "You are a workplace productivity assistant. Help users with their connected work tools.",
        "instructions": None,
        "models": [],
        "tags": [],
        "webSearch": None,
        "defaultReasoningEffort": None,
        "apiToolsetTools": [],
        "isActive": True,
        "isServiceAccount": False,
        "serviceAccountUserId": None,
        "sendUserContext": True,
        "createdBy": "u-alice",
        "updatedBy": None,
        "createdAtTimestamp": 1795182801853,
        "updatedAtTimestamp": 1795182801853,
        "isDeleted": False,
        "toolsets": [],
        "mcpServers": [],
        "knowledge": [],
        "skills": [],
    },
    "warnings": None,
}


def _with_agent_fields(**fields: Any) -> dict[str, Any]:
    body = copy.deepcopy(CREATED)
    body["agent"].update(fields)
    return body


def _check(monkeypatch: pytest.MonkeyPatch, doc: dict[str, Any], body: dict[str, Any]) -> None:
    monkeypatch.setattr(validator, "load_openapi_document", lambda: doc)
    validator.assert_response_matches_openapi_operation(body, "createAgent", status_code="201")


def _shared_spec() -> dict[str, Any]:
    with validator._OPENAPI_PATH.open(encoding="utf-8") as fh:
        return yaml.safe_load(fh)


def _fragment(tmp_path: Path, body: str) -> Path:
    path = tmp_path / "fragment.yaml"
    path.write_text(textwrap.dedent(body), encoding="utf-8")
    return path


def test_the_spec_files_an_extension_lists_exist() -> None:
    overlays, fragments = validator._extension_spec_files()
    assert [p for p in (*overlays, *fragments) if not p.is_file()] == []


def test_without_an_extension_the_shared_spec_is_used_as_written(tmp_path: Path) -> None:
    assert suite_extensions.modules("openapi_schema_validator", tmp_path) == []
    shared = _shared_spec()
    assert validator.merged_spec(shared, [], []) == shared


def test_a_create_response_matches_the_spec_this_tree_serves(monkeypatch: pytest.MonkeyPatch) -> None:
    _check(monkeypatch, validator.load_openapi_document(), CREATED)


def test_a_field_no_spec_names_still_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    for doc in (_shared_spec(), validator.load_openapi_document()):
        with pytest.raises(AssertionError, match="Additional properties are not allowed"):
            _check(monkeypatch, doc, _with_agent_fields(surprise="x"))


def test_a_fragment_adds_fields_to_a_closed_object(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    fragment = _fragment(tmp_path, """
        components:
          schemas:
            AgentCreateResponseAgent:
              properties:
                nickname:
                  type: string
    """)
    shared = _shared_spec()
    merged = validator.merged_spec(shared, [], [fragment])

    _check(monkeypatch, merged, _with_agent_fields(nickname="drafter"))
    with pytest.raises(AssertionError, match="Additional properties are not allowed"):
        _check(monkeypatch, merged, _with_agent_fields(nickname="drafter", surprise="x"))
    with pytest.raises(AssertionError, match="Additional properties are not allowed"):
        _check(monkeypatch, shared, _with_agent_fields(nickname="drafter"))


@pytest.mark.parametrize("value", ["true", "{}", "null"])
def test_an_extension_may_not_reopen_a_closed_object(tmp_path: Path, value: str) -> None:
    fragment = _fragment(tmp_path, f"""
        components:
          schemas:
            AgentCreateResponseAgent:
              additionalProperties: {value}
    """)
    with pytest.raises(ValueError, match="loosens additionalProperties at components/schemas/AgentCreateResponseAgent"):
        validator.merged_spec(_shared_spec(), [], [fragment])
    with pytest.raises(ValueError, match="loosens additionalProperties"):
        validator.merged_spec(_shared_spec(), [fragment], [])


@pytest.mark.parametrize("closed, ok", [(True, True), (False, False)], ids=["to_a_closed_schema", "to_an_open_schema"])
def test_a_closed_object_may_become_a_reference_only_to_a_closed_schema(tmp_path: Path, closed: bool, ok: bool) -> None:
    """A fragment that replaces a closed object with a ``$ref`` keeps it closed when the schema it names is closed."""
    closing = "additionalProperties: false" if closed else ""
    fragment = _fragment(tmp_path, f"""
        components:
          schemas:
            AgentCreateResponseAgent:
              $ref: '#/components/schemas/AgentCreateResponseAgentWider'
              type: null
              additionalProperties: null
              properties: null
            AgentCreateResponseAgentWider:
              type: object
              {closing}
              properties:
                nickname:
                  type: string
    """)
    if ok:
        validator.merged_spec(_shared_spec(), [], [fragment])
    else:
        with pytest.raises(ValueError, match="loosens additionalProperties at components/schemas/AgentCreateResponseAgent"):
            validator.merged_spec(_shared_spec(), [], [fragment])


@pytest.mark.parametrize("decoded_closed, ok", [(False, False), (True, True)], ids=["decodes_to_open", "decodes_to_closed"])
def test_a_reference_fragment_is_percent_decoded_as_the_validator_decodes_it(
    tmp_path: Path, decoded_closed: bool, ok: bool
) -> None:
    """``a%25b`` names the ``a%b`` schema, as ``referencing`` resolves it when a body is checked."""
    fragment = _fragment(tmp_path, f"""
        components:
          schemas:
            AgentCreateResponseAgent:
              $ref: '#/components/schemas/Wrapper/properties/a%25b'
              type: null
              additionalProperties: null
              properties: null
            Wrapper:
              properties:
                a%b:
                  type: object
                  additionalProperties: {'false' if decoded_closed else 'true'}
                a%25b:
                  type: object
                  additionalProperties: {'true' if decoded_closed else 'false'}
    """)
    if ok:
        validator.merged_spec(_shared_spec(), [], [fragment])
    else:
        with pytest.raises(ValueError, match="loosens additionalProperties at components/schemas/AgentCreateResponseAgent"):
            validator.merged_spec(_shared_spec(), [], [fragment])


@pytest.mark.parametrize(
    "schemas, ok",
    [
        ("Loop: {$ref: '#/components/schemas/Loop', additionalProperties: false}", False),
        ("Loop: {$ref: '#/components/schemas/B'}\nB: {$ref: '#/components/schemas/Loop', additionalProperties: false}", False),
        ("Loop: {$ref: '#/components/schemas/B'}\nB: {type: object, additionalProperties: false}", True),
    ],
    ids=["self_cycle_with_closed_sibling", "two_step_cycle_with_closed_sibling", "chain_to_a_closed_schema"],
)
def test_a_reference_cycle_is_not_closed(tmp_path: Path, schemas: str, ok: bool) -> None:
    """Draft 7 ignores keywords beside ``$ref``, so a cycle never reaches its ``additionalProperties: false`` and
    validating a body against it recurses without end."""
    fragment = _fragment(tmp_path, """
        components:
          schemas:
            AgentCreateResponseAgent:
              $ref: '#/components/schemas/Loop'
              type: null
              additionalProperties: null
              properties: null
""" + textwrap.indent(schemas, " " * 12) + "\n")
    if ok:
        validator.merged_spec(_shared_spec(), [], [fragment])
    else:
        with pytest.raises(ValueError, match="loosens additionalProperties at components/schemas/AgentCreateResponseAgent"):
            validator.merged_spec(_shared_spec(), [], [fragment])


@pytest.mark.parametrize(
    "agent, schemas, ok",
    [
        ("{$ref: '#/components/schemas/Open', additionalProperties: false}", "Open: {type: object}", False),
        ("{$ref: '#', additionalProperties: false}", "", False),
        ("{$ref: 'other.yaml#/components/schemas/Closed', additionalProperties: false}", "", False),
        ("{$ref: '#/components/schemas/a%25b'}", "a%b: {$ref: '#', additionalProperties: false}", False),
        (
            "{$ref: '#/components/schemas/Closed', additionalProperties: false}",
            "Closed: {type: object, additionalProperties: false}",
            True,
        ),
        (
            "{$ref: '#/components/schemas/Wrapper/allOf/0', additionalProperties: false}",
            "Wrapper: {allOf: [{type: object, additionalProperties: false}]}",
            True,
        ),
        (
            "{$ref: '#/components/schemas/Wrapper/allOf/0', additionalProperties: false}",
            "Wrapper: {allOf: [{type: object}]}",
            False,
        ),
        (
            "{$ref: '#/components/schemas/Wrapper/allOf/x', additionalProperties: false}",
            "Wrapper: {allOf: [{type: object, additionalProperties: false}]}",
            False,
        ),
    ],
    ids=["beside_a_ref_to_an_open_schema", "beside_a_ref_to_the_root", "beside_a_ref_to_another_file",
         "beside_a_root_ref_reached_by_a_decoded_pointer", "beside_a_ref_to_a_closed_schema",
         "beside_a_ref_to_a_closed_list_item", "beside_a_ref_to_an_open_list_item", "beside_a_non_numeric_list_token"],
)
def test_keywords_beside_a_reference_do_not_close_it(tmp_path: Path, agent: str, schemas: str, ok: bool) -> None:
    """Draft 7 ignores keywords beside ``$ref``: only the schema the chain ends at decides, and a reference the check
    cannot follow (``#`` itself, another document) is not closed."""
    doc: dict[str, Any] = {"components": {"schemas": yaml.safe_load(schemas) or {}}}
    doc["components"]["schemas"]["AgentCreateResponseAgent"] = {"type": None, "properties": None, **yaml.safe_load(agent)}
    fragment = tmp_path / "fragment.yaml"
    fragment.write_text(yaml.safe_dump(doc), encoding="utf-8")
    if ok:
        validator.merged_spec(_shared_spec(), [], [fragment])
    else:
        with pytest.raises(ValueError, match="loosens additionalProperties at components/schemas/AgentCreateResponseAgent"):
            validator.merged_spec(_shared_spec(), [], [fragment])


def test_overlays_and_fragments_merge_as_the_app_merges_them() -> None:
    target: dict[str, Any] = {"a": {"list": [1, 2], "keep": "x"}, "s": "old"}
    validator.merge_overlay(target, {"a": {"list": [2, 3]}, "s": "new"})
    assert target == {"a": {"list": [1, 2, 3], "keep": "x"}, "s": "new"}

    base = {"tags": [{"name": "A", "description": "a"}, {"name": "B"}], "gone": 1, "obj": {"list": [1], "x": 1}}
    merged = validator.merge_fragment(base, {"tags": [{"name": "A", "description": "A2"}, {"name": "C"}], "gone": None, "obj": {"list": [2]}})
    assert merged == {"tags": [{"name": "A", "description": "A2"}, {"name": "B"}, {"name": "C"}], "obj": {"list": [2], "x": 1}}
    assert base["gone"] == 1
