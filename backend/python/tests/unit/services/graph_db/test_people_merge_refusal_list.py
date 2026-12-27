"""The ArangoDB people merge refuses to fold, and refuses to delete, a person that holds an edge of any collection the
graph schema lets name a person besides entityRelations. A new such collection must join the refusal list, or a merge
could fold away a person that holds access through it."""
from __future__ import annotations

from app.config.constants.arangodb import CollectionNames
from app.schema.arango.graph import EDGE_DEFINITIONS
from app.services.graph_db.arango.arango_http_provider import PERSON_NON_RELATION_EDGES


def test_the_refusal_list_is_every_edge_collection_that_names_a_person() -> None:
    people = CollectionNames.PEOPLE.value
    naming = {d["edge_collection"] for d in EDGE_DEFINITIONS
              if people in (*d["from_vertex_collections"], *d["to_vertex_collections"])}
    assert naming - {CollectionNames.ENTITY_RELATIONS.value} == set(PERSON_NON_RELATION_EDGES)
