"""What may be put into the text of a Cypher statement."""
import pytest

from app.services.graph_db.neo4j.statements import fill, known_label


def test_a_part_is_put_in_as_it_is_and_is_not_read_for_holes() -> None:
    assert fill("MATCH (n:<<label>>) <<lock>>", label=known_label("Record"), lock="<<label>>") == "MATCH (n:Record) <<label>>"


@pytest.mark.parametrize("parts", [{}, {"label": "Record", "other": "x"}])
def test_the_holes_and_the_parts_have_to_match(parts: dict[str, str]) -> None:
    with pytest.raises(ValueError, match="differ"):
        fill("MATCH (n:<<label>>)", **parts)


@pytest.mark.parametrize("label", ["", "record", "Record) DETACH DELETE (n", "NotALabel"])
def test_only_a_label_of_a_collection_passes(label: str) -> None:
    with pytest.raises(ValueError, match="not a label of ours"):
        known_label(label)
