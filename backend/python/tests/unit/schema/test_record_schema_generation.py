"""The records and apps schemas carry a generation, and a change to a rule must raise it.

A process applies its own schema only while the live generation is lower. A rule changed without a new generation
would never reach a database that already holds the old one, so the rule's hash is pinned to the number.
"""

from __future__ import annotations

import copy
import hashlib
import json

import pytest

from app.schema.arango.documents import (
    APP_SCHEMA_GENERATION,
    RECORD_GROUP_SCHEMA_GENERATION,
    RECORD_SCHEMA_GENERATION,
    app_schema,
    record_group_schema,
    record_schema,
)
from app.services.graph_db.arango.record_schema_guard import (
    generation_of_schema,
    is_record_schema_error,
)

# Change the rule -> this hash changes -> bump RECORD_SCHEMA_GENERATION, then update the pair below.
PINNED = {
    2: "53cf2c2c1dd02fc6616e59bc8d67814a25887b4debf7f26399178514fa03b829",
    3: "f3f0ab23062f1b5875c4788e74cfd6da94c6a617e8195eb4a69918890ff962b6",  # + pendingVirtualRecordId
    4: "6bb2f59179f808ffc4c9e0a65699433dcda3e743e648964959aff7798ddf290b",  # + refreshIntentId, refreshIntentAtMs, refreshDoneId
    5: "2bd8de874f749e4b50db9eb74e190a8454421135c5de15bf53119f546b5cf632",  # + incarnationId
    6: "de869b01e604dcf9eba8ac2c4d1854afe61e37deaf19615098f2ebe0fea54538",  # + indexedParser, indexedParserAt, indexedParserVrid, indexedParserSource
    7: "1e9862aa1f14c599127cd4014e6cbeef6c75f1136661ceed458d5f832f7e8add",  # + indexedMd5, pendingTaxonomyRefs
    8: "38cb8cba9a68b08cd185a0e5384b2f785d564d87d4975ceb30b208614f957b7b",  # + CLOUDFLARE R2 connectorName
    9: "eea21e16acad8d9b84cbe912b9c2d9fb1e7919bfc4739b33685ce402f1ddef82",  # + editionFields, chat-attachment uploader fields
    10: "7d343b9badd63aad4db5825c66a0cf482137ae08d8d14527e2e49e68fe136ad3",  # + purgeLastFailedAt
    # A record-index build before main took 10 stamped 10 for its own rule (+ sourceAttributes); 11 is above it.
    11: "c2f82220969ae267736beffe33e46da205b7a7b49eaf001e113c01a9a8a1e537",  # + sourceAttributes
    # Work-fields builds stamped 11 for their own rule; 12 is above it.
    12: "b6101eee3bcea3edff6dea846da04c33f9c80a5903160f66f7871b25c0d36cc0",  # recordType + RELEASE, ITERATION
    # Builds of this change made before it moved above main's generation stamped 13, with one of two rules: most of those commits wrote
    # `375180d3...` (the owed fields without `owedSince`), and a few wrote this one (with it). Neither is pinned as a current rule: the current
    # generation is above both, so a database stamped 13 is widened to the current rule (RecordSchemaGuard.ensure_wide) whichever it carries.
    13: "07726cf93e12dd46373b06e8c5c7285393248f88abb7d6817c400cd659471fce",  # an earlier build of the owed-enrichment change (+ classifyOwed, classifyOwedDueAt, entitiesOwed, entitiesOwedDueAt, duplicateReconcileToken, owedSince)
    14: "d3a722d5a601892f9b6060acfebdff122b0de81fe36fce725cc9a4999b510529",  # + classifyOwed, classifyOwedDueAt, entitiesOwed, entitiesOwedDueAt, duplicateReconcileToken, owedSince (an earlier build of this change: its rule before main took 12; stamped 14)
    # This change on top of main's 12: its owed fields as well (an earlier build had them at 12 with `d3a722d5...`, a rule main's 12 does not share).
    15: "2d04ee5e4006726a69f9d20a6b6ee86979a87ff3a327d797a565920204484f69",  # + the owed fields, duplicateReconcileToken, owedSince, on top of main's 12
}
# Change record_group_schema's rule -> bump RECORD_GROUP_SCHEMA_GENERATION, then pin the new hash here.
RECORD_GROUPS_PINNED = {
    1: "dc77da539f5b1945ade1c17b978919b1eea54a4ad46b0a210670978ef85114d6",  # + repoKey
}
# Change app_schema's rule -> bump APP_SCHEMA_GENERATION, then pin the new hash here.
APPS_PINNED = {
    1: "98a503a14a4e9c5c6c9d7268889bc88f8e0422abf815da390f0252ad88c51fe8",
    2: "cfdd018a2668045ed11c1fe51a478f0d30ad34001e918821299b1909e4a068bf",  # + accessLimit
    3: "db48101707174de95784700079f30fa221c6913b5fdad4dfc5ceed7573a8dfff",  # + scopeChangedAt, indexingFiltersChangedAt, lastFullSyncDeleteAt
    # Stamped by record-query and work-fields builds made before they took generation 3 above, without its fields;
    # 5 and 6 follow them so a database such a build stamped still takes the merged rule.
    4: "aae66c4a49f862874e1563356442719835fc6c4acb8ac8b905da50ade1c81939",
    5: "ce687bad959023f9cf0cca71f20e3358a9f226b87fdf88aaa6e083e7699a54c2",  # 3 + roleCarriers, roleCarriersVersion, roleCarriersComplete, roleCarriersAfter, roleCarriersScan, roleCarriersClaim, roleCarriersClaimUntil
    6: "135532f980ebbb86e7298eca7d23c0104be023edc7702c251084bc155bce6575",  # + entityFacetsState, Phase, AfterKey, Errors, Exhausted
}


def _hash(schema: dict) -> str:
    rule = {k: v for k, v in schema["rule"].items() if k != "$comment"}
    return hashlib.sha256(json.dumps(rule, sort_keys=True).encode()).hexdigest()


def test_the_rule_hash_is_pinned_to_its_generation() -> None:
    assert RECORD_SCHEMA_GENERATION in PINNED, "a new generation needs its rule hash pinned here"
    assert _hash(record_schema) == PINNED[RECORD_SCHEMA_GENERATION], (
        "record_schema changed: raise RECORD_SCHEMA_GENERATION and pin the new hash in this file"
    )


def test_the_apps_rule_hash_is_pinned_to_its_generation() -> None:
    assert APP_SCHEMA_GENERATION in APPS_PINNED, "a new generation needs its rule hash pinned here"
    assert _hash(app_schema) == APPS_PINNED[APP_SCHEMA_GENERATION], (
        "app_schema changed: raise APP_SCHEMA_GENERATION and pin the new hash in this file"
    )
    assert generation_of_schema(app_schema) == APP_SCHEMA_GENERATION


def test_a_change_without_a_bump_fails_the_pin() -> None:
    """The negative control: a property added to the rule changes the hash."""
    changed = copy.deepcopy(record_schema)
    changed["rule"]["properties"]["aNewField"] = {"type": ["string", "null"]}
    assert _hash(changed) != PINNED[RECORD_SCHEMA_GENERATION]


def test_the_marker_is_in_the_rule_and_parses_to_the_generation() -> None:
    assert generation_of_schema(record_schema) == RECORD_SCHEMA_GENERATION


@pytest.mark.parametrize("schema", [None, {}, {"rule": {}}, {"rule": {"$comment": "other"}}, {"rule": {"$comment": "gen=x"}}, {"rule": "x"}])
def test_a_missing_or_unparsable_generation_is_zero(schema: object) -> None:
    assert generation_of_schema(schema) == 0  # type: ignore[arg-type]


def test_a_schema_with_a_higher_generation_reads_higher() -> None:
    assert generation_of_schema({"rule": {"$comment": f"pipeshub-record-schema gen={RECORD_SCHEMA_GENERATION + 1}"}}) > RECORD_SCHEMA_GENERATION


def test_only_the_records_schema_message_is_a_narrowing() -> None:
    assert is_record_schema_error('{"errorNum":1620,"errorMessage":"Document does not match the record schema."}')
    assert not is_record_schema_error('{"errorNum":1620,"errorMessage":"Document does not match the file record schema."}')
    assert not is_record_schema_error('{"errorNum":1200,"errorMessage":"Document does not match the record schema."}')


def test_the_record_groups_rule_hash_is_pinned_to_its_generation() -> None:
    assert RECORD_GROUP_SCHEMA_GENERATION in RECORD_GROUPS_PINNED, "a new generation needs its rule hash pinned here"
    assert _hash(record_group_schema) == RECORD_GROUPS_PINNED[RECORD_GROUP_SCHEMA_GENERATION], (
        "record_group_schema changed: raise RECORD_GROUP_SCHEMA_GENERATION and pin the new hash in this file"
    )
    assert generation_of_schema(record_group_schema) == RECORD_GROUP_SCHEMA_GENERATION


def test_a_new_generation_is_the_next_number() -> None:
    """A process applies its schema only while the live generation is lower, so a skipped number is a schema that installs which ran this
    build never apply: a change takes the generation after the last pinned one, and whichever change merges later takes the next."""
    assert sorted(PINNED) == list(range(min(PINNED), RECORD_SCHEMA_GENERATION + 1))
