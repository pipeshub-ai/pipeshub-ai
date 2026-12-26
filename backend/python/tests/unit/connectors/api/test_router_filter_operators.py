"""The save routes refuse a sync filter rule its field does not offer, and Outlook (personal) entries that are not addresses."""

from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from app.connectors.api.router import _validate_sync_filter_selections

BOX_FIELDS = [
    {"name": "folder_ids", "displayName": "Folders", "filterType": "list", "operators": ["in", "not_in"]},
    {"name": "modified", "displayName": "Modified", "filterType": "datetime", "operators": ["last_7_days", "is_after"]},
]
OUTLOOK_FIELDS = [
    {"name": "shared_mailboxes", "displayName": "Shared Mailboxes", "filterType": "multiselect", "operators": ["in", "not_in"]},
]
PERSONAL_FIELDS = [
    {"name": "shared_mailboxes", "displayName": "Shared Mailboxes", "filterType": "list", "operators": ["in"]},
]


def _registry(fields: list[dict]) -> AsyncMock:
    registry = AsyncMock()
    registry.get_connector_metadata = AsyncMock(
        return_value={"config": {"filters": {"sync": {"schema": {"fields": fields}}}}}
    )
    return registry


def _config(**entries: tuple[str, list[str]]) -> dict:
    return {"filters": {"sync": {"values": {
        key: {"operator": operator, "type": "list", "value": items} for key, (operator, items) in entries.items()
    }}}}


async def _save(fields: list[dict], connector_type: str, config: dict, stored: object = None) -> None:
    await _validate_sync_filter_selections(
        _registry(fields), connector_type, config, "saving", stored_sync_values=stored, new_folder_rules=True,
    )


@pytest.mark.parametrize(
    ("fields", "connector_type", "key", "operator", "expected"),
    [
        (BOX_FIELDS, "Box", "folder_ids", "contains", "Folders does not offer the 'contains' rule. Use one of: in, not_in."),
        (OUTLOOK_FIELDS, "Outlook", "shared_mailboxes", "contains",
         "Shared Mailboxes does not offer the 'contains' rule. Use one of: in, not_in."),
        (PERSONAL_FIELDS, "Outlook Personal", "shared_mailboxes", "not_in",
         "Shared Mailboxes does not offer the 'not_in' rule. Use one of: in."),
    ],
)
async def test_a_rule_the_field_does_not_offer_is_a_400(
    fields: list[dict], connector_type: str, key: str, operator: str, expected: str,
) -> None:
    value = "helpdesk@contoso.com" if key == "shared_mailboxes" else "101"
    with pytest.raises(HTTPException) as exc_info:
        await _save(fields, connector_type, _config(**{key: (operator, [value])}))

    assert exc_info.value.status_code == 400
    assert exc_info.value.detail == expected


async def test_the_rules_a_field_offers_are_saved() -> None:
    await _save(BOX_FIELDS, "Box", _config(folder_ids=("not_in", ["101"])))
    await _save(BOX_FIELDS, "Box", {"filters": {"sync": {"values": {
        "modified": {"operator": "last_7_days", "type": "datetime", "value": None},
    }}}})
    await _save(PERSONAL_FIELDS, "Outlook Personal", _config(shared_mailboxes=("in", ["helpdesk@contoso.com"])))


async def test_a_rule_saved_before_never_blocks_a_save_that_keeps_it() -> None:
    stored = _config(shared_mailboxes=("not_in", ["helpdesk@contoso.com"]))["filters"]["sync"]["values"]

    await _save(PERSONAL_FIELDS, "Outlook Personal", _config(shared_mailboxes=("not_in", ["helpdesk@contoso.com"])), stored)


@pytest.mark.parametrize("entry", [
    {"value": ["101"]},
    {"operator": "in", "value": ["101"]},
    {"operator": "in", "type": "x", "value": ["101"]},
    {"operator": "", "type": "list", "value": ["101"]},
    {"operator": "in", "type": "list", "value": {"id": "101"}},
    ["101"],
])
async def test_a_filter_the_sync_cannot_read_is_a_400(entry: object) -> None:
    """Stored, it would be skipped and the next sync would take everything."""
    config = {"filters": {"sync": {"values": {"folder_ids": entry}}}}
    with pytest.raises(HTTPException) as exc_info:
        await _save(BOX_FIELDS, "Box", config)

    assert exc_info.value.status_code == 400
    assert exc_info.value.detail == (
        'Folders was not saved because it can\'t be read. Send it with "type": "list", an "operator" (one of: in, not_in) and a "value".'
    )
    # A save that leaves an entry stored before as it is still goes through.
    await _save(BOX_FIELDS, "Box", config, {"folder_ids": entry})


async def test_an_unset_filter_without_a_rule_is_saved() -> None:
    await _save(BOX_FIELDS, "Box", {"filters": {"sync": {"values": {
        "folder_ids": {"value": []},
        "modified": {"operator": "", "type": "datetime", "value": {"start": None, "end": None}},
    }}}})


async def test_enabling_does_not_judge_the_rule() -> None:
    await _validate_sync_filter_selections(
        _registry(BOX_FIELDS), "Box", _config(folder_ids=("contains", ["101"])), "enabling this connector",
    )


@pytest.mark.parametrize("action", ["saving", "enabling this connector"])
async def test_an_outlook_personal_entry_that_is_not_an_address_is_a_400(action: str) -> None:
    config = _config(shared_mailboxes=("in", ["helpdesk@contoso.com", "", "not-an-email", "x@@y"]))
    with pytest.raises(HTTPException) as exc_info:
        await _validate_sync_filter_selections(_registry(PERSONAL_FIELDS), "Outlook Personal", config, action)

    assert exc_info.value.status_code == 400
    assert exc_info.value.detail == "Shared Mailboxes: entry 3 is not an email address."
    assert "not-an-email" not in exc_info.value.detail


@pytest.mark.parametrize("bad", [
    "helpdesk@contoso.com,", "helpdesk@contoso.com/path", "help/desk@contoso.com", "a@-contoso.com",
    "help..desk@contoso.com", ".helpdesk@contoso.com", "helpdesk.@contoso.com",
])
async def test_an_address_with_a_character_no_mailbox_has_is_a_400(bad: str) -> None:
    with pytest.raises(HTTPException) as exc_info:
        await _save(PERSONAL_FIELDS, "Outlook Personal", _config(shared_mailboxes=("in", [bad])))

    assert exc_info.value.detail == "Shared Mailboxes: entry 1 is not an email address."


async def test_a_picked_option_is_judged_by_its_id() -> None:
    def picked(*ids: str) -> dict:
        return {"filters": {"sync": {"values": {"shared_mailboxes": {
            "operator": "in", "type": "list", "value": [{"id": i, "label": "Helpdesk"} for i in ids],
        }}}}}

    await _save(PERSONAL_FIELDS, "Outlook Personal", picked("helpdesk@contoso.com", "it.desk+eu@mail.contoso.co.uk"))
    with pytest.raises(HTTPException) as exc_info:
        await _save(PERSONAL_FIELDS, "Outlook Personal", picked("helpdesk@contoso.com", "x@@y"))

    assert exc_info.value.detail == "Shared Mailboxes: entry 2 is not an email address."


async def test_a_dotted_local_part_is_saved() -> None:
    await _save(PERSONAL_FIELDS, "Outlook Personal", _config(shared_mailboxes=("in", ["it.service.desk@contoso.com"])))


@pytest.mark.parametrize("value", [123, {"id": "helpdesk@contoso.com"}, True])
async def test_a_value_that_is_not_a_list_or_text_is_a_400(value: object) -> None:
    config = {"filters": {"sync": {"values": {"shared_mailboxes": {"operator": "in", "type": "list", "value": value}}}}}
    with pytest.raises(HTTPException) as exc_info:
        await _save(PERSONAL_FIELDS, "Outlook Personal", config)

    assert exc_info.value.detail == "Shared Mailboxes: the value is not a list of email addresses."
