"""A record whose link can't be opened keeps it out of the model's context.

Demo records keep a made-up address so search still returns them, and set
hideWeburl so the chat never offers it. Every path that rebuilds a record for
the model has to carry that flag, or the model sees the address and repeats it.
"""

from __future__ import annotations

import asyncio

import pytest

from app.utils import chat_helpers as ch

URL = "https://jira.acme-demo.example/browse/INC-2031"


@pytest.fixture(autouse=True)
def _jira_app() -> None:
    # The records' app, as the store holds it: the link rule keeps a link only for a record of its own app.
    from app.models.entities import remember_app_types

    remember_app_types({"demo-connector": "Jira"})


def _graph_doc(hidden: bool) -> dict:
    return {
        "id": "rec-1",
        "recordName": "INC-2031: Synchronised billing retries",
        "recordType": "TICKET",
        "connectorName": "JIRA",
        "connectorId": "demo-connector",
        "externalRecordId": "INC-2031",
        "origin": "CONNECTOR",
        "webUrl": URL,
        "hideWeburl": hidden,
    }


def _record_dict(hidden: bool) -> dict:
    return {
        "id": "rec-1",
        "record_name": "INC-2031: Synchronised billing retries",
        "record_type": "TICKET",
        "connector_name": "JIRA",
        "connector_id": "demo-connector",
        "origin": "CONNECTOR",
        "weburl": URL,
        "hide_weburl": hidden,
    }


@pytest.mark.parametrize("type_doc", [None, {"status": "Done", "priority": "High"}], ids=["base", "ticket"])
@pytest.mark.parametrize("hidden", [True, False])
def test_a_rebuilt_record_keeps_its_link_hidden(type_doc: dict | None, hidden: bool) -> None:
    record = ch.create_record_instance_from_dict(_record_dict(hidden), type_doc)
    assert record is not None
    assert record.weburl == URL  # still stored, so search keeps finding it
    assert (URL in record.to_llm_context(frontend_url=None)) is not hidden


@pytest.mark.parametrize("hidden", [True, False])
def test_graph_records_carry_the_flag_into_the_record_dict(hidden: bool) -> None:
    assert ch._build_record_dict_from_graph_base(_graph_doc(hidden))["hide_weburl"] is hidden
    merged = ch._merge_graph_into_blob_record({"id": "rec-1", "record_name": "INC-2031"}, _graph_doc(hidden))
    assert merged["hide_weburl"] is hidden


def test_a_rebuilt_record_holds_its_own_source_fields_never_a_stored_copys() -> None:
    """They are one record's own, kept in the graph; the stored content is shared by every record with its bytes."""
    own, others = {"k": "this record"}, {"k": "another record"}
    doc = {**_graph_doc(False), "editionFields": own}
    assert ch._build_record_dict_from_graph_base(doc)["edition_fields"] == own
    stored = {"id": "rec-2", "record_name": "x", "edition_fields": others}
    assert ch._merge_graph_into_blob_record(stored, doc)["edition_fields"] == own
    assert ch._merge_graph_into_blob_record(stored, _graph_doc(False))["edition_fields"] is None
    for type_doc in (None, {"status": "Done"}):
        rebuilt = ch.create_record_instance_from_dict({**_record_dict(False), "edition_fields": own}, type_doc)
        assert rebuilt is not None and rebuilt.edition_fields == own
        assert ch.create_record_instance_from_dict(_record_dict(False), type_doc).edition_fields is None


def test_a_missing_flag_reads_as_visible() -> None:
    doc = _graph_doc(False)
    del doc["hideWeburl"]
    assert ch._build_record_dict_from_graph_base(doc)["hide_weburl"] is False


@pytest.mark.parametrize("hidden", [True, False])
def test_the_graph_only_fallback_hides_the_link_too(hidden: bool) -> None:
    text = ch._base_record_context_metadata_from_graph(_graph_doc(hidden))
    assert "INC-2031" in text
    assert (URL in text) is not hidden


def test_linked_record_context_leaves_out_a_hidden_link() -> None:
    context = asyncio.run(
        ch._build_linked_record_context_metadata(
            "rec-1", graph_provider=None, doc_index={"rec-1": _graph_doc(True)}, frontend_url=None,
            type_doc={"status": "Done"},
        )
    )
    assert context and "INC-2031" in context
    assert URL not in context


@pytest.mark.parametrize("connector", ["ONEDRIVE", "DROPBOX", None])
def test_the_graph_only_fallback_gives_a_folder_spelling_link_as_the_records_page(connector: str | None) -> None:
    doc = {**_graph_doc(False), "connectorName": connector,
           "webUrl": "https://contoso-my.sharepoint.com/personal/a/Documents/Board%20Only/plan.docx"}
    text = ch._base_record_context_metadata_from_graph(doc, frontend_url="https://app.example")
    assert "Board%20Only" not in text
    assert "Web URL: https://app.example/record/rec-1" in text


_BLOCK = {"type": "text", "data": "hello", "citation_metadata": None, "index": 0}
_HIDDEN = "https://console.example/buckets/finance/Board%20Only/plan.pdf"


@pytest.mark.parametrize(("record_id", "connector", "hide"), [
    ("", "S3", True),                     # no id: no page to give, and never the stored link
    ("live:ext-1", "S3", True),           # a live record: no page, and never the stored link
    ("", "ONEDRIVE", False),              # a source whose links may spell folders is hidden by the rule
    ("live:ext-1", "DROPBOX", None),
])
def test_a_citation_of_a_hidden_link_with_no_page_gives_no_link(record_id: str, connector: str, hide) -> None:
    record = {"id": record_id, "org_id": "o", "record_name": "plan.pdf", "record_type": "FILE", "origin": "CONNECTOR",
              "version": 1, "connector_name": connector, "weburl": _HIDDEN, "hide_weburl": hide}
    meta = ch.get_enhanced_metadata(record, _BLOCK, {})
    assert "Board%20Only" not in str(meta)
    assert not meta["webUrl"]


@pytest.mark.parametrize(("record_id", "expected"), [("r1", "/record/r1"), ("live:ext-1", None)])
def test_a_citation_of_a_hidden_link_gives_the_records_page_when_it_has_one(record_id: str, expected) -> None:
    record = {"id": record_id, "org_id": "o", "record_name": "plan.pdf", "record_type": "FILE", "origin": "CONNECTOR",
              "version": 1, "connector_name": "S3", "weburl": _HIDDEN, "hide_weburl": True}
    assert (ch.get_enhanced_metadata(record, _BLOCK, {})["webUrl"] or None) == expected


def test_a_live_citation_of_a_kept_link_still_gives_it() -> None:
    record = {"id": "live:ext-1", "org_id": "o", "record_name": "INC-1", "record_type": "TICKET", "origin": "CONNECTOR",
              "version": 1, "connector_name": "JIRA", "connector_id": "demo-connector", "weburl": URL, "hide_weburl": False}
    assert ch.get_enhanced_metadata(record, _BLOCK, {})["webUrl"].startswith(URL)


@pytest.mark.parametrize("meta", [
    {"webUrl": _HIDDEN, "hideWeburl": False},
    {"webUrl": _HIDDEN, "hideWeburl": False, "connector": "BOX"},
])
def test_hit_metadata_cannot_reopen_a_link_the_record_hides(meta: dict) -> None:
    """Hide flags combine with OR: the hit saying not hidden does not undo the record's own flag. The record is of a
    real S3 app, whose links are kept, so only the flag hides this one."""
    from app.models.entities import remember_app_types

    remember_app_types({"s3-app": "S3"})
    record = {"id": "r1", "org_id": "o", "record_name": "plan.pdf", "record_type": "FILE", "origin": "CONNECTOR",
              "version": 1, "connector_name": "S3", "connector_id": "s3-app", "weburl": _HIDDEN, "hide_weburl": True}
    out = ch.get_enhanced_metadata(record, _BLOCK, meta)
    assert "Board%20Only" not in str(out)
    assert out["webUrl"] == "/record/r1" and out["hideWeburl"] is True
    # The control: with neither flag set, the same S3 record keeps its stored link.
    shown = ch.get_enhanced_metadata({**record, "hide_weburl": False}, _BLOCK, {"webUrl": _HIDDEN, "hideWeburl": False})
    assert shown["webUrl"].startswith(_HIDDEN)


_ONEDRIVE = "https://contoso-my.sharepoint.com/personal/a/Documents/Board%20Only/plan.docx"


@pytest.mark.parametrize("hidden", [True, False])
def test_a_folder_spelling_link_keeps_the_records_own_flag_and_the_header_gives_its_page(hidden: bool) -> None:
    """The record dict carries the record's own flag; the header replaces a link its source may not keep with the
    record's page. Read as hidden, the header would give no link at all."""
    from app.models.entities import remember_app_types

    remember_app_types({"od-app": "OneDrive"})
    doc = {**_graph_doc(hidden), "connectorName": "ONEDRIVE", "connectorId": "od-app", "webUrl": _ONEDRIVE,
           "recordType": "FILE"}
    built = ch._build_record_dict_from_graph_base(doc)
    merged = ch._merge_graph_into_blob_record({"id": "rec-1", "record_name": "plan.docx"}, doc)
    assert built["hide_weburl"] is hidden and merged["hide_weburl"] is hidden
    record = ch.create_record_instance_from_dict(
        {**_record_dict(hidden), "record_type": "FILE", "connector_name": "ONEDRIVE", "connector_id": "od-app",
         "weburl": _ONEDRIVE}, None)
    assert record is not None
    text = record.to_llm_context(frontend_url="https://app.example")
    assert "Board%20Only" not in text
    assert ("https://app.example/record/rec-1" in text) is not hidden
