"""Unit tests for app.schema.arango.documents ArangoDB collection schemas."""

from __future__ import annotations

import app.schema.arango.documents as documents
import pytest
from jsonschema import Draft4Validator, ValidationError

from app.config.constants.arangodb import CollectionNames
from app.schema.node_schema_registry import adapt_schema

# Every *_schema defined in documents.py
ALL_DOCUMENT_SCHEMAS: dict[str, dict] = {
    name: getattr(documents, name)
    for name in dir(documents)
    if name.endswith("_schema") and not name.startswith("_")
}

# Schemas wired to Arango node collections (non-null entries from NODE_COLLECTIONS)
NODE_COLLECTION_SCHEMAS: dict[str, dict] = {
    CollectionNames.RECORDS.value: documents.record_schema,
    CollectionNames.FILES.value: documents.file_record_schema,
    CollectionNames.LINKS.value: documents.link_record_schema,
    CollectionNames.MAILS.value: documents.mail_record_schema,
    CollectionNames.WEBPAGES.value: documents.webpage_record_schema,
    CollectionNames.COMMENTS.value: documents.comment_record_schema,
    CollectionNames.PEOPLE.value: documents.people_schema,
    CollectionNames.USERS.value: documents.user_schema,
    CollectionNames.ROLES.value: documents.app_role_schema,
    CollectionNames.ORGS.value: documents.orgs_schema,
    CollectionNames.APPS.value: documents.app_schema,
    CollectionNames.DEPARTMENTS.value: documents.department_schema,
    CollectionNames.RECORD_GROUPS.value: documents.record_group_schema,
    CollectionNames.AGENT_INSTANCES.value: documents.agent_schema,
    CollectionNames.AGENT_TEMPLATES.value: documents.agent_template_schema,
    CollectionNames.AGENT_KNOWLEDGE.value: documents.knowledge_schema,
    CollectionNames.AGENT_TOOLSETS.value: documents.toolset_schema,
    CollectionNames.AGENT_TOOLS.value: documents.tool_schema,
    CollectionNames.AGENT_MCP_SERVERS.value: documents.mcp_server_schema,
    CollectionNames.TICKETS.value: documents.ticket_record_schema,
    CollectionNames.MEETINGS.value: documents.meeting_record_schema,
    CollectionNames.PROJECTS.value: documents.project_record_schema,
    CollectionNames.PULLREQUESTS.value: documents.pull_request_record_schema,
    CollectionNames.TEAMS.value: documents.team_schema,
    CollectionNames.PRODUCTS.value: documents.product_record_schema,
    CollectionNames.DEALS.value: documents.deal_record_schema,
    CollectionNames.ARTIFACTS.value: documents.artifact_record_schema,
    CollectionNames.SQL_TABLES.value: documents.sql_table_record_schema,
    CollectionNames.SQL_VIEWS.value: documents.sql_view_record_schema,
    CollectionNames.CODE_FILES.value: documents.code_file_record_schema,
    CollectionNames.MESSAGES.value: documents.message_record_schema,
}


def _collect_format_email_paths(obj: object, prefix: str = "") -> list[str]:
    """Return JSON paths where format is set to email."""
    paths: list[str] = []
    if isinstance(obj, dict):
        if obj.get("format") == "email":
            paths.append(prefix or "$")
        for key, value in obj.items():
            child_prefix = f"{prefix}.{key}" if prefix else key
            paths.extend(_collect_format_email_paths(value, child_prefix))
    elif isinstance(obj, list):
        for index, item in enumerate(obj):
            paths.extend(_collect_format_email_paths(item, f"{prefix}[{index}]"))
    return paths


# ---------------------------------------------------------------------------
# Coverage / inventory
# ---------------------------------------------------------------------------
class TestDocumentSchemaInventory:
    def test_all_expected_schemas_are_defined(self):
        expected = {
            "orgs_schema",
            "user_schema",
            "user_group_schema",
            "app_role_schema",
            "app_schema",
            "record_schema",
            "file_record_schema",
            "artifact_record_schema",
            "drive_record_schema",
            "mail_record_schema",
            "webpage_record_schema",
            "comment_record_schema",
            "link_record_schema",
            "ticket_record_schema",
            "project_record_schema",
            "meeting_record_schema",
            "message_record_schema",
            "pull_request_record_schema",
            "sql_table_record_schema",
            "sql_view_record_schema",
            "sql_column_record_schema",
            "stage_state_schema",
            "product_record_schema",
            "deal_record_schema",
            "record_group_schema",
            "department_schema",
            "agent_template_schema",
            "agent_schema",
            "agent_versions_schema",
            "team_schema",
            "people_schema",
            "source_account_schema",
            "knowledge_schema",
            "toolset_schema",
            "tool_schema",
            "mcp_server_schema",
            "agent_skills_schema",
            "agent_skill_versions_schema",
            "agent_skill_candidates_schema",
            "code_file_record_schema",
            "block_schema",
            "named_entity_schema",
            "value_mention_schema",
            "named_entity_persist_retry_schema",
            "agent_skills_schema",
            "agent_skill_versions_schema",
            "agent_skill_candidates_schema",
        }
        assert expected == set(ALL_DOCUMENT_SCHEMAS.keys())

    @pytest.mark.parametrize("schema_name", sorted(ALL_DOCUMENT_SCHEMAS.keys()))
    def test_each_schema_has_rule_object(self, schema_name: str):
        schema = ALL_DOCUMENT_SCHEMAS[schema_name]
        assert isinstance(schema, dict)
        assert "rule" in schema
        rule = schema["rule"]
        assert isinstance(rule, dict)
        assert rule.get("type") == "object"
        assert "properties" in rule
        assert isinstance(rule["properties"], dict)
        assert len(rule["properties"]) > 0


# ---------------------------------------------------------------------------
# Arango wrapper shape (level / message)
# ---------------------------------------------------------------------------
class TestDocumentSchemaWrapper:
    @pytest.mark.parametrize(
        ("collection_name", "schema"),
        sorted(NODE_COLLECTION_SCHEMAS.items()),
    )
    def test_node_collection_schemas_use_strict_validation_when_wrapped(
        self, collection_name: str, schema: dict
    ):
        if "level" not in schema:
            pytest.skip(f"{collection_name} schema is rule-only (no Arango wrapper)")
        assert schema["level"] == "strict"
        assert isinstance(schema.get("message"), str)
        assert schema["message"]


# ---------------------------------------------------------------------------
# Email field policy (Zammad / RFC quoted local-part regression)
# ---------------------------------------------------------------------------
class TestEmailFieldPolicy:
    def test_user_schema_email_is_string_without_format(self):
        email_prop = documents.user_schema["rule"]["properties"]["email"]
        assert email_prop == {"type": "string"}
        assert "format" not in email_prop

    def test_people_schema_email_is_optional_string_without_format(self):
        # A person a source names only by its own user id has no email (sourceKey instead).
        email_prop = documents.people_schema["rule"]["properties"]["email"]
        assert email_prop == {"type": ["string", "null"]}
        assert "format" not in email_prop

    @pytest.mark.parametrize("schema_name,schema", sorted(ALL_DOCUMENT_SCHEMAS.items()))
    def test_no_format_email_anywhere_in_document_schemas(self, schema_name: str, schema: dict):
        paths = _collect_format_email_paths(schema)
        assert paths == [], f"{schema_name} still uses format:email at {paths}"

    def test_user_schema_accepts_quoted_rfc_email_via_jsonschema(self):
        validator = Draft4Validator(adapt_schema(documents.user_schema))
        doc = {
            "id": "test-user-key",
            "email": '"john..doe"@example.com',
        }
        validator.validate(doc)

    def test_people_schema_accepts_quoted_rfc_email_via_jsonschema(self):
        validator = Draft4Validator(adapt_schema(documents.people_schema))
        doc = {
            "id": "test-people-key",
            "email": '"john..doe"@example.com',
            "createdAtTimestamp": 1,
            "updatedAtTimestamp": 1,
        }
        validator.validate(doc)


# ---------------------------------------------------------------------------
# A synced person's graph document (job title) against the strict user schema
# ---------------------------------------------------------------------------
class TestSyncedUserDocument:
    TITLES = [None, "", " ", "Staff Engineer", "Ünïcødé 职位 🚀", "x" * 100_000, "a\nb\x00c"]

    @staticmethod
    def _doc(title: str | None, *, node: bool = False) -> dict:
        from app.config.constants.arangodb import Connectors
        from app.models.entities import AppUser

        user = AppUser(app_name=Connectors.GOOGLE_DRIVE, connector_id="c", source_user_id="s",
                       email="u@test.com", full_name="U", title=title)
        doc = {**user.to_arango_base_user(), "orgId": "o", "isActive": False}
        # The graph-node form keys the user by ``id``, the Arango form by ``_key``.
        return {**{k: v for k, v in doc.items() if k != "_key"}, "id": user.id} if node else doc

    @pytest.mark.parametrize("title", TITLES, ids=lambda t: f"title-{len(t) if t else t!r}")
    def test_the_user_schema_accepts_the_document(self, title: str | None) -> None:
        Draft4Validator(documents.user_schema["rule"]).validate(self._doc(title))

    @pytest.mark.parametrize("title", TITLES, ids=lambda t: f"title-{len(t) if t else t!r}")
    def test_the_node_validator_accepts_the_document(self, title: str | None) -> None:
        from app.schema.node_validator import NodeSchemaValidator

        NodeSchemaValidator().validate_node_update(CollectionNames.USERS.value, self._doc(title, node=True))

    def test_a_null_designation_is_what_the_schema_rejects(self) -> None:
        with pytest.raises(ValidationError):
            Draft4Validator(documents.user_schema["rule"]).validate({**self._doc("T"), "designation": None})

    @pytest.mark.parametrize("text", ["", "Answer briefly.", "x" * 1000])
    def test_every_store_accepts_personal_instructions(self, text: str) -> None:
        from app.schema.node_validator import NodeSchemaValidator

        Draft4Validator(documents.user_schema["rule"]).validate({**self._doc("T"), "personalInstructions": text})
        # Neo4j and PostgreSQL check graph writes against the same schema.
        NodeSchemaValidator().validate_node_update(
            CollectionNames.USERS.value, {**self._doc("T", node=True), "personalInstructions": text},
        )

    @pytest.mark.parametrize("value", ["x" * 1001, None, 5])
    def test_personal_instructions_over_the_limit_or_not_text_are_rejected(self, value: object) -> None:
        with pytest.raises(ValidationError):
            Draft4Validator(documents.user_schema["rule"]).validate({**self._doc("T"), "personalInstructions": value})


# ---------------------------------------------------------------------------
# Required fields on key collections
# ---------------------------------------------------------------------------
class TestRequiredFields:
    @pytest.mark.parametrize(
        ("schema_name", "required_field"),
        [
            ("user_schema", "email"),
            ("orgs_schema", "accountType"),
            ("app_schema", "name"),
            ("record_schema", "recordName"),
            ("team_schema", "name"),
        ],
    )
    def test_required_fields_present(self, schema_name: str, required_field: str):
        rule = ALL_DOCUMENT_SCHEMAS[schema_name]["rule"]
        assert required_field in rule.get("required", [])

    def test_a_person_is_valid_with_an_email_or_with_only_a_source_key(self) -> None:
        validator = Draft4Validator(adapt_schema(documents.people_schema))
        base = {"orgId": "o", "createdAtTimestamp": 1, "updatedAtTimestamp": 1}
        assert validator.is_valid({**base, "email": "a@b.com"})
        assert validator.is_valid({**base, "sourceKey": "conn:acc-1"})

    def test_user_schema_disallows_extra_properties(self):
        rule = documents.user_schema["rule"]
        assert rule.get("additionalProperties") is False


def _valid_record_doc(**extra: object) -> dict[str, object]:
    doc = {
        "recordName": "upload.pdf",
        "externalRecordId": "document-1",
        "recordType": "FILE",
        "origin": "UPLOAD",
        "createdAtTimestamp": 1,
        "connectorId": "kb-1",
    }
    doc.update(extra)
    return doc


class TestRecordUploaderField:
    def test_accepts_uploaded_by(self) -> None:
        validator = Draft4Validator(adapt_schema(documents.record_schema))
        validator.validate(_valid_record_doc(uploadedBy="user-1"))

    def test_rejects_created_by(self) -> None:
        validator = Draft4Validator(adapt_schema(documents.record_schema))
        with pytest.raises(ValidationError):
            validator.validate(_valid_record_doc(createdBy="user-1"))


def _valid_app_doc(**extra):
    doc = {
        "name": "Drive",
        "type": "GOOGLE_DRIVE",
        "appGroup": "Google Workspace",
        "scope": "personal",
        "isActive": True,
        "createdAtTimestamp": 1,
    }
    doc.update(extra)
    return doc


def _valid_record_group_doc(**extra):
    doc = {
        "groupName": "Engineering",
        "groupType": "SLACK_CHANNEL",
        "connectorName": "SLACK",
        "createdAtTimestamp": 1,
    }
    doc.update(extra)
    return doc


class TestRecordGroupPermissionModel:
    """The field container-filtered search reads to decide whether it may trust
    a group's grant instead of verifying every record under it."""

    def test_accepts_group_level_and_record_level(self):
        validator = Draft4Validator(adapt_schema(documents.record_group_schema))
        validator.validate(_valid_record_group_doc(permissionModel="RECORD_GROUP_LEVEL"))
        validator.validate(_valid_record_group_doc(permissionModel="RECORD_LEVEL"))

    def test_unset_is_valid_and_means_verify(self):
        """Every group is unset until a connector declares otherwise, so the
        schema must accept both absent and null."""
        validator = Draft4Validator(adapt_schema(documents.record_group_schema))
        validator.validate(_valid_record_group_doc())
        validator.validate(_valid_record_group_doc(permissionModel=None))

    def test_rejects_app_level(self):
        """APP_LEVEL describes a connector. Accepting it here would let a group
        claim something the retrieval path has no way to honour."""
        validator = Draft4Validator(adapt_schema(documents.record_group_schema))
        with pytest.raises(Exception):
            validator.validate(_valid_record_group_doc(permissionModel="APP_LEVEL"))


class TestAppSchemaPermissionModel:
    def test_rejects_group_level(self):
        """Mirror of the connector-builder guard: RECORD_GROUP_LEVEL on an app doc
        reads as "not APP_LEVEL" downstream and silently means RECORD_LEVEL."""
        validator = Draft4Validator(adapt_schema(documents.app_schema))
        with pytest.raises(Exception):
            validator.validate(_valid_app_doc(permissionModel="RECORD_GROUP_LEVEL"))

    def test_still_accepts_the_two_connector_values(self):
        validator = Draft4Validator(adapt_schema(documents.app_schema))
        validator.validate(_valid_app_doc(permissionModel="APP_LEVEL"))
        validator.validate(_valid_app_doc(permissionModel="RECORD_LEVEL"))


class TestAppSchemaPropertySweep:
    def test_accepts_the_sweep_state_and_epoch(self) -> None:
        validator = Draft4Validator(adapt_schema(documents.app_schema))
        validator.validate(_valid_app_doc(propSweepEpoch=3, propSweep='{"watermark":1}'))
        validator.validate(_valid_app_doc(propSweepEpoch=None, propSweep=None))

    def test_refuses_an_epoch_that_is_not_a_number(self) -> None:
        validator = Draft4Validator(adapt_schema(documents.app_schema))
        with pytest.raises(ValidationError):
            validator.validate(_valid_app_doc(propSweepEpoch="3"))


class TestAppSchemaAccessLimit:
    """``accessLimit`` says who reaches a limited connector; the app schema is
    strict, so the field has to be listed before anything can write it."""

    @pytest.mark.parametrize("limit", ["CREATOR", "ORG", None])
    def test_accepts_the_two_limits_and_none(self, limit) -> None:
        validator = Draft4Validator(adapt_schema(documents.app_schema))
        validator.validate(_valid_app_doc(accessLimit=limit, permissionModel="APP_LEVEL"))

    def test_a_document_without_it_is_still_valid(self) -> None:
        Draft4Validator(adapt_schema(documents.app_schema)).validate(_valid_app_doc())

    @pytest.mark.parametrize("limit", ["USERS", "creator", "", True, 1, ["CREATOR"]])
    def test_rejects_anything_else(self, limit) -> None:
        validator = Draft4Validator(adapt_schema(documents.app_schema))
        with pytest.raises(ValidationError):
            validator.validate(_valid_app_doc(accessLimit=limit))

    def test_the_values_are_the_enum(self) -> None:
        from app.config.constants.arangodb import AccessLimit

        listed = documents.app_schema["rule"]["properties"]["accessLimit"]["enum"]
        assert listed == [*(limit.value for limit in AccessLimit), None]

    def test_the_update_validator_of_the_other_backends_takes_it(self, monkeypatch) -> None:
        """Neo4j and PostgreSQL validate every app write against this schema."""
        from app.schema.node_validator import NodeSchemaValidator, SchemaValidationError

        monkeypatch.setenv("GRAPH_SCHEMA_ENFORCEMENT", "strict")
        validator, apps = NodeSchemaValidator(), CollectionNames.APPS.value
        validator.validate_node_update(apps, {"accessLimit": "CREATOR", "permissionModel": "APP_LEVEL"})
        validator.validate_node_update(apps, {"accessLimit": None, "permissionModel": "RECORD_LEVEL"})
        with pytest.raises(SchemaValidationError):
            validator.validate_node_update(apps, {"accessLimit": "EVERYONE"})


class TestAppSchemaVectorMembership:
    def test_accepts_backfill_fields(self):
        validator = Draft4Validator(adapt_schema(documents.app_schema))
        validator.validate(
            _valid_app_doc(
                vectorMembershipBackfilled=False,
                vectorMembershipBackfillAfterKey="rec-1",
            )
        )
        validator.validate(
            _valid_app_doc(
                vectorMembershipBackfilled=True,
                vectorMembershipBackfillAfterKey=None,
            )
        )

    def test_accepts_the_payload_the_backfill_writer_emits(self):
        """The schema has to accept exactly what the backfill scanner PATCHes."""
        validator = Draft4Validator(adapt_schema(documents.app_schema))
        validator.validate(
            _valid_app_doc(
                vectorMembershipBackfilled=True,
                vectorMembershipBackfillAfterKey=None,
                vectorMembershipBackfillFailures=0,
                vectorMembershipBackfillAttempts=0,
                vectorMembershipBackfillVrids=12,
                vectorMembershipBackfillExhausted=False,
            )
        )
        validator.validate(
            _valid_app_doc(
                vectorMembershipBackfillAfterKey="rec-9",
                vectorMembershipBackfillVrids=50,
            )
        )

    def test_backfill_flag_defaults_false(self):
        flag = documents.app_schema["rule"]["properties"]["vectorMembershipBackfilled"]
        assert flag["type"] == "boolean"
        assert flag["default"] is False

    def test_still_rejects_unknown_properties(self):
        validator = Draft4Validator(adapt_schema(documents.app_schema))
        with pytest.raises(Exception):
            validator.validate(_valid_app_doc(notARealAppField=True))


class TestAppSchemaSyncQueue:
    """Arango applies this schema server-side and strictly, so a field it does not
    list is not merely unvalidated -- the whole write is rejected. The sync layer
    records owed resyncs this way, and losing that write strands a connector."""

    def test_accepts_the_payloads_the_sync_layer_writes(self):
        validator = Draft4Validator(adapt_schema(documents.app_schema))
        # _mark_queued / boot at capacity
        validator.validate(
            _valid_app_doc(status="QUEUED", pendingResync=True, pendingFullSync=True)
        )
        # _persist_pending_resync, then the re-issue and /sync/stop clearing it
        validator.validate(_valid_app_doc(pendingResync=True))
        validator.validate(_valid_app_doc(pendingResync=False, pendingFullSync=False))


# ---------------------------------------------------------------------------
# Artifact version bookkeeping
# ---------------------------------------------------------------------------
class TestArtifactVersionsField:
    """The schema has to accept exactly what the writer produces. It didn't,
    and every artifact version bump failed validation on Neo4j."""

    def test_accepts_the_serialized_form_the_writer_emits(self):
        from app.models.entities import serialize_artifact_versions
        from app.schema.node_validator import NodeSchemaValidator

        payload = serialize_artifact_versions([
            {"registryVersion": 1, "storageVersion": 0, "contentHash": "abc", "sizeBytes": 12, "createdAt": 1},
            {"registryVersion": 2, "storageVersion": 1, "contentHash": "def", "sizeBytes": 34, "createdAt": 2},
        ])

        NodeSchemaValidator().validate_node_update(
            CollectionNames.ARTIFACTS.value, {"versions": payload},
        )

    def test_still_accepts_arrays_written_before_serialization(self):
        from app.schema.node_validator import NodeSchemaValidator

        NodeSchemaValidator().validate_node_update(
            CollectionNames.ARTIFACTS.value, {"versions": []},
        )


# ---------------------------------------------------------------------------
# Node collection wiring
# ---------------------------------------------------------------------------
class TestNodeCollectionSchemaWiring:
    @pytest.mark.parametrize(
        ("collection_name", "schema"),
        sorted(NODE_COLLECTION_SCHEMAS.items()),
    )
    def test_node_collection_schema_is_documents_module_object(
        self, collection_name: str, schema: dict
    ):
        assert isinstance(schema, dict)
        assert "rule" in schema
        assert schema is ALL_DOCUMENT_SCHEMAS[
            next(name for name, value in ALL_DOCUMENT_SCHEMAS.items() if value is schema)
        ]


# ---------------------------------------------------------------------------
# Mail: the shared address and mail-state fields (absent means unknown)
# ---------------------------------------------------------------------------
class TestMailCoreFields:
    BASE = {"id": "m1", "threadId": "t1", "isParent": False}
    FULL = {
        "fromAddress": "joe+tag@example.com",
        "fromDomain": "example.com",
        "toAddresses": ["a@x.com", "b@xn--fa-hia.de"],
        "ccAddresses": [],
        "recipientDomains": ["x.com", "xn--fa-hia.de"],
        "hasAttachments": True,
        "isDraft": False,
        "receivedAtTimestamp": 1767000000000,
        "mailboxId": "0b1c2d3e-mailbox",
    }

    @staticmethod
    def _validator() -> Draft4Validator:
        return Draft4Validator(adapt_schema(documents.mail_record_schema))

    def test_a_mail_with_all_the_fields_is_valid(self) -> None:
        self._validator().validate({**self.BASE, **self.FULL})

    def test_a_mail_with_none_of_them_is_still_valid(self) -> None:
        self._validator().validate(self.BASE)

    @pytest.mark.parametrize("field", sorted(FULL))
    def test_a_null_is_refused_since_absent_means_unknown(self, field) -> None:
        assert not self._validator().is_valid({**self.BASE, field: None})

    @pytest.mark.parametrize("field", ["toAddresses", "ccAddresses", "recipientDomains"])
    def test_a_list_is_capped_at_the_stored_maximum(self, field) -> None:
        from app.utils.mail_address import MAIL_RECIPIENTS_STORED_MAX

        at_cap = [f"u{i}@x.com" for i in range(MAIL_RECIPIENTS_STORED_MAX)]
        assert self._validator().is_valid({**self.BASE, field: at_cap})
        assert not self._validator().is_valid({**self.BASE, field: [*at_cap, "one-more@x.com"]})

    def test_the_schema_stays_strict_and_closed(self) -> None:
        assert documents.mail_record_schema["level"] == "strict"
        assert documents.mail_record_schema["rule"]["additionalProperties"] is False
        assert not self._validator().is_valid({**self.BASE, "conversation": "m:t"})

    def test_the_node_validator_accepts_the_fields(self) -> None:
        from app.schema.node_validator import NodeSchemaValidator

        NodeSchemaValidator().validate_node_update(CollectionNames.MAILS.value, self.FULL)
