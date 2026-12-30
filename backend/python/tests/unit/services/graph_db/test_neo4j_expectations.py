"""What ``_cypher_expectations`` compares: the names a caller uses are the interface's, not Neo4j's."""
from app.services.graph_db.neo4j.neo4j_provider import _cypher_expectations


def test_the_key_is_compared_on_the_property_neo4j_stores_it_as() -> None:
    parameters: dict = {}
    assert _cypher_expectations({"_key": "r1", "virtualRecordId": None}, parameters) == ["n[$f0] = $v0", "n[$f1] IS NULL"]
    assert parameters == {"f0": "id", "v0": "r1", "f1": "virtualRecordId"}
