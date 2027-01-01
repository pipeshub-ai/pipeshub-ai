"""Generation 1 of the webpages rule: a page's labels with the time they were read, and the first generation the rule has.

The rule ships a release before any writer, so during a rolling deploy an older process and this one write the same
pages. Generation 1 must therefore be the old rule plus one optional property, accept everything an older writer sends,
and never be put back by a later start of a build that has the guard. The bounds are part of the rule.
"""

from __future__ import annotations

import copy
import logging
from typing import Any

import pytest
from jsonschema import Draft4Validator

from app.config.constants.arangodb import CollectionNames
from app.models.page_labels import (
    PAGE_LABEL_MAX_LENGTH,
    PAGE_LABELS_PROPERTY,
    PAGE_LABELS_READ_AT_PROPERTY,
    PAGE_LABELS_STORED_MAX,
)
from app.schema.arango.documents import WEBPAGE_SCHEMA_GENERATION, webpage_record_schema
from app.schema.node_validator import NodeSchemaValidator, SchemaValidationError
from app.services.graph_db.arango.arango_http_provider import TYPED_SCHEMA_GUARDS
from app.services.graph_db.arango.record_schema_guard import (
    RecordSchemaGuard,
    generation_of_schema,
)
from tests.unit.schema.test_record_schema_generation import _hash
from tests.unit.services.graph_db.test_mail_schema_guard import Server, _free_lock

WEBPAGES = CollectionNames.WEBPAGES.value
OLD_PAGE = {"orgId": "org-1", "domain": "https://example.atlassian.net/wiki"}


def _unversioned_schema() -> dict[str, Any]:
    """The rule as it shipped before generation 1, rebuilt from generation 1."""
    schema = copy.deepcopy(webpage_record_schema)
    del schema["rule"]["properties"][PAGE_LABELS_PROPERTY]
    del schema["rule"]["properties"][PAGE_LABELS_READ_AT_PROPERTY]
    del schema["rule"]["anyOf"]
    del schema["rule"]["$comment"]
    return schema


def test_generation_1_is_the_unversioned_rule_plus_the_labels_and_their_read_time_only() -> None:
    old = _unversioned_schema()
    assert old["rule"]["properties"] == {"orgId": {"type": "string"}, "domain": {"type": ["string", "null"]}}
    assert old["rule"]["additionalProperties"] is False and old["level"] == "strict"
    assert set(webpage_record_schema["rule"]["properties"]) - set(old["rule"]["properties"]) == {
        PAGE_LABELS_PROPERTY, PAGE_LABELS_READ_AT_PROPERTY}
    assert "required" not in webpage_record_schema["rule"], "an older writer's page holds no labels"
    assert generation_of_schema(old) == 0 and generation_of_schema(webpage_record_schema) == WEBPAGE_SCHEMA_GENERATION == 1
    assert _hash(webpage_record_schema) != _hash(old)


def test_the_webpages_rule_is_applied_by_generation_through_a_guard() -> None:
    """Without a row the last process to start wins: an older start puts the narrow rule back and every later update of
    a page that holds labels is refused."""
    rows = {name: (schema, generation) for name, schema, generation in TYPED_SCHEMA_GUARDS}
    assert rows[WEBPAGES] == (webpage_record_schema, WEBPAGE_SCHEMA_GENERATION)


class TestAcrossARollingDeploy:
    def test_an_older_writers_page_is_accepted(self) -> None:
        assert Draft4Validator(webpage_record_schema["rule"]).is_valid(OLD_PAGE)

    def test_a_page_with_labels_is_accepted_and_the_older_rule_would_refuse_it(self) -> None:
        page = {**OLD_PAGE, PAGE_LABELS_PROPERTY: ["release-notes"], PAGE_LABELS_READ_AT_PROPERTY: 1_767_225_600_000}
        assert Draft4Validator(webpage_record_schema["rule"]).is_valid(page)
        assert not Draft4Validator(_unversioned_schema()["rule"]).is_valid(page)


class TestTheGuardKeepsGeneration1:
    def _guard(self, server: Server, schema: dict[str, Any], generation: int) -> RecordSchemaGuard:
        return RecordSchemaGuard(
            server, logging.getLogger("test"), schema=schema, generation=generation, collection=WEBPAGES,
            lock_factory=_free_lock,
        )

    async def test_the_generation_1_guard_widens_the_unversioned_rule(self) -> None:
        server = Server(**{WEBPAGES: _unversioned_schema()})
        assert await self._guard(server, webpage_record_schema, WEBPAGE_SCHEMA_GENERATION).ensure_wide("start") is True
        assert server.live[WEBPAGES] is webpage_record_schema and server.puts == [WEBPAGES]

    async def test_a_second_start_leaves_generation_1_in_place(self) -> None:
        server = Server(**{WEBPAGES: webpage_record_schema})
        assert await self._guard(server, webpage_record_schema, WEBPAGE_SCHEMA_GENERATION).ensure_wide("poll") is False
        assert server.puts == []

    def test_a_refusal_by_the_narrow_rule_is_this_guards(self) -> None:
        guard = self._guard(Server(), webpage_record_schema, WEBPAGE_SCHEMA_GENERATION)
        assert guard.refused_by(Exception('{"errorNum":1620,"errorMessage":"Document does not match the webpage record schema."}'))
        assert not guard.refused_by(Exception('{"errorNum":1620,"errorMessage":"Document does not match the mail record schema."}'))


READ_AT = 1_767_225_600_000


def _stamped(props: dict[str, Any]) -> dict[str, Any]:
    """Labels are written with the time they were read; a test of the labels alone gets a valid stamp."""
    if PAGE_LABELS_PROPERTY in props and PAGE_LABELS_READ_AT_PROPERTY not in props:
        return {**props, PAGE_LABELS_READ_AT_PROPERTY: READ_AT}
    return props


def _ok(**props: Any) -> None:  # noqa: ANN401
    props = _stamped(props)
    NodeSchemaValidator().validate_node(WEBPAGES, {"id": "w1", **OLD_PAGE, **props})
    assert Draft4Validator(webpage_record_schema["rule"]).is_valid({**OLD_PAGE, **props})


def _refused(**props: Any) -> None:  # noqa: ANN401
    props = _stamped(props)
    with pytest.raises(SchemaValidationError):
        NodeSchemaValidator().validate_node(WEBPAGES, {"id": "w1", **OLD_PAGE, **props})
    assert not Draft4Validator(webpage_record_schema["rule"]).is_valid({**OLD_PAGE, **props})


class TestTheBounds:
    """What every store refuses: ArangoDB by the rule itself, Neo4j and PostgreSQL by the validator built from it."""

    def test_no_labels_is_a_known_answer(self) -> None:
        _ok(labels=[])

    def test_the_longest_list_and_the_longest_label_are_accepted(self) -> None:
        _ok(labels=[f"l{i}" for i in range(PAGE_LABELS_STORED_MAX)])
        _ok(labels=["a" * PAGE_LABEL_MAX_LENGTH])

    @pytest.mark.parametrize("labels", [
        pytest.param(None, id="null-is-never-written"),
        pytest.param([""], id="empty-label"),
        pytest.param(["a" * (PAGE_LABEL_MAX_LENGTH + 1)], id="label-too-long"),
        pytest.param([f"l{i}" for i in range(PAGE_LABELS_STORED_MAX + 1)], id="list-too-long"),
        pytest.param(["ops", "ops"], id="duplicate"),
        pytest.param([7], id="not-a-string"),
        pytest.param("ops", id="not-a-list"),
    ])
    def test_refused(self, labels: Any) -> None:  # noqa: ANN401
        _refused(labels=labels)

    @pytest.mark.parametrize(("path", "delta"), [(("maxItems",), 1), (("items", "maxLength"), 1), (("items", "minLength"), -1)])
    def test_each_bound_is_inside_the_pinned_hash(self, path: tuple[str, ...], delta: int) -> None:
        changed = copy.deepcopy(webpage_record_schema)
        node = changed["rule"]["properties"][PAGE_LABELS_PROPERTY]
        for key in path[:-1]:
            node = node[key]
        node[path[-1]] += delta
        assert _hash(changed) != _hash(webpage_record_schema)


class TestTheReadTime:
    """``labelsReadAt`` is when the request that read the labels was sent, in epoch milliseconds. It is written with
    ``labels`` or not at all: labels without it are refused, so no store holds a list whose age is unknown."""

    def test_labels_with_their_read_time_are_accepted(self) -> None:
        _ok(labels=["ops"], labelsReadAt=READ_AT)
        _ok(labels=[], labelsReadAt=0)

    def test_labels_without_a_read_time_are_refused(self) -> None:
        with pytest.raises(SchemaValidationError):
            NodeSchemaValidator().validate_node(WEBPAGES, {"id": "w1", **OLD_PAGE, "labels": ["ops"]})
        assert not Draft4Validator(webpage_record_schema["rule"]).is_valid({**OLD_PAGE, "labels": ["ops"]})

    def test_a_read_time_without_labels_is_refused(self) -> None:
        _refused(labelsReadAt=READ_AT)

    @pytest.mark.parametrize("read_at", [
        pytest.param(None, id="null"), pytest.param(-1, id="negative"), pytest.param(1.5, id="not-whole"),
        pytest.param("2027-01-01", id="a-string"), pytest.param(True, id="a-boolean"),
    ])
    def test_a_read_time_that_is_not_epoch_milliseconds_is_refused(self, read_at: Any) -> None:  # noqa: ANN401
        _refused(labels=["ops"], labelsReadAt=read_at)

    def test_the_pair_is_stated_without_a_draft_divergent_keyword(self) -> None:
        """ArangoDB reads the rule as draft-4 and the other stores' validator as the latest draft."""
        rule = webpage_record_schema["rule"]
        assert "dependencies" not in rule and "dependentRequired" not in rule
        assert rule["anyOf"][0] == {"required": [PAGE_LABELS_PROPERTY, PAGE_LABELS_READ_AT_PROPERTY]}

    def test_the_read_time_is_inside_the_pinned_hash(self) -> None:
        changed = copy.deepcopy(webpage_record_schema)
        del changed["rule"]["anyOf"]
        assert _hash(changed) != _hash(webpage_record_schema)
