"""Generation 2 of the mails rule: a mail's own state (read, flag, importance, attachment names, list id).

The rule ships a release before any writer, so during a rolling deploy a generation-1 process and a generation-2 process
write the same mails. Generation 2 must therefore be generation 1 plus new optional properties only, accept everything a
generation-1 writer sends, and never be put back to generation 1 by an older start. The bounds are part of the rule.
"""

from __future__ import annotations

import copy
import logging
from typing import Any

import pytest
from jsonschema import Draft4Validator

from app.config.constants.arangodb import CollectionNames
from app.models.entities import MailRecord
from app.models.mail_state import (
    MAIL_ATTACHMENT_NAME_MAX_LENGTH,
    MAIL_ATTACHMENT_NAMES_STORED_MAX,
    MAIL_FLAG_STATUSES,
    MAIL_IMPORTANCES,
    MAIL_LIST_ID_MAX_LENGTH,
    MAIL_STATE_PROPERTIES,
)
from app.schema.arango.documents import MAIL_SCHEMA_GENERATION, mail_record_schema
from app.schema.node_schema_registry import adapt_schema
from app.schema.node_validator import NodeSchemaValidator, SchemaValidationError
from app.services.graph_db.arango.record_schema_guard import (
    RecordSchemaGuard,
    generation_of_schema,
)
from tests.unit.schema.test_record_schema_generation import MAILS_PINNED, _hash
from tests.unit.services.graph_db.test_mail_schema_guard import Server, _free_lock

MAILS = CollectionNames.MAILS.value
STATE = ("isRead", "flagStatus", "importance", "attachmentNames", "listId")
# Every property generation 2 adds: the state, and the mark of a To or Cc list that named an entry that is not an address.
GEN2 = (*STATE, "recipientsPartial")

GEN1_MAIL = {
    "threadId": "t1", "isParent": False, "subject": "Q3 plan", "fromAddress": "ada@example.com", "fromDomain": "example.com",
    "toAddresses": ["bo@example.org"], "ccAddresses": [], "recipientDomains": ["example.org"], "hasAttachments": True,
}
GEN2_STATE = {
    "isRead": False, "flagStatus": "FLAGGED", "importance": "HIGH", "attachmentNames": ["plan.pdf", "budget.xlsx"],
    "listId": "announce.example.com", "recipientsPartial": True,
}


def _gen1_schema() -> dict[str, Any]:
    """The generation-1 rule as it shipped, rebuilt from generation 2; its hash must be the pinned one."""
    schema = copy.deepcopy(mail_record_schema)
    for name in GEN2:
        del schema["rule"]["properties"][name]
    schema["rule"]["$comment"] = "pipeshub-mail-schema gen=1"
    return schema


def _valid(schema: dict[str, Any], doc: dict[str, Any]) -> bool:
    return Draft4Validator(adapt_schema(schema)).is_valid(doc)


def test_generation_2_is_generation_1_plus_the_state_and_the_partial_recipients_mark_only() -> None:
    assert MAIL_SCHEMA_GENERATION == 2
    gen1 = _gen1_schema()
    assert _hash(gen1) == MAILS_PINNED[1], "generation 2 changed a generation-1 property, or added more than its six properties"
    assert generation_of_schema(gen1) == 1
    assert not set(GEN2) & set(mail_record_schema["rule"]["required"])
    assert set(MAIL_STATE_PROPERTIES.values()) == set(STATE)


class TestARollingDeploy:
    """Both generations' writers run at once; the live rule is generation 2 from the first start of the new build."""

    def test_a_generation_1_writers_mail_is_accepted_by_generation_2(self) -> None:
        assert _valid(mail_record_schema, GEN1_MAIL)

    def test_a_generation_2_writers_mail_is_accepted_and_generation_1_would_refuse_it(self) -> None:
        mail = {**GEN1_MAIL, **GEN2_STATE}
        assert _valid(mail_record_schema, mail)
        assert not _valid(_gen1_schema(), mail), "so the rule must be live a release before its first writer"

    def test_a_generation_1_update_of_a_mail_a_generation_2_writer_stored_is_accepted(self) -> None:
        # ArangoDB checks the whole document after the merge, so the older writer's update must leave a valid mail.
        stored = {**GEN1_MAIL, **GEN2_STATE}
        merged = {**stored, "subject": "Q3 plan (v2)", "toAddresses": ["bo@example.org", "cy@example.org"]}
        assert _valid(mail_record_schema, merged)


class TestAnOlderStartCannotNarrowGeneration2:
    def _guard(self, server: Server, schema: dict[str, Any], generation: int) -> RecordSchemaGuard:
        return RecordSchemaGuard(
            server, logging.getLogger("test"), schema=schema, generation=generation, collection=MAILS, lock_factory=_free_lock,
        )

    async def test_a_generation_1_guard_leaves_generation_2_in_place(self) -> None:
        server = Server(**{MAILS: mail_record_schema})
        old = self._guard(server, _gen1_schema(), 1)

        assert await old.ensure_wide("start") is False
        assert server.puts == [] and server.live[MAILS] is mail_record_schema

    async def test_the_generation_2_guard_widens_a_generation_1_rule(self) -> None:
        server = Server(**{MAILS: _gen1_schema()})
        new = self._guard(server, mail_record_schema, MAIL_SCHEMA_GENERATION)

        assert await new.ensure_wide("start") is True
        assert server.live[MAILS] is mail_record_schema
        assert await self._guard(server, _gen1_schema(), 1).ensure_wide("poll") is False
        assert server.puts == [MAILS]


def _ok(**state: Any) -> None:  # noqa: ANN401
    NodeSchemaValidator().validate_node(MAILS, {"id": "m1", **GEN1_MAIL, **state})


def _refused(**state: Any) -> None:  # noqa: ANN401
    with pytest.raises(SchemaValidationError):
        _ok(**state)


class TestTheBounds:
    """What every store refuses: ArangoDB by the rule itself, Neo4j and PostgreSQL by the validator built from the same rule."""

    def test_the_cut_list_and_the_longest_name_are_accepted(self) -> None:
        _ok(attachmentNames=[f"f{i}.pdf" for i in range(MAIL_ATTACHMENT_NAMES_STORED_MAX)])
        _ok(attachmentNames=["a" * MAIL_ATTACHMENT_NAME_MAX_LENGTH])
        _ok(listId="l" * MAIL_LIST_ID_MAX_LENGTH)

    def test_known_empty_answers_are_accepted(self) -> None:
        _ok(attachmentNames=[], flagStatus="NONE", isRead=True)

    @pytest.mark.parametrize("value", [True, False])
    def test_the_partial_recipients_mark_is_a_boolean(self, value: bool) -> None:
        _ok(recipientsPartial=value)

    @pytest.mark.parametrize("value", MAIL_FLAG_STATUSES)
    def test_every_flag_status(self, value: str) -> None:
        _ok(flagStatus=value)

    @pytest.mark.parametrize("value", MAIL_IMPORTANCES)
    def test_every_importance(self, value: str) -> None:
        _ok(importance=value)

    @pytest.mark.parametrize(
        "state",
        [
            {"attachmentNames": [f"f{i}.pdf" for i in range(MAIL_ATTACHMENT_NAMES_STORED_MAX + 1)]},
            {"attachmentNames": ["a" * (MAIL_ATTACHMENT_NAME_MAX_LENGTH + 1)]},
            {"attachmentNames": [""]},
            {"attachmentNames": ["plan.pdf", "plan.pdf"]},
            {"attachmentNames": "plan.pdf"},
            {"listId": "l" * (MAIL_LIST_ID_MAX_LENGTH + 1)},
            {"listId": ""},
            {"flagStatus": "flagged"},
            {"flagStatus": "NOT_FLAGGED"},
            {"importance": "URGENT"},
            {"isRead": "true"},
            {"isRead": None},
            {"flagStatus": None},
            {"importance": None},
            {"attachmentNames": None},
            {"listId": None},
            {"recipientsPartial": None},
            {"recipientsPartial": 1},
            {"unknownState": True},
        ],
        ids=[
            "101st-name", "name-too-long", "empty-name", "duplicate-name", "names-not-a-list", "list-id-too-long", "empty-list-id",
            "flag-lower-case", "flag-unknown", "importance-unknown", "is-read-string", "null-is-read", "null-flag", "null-importance",
            "null-names", "null-list-id", "null-partial-mark", "partial-mark-not-boolean", "unknown-property",
        ],
    )
    def test_refused(self, state: dict[str, Any]) -> None:
        _refused(**state)

    @pytest.mark.parametrize(
        ("prop", "path", "delta"),
        [
            ("attachmentNames", ("maxItems",), 1),
            ("attachmentNames", ("items", "maxLength"), 1),
            ("listId", ("maxLength",), 1),
        ],
    )
    def test_each_bound_is_inside_the_pinned_hash(self, prop: str, path: tuple[str, ...], delta: int) -> None:
        changed = copy.deepcopy(mail_record_schema)
        node = changed["rule"]["properties"][prop]
        for key in path[:-1]:
            node = node[key]
        node[path[-1]] += delta
        assert _hash(changed) != MAILS_PINNED[MAIL_SCHEMA_GENERATION]


class TestTheModel:
    def test_the_state_fields_default_to_unknown(self) -> None:
        record = MailRecord.model_construct()
        assert all(getattr(record, attribute) is None for attribute in MAIL_STATE_PROPERTIES)

    def test_a_stored_mail_state_is_read_back_and_an_absent_one_stays_unknown(self) -> None:
        record_doc = {
            "_key": "r1", "orgId": "o1", "recordName": "Q3 plan", "recordType": "MAIL", "externalRecordId": "x1", "version": 0,
            "origin": "CONNECTOR", "connectorName": "OUTLOOK", "connectorId": "c1", "createdAtTimestamp": 1, "updatedAtTimestamp": 1,
        }
        read = MailRecord.from_arango_record({**GEN1_MAIL, **GEN2_STATE}, record_doc)
        assert (read.is_read, read.flag_status, read.importance, read.attachment_names, read.list_id, read.recipients_partial) == (
            False, "FLAGGED", "HIGH", ["plan.pdf", "budget.xlsx"], "announce.example.com", True,
        )
        absent = MailRecord.from_arango_record(dict(GEN1_MAIL), record_doc)
        assert all(getattr(absent, attribute) is None for attribute in MAIL_STATE_PROPERTIES)
        assert absent.recipients_partial is None, "absent beside a stored list is read as partial by the readers, never as false here"
        # An Outlook mail is a state writer's: it stores what it read, and never an absent value as null.
        written = read.to_arango_record()
        assert {prop: written[prop] for prop in STATE} == {prop: GEN2_STATE[prop] for prop in STATE}
        assert not set(STATE) & set(absent.to_arango_record())
        gmail = MailRecord.from_arango_record({**GEN1_MAIL, **GEN2_STATE}, {**record_doc, "connectorName": "GMAIL"})
        assert not set(STATE) & set(gmail.to_arango_record()), "a connector not listed stores no state"
        # The partial mark is a shared mail field: an Outlook record (a listed writer) stores it when known, never as null.
        assert read.to_arango_record()["recipientsPartial"] is True
        assert "recipientsPartial" not in absent.to_arango_record()
