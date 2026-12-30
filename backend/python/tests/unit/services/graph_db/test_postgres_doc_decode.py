"""``base._doc``: a jsonb document as text or as a mapping, read as a dict of its own."""
from app.services.graph_db.postgres.base import _doc


def test_text_is_decoded_and_a_mapping_is_copied() -> None:
    assert _doc('{"a": [1, {"b": null}], "c": "x"}') == {"a": [1, {"b": None}], "c": "x"}
    given = {"a": 1}
    got = _doc(given)
    assert got == given and got is not given


def test_an_integer_wider_than_64_bits_is_read_whole() -> None:
    assert _doc('{"n": 123456789012345678901234567890}') == {"n": 123456789012345678901234567890}
