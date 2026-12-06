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
    # Stamped by builds of the stranded-record sweep change before main took 12 (work fields): databases such builds stamped must still take the merged rule.
    # The 12 those builds stamped (02953de361203b0e10d95777f35ad0e412c04276adc6dd0aa18ff7747eb132af: + deferralPending, strandRepublish, waitingMarker) collides
    # with main's 12 above and is recorded here only.
    13: "f6e24a87e021c59d3c1a2ade836c6a311c97f93d6000b1a0cfb35c23a1d2315e",  # a build of this change: 10 and the sweep fields, before main's 11
    14: "3efb6c1e25f962d46a5473d43ec9c20429105c51191db3a6caf2e77204874bdc",  # a build of this change: 11 (sourceAttributes) and the sweep fields
    15: "988730eeda8045bf2d211ba2168a43b5abcaf503fde3a30ac27cc69bf89ea377",  # 12 (main's work fields) and what the stranded-record sweep reads (deferralPending, waitingMarker, strandRepublish)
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
