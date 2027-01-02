"""The records and apps schemas carry a generation, and a change to a rule must raise it.

A process applies its own schema only while the live generation is lower. A rule changed without a new generation
would never reach a database that already holds the old one, so the rule's hash is pinned to the number.
"""

from __future__ import annotations

import copy
import hashlib
import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

from app.schema.arango.documents import (
    AGENT_SKILLS_SCHEMA_GENERATION,
    APP_SCHEMA_GENERATION,
    MAIL_SCHEMA_GENERATION,
    MESSAGE_SCHEMA_GENERATION,
    RECORD_GROUP_SCHEMA_GENERATION,
    RECORD_SCHEMA_GENERATION,
    USER_SCHEMA_GENERATION,
    WEBPAGE_SCHEMA_GENERATION,
    agent_skill_versions_schema,
    agent_skills_schema,
    app_schema,
    mail_record_schema,
    message_record_schema,
    record_group_schema,
    record_schema,
    user_schema,
    webpage_record_schema,
)
from app.schema.arango.edges import (
    NODE_RELATIONS_SCHEMA_GENERATION,
    RECORD_LINKS_SCHEMA_GENERATION,
    node_relations_schema,
    record_links_schema,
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
    # The stranded-record sweep's fields (15) and the owed-enrichment fields together: the rule that both changes need, landed second.
    16: "91beec4fb1e71e9e314974733c5106682d9eaa2478ec905dcb7306f4173e8133",  # 15 plus classifyOwed, classifyOwedDueAt, entitiesOwed, entitiesOwedDueAt, duplicateReconcileToken, owedSince
    # Builds of the OCR text layer's layered copy stamped 16 for their own rule (15 + ocrLayerDocumentId, ocrLayerRev:
    # fc10b3075e801b428070680689a08960ef3f11802e5f6ba9b144c4328aabf778), which collides with main's 16 above and is recorded
    # here only; 17 is above both.
    17: "7e0187fba3fd8daa876887c06c08152851fe2dedec33d8f9d7d8c4f6880d3b87",  # 16 + ocrLayerDocumentId, ocrLayerRev (the OCR text layer's layered copy)
    18: "39144a9eaf9e40a7a75552f04e2e87b6e6c14b43d883a41f04d96c51c2103892",  # + indexedRevisionId
    19: "a6c87411d3dff446d9242e08ded83bd9a901b2630f886a0f1ff5f3cc470c92f7",  # + BOX PERSONAL connectorName
    20: "c6021e827436e545fd725c7d46f62eb66cc38f491ae5ff1a1651f20d60c8d795",  # + sourceVersionTimestamp, sourceVersionRevisionId, sourceVersionPendingAt, statedDocumentTimestamp, statedDocumentDateBy, statedDocumentDateVia
    # Builds of the artifact-repair change stamped 20 for their own rule (19 + pendingVersionRunId:
    # 87b9478ccd12d6be1281515a67cee1ed928b5c4934956737e64d50668954d975), which collides with main's 20 above and is recorded
    # here only; 21 is above both.
    21: "0107e0c89bf8ed7945c3b45f7f95a26e8a464b98b052d071940366c6756eae99",  # + pendingVersionRunId
    # Builds of the claim-write change stamped 20 (19 + extractedAttributes, valuesAsOf, sourceVersion, attrRev, changedAt:
    # 3152206e5c47bdecfc71661e14784d3deb8e68c26aaf621378000c5c3b664dd1) and 21 (+ the resolved values Neo4j keeps on the record node:
    # b4a9df948af02c3e07e9d06ac46ba320090acfc9280f76793b3d9e536f703923), which collide with main's 20 and 21 above and are recorded
    # here only; 22 is above both.
    22: "aa3d6c91a2a2336164a9caa4d42542a77bcbab09f039180115c85f0f168729aa",  # 21 + the claim fields (extractedAttributes, valuesAsOf, sourceVersion, attrRev, changedAt) and the resolved values (rv_*, rvFence, rvHash)
    # Builds of the link-keys change stamped 19 (18 + linkKeysDigest, linkRefsDigest, linksJoinPending:
    # 1550aa824f9aa348d3ec902bac32512c66c80743b6a704629782150e1baf3385) and 22 (21 + the same fields:
    # c2c20029add58880d23602f434ab2236460785b7ccefd526daf7d5d1c218e28e), which collide with main's 19 and 22 above and are
    # recorded here only; 23 is above both.
    23: "876d5d04fc9de6cd32872b66ea9f91d0b1cc4ce4e3aea88f427034f078e8b857",  # 22 + linkKeysDigest, linkRefsDigest, linksJoinPending (links between records of different connectors)
    24: "edddba1fe138fe81cae83495ed14ef0a84cf8d3a3c9a81ef22a216bc83a38151",  # + contentState
    25: "d63eef6d1bd5401a14626fd75b9763eb2b45aad163fdd38a78518e5bbf91cce7",  # + CUSTOM SOURCE connectorName
    26: "07218bcee9231afec2e8d0a3150fbe4734eac0f004f9f097c90ae1828b0b9013",  # + rebuildClaimToken
    27: "98ac9f8f889fbf5dd29171e14a97b09ec302643582e6b689b067ff3d4a6c6a0f",  # + commenterCount
    28: "3e801d313effc7a848d8b0a981416fa7a1faaec838e369f998332f23371e5ad4",  # + commentersPartial
    29: "dfb4c260f055ef00563c2830dbe58c969ff58b418a71a64c7b722f7b04e71406",  # + authorsPartial
}
# Change record_group_schema's rule -> bump RECORD_GROUP_SCHEMA_GENERATION, then pin the new hash here.
RECORD_GROUPS_PINNED = {
    1: "dc77da539f5b1945ade1c17b978919b1eea54a4ad46b0a210670978ef85114d6",  # + repoKey
    2: "dca9132d25e5109d8e5297f64fc30ce5080db23ce356888bd04205be58e6b77d",  # + BOX PERSONAL connectorName
    3: "b8b8121def2dddc0fc7c66e1a0311299e9c96cedd46e7e90ae7283f0df6b87a9",  # + hideWeburl
    # Builds of the claim-write change stamped 3 for their own rule (2 + sourceAttributes, attrRev, changedAt:
    # 0884c4e6172d90617aec4bcd12a0d84c27ff88bbce74bbc8b63d583b9fef23eb), which collides with main's 3 above and is recorded
    # here only; 4 is above both.
    4: "7748e9c7d68b5c7e8db83c7d18ef1208ed57f7458307d139ef1929ea778ccf65",  # 3 + sourceAttributes, attrRev, changedAt (group subjects)
    5: "f071595bd793614ba9c9800663995b4e92e172ff1f1cf5421a506bb91c2af301",  # + CONTAINER groupType, CUSTOM SOURCE connectorName
    6: "912ca3920d4140ed4f953d65dd4e90e92cc34a64feae08d3207a55138db8200e",  # + channelType, channelSharing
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
    # Builds with the property sweep stamped 6 for their own rule (5 + propSweepEpoch, propSweep); 7 is above both.
    7: "f126a589f37741f194a8c265c4a163d255d2eb2107cda444064cda2276e94c7e",  # 6 + propSweepEpoch, propSweep
    8: "416aa83ffdeec758e5f44f469d735453043fc77e2632bfa8a2412c3c91042ae6",  # + bootResumeToken
    9: "cb379a6acc9b408f8b25943d3617d7f19f9a81133f1ce4d18da2bb12c246741e",  # + syncStartClock, syncStartedAtStore (an earlier build's rule: a database that build raised to 9 must be widened by 10)
    10: "70bf61d6e62d196528d7a8dc2c66d00d72f96faea9b53b269e3d336617581b00",  # + syncStartedAtStoreFor, syncHeartbeatClock, syncHeartbeatSeen, syncHeartbeatSeenAt
    11: "eb8613495d79a9dae4c0cced61e444bb2eb12527d65373bccfb7686b75d4c771",  # + failedSyncsInARow
    12: "239de0ad84910230520c8d70c4db0238f1a7c9a297ee513923232ee8a8a1a16c",  # + syncRunPod, syncStopRequestedFor
    13: "01c5ea72ff86ef69762f89c0e09fb732dd75227b37bb46347c7987fd0d24804f",  # + versionTimeMarkAfterKey, versionTimeMarkDone, versionTimeBackfilled
    # Builds of the records-when-off change stamped 12 and 13 for their own rules, without the fields of main's 12 and 13. Their 12
    # (75159e118d8f0b577f69f34e6693d0bbde9e6b75d72aa8dca5dc05076d3bb6a8: + recordsWhenOff, adminOffAt, credentialsRevokedAt, configSaveOffAt)
    # and 13 (c665d55a2a604692354bdca08452c16356f1d01a0d51d5c28da1c1d0360f383d: + handedOffSeq) collide with those above and are
    # recorded here only; 14 is above both.
    14: "83c2dc2d988acd7b13fe3d5a29e4f106bc8e32c01102f6274932ef924f9c6f53",  # + recordsWhenOff, adminOffAt, credentialsRevokedAt, configSaveOffAt, handedOffSeq
    # Builds of the connector-declarations change stamped 13 for their own rule (12 + connectorDeclaration:
    # 800236d223fa7b95607e94d8427a34c7b309a589114cd766a7bd732508a4169e), which collides with main's 13 above and is recorded
    # here only; 15 is above both.
    15: "69ea6f6fa7b342211a87d3001a0af8027f6f8729e76273027cffaef1dd345e76",  # + connectorDeclaration
    # Builds of the sync progress change stamped 7, 8, 11, 12, 13 and 15 for their own rule, on whatever main had then:
    # f0f5912ff2fe5e812fd418f99cd5e0f21697c9f8e32d05767bcb45f121840237, 18608a56d3e0530838d25f7d8bc2c76d73596ce7f6f08ae2207cae9f04cb26d3,
    # 69c5efaddb33fed512d86a8f15a65914e56979e40fca8aac21fd2be662ddd461, 82042bbd2fd2cc531e5b40f2701063376b532cb4cd3add5c3ec401b66c4743b6,
    # 63769dfffcdaff1cd3c55f6e59d21f73ce883d694fbc01aa92ca045135771280 and
    # fd71353785f0d8d455bc176e7f6273aa5a3a2c2b2cf0f2c64884ca271f6af5d4. They collide with main's own; 16 is above them all.
    16: "6840a2a5b69ae2ad7b48b7369e52c42a5f22c440fcb3754a01c499e536471e5b",  # + syncProgress, syncRuns, lastSyncError, awaitingFirstSync, readyAtTimestamp
    17: "6a628f3866e0f6132c0ee794557d2ac9bb35a5977b81179774096584d49c13b5",  # + switchOffNoticePendingAt
    18: "a18a7141db7c6413ebad6f7f821b32260c274ea56d8ad6da7937af9aebe35e18",  # + linkKeysRunFor, linkKeysRunVersion, linkCatchUpFrom
    # Builds of the accessLimitKept change stamped 16, 17 and 18 for their own rule, on whatever main had then
    # (617073700a07dd61ebd7ba00b9c967527b881627eaa86c53e27ea6e381c3f31f,
    # 09e789dcff865c9b255786a2d534bbcff912c50cdf54ef758dc490c24fc2ca9d and
    # cd403930d101d369cdb139128ea11816c9f8196fd00edc8f08c632a7da646271). They collide with main's own; 19 is above them all.
    19: "775998681be994d9a97d899cea30b7859cec488af3c3c0327632899608598fb1",  # + accessLimitKept
    20: "f2d5a3f30aa713dcd2ae67f2d148832a408d1330ae03411c71a813369d794dc7",  # + accessLimitHeldBy
    21: "6dd2e2e0048bac3b0182bec5a2c3ed4d5cb8c215784b4cf19f11826def1628c8",  # + accessLimit NONE, the custom source's fields, accessCheckPending
    22: "17bb4fcbb5d93c357d3c06279514930abdb414959b45423232435d443392ea4d",  # + commentersBackfilled
    23: "7551cd75354b554d17c7ebdcc048cf1c7dbf22682c85a646c79cfafb3facab9b",  # + chatAuthorsCursor, chatAuthorsClaim, chatAuthorsClaimUntil, chatAuthorsVersion
    24: "8d37e7f29bc77611df6bb394398951709d8ea5a0e96d6da660d08d8ec5b010ca",  # + permissionWarnings
    25: "cbc5485bb318d12903a7fa78181577bfc72bb6df2a11fe961977875323dc6c60",  # + scopeCurrentAt
    26: "d7c95961d1f0057d595170c87d9cd7e45119369ef7b7da7dd216ee2689b6280c",  # + appMessagesSkipped
    27: "10bfa89d6bfc519591066d9566ea7718b34ca33973aa8ba73d54255ed4356b95",  # + appMessagesSkippedFrom
}
# Change webpage_record_schema's rule -> bump WEBPAGE_SCHEMA_GENERATION, then pin the new hash here.
WEBPAGES_PINNED = {
    1: "b61d7a05836840333bb0b838f812425dd97a3733439d30a81f445219d6195b9e",  # + labels
}
# Change message_record_schema's rule -> bump MESSAGE_SCHEMA_GENERATION, then pin the new hash here.
MESSAGES_PINNED = {
    1: "8bee417d8ffda7d5a258db46cf62e6d714c0ef1571c818dcdb7d8e1b6130b917",  # + hasAttachments, hasLinks, hasEdits, inThread
    2: "f975a9a9fe379dfa9f1ac3f51f68dfcef1b9d77e3e67d8a8c624887fca8c8a02",  # + writerKind, appIds, appNames
    3: "e1336c4f4ebc858bb33ca9d6c71d3197800efed6383d5c7b96e1103ac04ca852",  # + writerKind, appIds, appNames null where not told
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


def test_the_messages_rule_hash_is_pinned_to_its_generation() -> None:
    assert MESSAGE_SCHEMA_GENERATION in MESSAGES_PINNED, "a new generation needs its rule hash pinned here"
    assert _hash(message_record_schema) == MESSAGES_PINNED[MESSAGE_SCHEMA_GENERATION], (
        "message_record_schema changed: raise MESSAGE_SCHEMA_GENERATION and pin the new hash in this file"
    )
    assert generation_of_schema(message_record_schema) == MESSAGE_SCHEMA_GENERATION


def test_the_webpages_rule_hash_is_pinned_to_its_generation() -> None:
    assert WEBPAGE_SCHEMA_GENERATION in WEBPAGES_PINNED, "a new generation needs its rule hash pinned here"
    assert _hash(webpage_record_schema) == WEBPAGES_PINNED[WEBPAGE_SCHEMA_GENERATION], (
        "webpage_record_schema changed: raise WEBPAGE_SCHEMA_GENERATION and pin the new hash in this file"
    )
    assert generation_of_schema(webpage_record_schema) == WEBPAGE_SCHEMA_GENERATION


def test_the_chat_flags_are_booleans_that_are_never_null() -> None:
    """Absent is unknown; a stored null would read as neither, so the schema refuses it."""
    props = message_record_schema["rule"]["properties"]
    for name in ("hasAttachments", "hasLinks", "hasEdits"):
        assert props[name] == {"type": "boolean"}, name


def test_the_record_groups_rule_hash_is_pinned_to_its_generation() -> None:
    assert RECORD_GROUP_SCHEMA_GENERATION in RECORD_GROUPS_PINNED, "a new generation needs its rule hash pinned here"
    assert _hash(record_group_schema) == RECORD_GROUPS_PINNED[RECORD_GROUP_SCHEMA_GENERATION], (
        "record_group_schema changed: raise RECORD_GROUP_SCHEMA_GENERATION and pin the new hash in this file"
    )
    assert generation_of_schema(record_group_schema) == RECORD_GROUP_SCHEMA_GENERATION


# Change user_schema's rule -> bump USER_SCHEMA_GENERATION, then pin the new hash here.
USERS_PINNED = {
    1: "8a54a12c050205082f6aaa89db09710350a807319fdaa173a768f023577c4131",
}


def test_the_users_rule_hash_is_pinned_to_its_generation() -> None:
    assert USER_SCHEMA_GENERATION in USERS_PINNED, "a new generation needs its rule hash pinned here"
    assert _hash(user_schema) == USERS_PINNED[USER_SCHEMA_GENERATION], (
        "user_schema changed: raise USER_SCHEMA_GENERATION and pin the new hash in this file"
    )
    assert generation_of_schema(user_schema) == USER_SCHEMA_GENERATION


# Change agent_skills_schema or agent_skill_versions_schema -> bump AGENT_SKILLS_SCHEMA_GENERATION, then pin both hashes.
AGENT_SKILLS_PINNED = {
    1: "dd0419d71f58f6a8d045d5f4573c4f9c975b18d399d296452bea2ce1ef6aca6c",
    2: "945c86593ec79c4cb170a7d4689636d8365e5664ecaf2bceaa15954f8622fe7d",  # skill files in blob storage
    3: "471c6137d2e3c0964d0a0d3311a55d761f0e3764c52d64c4b9c88f0e8f2e1980",  # the approval stamp of a learned skill
    4: "90aad74e53817536134ce8976d85ef72eb1fcc1a3810e6157f859be4f58f04ed",  # skill shares with roles; a warning stored with each skill file
}
AGENT_SKILL_VERSIONS_PINNED = {
    1: "ecbf10133e2fe13a820ba339a4af05566488938044dbe0a91b531d56539988b9",
    2: "0982a115dc37bae9989e187461cceb2dd7b50cbec2f58b6a562209c02de07008",  # skill files in blob storage
    3: "0982a115dc37bae9989e187461cceb2dd7b50cbec2f58b6a562209c02de07008",  # unchanged rule; the generation moves with the skills rule
    4: "bf16ebf115d2193cfe053edf17b6cf8480469dfcec2def6cfaeb5fd1029e43f4",  # the shares a deleted skill had; a warning stored with each skill file
}


@pytest.mark.parametrize(
    ("schema", "pinned"),
    [
        (agent_skills_schema, AGENT_SKILLS_PINNED),
        (agent_skill_versions_schema, AGENT_SKILL_VERSIONS_PINNED),
    ],
    ids=["agent_skills", "agent_skill_versions"],
)
def test_the_agent_skills_rule_hashes_are_pinned_to_their_generation(
    schema: dict, pinned: dict[int, str]
) -> None:
    assert AGENT_SKILLS_SCHEMA_GENERATION in pinned, (
        "a new generation needs its rule hash pinned here"
    )
    assert _hash(schema) == pinned[AGENT_SKILLS_SCHEMA_GENERATION], (
        "an agent skills schema changed: raise AGENT_SKILLS_SCHEMA_GENERATION and pin the new hashes in this file"
    )
    assert generation_of_schema(schema) == AGENT_SKILLS_SCHEMA_GENERATION


# Change mail_record_schema's rule (MAIL_RECIPIENTS_STORED_MAX included) -> bump MAIL_SCHEMA_GENERATION, then pin the new hash here.
MAILS_PINNED = {
    1: "0c7f7e79bd226b5b37e062303df7d7fe1340323b79ed30c10c851268c0b66fec",  # the address fields, the mailbox id, the attachment flag
    2: "13e24aeec268938480425f66a7bf1c376636126c04749fde72e296385c5a1747",  # + isRead, flagStatus, importance, attachmentNames, listId, recipientsPartial
}


def test_the_mails_rule_hash_is_pinned_to_its_generation() -> None:
    assert MAIL_SCHEMA_GENERATION in MAILS_PINNED, "a new generation needs its rule hash pinned here"
    assert _hash(mail_record_schema) == MAILS_PINNED[MAIL_SCHEMA_GENERATION], (
        "mail_record_schema changed: raise MAIL_SCHEMA_GENERATION and pin the new hash in this file"
    )
    assert generation_of_schema(mail_record_schema) == MAIL_SCHEMA_GENERATION


def test_a_change_to_the_stored_recipient_cap_fails_the_mails_pin() -> None:
    changed = copy.deepcopy(mail_record_schema)
    changed["rule"]["properties"]["toAddresses"]["maxItems"] += 1
    assert _hash(changed) != MAILS_PINNED[MAIL_SCHEMA_GENERATION]


# Change node_relations_schema / record_links_schema (a RecordRelations value added changes both) -> bump its generation
# and pin the new hash here.
NODE_RELATIONS_PINNED = {
    1: "45e3510c59e0f711119267b8acc01898a0427717c4f28c2e2034873501fe1665",  # + BINDS
}
RECORD_LINKS_PINNED = {
    1: "2d376f3adf08c6316594d91ad48944fce4de335905d623c30c367b44af92b4d3",  # + BINDS
}


@pytest.mark.parametrize(
    ("schema", "pinned", "generation"),
    [
        (node_relations_schema, NODE_RELATIONS_PINNED, NODE_RELATIONS_SCHEMA_GENERATION),
        (record_links_schema, RECORD_LINKS_PINNED, RECORD_LINKS_SCHEMA_GENERATION),
    ],
    ids=["node_relations", "record_links"],
)
def test_the_relation_enum_rule_hashes_are_pinned_to_their_generation(
    schema: dict, pinned: dict[int, str], generation: int
) -> None:
    assert generation in pinned, "a new generation needs its rule hash pinned here"
    assert _hash(schema) == pinned[generation], (
        "an edge schema changed (a new relation?): raise its generation and pin the new hash in this file"
    )
    assert generation_of_schema(schema) == generation


# The ledger is the append-only record of every pin that has shipped. The pin tables above must agree with it, so a
# merge that swaps an old pin's hash for a new rule's hash has to edit a ledger line too, which review can see; CI
# (check_schema_ledger_append_only.py) fails a PR that changes a line the base branch already has.
LEDGER = Path(__file__).with_name("schema_pins.ledger")
_LEDGER_TABLES = (
    "records",
    "record_groups",
    "apps",
    "users",
    "agent_skills",
    "agent_skill_versions",
    "mails",
    "messages",
    "webpages",
    "node_relations",
    "record_links",
)
_LEDGER_LINE = re.compile(
    rf"({'|'.join(_LEDGER_TABLES)}) ([1-9][0-9]*) ([0-9a-f]{{64}})"
)
Ledger = dict[tuple[str, int], str]


def _read_ledger(text: str) -> Ledger:
    """Parse strictly: blank and whole-line # comment lines are skipped; anything else is exactly `table n sha256`."""
    entries: Ledger = {}
    for number, raw in enumerate(text.splitlines(), 1):
        if not raw.strip() or raw.lstrip().startswith("#"):
            continue
        match = _LEDGER_LINE.fullmatch(raw)
        assert match, (
            f"ledger line {number} is not '<table> <generation> <sha256>': {raw!r}"
        )
        key = (match[1], int(match[2]))
        assert key not in entries, f"ledger lists {key} twice"
        entries[key] = match[3]
    return entries


def _pin_problems(ledger: Ledger, tables: dict[str, dict[int, str]]) -> list[str]:
    """Pins that disagree with the ledger: a changed hash, a removed pin, or a pin the ledger lacks."""
    pins = {
        (name, gen): digest
        for name, pinned in tables.items()
        for gen, digest in pinned.items()
    }
    problems = [
        f"{k[0]} generation {k[1]} changed hash: shipped pins are append-only, take the next number"
        for k in ledger
        if k in pins and pins[k] != ledger[k]
    ]
    problems += [
        f"{k[0]} generation {k[1]} was removed from the pins"
        for k in ledger
        if k not in pins
    ]
    problems += [
        f"{k[0]} generation {k[1]} is not in schema_pins.ledger: append it there"
        for k in pins
        if k not in ledger
    ]
    return problems


_TABLES = {
    "records": PINNED,
    "record_groups": RECORD_GROUPS_PINNED,
    "apps": APPS_PINNED,
    "users": USERS_PINNED,
    "agent_skills": AGENT_SKILLS_PINNED,
    "agent_skill_versions": AGENT_SKILL_VERSIONS_PINNED,
    "mails": MAILS_PINNED,
    "messages": MESSAGES_PINNED,
    "webpages": WEBPAGES_PINNED,
    "node_relations": NODE_RELATIONS_PINNED,
    "record_links": RECORD_LINKS_PINNED,
}
_H1, _H2, _H3 = "1" * 64, "2" * 64, "3" * 64
_SYNTHETIC = f"# a comment\n\nrecords 1 {_H1}\nrecords 2 {_H2}\napps 1 {_H3}\n"
_SYNTHETIC_TABLES = {"records": {1: _H1, 2: _H2}, "apps": {1: _H3}}


# A build whose rules extend these keeps its own generations in this optional file, in the ledger's format: they join the
# pins above and count as ledger lines. Absent here.
EXTRA_LEDGER = LEDGER.with_name("schema_pins_extra.ledger")


def _with_extra_pins(tables: dict[str, dict[int, str]], ledger: Ledger, extra_text: str) -> Ledger:
    """Adds the extra file's pins to ``tables`` in place; returns the ledger with its lines."""
    extra = _read_ledger(extra_text)
    taken = sorted(k for k in extra if k in ledger)
    assert not taken, f"extra pins {taken} are also in the shared ledger: take numbers of their own"
    for (table, generation), digest in extra.items():
        tables[table][generation] = digest
    return {**ledger, **extra}


_LEDGER_WITH_EXTRA = _with_extra_pins(_TABLES, _read_ledger(LEDGER.read_text()), EXTRA_LEDGER.read_text() if EXTRA_LEDGER.is_file() else "")


def test_the_pins_only_ever_append_to_the_ledger() -> None:
    assert _pin_problems(_LEDGER_WITH_EXTRA, _TABLES) == []


def test_a_synthetic_ledger_agrees_with_its_pins() -> None:
    assert _pin_problems(_read_ledger(_SYNTHETIC), _SYNTHETIC_TABLES) == []


def test_the_ledger_catches_a_rewritten_pin() -> None:
    """The negative control: a shipped pin given a new hash, or dropped, is reported."""
    ledger = _read_ledger(_SYNTHETIC)
    rewritten = {**_SYNTHETIC_TABLES, "records": {1: _H1, 2: "0" * 64}}
    assert _pin_problems(ledger, rewritten) == [
        "records generation 2 changed hash: shipped pins are append-only, take the next number"
    ]
    dropped = {**_SYNTHETIC_TABLES, "apps": {}}
    assert _pin_problems(ledger, dropped) == [
        "apps generation 1 was removed from the pins"
    ]


def test_the_next_generation_appends_without_touching_the_old_ones() -> None:
    ledger = _read_ledger(_SYNTHETIC)
    grown = {**_SYNTHETIC_TABLES, "records": {1: _H1, 2: _H2, 3: "4" * 64}}
    assert _pin_problems(ledger, grown) == [
        "records generation 3 is not in schema_pins.ledger: append it there"
    ]
    assert _pin_problems({**ledger, ("records", 3): "4" * 64}, grown) == []


@pytest.mark.parametrize(
    "line",
    [
        f"records 3 {_H1}  # a trailing comment",
        f"widgets 3 {_H1}",
        "records 3 abc",
        f"records 3 {'G' * 64}",
        f"records 0 {_H1}",
        f"records x {_H1}",
        f"records 3 {_H1} extra",
        f"records  3 {_H1}",
    ],
)
def test_a_malformed_ledger_line_is_rejected(line: str) -> None:
    with pytest.raises(AssertionError, match="is not '<table> <generation> <sha256>'"):
        _read_ledger(line)


def test_a_duplicate_ledger_entry_is_rejected() -> None:
    with pytest.raises(AssertionError, match="twice"):
        _read_ledger(f"records 3 {_H1}\nrecords 3 {_H2}\n")


# The two guards against a conflict resolved by "take theirs": merge=union keeps both sides' new lines, and the CI
# script fails a changed or removed base line. Both run against a throwaway repository with a real conflict.
_ROOT = next(
    p for p in Path(__file__).resolve().parents if (p / ".github" / "scripts").is_dir()
)
_SCRIPT = _ROOT / ".github" / "scripts" / "check_schema_ledger_append_only.py"
_REL = "backend/python/tests/unit/schema/schema_pins.ledger"
_ENV = {
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@example.com",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@example.com",
}


def _run(repo: Path, *cmd: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    import os

    return subprocess.run(
        list(cmd),
        cwd=repo,
        check=check,
        capture_output=True,
        text=True,
        env={**os.environ, **_ENV, "GIT_CONFIG_GLOBAL": "/dev/null"},
    )


def _repo_with_ledger(tmp_path: Path) -> Path:
    _run(tmp_path, "git", "init", "-q", "-b", "main")
    (tmp_path / ".gitattributes").write_text(f"{_REL} merge=union\n")
    ledger = tmp_path / _REL
    ledger.parent.mkdir(parents=True)
    ledger.write_text(f"records 1 {_H1}\n")
    _run(tmp_path, "git", "add", "-A")
    _run(tmp_path, "git", "commit", "-q", "-m", "base")
    return tmp_path


def _check(repo: Path) -> subprocess.CompletedProcess[str]:
    return _run(repo, sys.executable, "-I", str(_SCRIPT), "main", _REL, check=False)


def test_ci_accepts_a_ledger_that_only_gained_lines(tmp_path: Path) -> None:
    repo = _repo_with_ledger(tmp_path)
    _run(repo, "git", "checkout", "-q", "-b", "pr")
    (repo / _REL).write_text(f"records 1 {_H1}\nrecords 2 {_H2}\n")
    _run(repo, "git", "commit", "-qam", "append")
    assert _check(repo).returncode == 0


def test_ci_accepts_an_edited_comment(tmp_path: Path) -> None:
    repo = _repo_with_ledger(tmp_path)
    (repo / _REL).write_text(f"# old note\nrecords 1 {_H1}\n")
    _run(repo, "git", "commit", "-qam", "comment on the base")
    _run(repo, "git", "checkout", "-q", "-b", "pr")
    (repo / _REL).write_text(f"# a reworded note\nrecords 1 {_H1}\n")
    _run(repo, "git", "commit", "-qam", "reword")
    assert _check(repo).returncode == 0


def test_ci_accepts_a_base_without_a_ledger(tmp_path: Path) -> None:
    repo = _repo_with_ledger(tmp_path)
    _run(repo, "git", "rm", "-q", _REL)
    _run(repo, "git", "commit", "-qm", "no ledger on the base")
    _run(repo, "git", "checkout", "-q", "-b", "pr")
    (repo / _REL).parent.mkdir(parents=True, exist_ok=True)
    (repo / _REL).write_text(f"records 1 {_H1}\n")
    _run(repo, "git", "add", "-A")
    _run(repo, "git", "commit", "-qm", "introduce it")
    assert _check(repo).returncode == 0


_EXTRA_REL = "backend/python/tests/unit/schema/schema_pins_extra.ledger"


def _check_default(repo: Path) -> subprocess.CompletedProcess[str]:
    """The check as CI calls it: the base ref only, so it reads the shared ledger and the optional extra one beside it."""
    return _run(repo, sys.executable, "-I", str(_SCRIPT), "main", check=False)


def test_ci_rejects_a_changed_line_of_the_extra_ledger(tmp_path: Path) -> None:
    """Pins kept in the optional extra ledger are shipped too: a rewritten line there fails like one in the shared ledger."""
    repo = _repo_with_ledger(tmp_path)
    (repo / _EXTRA_REL).write_text(f"records 101 {_H1}\n")
    _run(repo, "git", "add", "-A")
    _run(repo, "git", "commit", "-qm", "an extra pin")
    _run(repo, "git", "checkout", "-q", "-b", "pr")
    assert _check_default(repo).returncode == 0
    (repo / _EXTRA_REL).write_text(f"records 101 {_H2}\n")
    _run(repo, "git", "commit", "-qam", "rewrite it")
    result = _check_default(repo)
    assert result.returncode == 1
    assert f"records 101 {_H1}" in result.stderr
    _run(repo, "git", "rm", "-q", _EXTRA_REL)
    _run(repo, "git", "commit", "-qm", "drop it")
    assert _check_default(repo).returncode == 1


def test_ci_accepts_a_tree_without_an_extra_ledger(tmp_path: Path) -> None:
    repo = _repo_with_ledger(tmp_path)
    _run(repo, "git", "checkout", "-q", "-b", "pr")
    (repo / _REL).write_text(f"records 1 {_H1}\nrecords 2 {_H2}\n")
    _run(repo, "git", "commit", "-qam", "append")
    assert _check_default(repo).returncode == 0


def test_ci_rejects_a_changed_base_line(tmp_path: Path) -> None:
    repo = _repo_with_ledger(tmp_path)
    _run(repo, "git", "checkout", "-q", "-b", "pr")
    (repo / _REL).write_text(f"records 1 {_H2}\n")
    _run(repo, "git", "commit", "-qam", "take theirs")
    result = _check(repo)
    assert result.returncode == 1
    assert f"records 1 {_H1}" in result.stderr


def test_a_take_theirs_conflict_is_rejected_even_when_it_applies_cleanly(
    tmp_path: Path,
) -> None:
    """Two branches take generation 2; resolving as the second branch's line only drops the first's, and CI says so."""
    repo = _repo_with_ledger(tmp_path)
    for branch, digest in (("a", _H2), ("b", _H3)):
        _run(repo, "git", "checkout", "-q", "-b", branch, "main")
        (repo / _REL).write_text(f"records 1 {_H1}\nrecords 2 {digest}\n")
        _run(repo, "git", "commit", "-qam", branch)
    _run(repo, "git", "checkout", "-q", "main")
    _run(repo, "git", "merge", "-q", "a")
    _run(repo, "git", "checkout", "-q", "b")
    # merge=union keeps both new lines, so there is no conflict to "take theirs" on and the duplicate check can fire.
    _run(repo, "git", "rebase", "-q", "main")
    merged = _read_text(repo / _REL)
    assert f"records 2 {_H2}" in merged and f"records 2 {_H3}" in merged
    with pytest.raises(AssertionError, match="twice"):
        _read_ledger(merged)


def test_without_union_the_same_rebase_conflicts(tmp_path: Path) -> None:
    """The control: without merge=union the rebase stops on a conflict, where a hasty resolution takes one side."""
    repo = _repo_with_ledger(tmp_path)
    (repo / ".gitattributes").write_text("")
    _run(repo, "git", "commit", "-qam", "no union")
    for branch, digest in (("a", _H2), ("b", _H3)):
        _run(repo, "git", "checkout", "-q", "-b", branch, "main")
        (repo / _REL).write_text(f"records 1 {_H1}\nrecords 2 {digest}\n")
        _run(repo, "git", "commit", "-qam", branch)
    _run(repo, "git", "checkout", "-q", "main")
    _run(repo, "git", "merge", "-q", "a")
    _run(repo, "git", "checkout", "-q", "b")
    assert _run(repo, "git", "rebase", "main", check=False).returncode != 0


def _read_text(path: Path) -> str:
    return path.read_text()


def test_a_new_generation_is_the_next_number() -> None:
    """A process applies its schema only while the live generation is lower, so a skipped number is a schema that installs which ran this
    build never apply: a change takes the generation after the last pinned one, and whichever change merges later takes the next."""
    assert sorted(PINNED) == list(range(min(PINNED), RECORD_SCHEMA_GENERATION + 1))


def test_a_gap_in_the_pinned_generations_is_seen() -> None:
    """The negative control: pins that skip a number (a change that took 17 when 16 was next) do not satisfy the rule above."""
    gapped = {g: h for g, h in PINNED.items() if g != 14}
    assert sorted(gapped) != list(range(min(gapped), RECORD_SCHEMA_GENERATION + 1))


def test_the_agent_skills_rule_accepts_the_approval_stamp_the_store_writes() -> None:
    """`GraphSkillStore.create_skill(approved_by=...)` stamps `approvedBy` and `approvedAtTimestamp`; the strict rule must
    allow them or approving a learned skill fails on ArangoDB and on the validated Neo4j path."""
    props = agent_skills_schema["rule"]["properties"]
    assert props["approvedBy"] == {"type": "string"}
    assert props["approvedAtTimestamp"] == {"type": "number"}


_VERSION_TIME_KEYS = {
    "sourceVersionTimestamp": 1_780_000_000_000,
    "sourceVersionRevisionId": "rev-2",
    "sourceVersionPendingAt": 1_780_000_000_000,
    "statedDocumentTimestamp": 1_779_926_400_000,
    "statedDocumentDateBy": "user-1",
    "statedDocumentDateVia": "user",
}


def _minimal_record(**extra: object) -> dict:
    return {
        "recordName": "a.pdf", "externalRecordId": "e1", "recordType": "FILE", "origin": "CONNECTOR",
        "createdAtTimestamp": 1, "connectorId": "c1", **extra,
    }


def test_the_version_time_and_stated_date_keys_are_in_generation_18() -> None:
    import jsonschema

    assert RECORD_SCHEMA_GENERATION >= 18
    jsonschema.validate(_minimal_record(**_VERSION_TIME_KEYS), record_schema["rule"])
    # Null is how a write removes a stale pair or marker.
    jsonschema.validate(_minimal_record(**dict.fromkeys(_VERSION_TIME_KEYS)), record_schema["rule"])
    jsonschema.validate(_minimal_record(statedDocumentDateVia="app"), record_schema["rule"])


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("sourceVersionTimestamp", "2026-05-28"),
        ("sourceVersionRevisionId", 7),
        ("sourceVersionPendingAt", "soon"),
        ("statedDocumentTimestamp", "2026-05-28"),   # never an ISO string: every stored time is epoch ms
        ("statedDocumentTimestamp", "28/05/2026"),
        ("statedDocumentTimestamp", 1_779_926_400_001),   # not 00:00 UTC of a day
        ("statedDocumentDateBy", 3),
        ("statedDocumentDateVia", "someone"),
    ],
)
def test_the_new_keys_refuse_wrong_types(key: str, value: object) -> None:
    import jsonschema

    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate(_minimal_record(**{key: value}), record_schema["rule"])


def test_extra_pins_join_the_tables_and_the_ledger() -> None:
    """A build whose rules extend these keeps its own generations in `schema_pins_extra.ledger` (absent here): they join
    the pins and count as ledger lines, and they may not take a number the shared ledger already has."""
    tables = {"records": {1: _H1}, "apps": {}}
    ledger = _with_extra_pins(tables, _read_ledger(f"records 1 {_H1}\n"), f"records 101 {_H2}\napps 101 {_H3}\n")
    assert tables == {"records": {1: _H1, 101: _H2}, "apps": {101: _H3}}
    assert _pin_problems(ledger, tables) == []
    with pytest.raises(AssertionError, match="also in the shared ledger"):
        _with_extra_pins({"records": {1: _H1}}, _read_ledger(f"records 1 {_H1}\n"), f"records 1 {_H2}\n")


def test_no_extra_pins_change_nothing() -> None:
    tables = {"records": {1: _H1}}
    assert _with_extra_pins(tables, _read_ledger(f"records 1 {_H1}\n"), "") == {("records", 1): _H1}
    assert tables == {"records": {1: _H1}}
