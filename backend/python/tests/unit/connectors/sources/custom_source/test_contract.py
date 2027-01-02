"""``contract.py`` and ``pipeshub-openapi.yaml`` describe one contract; these hold them together."""

import inspect
import re
from pathlib import Path
from typing import Any

import pytest
from jsonschema import Draft4Validator
from pydantic import BaseModel, ValidationError

from app.config.constants.arangodb import ExtensionTypes
from app.config.file_types import by_extension, gate_decision
from app.connectors.sources.custom_source import admin_router, contract, router
from tests.support.cpu_budget import thread_cpu
from tests.support.openapi_spec import openapi_spec

#: Every request body: the spec's component and the model.
REQUESTS = {
    "IngestGroupsRequest": contract.GroupsRequest,
    "IngestContainersRequest": contract.ContainersRequest,
    "IngestItemsRequest": contract.ItemsRequest,
    "IngestItemAccessRequest": contract.ItemsRequest,
    "IngestAccessChangesRequest": contract.AccessChangesRequest,
    "IngestDeleteRequest": contract.DeleteRequest,
    "IngestUploadsRequest": contract.UploadsRequest,
    "IngestUploadIdsRequest": contract.UploadIdsRequest,
    "IngestStatusRequest": contract.StatusRequest,
    "IngestSessionRequest": contract.SessionRequest,
    "IngestSessionCompleteRequest": contract.SessionCompleteRequest,
    "IngestFullSyncDecisionRequest": contract.FullSyncDecisionRequest,
    "IngestSchemaRequest": contract.SchemaRequest,
    "IngestSettingsRequest": contract.SettingsRequest,
    "IngestRevokeAndCloseRequest": contract.RevokeAndCloseRequest,
    "IngestReopenRequest": contract.ReopenRequest,
    "IngestConfirmHeldEmailRequest": contract.ConfirmHeldEmailRequest,
    "IngestReadersRequest": contract.ReadersRequest,
    "IngestExplainRequest": contract.ExplainRequest,
}
#: A batch envelope's entries, checked one by one.
ENTRIES = {
    "IngestGroupsRequest": contract.GroupEntry,
    "IngestContainersRequest": contract.ContainerEntry,
    "IngestItemsRequest": contract.ItemEntry,
    "IngestItemAccessRequest": contract.ItemAccessEntry,
    "IngestAccessChangesRequest": contract.AccessChangeEntry,
    "IngestDeleteRequest": contract.DeleteEntry,
    "IngestUploadsRequest": contract.UploadEntry,
}
SHAPES = {
    "IngestGroup": contract.GroupEntry,
    "IngestContainer": contract.ContainerEntry,
    "IngestItem": contract.ItemEntry,
    "IngestItemAccess": contract.ItemAccessEntry,
    "IngestAccessChange": contract.AccessChangeEntry,
    "IngestDelete": contract.DeleteEntry,
    "IngestUpload": contract.UploadEntry,
    "IngestBlocks": contract.Blocks,
    **{name: model for name, model in REQUESTS.items() if name not in ENTRIES},
}
BOUNDS = ("enum", "minLength", "maxLength", "maxItems", "minimum", "maximum")


def _schemas() -> dict[str, Any]:
    return openapi_spec()["components"]["schemas"]


def _shape(node: dict, root: dict, *, nulls: bool) -> dict:
    """Names, required fields, closedness and bounds of a schema, however it is written."""
    while "$ref" in node or "allOf" in node:
        if "$ref" in node:
            node = root[node["$ref"].rsplit("/", 1)[-1]]
        else:
            node = {**{k: v for k, v in node.items() if k != "allOf"}, **_resolved(node["allOf"][0], root)}
    nullable = bool(node.get("nullable"))
    if {"type": "null"} in node.get("anyOf", []):
        nullable = True
        branches = [b for b in node["anyOf"] if b != {"type": "null"}]
        if len(branches) == 1:
            node = branches[0]
            return {**_shape(node, root, nulls=nulls), **({"nullable": True} if nulls else {})}
    out: dict[str, Any] = {k: node[k] for k in BOUNDS if k in node and not (k == "minLength" and node[k] == 0)}
    if "const" in node:
        out["enum"] = [node["const"]]
    if "enum" in out:  # OpenAPI 3.0 lists null beside `nullable`
        out["enum"] = [v for v in out["enum"] if v is not None]
    if nullable and nulls:
        out["nullable"] = True
    if "properties" in node:
        out["properties"] = {n: _shape(p, root, nulls=nulls) for n, p in node["properties"].items()}
        out["required"] = sorted(node.get("required", []))
        out["closed"] = node.get("additionalProperties") is False
    if "items" in node:
        out["items"] = _shape(node["items"], root, nulls=nulls)
    if "oneOf" in node and "properties" not in node:
        out["oneOf"] = [_shape(b, root, nulls=nulls) for b in node["oneOf"]]
    return out


def _resolved(node: dict, root: dict) -> dict:
    return root[node["$ref"].rsplit("/", 1)[-1]] if "$ref" in node else node


def _json_schema(node: object) -> object:
    """OpenAPI 3.0 as a JSON Schema validator reads it: ``nullable`` admits null."""
    if isinstance(node, list):
        return [_json_schema(n) for n in node]
    if not isinstance(node, dict):
        return node
    out = {k: _json_schema(v) for k, v in node.items() if k != "nullable"}
    return {"anyOf": [out, {"type": "null"}]} if node.get("nullable") is True else out


def _spec_accepts(component: str, value: object) -> bool:
    root = {"components": {"schemas": _json_schema(_schemas())}, "$ref": f"#/components/schemas/{component}"}
    return Draft4Validator(root).is_valid(value)


def _model_accepts(component: str, value: object) -> bool:
    """A whole request, its entries included."""
    model = REQUESTS[component]
    try:
        request = model.model_validate(value)
        if component in ENTRIES:
            for entry in next(iter(request.model_dump(exclude_unset=True).values())):
                ENTRIES[component].model_validate(entry)
    except ValidationError:
        return False
    return True


def _request_examples() -> list[tuple[str, str, object]]:
    found = []
    for path, item in openapi_spec()["paths"].items():
        if "/{connectorId}/ingest" not in path:
            continue
        for method, operation in item.items():
            media = operation.get("requestBody", {}).get("content", {}).get("application/json")
            if media:
                component = media["schema"]["$ref"].rsplit("/", 1)[-1]
                found += [(f"{method} {path} {name}", component, e["value"]) for name, e in media["examples"].items()]
    return found


def test_contract_equals_openapi_limits_and_codes() -> None:
    spec = openapi_spec()
    assert contract.LIMITS == spec["x-ingest-limits"]
    codes = spec["x-ingest-codes"]
    assert {c: (v["status"], v["retryable"]) for c, v in codes["request"].items()} == contract.REQUEST_CODES
    assert {c: v["retryable"] for c, v in codes["entry"].items()} == contract.ENTRY_CODES
    assert tuple(codes["warning"]) == contract.WARNING_CODES  # the keys
    assert tuple(spec["x-ingest-reserved-fields"]) == contract.RESERVED_FIELDS
    assert sorted(spec["x-ingest-file-types"]) == sorted(contract.FILE_TYPES)  # their order says nothing
    problem_codes = _schemas()["IngestProblem"]["properties"]["code"]["x-extensible-enum"]
    assert problem_codes == list(contract.PROBLEM_CODES)


#: The Node API answers these itself.
CREDENTIAL_ROUTES = {
    ("get", "/connectors/{}/ingest-admin/credentials"): {"200"},
    ("post", "/connectors/{}/ingest-admin/credentials"): {"201"},
    ("delete", "/connectors/{}/ingest-admin/credentials/{}"): {"204"},
}


def test_the_spec_promises_the_success_answers_the_routes_give() -> None:
    """A route that only ever refuses has no success answer, and its description says so; any other has its own one."""
    given = dict(CREDENTIAL_ROUTES)
    refusing = set()
    for route in (*router.ingest_router.routes, *admin_router.router.routes):
        if not route.include_in_schema:
            continue
        for method in route.methods:
            key = (method.lower(), re.sub(r"{\w+}", "{}", route.path.removeprefix("/api/v1")))
            always_refuses = "_not_yet(" in inspect.getsource(route.endpoint)
            also = {str(status) for status in route.responses if 200 <= status < 300}
            given[key] = set() if always_refuses else {str(route.status_code or 200), *also}
            if always_refuses:
                refusing.add(key)

    promised, said = {}, set()
    for path, item in openapi_spec()["paths"].items():
        if not re.match(r"/connectors/{connectorId}/ingest(-admin)?(/|$)", path):
            continue
        for method, operation in item.items():
            key = (method, re.sub(r"{\w+}", "{}", path))
            promised[key] = {status for status in operation["responses"] if status.startswith("2")}
            text = " ".join(operation["description"].split())
            if "it always answers `not_supported_yet`" in text:
                said.add(key)
            else:
                assert not re.search("not offered|not supported yet", operation["summary"] + text, re.IGNORECASE), key

    assert promised == given
    assert said == refusing
    assert len(refusing) == 2


def test_the_file_types_are_the_ones_that_can_be_indexed() -> None:
    internal = {ExtensionTypes.SQL_TABLE, ExtensionTypes.SQL_VIEW, ExtensionTypes.CODE, ExtensionTypes.BLOCKS}
    converted = {"doc", "ppt", "pptx", "xls", "rtf", "odt"}  # LibreOffice opens them to index or to preview
    typeless = {"pyi", "pyx", "pxd", "mts", "cts", "gradle"}  # no type of their own to be stored as
    not_indexed = {"heic", "heif"}
    assert sorted(contract.FILE_TYPES) == sorted(
        t.value for t in ExtensionTypes if t not in internal and t.value not in converted | typeless | not_indexed)


@pytest.mark.parametrize("ending", contract.FILE_TYPES)
def test_the_indexer_takes_every_accepted_type(ending: str) -> None:
    decision = gate_decision(
        mime=by_extension(ending).canonical_mime, extension=ending, record_name=f"a.{ending}", is_code_file=False, code_file_extension=None,
    )
    assert decision.supported, decision


def test_the_accepted_types_are_these() -> None:
    """Written out: a change of the file type registry must not change what a source may send without being seen here."""
    assert sorted(contract.FILE_TYPES) == sorted((
        "pdf docx xlsx csv tsv txt md markdown mdx html htm png jpg jpeg webp svg gif bmp tiff tif epub json yaml yml "
        "msg eml xlsm docm dotx potx pptm log cfg py js jsx mjs cjs ts tsx java c h cpp cc cxx hpp hxx cs go rs rb php swift kt kts "
        "dart scala groovy lua sh bash"
    ).split())
    assert contract.TEXT_ENDINGS == {"text/plain": "txt", "text/markdown": "md", "text/html": "html"}


def test_the_guide_names_only_file_types_that_are_accepted() -> None:
    guide = (Path(contract.__file__).parent / "README.md").read_text(encoding="utf-8")
    [accepted] = [line for line in guide.splitlines() if line.startswith("Accepted: ")]
    [refused] = [line for line in guide.splitlines() if line.startswith("Every other type is refused")]
    named, not_taken = (set(re.findall(r"`\.([a-z0-9]+)`", line)) for line in (accepted, refused))
    assert {"docx", "xlsx", "eml", "png"} <= named
    optional = {"eml"}  # an installation may not take it, and the guide says where its own list is
    assert "The exact list of an installation is `x-ingest-file-types`" in accepted
    assert named - set(contract.FILE_TYPES) - optional == {"pptx"}  # "not .pptx"
    in_words = {"pdf", "markdown", "mdx", "htm", "jpeg", "tif", "yml"}  # "PDF", and other spellings of a named one
    program_files = set(
        "cfg py js jsx mjs cjs ts tsx java c h cpp cc cxx hpp hxx cs go rs rb php swift kt kts dart scala groovy lua sh bash".split())
    assert set(contract.FILE_TYPES) - named <= in_words | program_files, "a type the guide does not name"
    assert not_taken == {"doc", "xls", "ppt", "pptx"}
    assert not not_taken & set(contract.FILE_TYPES)


@pytest.mark.parametrize(
    "content",
    [
        {"text": "é" * (512 * 1024 + 1)},
        {"blocks": {"blocks": [{"index": 0, "type": "text", "data": "x" * (1024 * 1024)}]}},
    ],
    ids=["text", "blocks"],
)
def test_content_over_the_limit_has_its_own_entry_code(content: dict) -> None:
    with pytest.raises(ValidationError) as refused:
        contract.ItemEntry.model_validate({**ITEM, "content": content})
    error = refused.value.errors()[0]
    assert (error["type"], error["loc"]) == ("text_too_large", ("content",))
    assert error["type"] in contract.ENTRY_CODES
    assert "send it as a file" in error["msg"]


@pytest.mark.parametrize("component", sorted(SHAPES))
def test_contract_equals_openapi_shapes(component: str) -> None:
    model: type[BaseModel] = SHAPES[component]
    generated = model.model_json_schema()
    definitions = generated.get("$defs", {})
    nulls = component != "IngestBlocks"  # the spec asks clients to leave a block field out rather than send null
    published = _shape(_schemas()[component], _schemas(), nulls=nulls)
    ours = _shape(generated, definitions, nulls=nulls)
    # Written differently on purpose; the accept/refuse cases below hold them together.
    for side in (published, ours):
        side.get("properties", {}).pop("content", None)
        side.get("properties", {}).pop("attributes", None)
    if component in ENTRIES:  # an envelope's entries are checked by the entry model
        for side in (published, ours):
            for prop in side["properties"].values():
                prop.pop("items", None)
    assert ours == published


@pytest.mark.parametrize(
    ("name", "pattern"),
    [
        ("IngestId", contract.ID_PATTERN),
        ("IngestText", contract.TEXT_PATTERN),
        ("IngestUrl", contract.URL_PATTERN),
        ("IngestEmail", contract.EMAIL_PATTERN),
        ("IngestKind", contract.KIND_PATTERN),
        ("IngestTime", contract.TIME_PATTERN),
    ],
)
def test_contract_equals_openapi_patterns(name: str, pattern: str) -> None:
    # the file leaves surrogates out: a JavaScript validator without the u flag would refuse every emoji
    assert _schemas()[name]["pattern"] == pattern.replace(r"\ud800-\udfff", "")


@pytest.mark.parametrize(("where", "component", "value"), _request_examples(), ids=lambda v: v if isinstance(v, str) else "")
def test_every_request_example_is_accepted(where: str, component: str, value: object) -> None:
    assert _spec_accepts(component, value), where
    assert _model_accepts(component, value), where


ITEM = {"id": "a", "version": 1, "title": "t"}
ACCESS = {"version": 1, "inheritFrom": "none", "grants": []}


def _items(**change: object) -> tuple[str, object]:
    return "IngestItemsRequest", {"items": [{**ITEM, **change}]}


def _access(**change: object) -> tuple[str, object]:
    return _items(access={**ACCESS, **change})


ACCEPTED = [
    _items(parent=None, container=None, url=None),
    _items(id="https://acme.com/a b/é?x=1"),
    _items(version=2**53 - 1),
    _access(combine="all", inheritFrom="container"),
    _access(grants=[{"type": "user", "email": "a@b.c", "role": "reader"}, {"type": "group", "id": "g"}, {"type": "org"}]),
    _items(content={"none": "no_text"}),
    _items(content={"text": "line\nline\t‮", "mimeType": "text/markdown"}),
    _items(content={"blocks": {"blocks": [{"index": 0, "type": "text", "data": "x"}]}}),
    _items(attributes={"schemaVersion": 1, "values": {"a": None, "b": [ "x" ], "c": 1.5, "d": True}}),
    _items(people=[{"role": "owner", "name": "Dana"}], links=[{"type": "blocks", "id": "b"}]),
    ("IngestSettingsRequest", {"itemsPerSource": None}),
    ("IngestStatusRequest", {"groups": ["g"]}),
    _items(createdAt=None, updatedAt=None, type=None),
    _items(people=[], links=[], fields={}, attributes={"schemaVersion": 1, "values": {}}),
    _items(title="Launch plan \U0001f680", id="\U0001f680-1"),
    _items(people=[{"role": "editor", "name": "D"}, {"role": "involved", "name": "D"}]),
    _access(inheritFrom="container", combine="any"),
    _items(content={"text": "see storage://x in the docs ![a](https://acme.com/a.png)", "mimeType": "text/markdown"}),
    _items(content={"text": "![a](storage://" + "a" * 24 + ")"}),
    _items(content={"blocks": {"blocks": [{"index": 0, "type": "image",
                                           "data": {"uri": "data:image/png;base64,iVBORw0KGgoAAAANSUhEUg=="}}]}}),
]
REFUSED = [
    *(_items(**{name: "x"}) for name in contract.RESERVED_FIELDS),
    # A delete belongs to no full sync, and only the push of entries names one.
    ("IngestDeleteRequest", {"deletes": [], "session": "s"}),
    ("IngestItemsRequest", {"items": [], "session": ""}),
    _items(id=" a"), _items(id="a\n"), _items(id="a‮"), _items(id="x" * 1201),
    _items(version=-1), _items(version=2**53), _items(version="1"), _items(version=1.5),
    _items(title=""), _items(title="a\u0000"), _items(kind="A"), _items(kind=None),
    _items(url="ftp://a/b"), _items(url="https://u:p@acme.com/"),
    _items(createdAt="2026-01-01T00:00:00"),
    _items(access=None),
    _access(inheritFrom="source"), _access(grants=[{"type": "team", "id": "x"}]),
    _access(grants=[{"type": "user", "email": "n/a"}]),
    _access(grants=[{"type": "user", "email": "a@b.c", "role": "writer"}]),
    _access(deny=[]), ("IngestItemsRequest", {"items": [{**ITEM, "access": {"version": 1, "grants": []}}]}),
    _access(grants=[{"type": "org"}] * 1001),
    _items(content={}), _items(content={"text": "a", "contentRef": "b"}), _items(content={"none": {"reason": "no_text"}}),
    _items(content={"text": "a\u0000"}), _items(content={"contentRef": "r", "mimeType": "text/plain"}),
    *(_items(people=[{"role": role, "name": "D"}]) for role in ("modifier", "sender", "participant")),
    _items(content={"blocks": {"blocks": [{"index": 0, "type": "image", "data": {"uri": "storage://" + "a" * 24}}]}}),
    _items(content={"blocks": {"blocks": [{"index": 0, "type": "image", "data": {"uri": "http://169.254.169.254/x"}}]}}),
    _items(content={"blocks": {"blocks": [{"index": 0, "type": "image", "data": {"uri": "file:///etc/passwd"}}]}}),
    _items(content={"blocks": {"blocks": [{"index": 0, "type": "text", "data": "x", "weburl": "https://u:p@acme.com/"}]}}),
    _items(people=None), _items(links=None), _items(fields=None), _items(attributes=None),
    _items(people=[{"role": "owner", "name": "D"}] * 101),
    ("IngestItemsRequest", {"items": [ITEM] * 101}),
    ("IngestItemsRequest", {}),
    ("IngestContainersRequest", {"containers": [{"id": "c", "version": 1, "name": "n", "access": {**ACCESS, "inheritFrom": "container"}}]}),
    ("IngestUploadsRequest", {"uploads": [{"entity": "group", "id": "g", "fileName": "f", "size": 1, "sha256": "0" * 64}]}),
    ("IngestUploadsRequest", {"uploads": [{"entity": "item", "id": "i", "fileName": "a/b", "size": 1, "sha256": "0" * 64}]}),
    ("IngestSettingsRequest", {}),
    ("IngestSettingsRequest", {"itemsPerSource": 0}),
    ("IngestExplainRequest", {"email": "a@b.c", "entity": "container", "id": "c"}),
]
#: Refused by the model for a reason a JSON Schema of OpenAPI 3.0 cannot say.
ONLY_THE_MODEL_REFUSES = [
    _items(id="é" * 1201),
    _items(createdAt="2026-02-30T00:00:00Z"),
    _access(combine="all"),
    _access(inheritFrom="container"),
    _access(inheritFrom="parent"),
    _items(people=[{"role": "owner"}]),
    _items(links=[{"type": "blocks"}]),
    _items(links=[{"type": "blocks", "id": "b", "url": "https://a.com/"}]),
    _items(title="a\ud800"),
    _items(parent="a"),
    _items(container=None, access={**ACCESS, "inheritFrom": "container", "combine": "any"}),
    _items(attributes={"schemaVersion": 1, "values": {"a": "\u65e5" * 400}}),
    _items(attributes={"schemaVersion": 1, "values": {"a": ["\u65e5" * 400]}}),
    _items(content={"blocks": {"blocks": [{"index": 0, "type": "image", "data": {"uri": "data:image/png;base64,QUFB"}}]}}),
    _items(content={"blocks": {"block_groups": [{"index": 0, "type": "text_section", "requires_processing": True,
                                                 "format": "markdown", "data": "![a](https://acme.com/a.png)"}]}}),
    _items(content={"blocks": {"block_groups": [{"index": 0, "type": "text_section", "requires_processing": True,
                                                 "format": "html", "data": '<img src="storage://' + "a" * 24 + '">'}]}}),
    _items(content={"text": "![a](storage://" + "a" * 24 + ")", "mimeType": "text/markdown"}),
    _items(content={"text": '<img src=" STORAGE://' + "a" * 24 + '">', "mimeType": "text/html"}),
    _items(content={"text": '<img src="storage&#58;//' + "a" * 24 + '">', "mimeType": "text/html"}),
    *(("IngestAccessChangesRequest", {"changes": [{"entity": "item", "id": "a", "baseVersion": 2, "version": v,
                                                   "add": [{"type": "user", "email": "a@b.c"}]}]}) for v in (1, 2)),
    ("IngestAccessChangesRequest", {"changes": [{"entity": "item", "id": "a", "baseVersion": 1, "version": 2,
                                                 "add": [{"type": "user", "email": "A@b.c"}],
                                                 "remove": [{"type": "user", "email": "a@B.c"}]}]}),
    ("IngestContainersRequest", {"containers": [{"id": "c", "version": 1, "name": "n", "parent": "c"}]}),
    _items(content={"text": "é" * (512 * 1024 + 1)}),
    _items(attributes={"schemaVersion": 1, "values": {str(n): "x" * 1024 for n in range(65)}}),
    _items(fields={name: ["x" * 1024] * 64 for name in ("labels", "components")}),
    ("IngestStatusRequest", {}),
    ("IngestAccessChangesRequest", {"changes": [{"entity": "item", "id": "a", "version": 2, "baseVersion": 1}]}),
    ("IngestAccessChangesRequest", {"changes": [{"entity": "group", "id": "g", "version": 2, "baseVersion": 1, "add": [{"type": "org"}]}]}),
]


@pytest.mark.parametrize(("component", "value"), ACCEPTED)
def test_spec_and_model_accept(component: str, value: object) -> None:
    assert _spec_accepts(component, value)
    assert _model_accepts(component, value)


@pytest.mark.parametrize(("component", "value"), REFUSED)
def test_spec_and_model_refuse(component: str, value: object) -> None:
    assert not _spec_accepts(component, value)
    assert not _model_accepts(component, value)


@pytest.mark.parametrize(("component", "value"), ONLY_THE_MODEL_REFUSES)
def test_model_refuses_what_the_spec_only_describes(component: str, value: object) -> None:
    assert not _model_accepts(component, value)


def test_a_reserved_field_is_refused_by_name() -> None:
    for name in contract.RESERVED_FIELDS:
        with pytest.raises(ValidationError) as refused:
            contract.ItemEntry.model_validate({**ITEM, name: "x"})
        assert refused.value.errors()[0]["loc"] == (name,)


def test_one_bad_entry_does_not_refuse_the_envelope() -> None:
    envelope = contract.ItemsRequest.model_validate({"items": [ITEM, {"id": 3}, "x"]})
    assert len(envelope.items) == 3
    assert set(contract.BATCHES) == {"/groups", "/containers", "/items", "/items/access", "/access/changes", "/delete", "/uploads"}


@pytest.mark.parametrize("mime", [None, "text/plain", "text/markdown"])
def test_a_text_indexed_as_markdown_with_too_many_img_tags_is_refused(mime: str | None) -> None:
    """A plain text is stored as a .txt, which indexing reads as Markdown. At the limit it is taken; one more, in any
    case of letters, is refused the same way every time."""
    most = contract.LIMITS["imgTagsPerText"]
    typed = {} if mime is None else {"mimeType": mime}
    contract.ItemEntry.model_validate({**ITEM, "content": {"text": "<img src=x> " * most, **typed}})
    over = {**ITEM, "content": {"text": "<img src=x> " * most + "<IMG src=x>", **typed}}
    for _ in range(2):
        with pytest.raises(ValidationError) as refused:
            contract.ItemEntry.model_validate(over)
        error = refused.value.errors()[0]
        assert (error["type"], error["ctx"]["field"]) == ("invalid_entry", "text")
        assert error["msg"] == f"more than {most} <img tags"


def test_a_text_indexed_as_html_has_no_img_tag_limit() -> None:
    text = "<img src=x> " * (contract.LIMITS["imgTagsPerText"] + 1)
    contract.ItemEntry.model_validate({**ITEM, "content": {"text": text, "mimeType": "text/html"}})


@pytest.mark.parametrize(("mime", "image"), [
    ("text/markdown", "![a](https://a.test/x.png) "),
    ("text/html", '<img src="https://a.test/x.png"> '),
], ids=["markdown", "html"])
def test_a_text_that_names_storage_holds_at_most_1000_images(mime: str, image: str) -> None:
    def item(images: int) -> dict:
        return {**ITEM, "content": {"text": "storage:// " + image * images, "mimeType": mime}}

    contract.ItemEntry.model_validate(item(1000))
    with pytest.raises(ValidationError) as refused:
        contract.ItemEntry.model_validate(item(1001))
    error = refused.value.errors()[0]
    assert (error["ctx"]["field"], error["msg"]) == ("text", "more than 1000 images")


def test_100_000_img_tags_are_refused_before_the_text_is_parsed() -> None:
    """A tag without a src is no image, so the limit of tags refuses them; parsing them takes seconds."""
    text = "storage://" + "<img/x> " * 100_000
    entry = {**ITEM, "content": {"text": text, "mimeType": "text/markdown"}}
    most = contract.LIMITS["imgTagsPerText"]
    with thread_cpu() as cpu, pytest.raises(ValidationError, match=f"more than {most} <img tags"):
        contract.ItemEntry.model_validate(entry)
    assert cpu.seconds < 2


@pytest.mark.parametrize(
    ("mime", "text"),
    [
        ("text/html", "<p>hello world</p>" * 55_000 + "<img src=q>"),
        ("text/markdown", "hello world\n\n" * 75_000 + "![a](q)"),
    ],
    ids=["html", "markdown"],
)
def test_a_page_with_a_picture_costs_no_image_parse(mime: str, text: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """Seven such entries fit in one request. Parsing each took more than a second of CPU."""

    def parse(*_: object) -> list[str]:
        raise AssertionError("a text that names no storage:// address was parsed")

    monkeypatch.setattr(contract, "group_image_sources", parse)
    assert 900_000 < len(text) <= contract.LIMITS["inlineBytes"]
    entry = {**ITEM, "content": {"text": text, "mimeType": mime}}
    with thread_cpu() as cpu:
        for _ in range(7):
            contract.ItemEntry.model_validate(entry)
    assert cpu.seconds < 3


def _field(**more: object) -> dict:
    return {"name": "region", "type": "STRING", "displayLabel": "Region", **more}


@pytest.mark.parametrize("prop", [
    _field(description="Where the account is.", aliases=["area"], filterable=True, facetable=True),
    _field(type="ENUM_LIST", enumValues=[{"value": "eu", "label": "Europe"}, {"value": "us"}], facetable=True),
    _field(type="DATE"), _field(type="DURATION"), _field(type="INT", unit="EUR"),
    _field(retrievable=False, filterable=True),
])
def test_an_attribute_definition_is_accepted(prop: dict) -> None:
    contract.SchemaRequest.model_validate({"properties": [prop]})
    assert _spec_accepts("IngestSchemaRequest", {"properties": [prop]})


@pytest.mark.parametrize(("properties", "field"), [
    ([_field(name="status")], "name"),
    ([_field(name="Kind".lower())], "name"),
    ([_field(name="dueat")], "name"),
    ([_field(), _field(name="regioN")], "properties.1.name"),
    ([_field(type="INT", facetable=True)], "facetable"),
    ([_field(facetable=True, retrievable=False)], "facetable"),
    ([_field(facetable=True, filterable=False)], "filterable"),
    ([_field(unit="EUR")], "unit"),
    ([_field(type="DURATION", unit="ms")], "unit"),
    ([_field(type="ENUM")], "enumValues"),
    ([_field(enumValues=[{"value": "a"}])], "enumValues"),
    ([_field(type="ENUM", enumValues=[{"value": "a"}, {"value": "a", "label": "A"}])], "enumValues"),
])
def test_an_attribute_definition_is_refused_with_the_field_named(properties: list, field: str) -> None:
    with pytest.raises(ValidationError) as refused:
        contract.SchemaRequest.model_validate({"properties": properties})
    assert refused.value.errors()[0]["ctx"]["field"] == field


def test_searchable_is_not_supported_yet() -> None:
    with pytest.raises(ValidationError) as refused:
        contract.SchemaRequest.model_validate({"properties": [_field(searchable=True)]})
    assert refused.value.errors()[0]["type"] == "not_supported_yet"


@pytest.mark.parametrize("prop", [
    _field(type="ENUM", enumValues=["open", "closed"]),  # the earlier form of a list of values
    _field(description="one\ntwo"), _field(description="x" * 513), _field(aliases=["a"] * 11),
    _field(displayLabel="a\u202eb"),
])
def test_an_attribute_definition_no_schema_accepts(prop: dict) -> None:
    with pytest.raises(ValidationError):
        contract.SchemaRequest.model_validate({"properties": [prop]})
    assert not _spec_accepts("IngestSchemaRequest", {"properties": [prop]})


def _named(name: str, **more: object) -> dict:
    return {"name": name, "type": "STRING", "displayLabel": name, **more}


@pytest.mark.parametrize("name", ["title", "orgId", "connectorId", "metadata"])
def test_no_name_is_reserved_for_the_search_index(name: str) -> None:
    contract.SchemaRequest.model_validate({"properties": [_named(name)]})


@pytest.mark.parametrize("field", ["displayLabel", "description", "aliases", "unit", "value", "label"])
@pytest.mark.parametrize("text", [
    "a\nb", "a\x00b", "a\u2028b", "a\u202eb", "a\u200bb", "a\U000e0041b", "a\U000e0100b", "a\u3164b", " ",
])
def test_a_text_of_a_schema_is_one_line_of_visible_characters(field: str, text: str) -> None:
    prop = _named("x", type="INT") if field == "unit" else _named("x")
    if field in ("value", "label"):
        prop = _named("x", type="ENUM", enumValues=[{"value": "a", field: text}])
    else:
        prop[field] = [text] if field == "aliases" else text
    with pytest.raises(ValidationError):
        contract.SchemaRequest.model_validate({"properties": [prop]})


def test_visible_text_in_any_language_is_taken() -> None:
    contract.SchemaRequest.model_validate({"properties": [_named(
        "x", displayLabel="R\u00e9gion \u5730\u57df", aliases=["\u0645\u0646\u0637\u0642\u0629"],
    )]})


@pytest.mark.parametrize(("properties", "field"), [
    ([_named("a", displayLabel="Region"), _named("b", displayLabel="REGION")], "properties.1.displayLabel"),
    ([_named("a"), _named("b", aliases=["A"])], "properties.1.aliases"),
    ([_named("a", aliases=["zone"]), _named("b", displayLabel="Zone")], "properties.1.displayLabel"),
    ([_named("a", displayLabel="b"), _named("b")], "properties.0.displayLabel"),
    ([_named("a", displayLabel="Status")], "properties.0.displayLabel"),
    ([_named("start", displayLabel="Start")], "properties.0.displayLabel"),
    ([_named("a", aliases=["item TYPE"])], "properties.0.aliases"),
])
def test_a_label_or_alias_cannot_read_as_another_attribute(properties: list, field: str) -> None:
    with pytest.raises(ValidationError) as refused:
        contract.SchemaRequest.model_validate({"properties": properties})
    assert refused.value.errors()[0]["ctx"]["field"] == field


def test_an_attribute_may_repeat_its_own_name_as_label_and_alias() -> None:
    contract.SchemaRequest.model_validate({"properties": [_named("region", displayLabel="Region", aliases=["REGION"])]})


def test_one_schema_is_at_most_64_kb() -> None:
    options = [{"value": f"{i:03}" + "v" * 300} for i in range(256)]
    with pytest.raises(ValidationError) as refused:
        contract.SchemaRequest.model_validate({"properties": [_named("x", type="ENUM", enumValues=options)]})
    assert refused.value.errors()[0]["ctx"]["field"] == "properties"


@pytest.mark.parametrize("label", [
    "\u0915\u094d\u200d\u0937",  # Hindi, a half form kept
    "\u0645\u06cc\u200c\u0634\u0648\u062f",  # Persian, two parts of one word
])
def test_a_joiner_inside_a_word_of_a_script_that_uses_it_is_taken(label: str) -> None:
    contract.SchemaRequest.model_validate({"properties": [_named(
        "x", type="ENUM", displayLabel=label, description=label, aliases=[label + "2"],
        enumValues=[{"value": "a", "label": label}],
    )]})


@pytest.mark.parametrize("text", [
    "a\u200db", "a\u200cb", "\u200c\u0645\u06cc", "\u0645\u06cc\u200c", "\u0645\u200c\u200c\u06cc",
    "\u0645\u200ca", "\u060c\u200c\u0645",
])
def test_a_joiner_anywhere_else_is_refused(text: str) -> None:
    with pytest.raises(ValidationError):
        contract.SchemaRequest.model_validate({"properties": [_named("x", displayLabel=text)]})


def test_a_joiner_is_no_part_of_an_option_s_value() -> None:
    with pytest.raises(ValidationError):
        contract.SchemaRequest.model_validate({"properties": [
            _named("x", type="ENUM", enumValues=[{"value": "\u0645\u06cc\u200c\u0634"}]),
        ]})


def test_labels_that_differ_only_in_a_joiner_are_one_label() -> None:
    with pytest.raises(ValidationError) as refused:
        contract.SchemaRequest.model_validate({"properties": [
            _named("a", displayLabel="\u0645\u06cc\u200c\u0634"), _named("b", displayLabel="\u0645\u06cc\u0634"),
        ]})
    assert refused.value.errors()[0]["ctx"]["field"] == "properties.1.displayLabel"
