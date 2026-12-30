"""Every typed record keeps the record's link-visibility setting (``hideWeburl``).

A converter that skipped it loaded a record whose source link is hidden (an object-store
console link, a local path) as visible: the link then reached the model's record context,
and a record saved back (``to_arango_base_record`` writes the flag) stored it as visible.
"""

from __future__ import annotations

from typing import Any

import pytest

from app.config.constants.arangodb import Connectors, OriginTypes
from app.models import entities as E
from app.models.record_convert import convert_record_dict_to_record

_HIDDEN_LINK = "https://console.example.com/bucket/object?prefix=folder/item.pdf"

_TYPED = [
    (E.FileRecord, E.RecordType.FILE, {"is_file": True}),
    (E.MessageRecord, E.RecordType.MESSAGE, {}),
    (E.MailRecord, E.RecordType.MAIL, {}),
    (E.LinkRecord, E.RecordType.LINK, {"url": "https://example.com", "is_public": E.LinkPublicStatus.FALSE}),
    (E.CommentRecord, E.RecordType.COMMENT, {"author_source_id": "author-1"}),
    (E.TicketRecord, E.RecordType.TICKET, {}),
    (E.ProjectRecord, E.RecordType.PROJECT, {}),
    (E.ProductRecord, E.RecordType.PRODUCT, {}),
    (E.DealRecord, E.RecordType.DEAL, {}),
    (E.SQLViewRecord, E.RecordType.SQL_VIEW, {}),
    (E.SQLTableRecord, E.RecordType.SQL_TABLE, {}),
    (E.SQLColumnRecord, E.RecordType.SQL_COLUMN, {}),
    (E.PullRequestRecord, E.RecordType.PULL_REQUEST, {}),
    (E.ArtifactRecord, E.RecordType.ARTIFACT, {}),
    (E.CodeFileRecord, E.RecordType.CODE_FILE, {}),
    (E.MeetingRecord, E.RecordType.MEETING, {}),
    (E.WebpageRecord, E.RecordType.CONFLUENCE_PAGE, {}),
]
_IDS = [cls.__name__ for cls, _, _ in _TYPED]


def _stored(cls: type[E.Record], record_type: E.RecordType, extra: dict[str, Any], *, hidden: bool) -> tuple[dict, dict]:
    """The type and record documents a record of ``cls`` with a source link is stored as."""
    record = cls(
        id="rec-1", org_id="org-1", record_name="item", record_type=record_type, external_record_id="ext-1",
        version=0, origin=OriginTypes.CONNECTOR, connector_name=Connectors.S3, connector_id="conn-1",
        weburl=_HIDDEN_LINK, hide_weburl=hidden, **extra,
    )
    to_type_doc = getattr(record, "to_arango_record", None) or record.to_arango_artifact_record
    return to_type_doc(), record.to_arango_base_record()


def test_every_typed_builder_is_covered() -> None:
    from app.services.graph_db.common.typed_record import _BY_COLLECTION

    assert set(_BY_COLLECTION.values()) <= {cls for cls, _, _ in _TYPED}


@pytest.mark.parametrize(("cls", "record_type", "extra"), _TYPED, ids=_IDS)
def test_a_hidden_link_loads_hidden(cls: type[E.Record], record_type: E.RecordType, extra: dict[str, Any]) -> None:
    type_doc, record_doc = _stored(cls, record_type, extra, hidden=True)
    assert record_doc["hideWeburl"] is True
    assert cls.from_arango_record(type_doc, record_doc).hide_weburl is True


@pytest.mark.parametrize(("cls", "record_type", "extra"), _TYPED, ids=_IDS)
def test_a_record_saved_back_keeps_its_link_hidden(
    cls: type[E.Record], record_type: E.RecordType, extra: dict[str, Any]
) -> None:
    type_doc, record_doc = _stored(cls, record_type, extra, hidden=True)
    assert cls.from_arango_record(type_doc, record_doc).to_arango_base_record()["hideWeburl"] is True


@pytest.mark.parametrize(("cls", "record_type", "extra"), _TYPED, ids=_IDS)
def test_a_record_stored_without_the_setting_loads_visible(
    cls: type[E.Record], record_type: E.RecordType, extra: dict[str, Any]
) -> None:
    type_doc, record_doc = _stored(cls, record_type, extra, hidden=True)
    del record_doc["hideWeburl"]
    assert cls.from_arango_record(type_doc, record_doc).hide_weburl is False


@pytest.mark.parametrize(("cls", "record_type", "extra"), _TYPED, ids=_IDS)
def test_a_record_stored_with_a_null_setting_loads_visible(
    cls: type[E.Record], record_type: E.RecordType, extra: dict[str, Any]
) -> None:
    type_doc, record_doc = _stored(cls, record_type, extra, hidden=True)
    record_doc["hideWeburl"] = None
    assert cls.from_arango_record(type_doc, record_doc).hide_weburl is False


def test_the_base_builder_and_the_converter_load_a_null_setting_visible() -> None:
    _, record_doc = _stored(E.FileRecord, E.RecordType.FILE, {"is_file": True}, hidden=True)
    record_doc["hideWeburl"] = None
    assert E.Record.from_arango_base_record(record_doc).hide_weburl is False
    assert convert_record_dict_to_record(record_doc).hide_weburl is False


@pytest.mark.parametrize(("cls", "record_type", "extra"), _TYPED, ids=_IDS)
def test_the_model_context_leaves_a_hidden_link_out(
    cls: type[E.Record], record_type: E.RecordType, extra: dict[str, Any]
) -> None:
    E.remember_app_types({"conn-1": "S3"})       # the record's app, as the store holds it
    hidden = cls.from_arango_record(*_stored(cls, record_type, extra, hidden=True))
    shown = cls.from_arango_record(*_stored(cls, record_type, extra, hidden=False))
    assert _HIDDEN_LINK not in hidden.to_llm_context()
    assert _HIDDEN_LINK in shown.to_llm_context()


def test_the_record_document_converter_keeps_a_hidden_link_hidden() -> None:
    _, record_doc = _stored(E.FileRecord, E.RecordType.FILE, {"is_file": True}, hidden=True)
    assert convert_record_dict_to_record(record_doc).hide_weburl is True


@pytest.mark.parametrize(("stored", "loaded"), [(True, True), (False, False), (None, None), ("yes", True)])
def test_a_record_group_keeps_its_link_visibility_setting(stored: object, loaded: bool | None) -> None:
    group = E.RecordGroup(
        name="bucket", external_group_id="bucket", group_type=E.RecordGroupType.BUCKET, connector_name=Connectors.S3,
        connector_id="conn-1", web_url=_HIDDEN_LINK, hide_weburl=True,
    )
    doc = group.to_arango_base_record_group()
    assert doc["hideWeburl"] is True
    doc["hideWeburl"] = stored
    assert E.RecordGroup.from_arango_base_record_group(doc).hide_weburl is loaded


def _group(**fields: object) -> E.RecordGroup:
    return E.RecordGroup(
        name="team", external_group_id="team", group_type=E.RecordGroupType.DRIVE, connector_name=Connectors.S3,
        connector_id="conn-1", web_url=_HIDDEN_LINK, **fields,
    )


def test_a_record_group_that_does_not_set_the_link_flag_writes_no_hide_field() -> None:
    """A store whose record-group schema predates the field refuses a group that carries it, so only groups that set it carry it."""
    doc = _group().to_arango_base_record_group()
    assert "hideWeburl" not in doc
    assert "hideWeburl" not in E.RecordGroup.from_arango_base_record_group(doc).to_arango_base_record_group()


def test_a_record_group_that_clears_the_link_flag_writes_it() -> None:
    assert _group(hide_weburl=False).to_arango_base_record_group()["hideWeburl"] is False
