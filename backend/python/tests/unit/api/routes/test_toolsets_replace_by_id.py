"""Saving an edited toolset record replaces it in the stored list; a record deleted since it was read is a 409, never
put back by the save."""

import pytest

from app.api.routes.toolsets import _replace_by_id
from app.config.configuration_service import ConfigConflict

PATH = "/services/toolset-instances"


def test_the_record_of_this_id_is_replaced_and_the_others_kept() -> None:
    mutate = _replace_by_id(PATH, "b", {"_id": "b", "name": "new"})
    assert mutate([{"_id": "a"}, {"_id": "b", "name": "old"}]) == [{"_id": "a"}, {"_id": "b", "name": "new"}]


@pytest.mark.parametrize("current", [[{"_id": "a"}], [], None])
def test_a_record_deleted_meanwhile_is_a_conflict_not_appended(current: object) -> None:
    with pytest.raises(ConfigConflict):
        _replace_by_id(PATH, "b", {"_id": "b"})(current)
