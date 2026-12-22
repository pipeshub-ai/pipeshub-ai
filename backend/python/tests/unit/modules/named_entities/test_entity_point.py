"""What a named entity's vector point is, and which named nodes get one.

Every writer of a named-entity point (the index path, the dedup path, the
entity index rebuild) builds it with ``EntityRecord.for_named_entity`` and
asks ``gets_vector_point`` first, so the writers cannot drift apart.
"""

import pytest

from app.models.entities import EntityRecord, EntityType, EntityTypeCategory
from app.modules.named_entities.domain.kinds import EntityKind, gets_vector_point


def test_the_factory_builds_the_point_with_the_records_membership() -> None:
    point = EntityRecord.for_named_entity("n1", "Acme", "org-1", "organization", "conn-1", "rg-1")

    assert (point.entity_type, point.kind, point.type_category) == (
        EntityType.NAMED_ENTITY, "organization", EntityTypeCategory.PREDEFINED,
    )
    assert (point.connector_ids, point.record_group_ids) == (["conn-1"], ["rg-1"])
    # The payload points already hold: same fields, no aliases, so only membership moves.
    assert point.to_vector_payload() == {
        "entityId": "n1", "entityType": "named_entity", "orgId": "org-1", "name": "Acme", "canonicalName": "Acme",
        "domain": None, "typeCategory": "predefined", "aliases": [], "level": None, "kind": "organization",
    }


def test_a_record_with_no_connector_or_group_gives_empty_membership() -> None:
    point = EntityRecord.for_named_entity("n1", "Acme", "org-1", "organization", None, "")

    assert (point.connector_ids, point.record_group_ids) == ([], [])


@pytest.mark.parametrize(("kind", "merged_into", "expected"), [
    (EntityKind.ORGANIZATION, None, True),
    ("Organization", None, True),           # a stored kind, in whatever case the store holds it
    (EntityKind.ORGANIZATION, "survivor", False),
    (EntityKind.PERSON, None, False),       # PII is never embedded
    (EntityKind.EMAIL, None, False),
    (EntityKind.DATE, None, False),         # a typed value, not a shared node
    ("not-a-kind", None, False),
])
def test_only_embeddable_non_pii_unmerged_nodes_get_a_point(kind, merged_into, expected) -> None:
    assert gets_vector_point(kind, merged_into) is expected
