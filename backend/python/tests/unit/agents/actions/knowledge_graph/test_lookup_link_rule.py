"""A lookup match of a typed record gives its link by the record-link rule, including a record read without its id."""
import pytest

from app.agents.actions.knowledge_graph.resolver import _record_to_match
from app.utils.chat_helpers import create_record_instance_from_dict

ONEDRIVE_LINK = "https://contoso-my.sharepoint.com/personal/a/Documents/Board%20Only/plan.docx"


def _record(rid: str, connector: str, link: str, hide: bool = False) -> object:
    return create_record_instance_from_dict({
        "id": rid, "record_name": "plan.docx", "record_type": "FILE", "connector_name": connector,
        "origin": "CONNECTOR", "weburl": link, "hide_weburl": hide, "connector_id": "app-1",
    })


@pytest.mark.parametrize(("rid", "connector", "link", "hide", "expected"), [
    ("r1", "ONEDRIVE", ONEDRIVE_LINK, False, "/record/r1"),
    ("", "ONEDRIVE", ONEDRIVE_LINK, False, None),  # no id, no page: never the stored link
    ("r1", "BOX", "https://app.box.com/file/1", True, None),
    ("r1", "BOX", "https://app.box.com/file/1", False, "https://app.box.com/file/1"),
])
def test_a_typed_records_match_gives_the_link_the_rule_answers(rid, connector, link, hide, expected) -> None:
    from app.models.entities import remember_app_types

    remember_app_types({"app-1": connector})        # the record's own app, as the store holds it
    record = _record(rid, connector, link, hide)
    assert record is not None
    assert _record_to_match(record, "plan.docx").web_url == expected
