"""The push decoder: a request body to changes, refusing per entry."""

import ast
import asyncio
import copy
import json
import os
import pathlib
import random
import subprocess
import sys
import threading
from collections.abc import Callable

import pytest

from app.connectors.sources.custom_source import contract, entries
from app.connectors.sources.custom_source.model import (
    UNSET,
    Access,
    AccessChange,
    Body,
    Change,
    DeleteTarget,
    Grant,
)
from tests.support.cpu_budget import thread_cpu
from tests.support.eventually import until

NOW = 1_800_000_000_000


def access(**over: object) -> dict:
    return {"version": 1, "inheritFrom": "none", "grants": [{"type": "user", "email": "a@x.io"}], **over}


def item(ident: str = "i1", **over: object) -> dict:
    return {"id": ident, "version": 1, "title": "T", "content": {"text": "hello"}, "access": access(), **over}


def decode(route: str, body: object, now_ms: int = NOW) -> entries.Decoded:
    raw = body if isinstance(body, bytes) else json.dumps(body).encode()
    return asyncio.run(entries.decode_push(raw, route, now_ms=now_ms))


def one(route: str, entry: object, listed: str = "items") -> object:
    """The single change of a one-entry request."""
    decoded = decode(route, {listed: [entry]})
    assert decoded.request_error is None, decoded.request_error
    assert not decoded.refused, decoded.refused
    ((index, change),) = decoded.changes
    assert index == 0
    return change


def refused(entry: object, route: str = "/items", listed: str = "items") -> entries.Refused:
    decoded = decode(route, {listed: [entry]})
    assert decoded.request_error is None, decoded.request_error
    assert not decoded.changes, decoded.changes
    (only,) = decoded.refused
    return only


def fields(refusal: entries.Refused) -> list[str]:
    return [error["field"] for error in refusal.field_errors]


# ---- changes ----------------------------------------------------------------

def test_an_item_becomes_a_change_and_what_is_left_out_is_unset() -> None:
    change = one("/items", item())
    assert isinstance(change, Change)
    assert (change.entity, change.external_id, change.version, change.kind) == ("item", "i1", 1, None)
    assert change.container is UNSET and change.parent is UNSET and change.restore_of is None
    assert change.content.title == "T"
    assert change.content.body == Body("text", "text/plain", "hello")
    for name in ("url", "created_at", "updated_at", "attributes", "type", "people", "links", "fields"):
        assert getattr(change.content, name) is UNSET, name
    assert change.access == Access(1, "none", None, (Grant("user", email="a@x.io"),))


def test_every_part_of_an_item_is_carried() -> None:
    change = one("/items", item(
        kind="ticket", container="c1", parent="p1", url="https://x.io/1", createdAt="2026-01-01T00:00:00Z",
        updatedAt=None, type="ticket", people=[{"role": "author", "email": "Ann@X.io", "name": "Ann"}],
        links=[{"type": "blocks", "id": "i2"}], fields={"status": "Open", "points": 3},
        attributes={"schemaVersion": 2, "values": {"amount": 42000.0, "rate": 1.5, "tags": ["a"]}},
        access=access(inheritFrom="parent", combine="any"), restoreOf=5,
    ))
    assert (change.kind, change.container, change.parent, change.restore_of) == ("ticket", "c1", "p1", 5)
    content = change.content
    assert (content.url, content.created_at, content.updated_at, content.type) == (
        "https://x.io/1", "2026-01-01T00:00:00Z", None, "ticket",
    )
    assert content.people == ({"role": "author", "email": "ann@x.io", "name": "Ann"},)
    assert content.links == ({"type": "blocks", "id": "i2"},)
    assert content.fields == {"status": "Open", "points": 3}
    assert content.attributes == {"schema_version": 2, "values": {"amount": 42000, "rate": 1.5, "tags": ["a"]}}
    assert type(content.attributes["values"]["amount"]) is int
    assert (change.access.inherit_from, change.access.combine) == ("parent", "any")


def test_empty_lists_and_null_clear() -> None:
    change = one("/items", item(container=None, parent=None, people=[], links=[], fields={}, url=None))
    content = change.content
    assert (change.container, change.parent, content.url) == (None, None, None)
    assert (content.people, content.links, content.fields) == ((), (), {})


@pytest.mark.parametrize(("sent", "body"), [
    ({"text": "# a", "mimeType": "text/markdown"}, Body("text", "text/markdown", "# a")),
    ({"none": "no_text"}, Body("none", reason="no_text")),
    ({"contentRef": "r1"}, Body("ref", ref="r1")),
    ({"blocks": {"blocks": [{"index": 0, "type": "text", "data": "x", "format": "txt"}]}},
     Body("blocks", data={"blocks": [{"index": 0, "type": "text", "data": "x", "format": "txt"}]})),
])
def test_each_form_of_content(sent: dict, body: Body) -> None:
    assert one("/items", item(content=sent)).content.body == body


def test_an_address_is_lowered_from_a_to_z_only() -> None:
    change = one("/items", item(access=access(grants=[{"type": "user", "email": "BOB@X.io\u00c9"}])))
    assert change.access.grants == (Grant("user", email="bob@x.io\u00c9"),)
    spaced = refused(item(access=access(grants=[{"type": "user", "email": " a@x.io"}])))
    assert (spaced.code, fields(spaced)) == ("invalid_entry", ["access.grants.0.email"])


def test_a_container_change() -> None:
    change = one("/containers", {"id": "c1", "version": 2, "name": "Space", "parent": None,
                                 "access": access()}, "containers")
    assert (change.entity, change.content.title, change.parent) == ("container", "Space", None)
    assert change.content.body is UNSET and change.container is UNSET


def test_a_folder_sent_with_a_container_is_refused() -> None:
    """Only items take ``container``, so nobody can be asked to name it for a folder."""
    got = refused({"id": "c1", "version": 1, "name": "Space", "container": None, "access": access()},
                  "/containers", "containers")
    assert (got.code, fields(got)) == ("invalid_entry", ["container"])


def test_a_group_is_a_list_of_readers() -> None:
    change = one("/groups", {"id": "g", "name": "G", "version": 3, "members": ["A@x.io"]}, "groups")
    assert (change.entity, change.content.title, change.version) == ("group", "G", 3)
    assert change.access == Access(3, "none", None, (Grant("user", email="a@x.io"),))


def test_access_alone_and_access_changes_and_deletes() -> None:
    change = one("/items/access", {"id": "i", "access": access()})
    assert (change.version, change.content, change.access.version) == (None, UNSET, 1)
    changed = one("/access/changes", {"entity": "container", "id": "c", "version": 3, "baseVersion": 2,
                                      "add": [{"type": "user", "email": "Z@x.io"}],
                                      "remove": [{"type": "group", "id": "g"}]}, "changes")
    assert changed == AccessChange("container", "c", 3, 2, (Grant("user", email="z@x.io"),),
                                   (Grant("group", id="g"),))
    target = one("/delete", {"entity": "container", "id": "c", "version": 4, "cascade": True}, "deletes")
    assert target == DeleteTarget("container", "c", 4, cascade=True)


def test_an_upload_is_passed_on_as_checked() -> None:
    upload = one("/uploads", {"entity": "item", "id": "i", "fileName": "a.PDF", "size": 1, "sha256": "0" * 64},
                 "uploads")
    assert isinstance(upload, contract.UploadEntry) and upload.fileName == "a.PDF"


@pytest.mark.parametrize(("name", "refused_files"), [
    ("a.exe", "ending in .exe"), ("noending", "without an ending"), ("pdf", "without an ending"),
    ("a.heic", "ending in .heic"), ("a.HEIF", "ending in .heif"),
])
def test_a_file_that_cannot_be_indexed_is_refused_and_says_which_ending(name: str, refused_files: str) -> None:
    got = refused({"entity": "item", "id": "i", "fileName": name, "size": 1, "sha256": "0" * 64},
                  "/uploads", "uploads")
    assert (got.code, fields(got)) == ("type_not_allowed", ["fileName"])
    assert got.field_errors[0]["message"] == f"Files {refused_files} cannot be indexed."


def test_org_and_group_grants_reach_the_rules() -> None:
    """Whether they are supported is a fact of the install, which ``rules.py`` decides."""
    change = one("/items", item(access=access(grants=[{"type": "org"}, {"type": "group", "id": "g"}])))
    assert change.access.grants == (Grant("org"), Grant("group", id="g"))


# ---- refusals per entry -----------------------------------------------------

def test_one_bad_entry_saves_the_rest() -> None:
    bad = item("i2", access=access(grants=[{"type": "user", "email": "a@x.io"}, {"type": "user", "email": "no"}]))
    decoded = decode("/items", {"items": [item("i1"), bad, item("i3"), "text"]})
    assert [index for index, _ in decoded.changes] == [0, 2]
    wrong, not_object = decoded.refused
    assert (wrong.index, wrong.entity, wrong.external_id, wrong.code) == (1, "item", "i2", "invalid_entry")
    assert fields(wrong) == ["access.grants.1.email"]
    assert (not_object.index, not_object.code, not_object.external_id) == (3, "invalid_entry", None)


@pytest.mark.parametrize(("over", "field"), [
    ({"titel": "x"}, "titel"),
    ({"access": access(deny=[])}, "access.deny"),
    ({"access": access(grantsRef="r")}, "access.grantsRef"),
    ({"session": "s"}, "session"),
    ({"orgGrants": True}, "orgGrants"),
    ({"access": access(inheritFrom="source")}, "access.inheritFrom"),
    ({"access": access(grants=[{"type": "team", "id": "t"}])}, "access.grants.0.type"),
    ({"access": access(grants=[{"type": "user", "email": "a@x.io", "role": "writer"}])}, "access.grants.0.role"),
    ({"access": access(inheritFrom="parent", combine="any"), "parent": None}, "access.inheritFrom"),
    ({"access": access(inheritFrom="container")}, "access.combine"),
    ({"access": access(combine="all")}, "access.combine"),
    ({"parent": "i1"}, "parent"),
    ({"content": {"text": "a", "none": "empty"}}, "content"),
    ({"version": "1"}, "version"),
    ({"version": 1.0}, "version"),
    ({"attributes": {"schemaVersion": 1, "values": {"k": {"a": 1}}}}, "attributes.values.k"),
])
def test_a_wrong_field_is_named(over: dict, field: str) -> None:
    got = refused(item(**over))
    assert (got.code, fields(got)[0]) == ("invalid_entry", field), got.field_errors
    assert all("^" not in error["message"] and len(error["message"]) <= 300 for error in got.field_errors)


@pytest.mark.parametrize("over", [
    {"title": "a\u0000b"}, {"title": "a\u202eb"}, {"title": "a\ud800b"}, {"id": "a\u0007"},
    {"content": {"text": "a\u0000"}}, {"content": {"text": "\udfff"}},
    {"content": {"blocks": {"blocks": [{"index": 0, "type": "text", "data": "a\u0000", "format": "txt"}]}}},
    {"attributes": {"schemaVersion": 1, "values": {"k": "a\u2066"}}},
    {"attributes": {"schemaVersion": 1, "values": {"k": ["a\n"]}}},
    {"attributes": {"schemaVersion": 1, "values": {"k\u0000": 1}}},
    {"contentRef\ud800": 1},
    # A key with no canonical JSON form: nothing that holds it has a digest.
    {"attributes": {"schemaVersion": 1, "values": {"__proto__": 1}}},
    {"content": {"blocks": {"blocks": [{"index": 0, "type": "table_row", "format": "json", "data": {"__proto__": 1}}]}}},
])
def test_characters_that_are_not_allowed(over: dict) -> None:
    got = refused(item(**over))
    assert got.code == "invalid_entry" and got.field_errors
    # The answer is sent back as JSON, so nothing of it may be unencodable.
    json.dumps([got.external_id, got.field_errors], ensure_ascii=False).encode("utf-8")


def test_text_may_have_line_breaks() -> None:
    assert one("/items", item(content={"text": "a\n\tb\r\n"}))


@pytest.mark.parametrize("over", [
    {"fields": {"amount": 2**53}},
    {"fields": {"points": -(2**53)}},
    {"attributes": {"schemaVersion": 1, "values": {"k": 2**53}}},
    {"attributes": {"schemaVersion": 2**53, "values": {}}},
])
def test_whole_numbers_stay_within_2_53(over: dict) -> None:
    got = refused(item(**over))
    assert got.code == "invalid_entry" and got.field_errors


@pytest.mark.parametrize("number", [2**53, -(2**53)])
def test_an_attribute_value_past_2_53_is_refused_with_its_field_named(number: int) -> None:
    """Before the schema is read, so it is ``invalid_entry``, as the API description says."""
    got = refused(item(attributes={"schemaVersion": 1, "values": {"k": number}}))
    assert got.code == "invalid_entry"
    assert [error["field"] for error in got.field_errors] == ["attributes.values.k"]


def test_the_largest_whole_numbers_are_kept_exactly() -> None:
    top = 2**53 - 1
    change = one("/items", item(attributes={"schemaVersion": 1, "values": {"a": top, "b": -top, "c": 1e300}}))
    assert change.content.attributes["values"] == {"a": top, "b": -top, "c": 1e300}
    assert type(change.content.attributes["values"]["c"]) is float


@pytest.mark.parametrize("version", [NOW + 300_001, 2**53, 2**60, -1])
def test_a_version_out_of_range(version: int) -> None:
    for route, listed, entry in (
        ("/items", "items", item(version=version)),
        ("/items", "items", item(access=access(version=version))),
        ("/items/access", "items", {"id": "i", "access": access(version=version)}),
        ("/delete", "deletes", {"entity": "item", "id": "i", "version": version}),
        ("/access/changes", "changes", {"entity": "item", "id": "i", "version": version, "baseVersion": 0,
                                        "add": [{"type": "user", "email": "a@x.io"}]}),
        ("/groups", "groups", {"id": "g", "name": "G", "version": version, "members": []}),
    ):
        assert refused(entry, route, listed).code == "version_out_of_range", (route, entry)


def test_a_version_five_minutes_ahead_is_taken() -> None:
    assert one("/items", item(version=NOW + 300_000, access=access(version=NOW + 300_000)))


def test_the_same_id_twice_refuses_both() -> None:
    decoded = decode("/items", {"items": [item("a"), item("b"), item("a", title=1)]})
    assert [index for index, _ in decoded.changes] == [1]
    assert [(r.index, r.code) for r in decoded.refused] == [(0, "duplicate_id"), (2, "duplicate_id")]


def test_the_same_id_for_two_entities_is_not_a_duplicate() -> None:
    decoded = decode("/delete", {"deletes": [{"entity": "item", "id": "a", "version": 1},
                                             {"entity": "container", "id": "a", "version": 1}]})
    assert len(decoded.changes) == 2 and not decoded.refused


@pytest.mark.parametrize(("over", "code"), [
    ({"access": access(grants=[{"type": "user", "email": f"u{n}@x.io"} for n in range(1001)])}, "too_many_grants"),
    ({"content": {"text": "a" * (1 << 20) + "b"}}, "text_too_large"),
])
def test_codes_of_their_own(over: dict, code: str) -> None:
    got = refused(item(**over))
    assert got.code == code and got.field_errors


def test_too_many_members_of_a_group() -> None:
    members = [f"u{n}@x.io" for n in range(1001)]
    got = refused({"id": "g", "name": "G", "version": 1, "members": members}, "/groups", "groups")
    assert (got.code, fields(got)) == ("too_many_grants", ["members"])


@pytest.mark.parametrize("left_out", ["content", "access"])
def test_a_restore_needs_content_and_access(left_out: str) -> None:
    entry = item(restoreOf=1)
    del entry[left_out]
    got = refused(entry)
    assert (got.code, fields(got)) == ("restore_incomplete", [left_out])


def test_a_restore_of_a_container_needs_access() -> None:
    got = refused({"id": "c", "version": 1, "name": "N", "restoreOf": 1}, "/containers", "containers")
    assert (got.code, fields(got)) == ("restore_incomplete", ["access"])


def test_every_refusal_code_is_a_code_of_the_contract() -> None:
    assert {"invalid_entry", "duplicate_id", "version_out_of_range", "too_many_grants", "text_too_large",
            "restore_incomplete", "type_not_allowed"} <= set(contract.ENTRY_CODES)


# ---- images -----------------------------------------------------------------

STORED = "storage://0123456789abcdef01234567"


@pytest.mark.parametrize("content", [
    {"text": f"![a]({STORED})", "mimeType": "text/markdown"},
    {"text": f'<img src="{STORED}">', "mimeType": "text/html"},
    {"text": '<img src="&#115;torage://0123456789abcdef01234567">', "mimeType": "text/html"},
    {"blocks": {"blocks": [{"index": 0, "type": "image", "format": "base64", "data": {"uri": STORED}}]}},
])
def test_no_stored_document_is_named_by_an_image(content: dict) -> None:
    got = refused(item(content=content))
    assert got.code == "invalid_entry" and fields(got)[0].startswith("content")


def test_nothing_here_reaches_the_step_that_reads_stored_documents() -> None:
    """The knowledge base push fetches ``storage://`` images by id; no custom source code may call it."""
    package = pathlib.Path(entries.__file__).parent
    reached = set()
    for path in package.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.ImportFrom):
                reached.update({node.module or "", *(f"{node.module}.{a.name}" for a in node.names)})
            elif isinstance(node, ast.Import):
                reached.update(a.name for a in node.names)
    forbidden = ("materialiser", "materialiser_child", "service", "worker", "spool")
    assert not [name for name in reached if "localKB" in name and name.rsplit(".", 1)[-1] in forbidden]


# ---- the whole request ------------------------------------------------------

def request_error(route: str, body: object) -> entries.RequestError:
    decoded = decode(route, body)
    assert not decoded.changes and not decoded.refused
    assert decoded.request_error is not None
    return decoded.request_error


@pytest.mark.parametrize("body", [
    b"", b"{", b"[]", b"1", b'"items"', b"\xff\xfe{\x00}\x00", b"\xef\xbb\xbf{}",
    b'{"items":[],"items":[]}',
    b'{"items":[NaN]}', b'{"items":[Infinity]}', b'{"items":[-Infinity]}',
    b"[" * 100_000, b'{"items":[]}x',
])
def test_a_body_that_is_not_strict_json(body: bytes) -> None:
    error = request_error("/items", body)
    assert error.code == "invalid_request"
    json.dumps([error.message, error.field_errors, error.details], ensure_ascii=False).encode("utf-8")


def nested(levels: int) -> bytes:
    """``levels`` containers deep, the request's own object being the first."""
    value: object = 1
    for _ in range(levels - 2):
        value = [value]
    return json.dumps({"items": [value]}).encode()


def test_32_levels_are_taken_and_33_are_not() -> None:
    (taken,), (too_deep,) = decode("/items", nested(32)).refused, decode("/items", nested(33)).refused
    assert "levels" not in taken.field_errors[0]["message"]
    assert too_deep.field_errors == ({"field": "", "message": "Nested more than 32 levels deep."},)


@pytest.mark.parametrize(("raw", "field", "message"), [
    (b'"fields": {"points": 1e999}', "fields.points", "Is too large a number."),
    (b'"fields": {"points": -1e999}', "fields.points", "Is too large a number."),
    (b'"version": ' + b"1" * 4301, "version", "Is too long a number."),
    (b'"attributes": {"schemaVersion": 1, "values": {"n": -' + b"9" * 5000 + b"}}", "attributes.values.n",
     "Is too long a number."),
    (b'"title": "a", "title": "b"', "title", "The key is repeated."),
    (b'"fields": {"status": "a", "status": "a"}', "fields.status", "The key is repeated."),
    (b'"people": ' + b"[" * 40 + b"]" * 40, "", "Nested more than 32 levels deep."),
])
def test_what_cannot_be_read_in_one_entry_refuses_that_entry_alone(raw: bytes, field: str, message: str) -> None:
    bad = json.dumps(item("bad")).encode()[:-1]
    for name in ("fields", "version", "attributes", "title", "people"):
        if raw.startswith(f'"{name}"'.encode()):
            bad = json.dumps({k: v for k, v in item("bad").items() if k != name}).encode()[:-1]
    body = b'{"items":[' + json.dumps(item("good")).encode() + b"," + bad + b"," + raw + b"}]}"

    decoded = decode("/items", body)

    assert decoded.request_error is None, decoded.request_error
    assert [(i, c.external_id) for i, c in decoded.changes] == [(0, "good")]
    (only,) = decoded.refused
    assert (only.index, only.external_id, only.code) == (1, "bad", "invalid_entry")
    assert (only.field_errors[0]["field"], only.field_errors[0]["message"]) == (field, message)


def test_a_body_with_a_long_number_still_reads_its_other_numbers() -> None:
    body = b'{"items":[' + json.dumps(item("a", version=7)).encode() + b',{"id":"b","version":' + b"1" * 5000 + b"}]}"
    ((_, change),) = decode("/items", body).changes
    assert change.version == 7


# ---- a request that is not a batch -------------------------------------------

def test_a_plain_request_is_read_as_strictly() -> None:
    assert entries.read_json(b'{"items": ["a"], "points": 1.5}') == {"items": ["a"], "points": 1.5}


@pytest.mark.parametrize("body", [
    b"", b"[]", b'{"items":["a"],"items":["b"]}', b'{"x":{"a":1,"a":2}}', b'{"x":1e999}', b'{"x":NaN}',
    b'{"x":' + b"1" * 5000 + b"}", b'{"x":' + b"[" * 40 + b"]" * 40 + b"}", b"[" * 100_000,
])
def test_a_plain_request_that_cannot_be_read(body: bytes) -> None:
    error = entries.read_json(body)
    assert isinstance(error, entries.RequestError) and error.code == "invalid_request"


# ---- which field ------------------------------------------------------------

def change(**over: object) -> dict:
    return {"entity": "item", "id": "a", "version": 2, "baseVersion": 1, "add": [{"type": "user", "email": "a@x.io"}],
            **over}


def block_item(blocks: dict) -> dict:
    return item(content={"blocks": blocks})


def text_block(**over: object) -> dict:
    return {"index": 0, "type": "text", "data": "x", **over}


@pytest.mark.parametrize(("route", "listed", "entry", "field"), [
    ("/access/changes", "changes", change(version=1), "version"),
    ("/access/changes", "changes", change(remove=[{"type": "user", "email": "A@x.io"}]), "remove"),
    ("/access/changes", "changes", change(add=[]), "add"),
    ("/access/changes", "changes", change(entity="group", add=[{"type": "org"}]), "add.0"),
    ("/access/changes", "changes",
     change(entity="group", remove=[{"type": "user", "email": "b@x.io"}, {"type": "group", "id": "g"}]), "remove.1"),
    ("/items", "items", block_item({"blocks": [text_block(data=5)]}), "content.blocks.blocks.0.data"),
    ("/items", "items", block_item({"block_groups": [{"index": 0, "type": "table", "data": 5}]}),
     "content.blocks.block_groups.0.data"),
    ("/items", "items", block_item({"blocks": [text_block(), text_block(index=1, weburl="https://u:p@x.io/")]}),
     "content.blocks.blocks.1.weburl"),
    ("/items", "items", block_item({"blocks": [{"index": 0, "type": "image", "data": {"uri": "https://x.io/a.png"}}]}),
     "content.blocks.blocks.0.data.uri"),
    ("/items", "items", item(content={"text": "![a](storage://abc)", "mimeType": "text/markdown"}), "content.text"),
    ("/items", "items", item(attributes={"schemaVersion": 1, "values": {"note": "漢" * 400}}),
     "attributes.values.note"),
    ("/items", "items", item(attributes={"schemaVersion": 1, "values": {"tags": ["a"] * 65}}), "attributes.values.tags"),
])
def test_a_refusal_names_the_field_to_mend(route: str, listed: str, entry: dict, field: str) -> None:
    assert fields(refused(entry, route, listed))[0] == field


def test_an_attribute_list_that_is_too_long_says_how_long_it_may_be() -> None:
    refusal = refused(item(attributes={"schemaVersion": 1, "values": {"tags": ["a"] * 65}}))
    assert "at most 64 texts" in refusal.field_errors[0]["message"]


@pytest.mark.parametrize("entry", [
    item(access=access(grants=[{"type": "sentinel-7f3a"}])),
    item(access=access(grants=[{"type": {"secret": "sentinel-7f3a"}}])),
    block_item({"blocks": [{"index": 0, "type": "sentinel-7f3a", "data": "x"}]}),
    item(createdAt="2026-13-99T00:00:00Z"),
], ids=["grant type", "object as grant type", "block type", "time"])
def test_a_message_does_not_repeat_what_was_sent(entry: dict) -> None:
    messages = " ".join(error["message"] for error in refused(entry).field_errors)
    assert "sentinel" not in messages and "2026-13" not in messages


# ---- ids, addresses and times -----------------------------------------------

@pytest.mark.parametrize("bad", ["﻿a@x.io", "a@x.io﻿", "a‮b@x.io", "ab@x.io", "ab@x.io", "a@x⁦.io"])
def test_an_address_with_a_hidden_character_is_refused(bad: str) -> None:
    assert not contract.re.fullmatch(contract.EMAIL_PATTERN, bad)
    assert refused(item(access=access(grants=[{"type": "user", "email": bad}]))).code == "invalid_entry"


@pytest.mark.parametrize("bad", ["﻿note-1", "note-1﻿", "no﻿te"])
def test_an_id_with_a_byte_order_mark_is_refused(bad: str) -> None:
    refusal = refused(item(bad))
    assert (refusal.external_id, fields(refusal)) == (None, ["id"])


@pytest.mark.parametrize("when", ["0001-01-01T00:00:00+14:00", "9999-12-31T23:59:59-14:00"])
@pytest.mark.parametrize("over", [{"createdAt": None}, {"updatedAt": None}, {"fields": "dueAt"}])
def test_a_time_that_has_no_utc_form_is_refused(when: str, over: dict) -> None:
    ((name, inner),) = over.items()
    entry = item(**({name: {inner: when}} if inner else {name: when}))
    assert fields(refused(entry))[0].startswith(name)


def test_the_first_and_last_times_that_have_one_are_taken() -> None:
    one("/items", item(createdAt="0001-01-01T00:00:00Z", updatedAt="9999-12-31T23:59:59Z"))


# ---- the cost of a page that names storage:// --------------------------------

def test_the_image_check_builds_no_tree(monkeypatch: pytest.MonkeyPatch) -> None:
    """A tree of nested tags cost seconds of CPU for a page of 1 MB."""
    def tree(*args: object, **kwargs: object) -> None:
        pytest.fail("a document tree was built")

    monkeypatch.setattr("bs4.BeautifulSoup.__init__", tree)
    page = "storage:// <img src=q>" + "<b><p>" * 1000
    one("/items", item(content={"text": page, "mimeType": "text/html"}))
    assert refused(item(content={"text": page + "<img src='storage://abc'>", "mimeType": "text/html"}))
    group = {"index": 0, "type": "text_section", "requires_processing": True, "format": "html",
             "data": "<b><p>" * 10 + "<img src='data:image/png;base64,iVBORw0KGgo='>"}
    decode("/items", {"items": [block_item({"block_groups": [group]})]})


@pytest.mark.parametrize(("body", "field"), [
    ({}, "items"), ({"items": 1}, "items"), ({"items": [], "syncId": "s"}, "syncId"),
    ({"items": [], "a\ud800": 1}, "a?"),
])
def test_the_request_s_own_fields(body: dict, field: str) -> None:
    error = request_error("/items", body)
    assert error.code == "invalid_request" and field in [e["field"] for e in error.field_errors]


def test_too_many_entries_names_the_limit() -> None:
    error = request_error("/items", {"items": [item(str(n)) for n in range(101)]})
    assert (error.code, error.details) == ("invalid_request", {"limit": "itemsPerRequest", "max": 100})


@pytest.mark.parametrize(("route", "listed", "entry"), [
    ("/items", "items", lambda n, g: item(str(n), access=access(grants=g))),
    ("/groups", "groups", lambda n, g: {"id": str(n), "name": "N", "version": 1, "members": [x["email"] for x in g]}),
    ("/access/changes", "changes", lambda n, g: {"entity": "item", "id": str(n), "version": 2, "baseVersion": 1,
                                                 "add": g[:500], "remove": g[500:]}),
])
def test_too_many_grants_in_a_request(route: str, listed: str, entry: object) -> None:
    grants = [{"type": "user", "email": f"u{n}@x.io"} for n in range(1000)]
    assert decode(route, {listed: [entry(n, grants) for n in range(10)]}).request_error is None
    error = request_error(route, {listed: [entry(n, grants) for n in range(10)] + [entry(10, grants)]})
    assert (error.code, error.details) == ("invalid_request", {"limit": "grantsPerRequest", "max": 10_000})


@pytest.mark.parametrize(("route", "name"), [
    ("/items", "requestBytes"), ("/containers", "requestBytes"), ("/access/changes", "urgentRequestBytes"),
    ("/items/access", "urgentRequestBytes"), ("/delete", "urgentRequestBytes"),
])
def test_a_body_over_its_size(route: str, name: str) -> None:
    error = request_error(route, b" " * (contract.LIMITS[name] + 1))
    assert (error.code, error.details) == ("body_too_large", {"limit": name, "max": contract.LIMITS[name]})


def test_every_batch_route_of_the_contract_is_decoded() -> None:
    for route, (_, listed, _) in contract.BATCHES.items():
        decoded = decode(route, {listed: []})
        assert decoded == entries.Decoded((), (), None), route


def test_the_event_loop_keeps_running_while_a_body_is_checked(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[int] = []
    entered, release = threading.Event(), threading.Event()
    real = entries._decode

    def held(*args: object) -> entries.Decoded:
        seen.append(threading.get_ident())
        entered.set()
        assert release.wait(timeout=30), "the event loop did not go on while the body was checked"
        return real(*args)

    monkeypatch.setattr(entries, "_decode", held)

    async def run() -> None:
        decoding = asyncio.create_task(entries.decode_push(b'{"items":[]}', "/items", now_ms=NOW))
        try:
            assert await until(entered.is_set) and not decoding.done()
        finally:
            release.set()
        await decoding

    asyncio.run(run())
    assert seen and seen[0] != threading.get_ident()


def test_no_entry_but_the_first_is_looked_at_after_the_time(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(entries, "DECODE_SECONDS", -1)
    decoded = decode("/items", {"items": [item("a"), item("b"), item("c")]})
    assert [index for index, _ in decoded.changes] == [0]
    assert [(r.index, r.external_id, r.code) for r in decoded.refused] == [
        (1, "b", "not_processed"), (2, "c", "not_processed")]
    assert contract.ENTRY_CODES["not_processed"] is True


# ---- the size of one entry --------------------------------------------------


def largest_entry(content: dict) -> dict:
    """An item with every part at the most the contract allows."""
    def address(n: int) -> str:
        return f"{n:0>249}@x.io"

    return item(
        "i" * 1200, title="t" * 1024, url="https://x.io/" + "u" * 2035, container="c" * 1200, parent="p" * 1200,
        kind="k" * 64, type="ticket", createdAt="2026-01-01T00:00:00.123456789+05:30",
        updatedAt="2026-01-01T00:00:00Z", content=content,
        access=access(inheritFrom="parent", combine="all",
                      grants=[{"type": "user", "email": address(n), "role": "reader"} for n in range(1000)]),
        people=[{"role": "author", "email": address(n), "name": "n" * 100} for n in range(100)],
        links=[{"type": "related", "id": f"{n:0>100}", "label": "l" * 50} for n in range(100)],
        attributes={"schemaVersion": 1, "values": {f"k{n:03}": "v" * 240 for n in range(250)}},
    )


def rows(count: int) -> dict:
    """Table rows of empty cells: the most values that 1 MB of blocks can hold."""
    cells = [""] * 512
    return {"blocks": {"blocks": [
        {"index": n, "type": "table_row", "format": "json", "data": {"cells": cells}} for n in range(count)
    ]}}


@pytest.mark.parametrize("content", [{"text": "a" * (1 << 20)}, rows(600)], ids=["text", "cells"])
def test_an_entry_at_every_maximum_is_taken(content: dict) -> None:
    if "blocks" in content:
        written = len(json.dumps(content["blocks"], separators=(",", ":")))
        assert 0.9 * (1 << 20) < written <= 1 << 20, written
    assert one("/items", largest_entry(content))


def test_10_000_grants_on_one_item_are_still_counted() -> None:
    grants = [{"type": "user", "email": f"{n:0>249}@x.io", "role": "reader"} for n in range(10_000)]
    assert refused(item(access=access(grants=grants))).code == "too_many_grants"


@pytest.mark.parametrize(("over", "code", "field"), [
    ({"content": {"text": "a" * (7 << 20)}}, "text_too_large", "content"),
    ({"content": {"blocks": {"blocks": [{"x": [""] * 900_000}]}}}, "text_too_large", "content"),
    ({"fields": {"labels": [""] * 900_000}}, "invalid_entry", ""),
    ({"access": access(deny=[""] * 900_000)}, "invalid_entry", ""),
])
def test_an_entry_far_above_any_valid_one_is_refused_unread(
    over: dict, code: str, field: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    def read_again(*args: object, **kwargs: object) -> None:
        raise AssertionError("the entry was written out and read by the model")

    monkeypatch.setattr(contract.ItemEntry, "model_validate_json", read_again)
    got = refused(item(**over))
    assert (got.code, fields(got)) == (code, [field])


def test_an_unknown_field_is_refused_before_the_model_reads_the_entry(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(contract.ItemEntry, "model_validate_json", None)
    got = refused(item(x=[[]] * 10, titel=1))
    assert (got.code, fields(got)) == ("invalid_entry", ["x", "titel"])


def test_the_other_entries_go_on_past_an_oversized_one() -> None:
    decoded = decode("/items", {"items": [item("a"), item("b", content={"text": "a" * (7 << 20)}), item("c")]})
    assert [index for index, _ in decoded.changes] == [0, 2] and [r.index for r in decoded.refused] == [1]


# ---- arrays and objects per request ----------------------------------------

MOST = 200_000


def with_containers(count: int) -> bytes:
    """A request of exactly ``count`` arrays and objects."""
    # The request, its list, the entry and the entry's field are four of them.
    return b'{"items":[{"id":"a","x":[' + b",".join([b"[]"] * (count - 4)) + b"]}]}"


def test_200_000_arrays_and_objects_are_read_and_one_more_is_not() -> None:
    assert contract.LIMITS["jsonContainers"] == MOST
    at_the_limit = decode("/items", with_containers(MOST))
    assert at_the_limit.request_error is None and [r.code for r in at_the_limit.refused] == ["invalid_entry"]
    error = request_error("/items", with_containers(MOST + 1))
    assert (error.code, error.details) == ("body_too_large", {"limit": "jsonContainers", "max": MOST})


def test_brackets_inside_text_are_not_counted() -> None:
    code = ('a["\\"] = {"[": [{}]}; // \\" {[' * 50_000)[: 1 << 20]
    brackets = "[{" * (1 << 19)
    decoded = decode("/items", {"items": [
        item(str(n), content={"text": brackets if n else code}) for n in range(7)
    ]})
    assert decoded.request_error is None and not decoded.refused and len(decoded.changes) == 7
    assert decoded.changes[1][1].content.body.data.count("[") == 1 << 19


def containers_of(value: object) -> int:
    if isinstance(value, dict):
        return 1 + sum(map(containers_of, value.values()))
    if isinstance(value, list):
        return 1 + sum(map(containers_of, value))
    return 0


def test_the_count_is_that_of_the_parsed_body() -> None:
    rng = random.Random(7)
    pieces = ("[", "{", "]", '"', "\\", "a", "\n", "\u005b", "\u00e9", ",", ":", " ")

    def text() -> str:
        return "".join(rng.choices(pieces, k=rng.randrange(8)))

    def value(depth: int) -> object:
        kind = rng.randrange(4 if depth < 4 else 2)
        if kind == 0:
            return rng.choice((1, -2.5, True, None))
        if kind == 1:
            return text()
        if kind == 2:
            return [value(depth + 1) for _ in range(rng.randrange(4))]
        return {text(): value(depth + 1) for _ in range(rng.randrange(4))}

    for _ in range(5_000):
        sent = value(0)
        raw = json.dumps(sent, ensure_ascii=rng.random() < 0.5).encode()
        assert entries._containers(raw) == containers_of(sent), raw


FULL = 8 * 1024 * 1024
OVER = b"[" * (MOST + 1)


@pytest.mark.parametrize("body", [
    # An unclosed string of escapes, odd and even in number.
    lambda: OVER + b'"' + b"\\" * FULL,
    lambda: OVER + b'"' + b"\\" * (FULL + 1),
    lambda: OVER + b'"' + b'\\"' * (FULL // 2),
    lambda: OVER + b'""' * (FULL // 2),
    lambda: OVER + b'"' * (FULL + 1),
    lambda: OVER + b'"["' * (FULL // 3),
    lambda: OVER + b'"\\""[' * (FULL // 5),
    lambda: b'"' + b"[" * FULL,
    lambda: b"\\" * FULL + OVER,
], ids=["backslashes", "odd-backslashes", "escaped-quotes", "empty-strings", "quotes",
        "bracket-strings", "escape-strings", "unclosed", "outside"])
def test_counting_a_crafted_body_takes_one_pass(body: Callable[[], bytes]) -> None:
    raw = body()
    with thread_cpu() as cpu:
        entries._containers(raw)
    # A second look at any part of a body this size would take minutes.
    assert cpu.seconds < 5


# Its own process, so that the peak is this decode's and nothing else's.
PEAK = """
import sys
from app.connectors.sources.custom_source import entries

def peak():
    with open("/proc/self/status") as status:
        return next(int(line.split()[1]) // 1024 for line in status if line.startswith("VmHWM"))

body = sys.stdin.buffer.read()
before = peak()
decoded = entries._decode(body, "/items", 0)
print(peak() - before, decoded.request_error.code if decoded.request_error else "read")
"""


def peak_of(body: bytes) -> tuple[int, str]:
    """MB a decode added to the peak of its process, and what became of the request."""
    run = subprocess.run(
        [sys.executable, "-c", PEAK], input=body, capture_output=True, check=True, timeout=120,
        env={**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)},
    )
    added, outcome = run.stdout.split()[-2:]
    return int(added), outcome.decode()


@pytest.mark.skipif(not os.path.exists("/proc/self/status"), reason="reads the peak from /proc")
@pytest.mark.timeout(300)
def test_the_memory_a_body_can_take_is_bounded() -> None:
    # 2.8 million empty lists: parsed, they took 1.2 GB. Now they are refused unparsed.
    added, outcome = peak_of(with_containers(2_800_000))
    assert outcome == "body_too_large" and added < 150, (added, outcome)

    # One entry of 8 MB, inside the limit on arrays and objects: refused for its size before it is
    # written out and read again, which took three times as much. The bounds are wide, to catch a
    # change that multiplies the cost and not one that adds to it.
    strings = b",".join([b'"ab"'] * 1_600_000)
    added, outcome = peak_of(b'{"items":[{"id":"a","fields":{"x":[' + strings + b"]}}]}")
    assert outcome == "read" and added < 350, (added, outcome)


# ---- damaged bodies ---------------------------------------------------------

JUNK = (None, True, 0, -1, 2**70, 1.5, "", " ", "a\u0000", "\ud800", "x" * 3000, [], {}, [[]], {"a": 1},
        "org", "group", "user", "all", "parent", "storage://x")

SEEDS = (
    ("/items", "items", item(parent="p", access=access(inheritFrom="parent", combine="any", grants=[
        {"type": "user", "email": "A@x.io"}, {"type": "group", "id": "g"}]))),
    ("/items", "items", item(people=[{"role": "author", "email": "p@x.io"}], restoreOf=1,
                             attributes={"schemaVersion": 1, "values": {"k": 1.0}},
                             content={"blocks": {"blocks": [{"index": 0, "type": "text", "data": "x", "format": "txt"}]}})),
    ("/containers", "containers", {"id": "c", "version": 1, "name": "N", "access": access()}),
    ("/groups", "groups", {"id": "g", "name": "G", "version": 1, "members": ["a@x.io"]}),
    ("/access/changes", "changes", {"entity": "item", "id": "i", "version": 2, "baseVersion": 1,
                                    "add": [{"type": "user", "email": "a@x.io"}],
                                    "remove": [{"type": "org"}]}),
    ("/delete", "deletes", {"entity": "item", "id": "i", "version": 1}),
)


def damage(rng: random.Random, value: object) -> object:
    if isinstance(value, dict) and value and rng.random() < 0.8:
        out = dict(value)
        key = rng.choice(list(out))
        roll = rng.random()
        if roll < 0.15:
            del out[key]
        elif roll < 0.25:
            out[rng.choice(("grants", "deny", "access", "type", "id", "email", "x"))] = out[key]
        else:
            out[key] = damage(rng, out[key])
        return out
    if isinstance(value, list) and value and rng.random() < 0.8:
        out = list(value)
        at = rng.randrange(len(out))
        out[at] = damage(rng, out[at])
        if rng.random() < 0.1:
            out.append(out[at])
        return out
    return rng.choice(JUNK)


def named(entry: dict) -> set[Grant]:
    """The readers an entry names, read from the raw entry."""
    access_ = entry.get("access") if isinstance(entry.get("access"), dict) else {}
    out: set[Grant] = set()
    for source in (access_.get("grants"), entry.get("add"), entry.get("remove")):
        for grant in source if isinstance(source, list) else []:
            if not isinstance(grant, dict):
                continue
            if grant.get("type") == "user" and isinstance(grant.get("email"), str):
                out.add(Grant("user", email=grant["email"].lower()))
            elif grant.get("type") == "group" and isinstance(grant.get("id"), str):
                out.add(Grant("group", id=grant["id"]))
            elif grant.get("type") == "org":
                out.add(Grant("org"))
    for email in entry.get("members") if isinstance(entry.get("members"), list) else []:
        if isinstance(email, str):
            out.add(Grant("user", email=email.lower()))
    return out


def granted(change: object) -> set[Grant]:
    if isinstance(change, AccessChange):
        return {*change.add, *change.remove}
    if isinstance(change, Change) and change.access is not UNSET and change.access is not None:
        return set(change.access.grants)
    return set()


def test_50_000_damaged_bodies_add_no_reader_and_raise_nothing() -> None:
    rng = random.Random(20261224)
    taken = turned_down = 0
    for _ in range(50_000):
        route, listed, seed = rng.choice(SEEDS)
        body: object = {listed: [copy.deepcopy(seed)]}
        for _ in range(rng.randint(1, 3)):
            body = damage(rng, body)
        raw = json.dumps(body).encode()
        if rng.random() < 0.1:
            broken = bytearray(raw)
            broken[rng.randrange(len(broken))] = rng.randrange(256)
            raw = bytes(broken)
        decoded = entries._decode(raw, route, NOW)
        turned_down += bool(decoded.refused or decoded.request_error)
        if not decoded.changes:
            continue
        sent = json.loads(raw)[listed]
        for index, change in decoded.changes:
            taken += 1
            assert granted(change) <= named(sent[index]), raw
        answer = [(r.external_id, r.field_errors) for r in decoded.refused]
        json.dumps(answer, ensure_ascii=False).encode("utf-8")
    # The run is worth nothing if the damage always or never refuses.
    assert taken > 1000 and turned_down > 10_000, (taken, turned_down)
