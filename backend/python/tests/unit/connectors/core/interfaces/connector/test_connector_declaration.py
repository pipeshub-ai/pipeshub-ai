"""The connector declaration: what it may name, its stored form, and how a reader treats what it cannot read."""

from __future__ import annotations

import dataclasses
import json

import pytest

from app.connectors.core.interfaces.connector.declaration import (
    DECLARATION_SCHEMA,
    MAX_DECLARATION_BYTES,
    MAX_NAME_CHARS,
    ConnectorDeclaration,
    DeclarationError,
    FieldDeclaration,
    LinkDirection,
    Membership,
    MembershipKind,
    PropertyKey,
    RecordTypeDeclaration,
    RoleDeclaration,
    SourceField,
    default_vocabulary,
    parse_declaration,
)


def _ticket(**kw: object) -> RecordTypeDeclaration:
    return RecordTypeDeclaration("TICKET", **kw)  # type: ignore[arg-type]


def _declaration(*types: RecordTypeDeclaration, version: int = 1) -> ConnectorDeclaration:
    return ConnectorDeclaration(version=version, record_types=types)


FULL = _declaration(
    _ticket(
        roles=(
            RoleDeclaration("ASSIGNED_TO"),
            RoleDeclaration("REPORTED_BY", applicable=False, closest="CREATED_BY"),
        ),
        fields=(FieldDeclaration("points", (SourceField("cf_1", "Story Points"), SourceField("cf_2"))),),
        membership=Membership.parent_child(),
    ),
    RecordTypeDeclaration("PROJECT", membership=Membership.link("LINKED_TO", LinkDirection.OUT)),
    RecordTypeDeclaration("RELEASE", membership=Membership.in_property("fixVersions", PropertyKey.NAME)),
    RecordTypeDeclaration("ITERATION", membership=Membership.in_property("iterationIds")),
)


class TestValidation:
    def test_a_declaration_of_known_parts_validates_to_its_stored_form(self) -> None:
        assert FULL.validate() == FULL.to_json()

    @pytest.mark.parametrize(("declaration", "names"), [
        (_declaration(_ticket(roles=(RoleDeclaration("WATCHED_BY"),))), "WATCHED_BY"),
        (_declaration(_ticket(fields=(FieldDeclaration("story_points_total"),))), "story_points_total"),
        (_declaration(RecordTypeDeclaration("SPACESHIP")), "SPACESHIP"),
        (_declaration(_ticket(membership=Membership(MembershipKind.LINK, "FOLLOWS", direction=LinkDirection.OUT))), "link"),
        (_declaration(_ticket(membership=Membership(MembershipKind.PROPERTY, "notAProperty", key=PropertyKey.NAME))), "property"),
    ])
    def test_an_unknown_role_field_type_or_membership_is_refused(self, declaration: ConnectorDeclaration, names: str) -> None:
        with pytest.raises(DeclarationError, match=names):
            declaration.validate()

    def test_a_membership_kind_the_contract_does_not_have_is_refused(self) -> None:
        with pytest.raises(ValueError):
            MembershipKind("walk_everything")

    @pytest.mark.parametrize("membership", [
        Membership(MembershipKind.PARENT_CHILD, "PARENT_CHILD"),
        Membership(MembershipKind.LINK, "LINKED_TO"),  # no direction
        Membership(MembershipKind.LINK, "PARENT_CHILD", direction=LinkDirection.OUT),  # hierarchy is its own kind
        Membership(MembershipKind.PROPERTY, "iterationIds"),  # no key
        Membership(MembershipKind.PROPERTY, "iterationIds", direction=LinkDirection.IN, key=PropertyKey.EXTERNAL_ID),
    ])
    def test_a_membership_names_exactly_what_its_kind_needs(self, membership: Membership) -> None:
        with pytest.raises(DeclarationError, match="membership"):
            _declaration(_ticket(membership=membership)).validate()

    def test_a_field_that_does_not_apply_to_the_record_type_is_refused(self) -> None:
        with pytest.raises(DeclarationError, match="does not apply"):
            _declaration(RecordTypeDeclaration("FILE", fields=(FieldDeclaration("points"),))).validate()

    @pytest.mark.parametrize("declaration", [
        _declaration(_ticket(), _ticket()),
        _declaration(_ticket(roles=(RoleDeclaration("ASSIGNED_TO"), RoleDeclaration("ASSIGNED_TO")))),
        _declaration(_ticket(fields=(FieldDeclaration("points"), FieldDeclaration("points")))),
        _declaration(_ticket(fields=(FieldDeclaration("points", (SourceField("a"), SourceField("a"))),))),
        _declaration(_ticket(fields=(FieldDeclaration("points", (SourceField(" "),)),))),
        _declaration(_ticket(fields=(FieldDeclaration("priority", no_value=("None", "None")),))),
    ])
    def test_a_part_declared_twice_or_empty_is_refused(self, declaration: ConnectorDeclaration) -> None:
        with pytest.raises(DeclarationError):
            declaration.validate()

    @pytest.mark.parametrize("role", [
        RoleDeclaration("ASSIGNED_TO", closest="CREATED_BY"),  # applicable roles have no closest
        RoleDeclaration("REPORTED_BY", applicable=False, closest="REPORTED_BY"),
        RoleDeclaration("REPORTED_BY", applicable=False, closest="WATCHED_BY"),
    ])
    def test_a_closest_role_is_another_role_of_a_role_that_does_not_apply(self, role: RoleDeclaration) -> None:
        with pytest.raises(DeclarationError, match="closest"):
            _declaration(_ticket(roles=(role,))).validate()

    @pytest.mark.parametrize("version", [0, -1, True, 1.5])
    def test_the_version_is_a_whole_number_from_one(self, version: object) -> None:
        with pytest.raises(DeclarationError, match="version"):
            ConnectorDeclaration(version=version).validate()  # type: ignore[arg-type]

    @pytest.mark.parametrize("part", [
        _ticket(roles=(RoleDeclaration("ASSIGNED_TO", since=3),)),
        _ticket(fields=(FieldDeclaration("points", since=0),)),
        _ticket(membership=Membership.parent_child(since=3)),
    ])
    def test_each_part_changed_at_a_version_no_later_than_the_declaration(self, part: RecordTypeDeclaration) -> None:
        with pytest.raises(DeclarationError, match="since"):
            _declaration(part, version=2).validate()

    def test_a_part_changed_at_the_current_version_is_valid(self) -> None:
        _declaration(_ticket(
            roles=(RoleDeclaration("ASSIGNED_TO", since=2),),
            fields=(FieldDeclaration("points", since=2),),
            membership=Membership.parent_child(since=2),
        ), version=2).validate()

    def test_another_schema_is_refused(self) -> None:
        with pytest.raises(DeclarationError, match="schema"):
            dataclasses.replace(FULL, schema=DECLARATION_SCHEMA + 1).validate()

    def test_text_that_is_not_valid_unicode_is_refused(self) -> None:
        with pytest.raises(DeclarationError, match="Unicode"):
            _declaration(_ticket(fields=(FieldDeclaration("points", (SourceField("cf_1", "Points \ud800"),)),))).validate()

    def test_a_declaration_past_the_size_bound_is_refused(self) -> None:
        many = tuple(SourceField(f"customfield_{i:06d}", "x" * 40) for i in range(MAX_DECLARATION_BYTES // 40))
        with pytest.raises(DeclarationError, match="larger"):
            _declaration(_ticket(fields=(FieldDeclaration("points", many),))).validate()


class TestStoredForm:
    def test_the_stored_form_reads_back_as_the_same_declaration(self) -> None:
        assert parse_declaration(FULL.to_json()) == FULL

    def test_the_stored_form_is_canonical(self) -> None:
        text = FULL.to_json()
        assert text == json.dumps(json.loads(text), sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        assert json.loads(text)["schema"] == DECLARATION_SCHEMA

    def test_equal_declarations_store_equal_text_and_different_ones_do_not(self) -> None:
        other = _declaration(_ticket(fields=(FieldDeclaration("points", (SourceField("cf_9"),)),)))
        same = _declaration(_ticket(fields=(FieldDeclaration("points", (SourceField("cf_9"),)),)))
        assert other.to_json() == same.to_json()
        assert other.to_json() != FULL.to_json()

    @pytest.mark.parametrize("text", [
        None,
        "",
        "not json",
        "[]",
        json.dumps({"schema": DECLARATION_SCHEMA + 1, "version": 1, "recordTypes": []}),
        json.dumps({"version": 1, "recordTypes": []}),
        json.dumps({"schema": DECLARATION_SCHEMA, "recordTypes": []}),
        json.dumps({"schema": DECLARATION_SCHEMA, "version": 1, "recordTypes": [{"recordType": "TICKET",
                    "roles": [{"role": "WATCHED_BY"}]}]}),
        json.dumps({"schema": DECLARATION_SCHEMA, "version": 1, "recordTypes": [{"recordType": "TICKET",
                    "membership": {"kind": "teleport"}}]}),
        json.dumps({"schema": DECLARATION_SCHEMA, "version": 1, "recordTypes": [{"roles": []}]}),
        # A value of the wrong JSON type is malformed, even where Python would accept it.
        json.dumps({"schema": True, "version": 1, "recordTypes": []}),
        json.dumps({"schema": DECLARATION_SCHEMA, "version": 1, "recordTypes": {}}),
        json.dumps({"schema": DECLARATION_SCHEMA, "version": 1, "recordTypes": [{"recordType": "TICKET",
                    "roles": {"role": "ASSIGNED_TO"}}]}),
        json.dumps({"schema": DECLARATION_SCHEMA, "version": 1, "recordTypes": [{"recordType": "TICKET",
                    "roles": [{"role": "ASSIGNED_TO", "applicable": "false"}]}]}),
        json.dumps({"schema": DECLARATION_SCHEMA, "version": 1, "recordTypes": [{"recordType": "TICKET",
                    "fields": [{"field": "priority", "noValue": "None"}]}]}),
        json.dumps({"schema": DECLARATION_SCHEMA, "version": 1, "recordTypes": [{"recordType": "TICKET",
                    "fields": [{"field": "points", "derivedFrom": {"id": "cf_1"}}]}]}),
        json.dumps({"schema": DECLARATION_SCHEMA, "version": 1, "recordTypes": [{"recordType": "TICKET",
                    "membership": {"kind": "parent_child", "direction": False}}]}),
        # parent_child accepts a missing key, so only this one fails if a falsy key is dropped, not refused.
        json.dumps({"schema": DECLARATION_SCHEMA, "version": 1, "recordTypes": [{"recordType": "TICKET",
                    "membership": {"kind": "parent_child", "key": 0}}]}),
        json.dumps({"schema": DECLARATION_SCHEMA, "version": 1, "recordTypes": [{"recordType": "ITERATION",
                    "membership": {"kind": "property", "target": "iterationIds", "key": 0}}]}),
        # What a writer could never store: a lone surrogate (JSON escape) and text past the size bound.
        '{"schema":1,"version":1,"recordTypes":[{"recordType":"TICKET","fields":[{"field":"points",'
        '"derivedFrom":[{"id":"cf_\\ud800"}]}]}]}',
        json.dumps({"schema": DECLARATION_SCHEMA, "version": 1, "recordTypes": [{"recordType": "TICKET",
                    "fields": [{"field": "points", "derivedFrom": [
                        {"id": f"customfield_{i:06d}", "label": "x" * 40} for i in range(MAX_DECLARATION_BYTES // 40)
                    ]}]}]}),
    ])
    def test_what_this_build_cannot_read_is_undeclared(self, text: str | None) -> None:
        assert parse_declaration(text) is None

    def test_the_membership_token_names_its_kind_and_target(self) -> None:
        assert Membership.parent_child().token == "parent_child"
        assert Membership.link("LINKED_TO").token == "link:LINKED_TO"
        assert Membership.in_property("iterationIds").token == "property:iterationIds"

    def test_lookups_by_type_role_and_field(self) -> None:
        ticket = FULL.record_type("TICKET")
        assert ticket is not None and FULL.record_type("DEAL") is None
        assert ticket.role("REPORTED_BY") == RoleDeclaration("REPORTED_BY", applicable=False, closest="CREATED_BY")
        assert ticket.role("OWNED_BY") is None
        assert [s.id for s in ticket.field("points").derived_from] == ["cf_1", "cf_2"]  # type: ignore[union-attr]


class TestVocabulary:
    def test_the_default_vocabulary_is_the_platform_registries(self) -> None:
        vocab = default_vocabulary()
        assert {"ASSIGNED_TO", "REPORTED_BY", "CREATED_BY", "LEAD_BY"} <= vocab.roles
        assert "FOR_ACCOUNT" not in vocab.roles  # an organisation edge, not a person role
        assert "PARENT_CHILD" not in vocab.link_relations
        assert {"iterationIds", "fixVersions"} <= vocab.member_properties
        assert "points" in vocab.fields and "TICKET" in vocab.record_types


class TestSchemaOnly:
    """Readable by every user of the connector, so it holds names of the schema and never a record's data."""

    @pytest.mark.parametrize(("path", "extra"), [
        ((), {"records": ["rec-1"]}),
        ((), {"count": 12}),
        (("recordTypes", 0), {"examples": ["Fix login bug"]}),
        (("recordTypes", 0, "roles", 0), {"person": "someone@example.com"}),
        (("recordTypes", 0, "roles", 0), {"label": "Assignee"}),
        (("recordTypes", 0, "fields", 0), {"values": ["3", "5"]}),
        (("recordTypes", 0, "fields", 0, "derivedFrom", 0), {"sample": 8}),
        (("recordTypes", 0, "membership"), {"container": "Payments team"}),
    ])
    def test_a_stored_key_outside_the_schema_makes_it_unreadable(self, path: tuple, extra: dict) -> None:
        raw = json.loads(FULL.to_json())
        node = raw
        for step in path:
            node = node[step]
        node.update(extra)
        assert parse_declaration(json.dumps(raw)) is None

    def test_the_stored_form_holds_only_schema_keys(self) -> None:
        allowed = {"schema", "version", "recordTypes", "recordType", "roles", "role", "applicable", "closest", "since",
                   "fields", "field", "derivedFrom", "id", "label", "noValue", "membership", "kind", "target",
                   "direction", "key"}

        def keys(node: object) -> set[str]:
            if isinstance(node, dict):
                return set(node) | {k for v in node.values() for k in keys(v)}
            if isinstance(node, list):
                return {k for v in node for k in keys(v)}
            return set()

        assert keys(json.loads(FULL.to_json())) <= allowed

    def test_the_only_free_text_is_a_source_field_s_id_and_name_and_no_value_tokens_all_bounded(self) -> None:
        long = "x" * (MAX_NAME_CHARS + 1)
        for field in (
            FieldDeclaration("points", (SourceField(long),)),
            FieldDeclaration("points", (SourceField("cf_1", long),)),
            FieldDeclaration("priority", no_value=(long,)),
        ):
            with pytest.raises(DeclarationError):
                _declaration(_ticket(fields=(field,))).validate()


def test_the_postgresql_statements_name_the_stored_property() -> None:
    from app.services.graph_db.interface.graph_db_provider import (
        CONNECTOR_DECLARATION_FIELD,
    )
    from app.services.graph_db.postgres import connector_declarations as pg

    assert f"'{CONNECTOR_DECLARATION_FIELD}'" in pg._GET
    assert pg._SET.count(CONNECTOR_DECLARATION_FIELD) == 2
