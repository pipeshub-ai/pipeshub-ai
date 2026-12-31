"""A field's name is its key in the registry: a second field with a taken name must stop the import, never replace the
first one unseen (a mail field and a chat flag once shared a name, and the mail field went missing)."""

from __future__ import annotations

import pytest

from app.modules.retrieval.record_fields import (
    FIELDS,
    INTERNAL_FIELDS,
    FieldKind,
    RecordField,
    Store,
    by_name,
)


def _field(name: str, store: Store) -> RecordField:
    return RecordField(name, FieldKind.VALUE, store, "p", None, description="d")


def test_a_second_field_with_a_taken_name_is_refused() -> None:
    with pytest.raises(ValueError, match="has_attachment"):
        by_name((_field("has_attachment", Store.MAIL), _field("has_attachment", Store.CHANNEL)))


def test_distinct_names_are_kept_in_order() -> None:
    first, second = _field("a", Store.RECORD), _field("b", Store.RECORD)
    assert list(by_name((first, second)).items()) == [("a", first), ("b", second)]


def test_no_internal_field_takes_a_name_the_model_sees() -> None:
    assert not set(FIELDS) & set(INTERNAL_FIELDS)
