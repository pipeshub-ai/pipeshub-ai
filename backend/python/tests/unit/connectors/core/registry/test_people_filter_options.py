"""The people picker shared by the owner and author filters (``app/connectors/core/registry/people_options.py``), and
the SharePoint ``created_by`` hook that answers with it."""

from __future__ import annotations

import logging
from typing import Any

import pytest

from app.config.constants.arangodb import Connectors
from app.connectors.core.registry.filters import SyncFilterKey
from app.connectors.core.registry.people_options import (
    people_filter_options,
    people_labels,
    people_options,
)
from app.connectors.sources.microsoft.sharepoint_online.connector import (
    SharePointConnector,
)
from app.models.entities import AppUser

ANN = "0b1c2d3e-0000-4000-8000-000000000001"
BO = "0b1c2d3e-0000-4000-8000-000000000002"


def _user(source_id: str, email: str, name: str) -> AppUser:
    return AppUser(app_name=Connectors.SHAREPOINT_ONLINE, connector_id="c1", source_user_id=source_id, email=email,
                   full_name=name)


USERS = [
    _user(BO, "bo.kim@acme.test", "Bo Kim"),
    _user(ANN, "Ann.Lee@Acme.test", "Ann Lee"),
    _user("x-3", "cy@acme.test", ""),
    _user("x-4", "dee@acme.test", "dee@acme.test"),
]


def _ids(response: Any) -> list[str]:  # noqa: ANN401
    return [o.id for o in response.options]


@pytest.mark.parametrize(("search", "found"), [
    (None, [ANN, BO, "x-3", "x-4"]),
    ("  ", [ANN, BO, "x-3", "x-4"]),
    ("ann lee", [ANN]),
    ("LEE ann", [ANN]),
    ("ann.lee@ACME", [ANN]),
    ("kim", [BO]),
    ("000000000002", [BO]),
    ("x-3", ["x-3"]),
    ("acme.test", [ANN, BO, "x-3", "x-4"]),
    ("nobody", []),
])
def test_people_match_on_every_word_in_name_login_or_id_in_any_case(search: str | None, found: list[str]) -> None:
    assert _ids(people_options(USERS, 1, 20, search)) == found


def test_labels_name_the_person_and_their_login_once() -> None:
    labels = {o.id: o.label for o in people_options(USERS, 1, 20, None).options}

    assert labels == {
        ANN: "Ann Lee (Ann.Lee@Acme.test)", BO: "Bo Kim (bo.kim@acme.test)", "x-3": "cy@acme.test", "x-4": "dee@acme.test",
    }


def test_pages_do_not_overlap_or_drop_and_say_when_there_is_more() -> None:
    pages = [people_options(USERS, page, 3, None) for page in (1, 2, 3)]

    assert [_ids(p) for p in pages] == [[ANN, BO, "x-3"], ["x-4"], []]
    assert [p.has_more for p in pages] == [True, False, False]
    assert [(p.page, p.limit) for p in pages] == [(1, 3), (2, 3), (3, 3)]


def test_a_user_listed_twice_is_one_option() -> None:
    assert _ids(people_options([*USERS, _user(ANN, "ann@other.test", "Ann L")], 1, 20, "ann")) == [ANN]


def test_saved_values_get_their_labels_by_id_or_by_login_and_unknown_ones_none() -> None:
    labels = people_labels(USERS, [ANN, " BO.KIM@acme.test ", "gone@acme.test", "", "x-3"])

    assert [(o.id, o.label) for o in labels] == [
        (ANN, "Ann Lee (Ann.Lee@Acme.test)"), (" BO.KIM@acme.test ", "Bo Kim (bo.kim@acme.test)"), ("x-3", "cy@acme.test"),
    ]


class _Processor:
    def __init__(self, users: list[AppUser], fail: bool = False) -> None:
        self.users, self.fail, self.asked = users, fail, []

    async def get_all_app_users(self, connector_id: str, *, raise_on_error: bool = False) -> list[AppUser]:
        self.asked.append((connector_id, raise_on_error))
        if self.fail and raise_on_error:
            raise RuntimeError("graph down")
        return [] if self.fail else self.users


async def test_the_picker_reads_the_graph_so_that_an_outage_raises() -> None:
    processor = _Processor(USERS)

    got = await people_filter_options(processor, "c1", 1, 20, "kim")

    assert _ids(got) == [BO] and processor.asked == [("c1", True)]
    with pytest.raises(RuntimeError):
        await people_filter_options(_Processor(USERS, fail=True), "c1", 1, 20, None)


async def test_sharepoint_answers_created_by_with_the_synced_people() -> None:
    connector = SharePointConnector.__new__(SharePointConnector)
    connector.logger = logging.getLogger("test.sharepoint")
    connector.connector_id = "c1"
    connector.data_entities_processor = _Processor(USERS)

    got = await connector.get_filter_options(SyncFilterKey.CREATED_BY.value, page=1, limit=20, search="ann")

    assert [(o.id, o.label) for o in got.options] == [(ANN, "Ann Lee (Ann.Lee@Acme.test)")]


async def test_sharepoint_labels_saved_created_by_values_and_leaves_its_other_filters_alone() -> None:
    connector = SharePointConnector.__new__(SharePointConnector)
    connector.connector_id = "c1"
    connector.data_entities_processor = _Processor(USERS)

    labels = await connector.get_filter_option_labels(SyncFilterKey.CREATED_BY.value, [ANN.upper(), "bo.kim@acme.test"])

    assert [(o.id, o.label) for o in labels] == [
        (ANN.upper(), "Ann Lee (Ann.Lee@Acme.test)"), ("bo.kim@acme.test", "Bo Kim (bo.kim@acme.test)"),
    ]
    assert await connector.get_filter_option_labels(SyncFilterKey.SITE_IDS.value, ["s1"]) is None
