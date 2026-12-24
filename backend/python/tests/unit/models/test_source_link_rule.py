"""The record-link rule over every connector spelling, ``hideWeburl`` value and corrupt link: no reader is given a
link that spells a folder above the file, or a link the record hides."""
from __future__ import annotations

from unittest.mock import patch

import pytest

from app.models.entities import (
    answered_link,
    keeps_source_link,
    remember_app_types,
    shown_web_url,
)
from app.utils import pattern_match
from app.utils.not_indexed import record_metadata_lines

HIDDEN = "Board%20Only%20-%20Layoffs"            # a hidden folder's name, as Graph spells it in a link
HIDDEN_PLAIN = "Board Only - Layoffs"
ONEDRIVE_LINK = f"https://contoso-my.sharepoint.com/personal/a_contoso_com/Documents/{HIDDEN}/plan.docx"
DROPBOX_LINK = f"https://www.dropbox.com/home/{HIDDEN}/plan.docx"
BOX_LINK = "https://app.box.com/file/123"
FOLDER_SPELLING = [("ONEDRIVE", ONEDRIVE_LINK), ("SHAREPOINT ONLINE", ONEDRIVE_LINK), ("DROPBOX", DROPBOX_LINK),
                   ("GITLAB", f"https://gitlab.example/{HIDDEN}/proj/-/blob/abc/a.py"), (None, ONEDRIVE_LINK),
                   ("onedrive", ONEDRIVE_LINK), ("NEW_CONNECTOR", ONEDRIVE_LINK)]


@pytest.fixture(autouse=True)
def _box_app() -> None:
    # Every document here is of app c1, a Box app as the store holds it: the rule keeps a link only for its own app.
    remember_app_types({"c1": "Box"})


def _doc(connector, link, hide=None, rid="r1") -> dict:
    d = {"_key": rid, "id": rid, "recordName": "plan.docx", "recordType": "FILE", "webUrl": link,
         "origin": "CONNECTOR", "connectorId": "c1", "mimeType": "application/msword"}
    if connector is not None:
        d["connectorName"] = connector
    if hide is not None:
        d["hideWeburl"] = hide
    return d


def _no_hidden(text: str) -> None:
    assert HIDDEN not in text and HIDDEN_PLAIN not in text, text


# --- record_metadata_lines (not_indexed.py) ---------------------------------------------------------------------
@pytest.mark.parametrize("connector,link", FOLDER_SPELLING)
@pytest.mark.parametrize("hide", [None, False, True, "false", 0])
def test_metadata_lines_never_spell_a_hidden_folder(connector, link, hide) -> None:
    out = "\n".join(record_metadata_lines(_doc(connector, link, hide), "https://app.example"))
    _no_hidden(out)
    if hide:
        assert "Web URL" not in out                     # hideWeburl wins (a truthy string included: fails closed)
    else:
        assert "Web URL: https://app.example/record/r1" in out


@pytest.mark.parametrize("hide,expect", [(None, BOX_LINK), (False, BOX_LINK), (True, None)])
def test_metadata_lines_keep_an_item_only_link_unless_hidden(hide, expect) -> None:
    out = "\n".join(record_metadata_lines(_doc("BOX", BOX_LINK, hide), None))
    assert (f"Web URL: {expect}" in out) if expect else ("Web URL" not in out)


@pytest.mark.parametrize("bad", [12345, ["https://x/" + HIDDEN], {"href": ONEDRIVE_LINK}, b"https://x/", 1.5])
def test_metadata_lines_with_a_non_string_link_from_a_folder_spelling_source(bad) -> None:
    out = "\n".join(record_metadata_lines(_doc("ONEDRIVE", bad), None))
    _no_hidden(out)
    assert "Web URL: /record/r1" in out                 # the page, relative when the app's address is unknown


@pytest.mark.parametrize("bad", [12345, ["https://x/a"], {"href": "https://x/a"}])
def test_metadata_lines_with_a_non_string_link_from_a_keeping_source_give_no_link(bad) -> None:
    out = "\n".join(record_metadata_lines(_doc("BOX", bad), None))
    assert "Web URL" not in out


def test_metadata_lines_with_no_record_id_give_no_link_for_a_folder_spelling_source() -> None:
    d = _doc("ONEDRIVE", ONEDRIVE_LINK)
    d.pop("_key"), d.pop("id")
    out = "\n".join(record_metadata_lines(d, "https://app.example"))
    _no_hidden(out)
    assert "Web URL" not in out


@pytest.mark.parametrize("name", [["BOX"], {"BOX": 1}, 7, None])
def test_a_connector_name_that_is_not_a_string_keeps_no_link(name) -> None:
    assert keeps_source_link(name, "c1") is False
    assert answered_link(BOX_LINK, None, name, "n1", connector_id="c1") == "/record/n1"


# --- pattern_match bare-document fallback -----------------------------------------------------------------------
@pytest.mark.parametrize("connector,link", FOLDER_SPELLING)
@pytest.mark.parametrize("hide", [None, True])
def test_pattern_hint_bare_document_never_spells_a_hidden_folder(connector, link, hide) -> None:
    with patch.object(pattern_match, "create_record_instance_from_dict", return_value=None):
        out = pattern_match._render_graph_record_metadata(_doc(connector, link, hide))
    _no_hidden(out)
    if hide:
        assert "Web URL" not in out
    else:
        assert "Web URL: /record/r1" in out


@pytest.mark.parametrize("connector,link", FOLDER_SPELLING[:3])
def test_pattern_hint_typed_path_never_spells_a_hidden_folder(connector, link) -> None:
    out = pattern_match._render_graph_record_metadata(_doc(connector, link))
    _no_hidden(out)


# --- answered_link (router._named_root_view) --------------------------------------------------------------------
@pytest.mark.parametrize("connector,link", FOLDER_SPELLING)
def test_answered_link_for_a_record_folder_and_group(connector, link) -> None:
    assert answered_link(link, None, connector, "n1", connector_id="c1") == "/record/n1"
    assert answered_link(link, None, connector, "n1", connector_id="c1", is_record=False) is None
    assert answered_link(link, True, connector, "n1", connector_id="c1") is None
    assert answered_link(link, None, connector, None, connector_id="c1") is None


@pytest.mark.parametrize("bad", [{"href": "x"}, ["x"], 12345, b"https://x/"])
def test_a_link_that_is_not_a_string_is_never_answered_as_stored(bad) -> None:
    assert answered_link(bad, None, "BOX", "n1", connector_id="c1") is None
    assert shown_web_url(bad, None, "BOX", "n1", "https://app.example", connector_id="c1") is None


def test_shown_web_url_and_answered_link_agree_on_every_connector() -> None:
    from app.config.constants.arangodb import Connectors
    for c in Connectors:
        remember_app_types({"own": c.value})
        a = answered_link(ONEDRIVE_LINK, None, c.value, "n1", connector_id="own")
        s = shown_web_url(ONEDRIVE_LINK, None, c.value, "n1", None, connector_id="own")
        assert a == s, (c, a, s)


@pytest.mark.parametrize("connector", ["S3", "BOX", "LOCAL_FS", "ONEDRIVE", None])
def test_stored_link_fields_give_the_page_for_a_link_the_record_hides(connector) -> None:
    from app.models.entities import stored_link_fields
    doc = {"webUrl": "https://console.example/buckets/fin/Board%20Only/plan.pdf", "hideWeburl": True}
    if connector:
        doc["connectorName"] = connector
    assert stored_link_fields(doc, "r1") == {"webUrl": "/record/r1", "hideWeburl": True}


def test_stored_link_fields_keep_a_kept_link_that_is_not_hidden() -> None:
    from app.models.entities import stored_link_fields
    doc = {"webUrl": BOX_LINK, "connectorName": "BOX", "connectorId": "c1"}
    assert stored_link_fields(doc, "r1") == {"webUrl": BOX_LINK, "hideWeburl": False}
    assert stored_link_fields({**doc, "connectorName": "KB"}, "r1") == {"webUrl": "/record/r1", "hideWeburl": True}


@pytest.mark.parametrize(("connector", "app_type", "link"), [
    ("ONEDRIVE", "OneDrive", ONEDRIVE_LINK), ("SHAREPOINT ONLINE", "SharePoint Online", ONEDRIVE_LINK),
    ("DROPBOX", "Dropbox", DROPBOX_LINK), ("GITLAB", "GitLab", f"https://gitlab.example/{HIDDEN}/proj/-/blob/abc/a.py"),
])
def test_a_folder_spelling_source_of_its_own_app_still_gives_the_records_page(connector: str, app_type: str, link: str) -> None:
    """The record's name matches its app here, so only the source allowlists decide: adding one of these sources to an
    allowlist turns this red (the Box-app cases above are refused by the name check alone)."""
    remember_app_types({"own-app": app_type})
    assert keeps_source_link(connector, "own-app") is False
    assert answered_link(link, False, connector, "r1", connector_id="own-app") == "/record/r1"


LIVE_ID = "live:00000000000000000000000000000001"


@pytest.mark.parametrize("connector", ["DRIVE", "ONEDRIVE", None])
@pytest.mark.parametrize("hide", [None, False, True])
def test_a_live_record_is_never_given_a_record_page(connector, hide) -> None:
    """A live record was read by a tool and never saved: the app has no page for it, so no rule falls back to one. A
    source link its app may keep is still given, unless it is hidden."""
    from app.models.entities import stored_link_fields

    link = "https://drive.google.com/file/d/abc/view"
    for frontend in (None, "https://app.example"):
        shown = shown_web_url(link, hide, connector, LIVE_ID, frontend, connector_id=None)
        assert shown is None or "/record/" not in shown, (connector, hide, frontend, shown)
    answered = answered_link(link, hide, connector, LIVE_ID, connector_id=None)
    assert answered is None or "/record/" not in answered
    assert "/record/" not in str(stored_link_fields(_doc(connector, link, hide, rid=LIVE_ID), LIVE_ID)["webUrl"])
    lines = record_metadata_lines(_doc(connector, link, hide, rid=LIVE_ID))
    assert not any("/record/" in line for line in lines), lines


def test_a_saved_record_still_gets_its_page_where_its_source_link_is_withheld() -> None:
    assert shown_web_url("https://x", False, "DRIVE", "r1", None, connector_id=None) == "/record/r1"
    assert answered_link("https://x", False, "DRIVE", "r1", connector_id=None) == "/record/r1"
