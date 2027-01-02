"""Request models, limits and codes of the custom source push API.

``pipeshub-openapi.yaml`` is the published contract; the tests of this module and of
``modules/custom_source/limits.ts`` hold all three together. Reading a body (JSON
rules, one refusal per entry) and every check that needs stored state are not here.

A batch envelope leaves its entries unchecked, so one bad entry can be refused on
its own with the model that ``BATCHES`` names for it.
"""

import html
import json
import re
import unicodedata
from datetime import datetime, timezone
from typing import Annotated, Any, Literal, Self

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictInt,
    model_validator,
)
from pydantic_core import PydanticCustomError

from app.config import file_types
from app.config.file_types import Route, labels_route
from app.connectors.sources.localKB.push.contract import (
    MAX_BLOCKS,  # noqa: F401 - counted by ``entries``
    MAX_GROUPS,  # noqa: F401
    Blocks,
    PushRefusal,
    Value,
)
from app.connectors.sources.localKB.push.images import (
    MAX_IMAGES_PER_RECORD,
    STORAGE_SCHEME,
    check_blocks_images,
    group_image_sources,
)
from app.models.record_metadata import (
    MAX_PROPERTIES,
    MAX_STRING_BYTES,
    PROPERTY_NAME_PATTERN,
)
from app.modules.parsers.markdown.image_references import TooManyImages

MAX_SAFE_INTEGER = 2**53 - 1

#: The values of one attribute, as ``Value`` takes them.
MAX_VALUES_PER_ATTRIBUTE = 64

LIMITS: dict[str, int] = {
    "requestBytes": 8 * 1024 * 1024,
    "urgentRequestBytes": 1024 * 1024,
    "itemsPerRequest": 100,
    "grantsPerRequest": 10_000,
    "inlineBytes": 1024 * 1024,
    "imgTagsPerText": 5_000,
    "itemGrants": 1_000,
    "inlineList": 1_000,
    "changeEntries": 1_000,
    "attributeBytes": 64 * 1024,
    "factsBytes": 64 * 1024,
    "peoplePerItem": 100,
    "linksPerItem": 100,
    "requestsInFlight": 4,
    "requestsInFlightPerOrg": 8,
    "requestsInFlightPerProcess": 16,
    "uploadRequestsInFlight": 4,
    "readingPlacesPerProcess": 32,
    "readingPlacesPerOrg": 4,
    "bodySeconds": 30,
    "urgentBodySeconds": 5,
    "serverSeconds": 38,
    "gatewaySeconds": 45,
    "clientSeconds": 60,
    "unfinishedUploads": 10_000,
    "unfinishedUploadBytesPerOrg": 50 * 1024**3,
    "uploadLinkSeconds": 900,
    "uploadSeconds": 24 * 3600,
    "uploadMaxSeconds": 72 * 3600,
    "idChars": 1_200,
    "idBytes": 2_400,
    "titleChars": 1_024,
    "urlChars": 2_048,
    "fileNameChars": 255,
    "containerLevels": 20,
    "jsonLevels": 32,
    "jsonContainers": 200_000,
    "namesPerObject": MAX_PROPERTIES,
    "versionAheadMs": 5 * 60 * 1000,
    "pageSize": 100,
}

#: Code of a whole request that failed: (HTTP status, may be sent again).
REQUEST_CODES: dict[str, tuple[int, bool]] = {
    "invalid_request": (400, False),
    "not_authenticated": (401, False),
    "wrong_credential": (403, False),
    "not_found": (404, False),
    "not_offered": (404, False),
    "body_timeout": (408, True),
    "source_paused": (409, False),
    "source_deleting": (409, False),
    "session_open": (409, True),
    "session_closed": (409, False),
    "hold_changed": (409, False),
    "not_supported_yet": (409, False),
    "settings_changed": (412, False),
    "body_too_large": (413, False),
    "unsupported_media_type": (415, False),
    "if_match_required": (428, False),
    "too_many_requests": (429, True),
    "server_busy": (503, True),
}

#: Code of one entry: may be sent again, unchanged. ``True`` means that waiting is enough.
ENTRY_CODES: dict[str, bool] = {
    **dict.fromkeys(
        (
            "invalid_entry", "duplicate_id", "version_out_of_range", "item_deleted",
            "stale_version", "stale_access_version", "version_conflict", "access_conflict",
            "base_version_mismatch", "kind_conflict", "has_children", "too_many_grants",
            "too_many_items", "groups_not_supported", "group_id_retired", "source_paused", "org_grants_not_supported",
            "access_required", "restore_incomplete", "nothing_to_remove", "attribute_invalid",
            "content_ref_invalid", "content_missing", "upload_not_found", "size_mismatch",
            "type_not_allowed", "file_too_large", "not_uploaded", "not_supported_yet", "text_too_large",
            "container_not_found", "parent_in_other_container", "parent_cycle", "too_deep",
        ),
        False,
    ),
    **dict.fromkeys(("not_processed", "access_applying", "entity_deleting", "too_many_uploads"), True),
}

WARNING_CODES: tuple[str, ...] = ("parent_not_defined", "group_not_defined", "email_pending", "not_in_sync")

#: Every code ``/problems`` answers.
PROBLEM_CODES: tuple[str, ...] = (
    "indexing_failed", "unresolved", "resend_needed", "not_removed", "not_in_sync", "parent_in_other_container",
)

#: File name endings ``/uploads`` takes: types that can be indexed and have a type of their own to be stored as.
#: Not those LibreOffice converts to index or to preview (doc, ppt, pptx, xls, rtf, odt), nor PipesHub's own tables.
FILE_TYPES: tuple[str, ...] = tuple(
    ending
    for kind in file_types.FILE_TYPES
    if kind.ext_indexable and kind.canonical_mime
    if not kind.libreoffice_from and kind.key != "pptx" and kind.route not in (Route.SQL_TABLE, Route.SQL_VIEW)
    for ending in kind.extensions
)

#: Names a later version may use. Until then ``extra="forbid"`` refuses each one by name.
RESERVED_FIELDS: tuple[str, ...] = (
    "count", "deleteHold", "deny", "grantsRef", "holdId", "membersRef", "orgGrants",
)

# The same expressions as in the OpenAPI file. A surrogate is refused here too.
ID_PATTERN = r"^(?!\s)(?![\s\S]*\s$)[^\u0000-\u001f\u007f-\u009f\u202a-\u202e\u2066-\u2069\ufeff\ud800-\udfff]+$"
TEXT_PATTERN = r"^[^\u0000-\u001f\u007f-\u009f\u202a-\u202e\u2066-\u2069\ud800-\udfff]+$"
URL_PATTERN = (
    r"^https?://[^/\s@\\\u0000-\u001f\u007f-\u009f\u202a-\u202e\u2066-\u2069\ud800-\udfff]+"
    r"(/[^\s\\\u0000-\u001f\u007f-\u009f\u202a-\u202e\u2066-\u2069\ud800-\udfff]*)?$"
)
FILE_NAME_PATTERN = r"^[^\u0000-\u001f\u007f-\u009f\u202a-\u202e\u2066-\u2069\ud800-\udfff/\\]+$"
BODY_TEXT_PATTERN = r"^[^\u0000\ud800-\udfff]*$"
EMAIL_PATTERN = r"^[^\s@\u0000-\u001f\u007f-\u009f\u202a-\u202e\u2066-\u2069\ufeff\ud800-\udfff]+@[^\s@\u0000-\u001f\u007f-\u009f\u202a-\u202e\u2066-\u2069\ufeff\ud800-\udfff]+$"
KIND_PATTERN = r"^[a-z0-9_-]{1,64}$"
SHA256_PATTERN = r"^[0-9a-f]{64}$"
TIME_PATTERN = r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d{1,9})?(Z|[+-]\d{2}:\d{2})$"


def _matching(pattern: str, min_length: int = 0, max_length: int | None = None) -> object:
    compiled = re.compile(pattern)

    def check(value: str) -> str:
        if not compiled.fullmatch(value):
            raise ValueError(f"does not match {pattern}")
        return value

    return Annotated[str, Field(min_length=min_length, max_length=max_length), AfterValidator(check)]


def _real_time(value: str) -> str:
    try:
        # Whoever stores it converts it to UTC, which overflows at both ends of the calendar.
        datetime.fromisoformat(value).astimezone(timezone.utc)
    except (ValueError, OverflowError):
        raise ValueError("is not a real date and time") from None
    return value


def _id_bytes(value: str) -> str:
    if len(value.encode()) > LIMITS["idBytes"]:
        raise ValueError(f"is longer than {LIMITS['idBytes']} bytes")
    return value


Id = Annotated[_matching(ID_PATTERN, 1, LIMITS["idChars"]), AfterValidator(_id_bytes)]
Text = _matching(TEXT_PATTERN, 1, LIMITS["titleChars"])
Url = _matching(URL_PATTERN, max_length=LIMITS["urlChars"])
Email = _matching(EMAIL_PATTERN, max_length=254)
Kind = _matching(KIND_PATTERN)
Time = Annotated[_matching(TIME_PATTERN, max_length=40), AfterValidator(_real_time)]
#: ``versionAheadMs`` is checked against the clock by the decoder.
Version = Annotated[StrictInt, Field(ge=0, le=MAX_SAFE_INTEGER)]
Number = Annotated[float, Field(allow_inf_nan=False)]


def _json_bytes(value: object) -> int:
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8", "surrogatepass"))


def _too_large(what: str) -> PydanticCustomError:
    """The error type is the entry code, so the caller of the model can answer with it."""
    return PydanticCustomError(
        "text_too_large", "{what}: more than {limit} bytes; send it as a file through /uploads",
        {"field": what, "what": what, "limit": LIMITS["inlineBytes"]},
    )


def _about(field: str, message: str) -> PydanticCustomError:
    """A rule over several fields, naming the one to mend: the location of such an error is only the object."""
    return PydanticCustomError("invalid_entry", "{message}", {"field": field, "message": message})


class _Model(BaseModel):
    """A field with a default of ``None`` may be left out but not sent as ``null``: only ``X | None`` takes that."""

    model_config = ConfigDict(extra="forbid", strict=True)


# ---- access -----------------------------------------------------------------

class UserGrant(_Model):
    type: Literal["user"]
    email: Email
    role: Literal["reader"] = None


class GroupGrant(_Model):
    type: Literal["group"]
    id: Id
    role: Literal["reader"] = None


class OrgGrant(_Model):
    type: Literal["org"]
    role: Literal["reader"] = None


Grant = Annotated[UserGrant | GroupGrant | OrgGrant, Field(discriminator="type")]
Grants = Annotated[list[Grant], Field(max_length=LIMITS["inlineList"], fail_fast=True)]


class Access(_Model):
    version: Version
    inheritFrom: Literal["parent", "container", "none"]
    #: No default: left out, it would have to mean the wider one.
    combine: Literal["any", "all"] = None
    grants: Grants

    @model_validator(mode="after")
    def _something_to_combine(self) -> Self:
        if self.inheritFrom == "none":
            if self.combine == "all":
                raise _about("combine", "combine all needs inheritFrom parent or container")
        elif self.combine is None:
            raise _about("combine", "send combine, any or all, when inheritFrom is not none")
        return self


class ContainerAccess(Access):
    inheritFrom: Literal["parent", "none"]


# ---- what an item holds and is ----------------------------------------------

def _check_blocks(blocks: Blocks) -> Blocks:
    """``data:`` images only, checked as the push of a knowledge base does, and no web address with a password.

    A ``storage://`` reference names a stored document, which this source type must never read by id.
    """
    try:
        stored = check_blocks_images(blocks)
    except PushRefusal as refused:
        raise _about(refused.location.replace("[", ".").replace("]", ""), refused.message) from None
    if stored.order:
        raise _about("blocks", "storage:// images are not accepted; send the image as a data: URI")
    for name, nodes in (("blocks", blocks.blocks), ("block_groups", blocks.block_groups)):
        for i, node in enumerate(nodes or []):
            if node.weburl is not None and not re.fullmatch(URL_PATTERN, str(node.weburl)):
                raise _about(
                    f"blocks.{name}.{i}.weburl", "weburl must be an http or https address without a user name or password",
                )
    return blocks


#: The ending of the file an inline text is stored as, by its ``mimeType``; left out is plain text.
TEXT_ENDINGS: dict[str, str] = {
    kind.mimes[0]: kind.extensions[0]
    for kind in file_types.FILE_TYPES
    if kind.mimes and kind.route in (Route.TXT, Route.MD, Route.HTML)
}


def _read_as_markdown(mime: str | None) -> bool:
    """Whether indexing reads the stored file of an inline text as Markdown, by the indexer's own routing."""
    mime = mime or "text/plain"
    reader = labels_route(TEXT_ENDINGS[mime], mime)
    return reader is not None and reader.route in (Route.TXT, Route.MD, Route.MDX)


def _check_text_images(text: str, mime: str | None) -> None:
    """No ``storage://`` image in Markdown or HTML text. Other addresses are left to indexing."""
    # Parsing costs seconds of CPU for a page of 1 MB, so only a text that names the scheme is parsed. An HTML
    # attribute may spell it with character references, hence the unescape.
    if mime not in ("text/markdown", "text/html") or STORAGE_SCHEME not in html.unescape(text).lower():
        return
    try:
        sources = group_image_sources(text, "html" if mime == "text/html" else "markdown", MAX_IMAGES_PER_RECORD)
    except TooManyImages:
        raise _about("text", f"more than {MAX_IMAGES_PER_RECORD} images") from None
    if any(source.strip().lower().startswith(STORAGE_SCHEME) for source in sources):
        raise _about("text", "storage:// images are not accepted; send the image as a data: URI")


class Content(_Model):
    text: _matching(BODY_TEXT_PATTERN) = None
    mimeType: Literal[tuple(TEXT_ENDINGS)] = None
    blocks: Blocks = None
    contentRef: Annotated[str, Field(min_length=1, max_length=4096)] = None
    #: Why there is nothing to index.
    none: Kind = None

    @model_validator(mode="after")
    def _one_form(self) -> Self:
        forms = self.model_fields_set & {"text", "blocks", "contentRef", "none"}
        if len(forms) != 1:
            raise ValueError("send exactly one of text, blocks, contentRef and none")
        if "mimeType" in self.model_fields_set and "text" not in forms:
            raise ValueError("mimeType belongs to text")
        if self.text is not None and len(self.text.encode()) > LIMITS["inlineBytes"]:
            raise _too_large("text")
        if self.blocks is not None and len(self.blocks.model_dump_json(exclude_none=True).encode()) > LIMITS["inlineBytes"]:
            raise _too_large("blocks")
        if self.blocks is not None:
            _check_blocks(self.blocks)
        if self.text is not None:
            # Reading a text as Markdown costs seconds of CPU for 1 MB of such tags, here as in indexing: counted first.
            most = LIMITS["imgTagsPerText"]
            if _read_as_markdown(self.mimeType) and self.text.lower().count("<img") > most:
                raise _about("text", f"more than {most} <img tags")
            _check_text_images(self.text, self.mimeType)
        return self


class Person(_Model):
    role: Literal[
        "assignee", "reporter", "creator", "author", "owner", "editor", "reviewer", "recipient", "involved",
    ]
    email: Email = None
    name: Text = None

    @model_validator(mode="after")
    def _someone(self) -> Self:
        if self.email is None and self.name is None:
            raise ValueError("send email, name or both")
        return self


class Link(_Model):
    type: Literal[
        "related", "blocks", "blocked_by", "duplicates", "depends_on", "causes", "caused_by",
        "implements", "modifies", "foreign_key", "reply_to",
    ]
    id: Id = None
    url: Url = None
    label: Text = None

    @model_validator(mode="after")
    def _one_target(self) -> Self:
        if (self.id is None) == (self.url is None):
            raise ValueError("send exactly one of id and url")
        return self


Texts = Annotated[list[Text], Field(max_length=64, fail_fast=True)]


class Fields(_Model):
    status: Text = None
    state: Literal["not_started", "in_progress", "open", "done", "cancelled"] = None
    priority: Literal["lowest", "low", "medium", "high", "highest", "critical", "blocker"] = None
    itemType: Text = None
    labels: Texts = None
    components: Texts = None
    releases: Texts = None
    iterations: Texts = None
    milestone: Text = None
    organization: Text = None
    path: Text = None
    points: Number = None
    progress: Annotated[float, Field(ge=0, le=1)] = None
    health: Literal["on_track", "some_risk", "at_risk", "high_risk", "off_track"] = None
    amount: Number = None
    outcome: Literal["won", "lost", "open"] = None
    startAt: Time = None
    dueAt: Time = None
    resolvedAt: Time = None
    closeAt: Time = None


class Attributes(_Model):
    schemaVersion: Annotated[StrictInt, Field(ge=1)]
    values: Annotated[
        dict[Annotated[str, Field(max_length=64)], Value], Field(max_length=MAX_PROPERTIES)
    ]

    @model_validator(mode="after")
    def _size(self) -> Self:
        for name, value in self.values.items():
            texts = (t for t in (value if isinstance(value, list) else [value]) if isinstance(t, str))
            if any(len(t.encode("utf-8", "surrogatepass")) > MAX_STRING_BYTES for t in texts):
                raise _about(f"values.{name}", f"a text value is larger than {MAX_STRING_BYTES} bytes")
        if _json_bytes(self.values) > LIMITS["attributeBytes"]:
            raise _about("values", f"values are larger than {LIMITS['attributeBytes']} bytes")
        return self


# ---- entries ----------------------------------------------------------------

class GroupEntry(_Model):
    id: Id
    name: Text
    version: Version
    members: Annotated[list[Email], Field(max_length=LIMITS["inlineList"], fail_fast=True)]
    restoreOf: Version = None


class ContainerEntry(_Model):
    id: Id
    kind: Kind = None
    version: Version
    name: Text
    parent: Id | None = None
    url: Url | None = None
    access: ContainerAccess = None
    restoreOf: Version = None

    @model_validator(mode="after")
    def _place(self) -> Self:
        if self.parent == self.id:
            raise _about("parent", "parent is the container itself")
        if self.access is not None and self.access.inheritFrom == "parent" and "parent" in self.model_fields_set and self.parent is None:
            raise _about("access.inheritFrom", "inheritFrom parent needs a parent")
        return self


class ItemEntry(_Model):
    id: Id
    kind: Kind = None
    version: Version
    title: Text
    container: Id | None = None
    parent: Id | None = None
    url: Url | None = None
    createdAt: Time | None = None
    updatedAt: Time | None = None
    content: Content = None
    type: Literal[
        "page", "file", "message", "mail", "ticket", "comment", "meeting", "project", "release",
        "iteration", "pull_request", "code_file", "deal", "case", "product", "table", "other",
    ] | None = None
    people: Annotated[list[Person], Field(max_length=LIMITS["peoplePerItem"], fail_fast=True)] = None
    links: Annotated[list[Link], Field(max_length=LIMITS["linksPerItem"], fail_fast=True)] = None
    fields: Fields = None
    attributes: Attributes = None
    access: Access = None
    restoreOf: Version = None

    @model_validator(mode="after")
    def _place(self) -> Self:
        if self.parent == self.id:
            raise _about("parent", "parent is the item itself")
        if self.access is not None:
            for place in ("parent", "container"):
                if self.access.inheritFrom == place and place in self.model_fields_set and getattr(self, place) is None:
                    raise _about("access.inheritFrom", f"inheritFrom {place} needs a {place}")
        return self

    @model_validator(mode="after")
    def _facts_size(self) -> Self:
        facts = self.model_dump(include={"type", "people", "links", "fields"}, exclude_unset=True)
        if _json_bytes(facts) > LIMITS["factsBytes"]:
            raise _about("fields", f"type, people, links and fields are larger than {LIMITS['factsBytes']} bytes")
        return self


class ItemAccessEntry(_Model):
    id: Id
    access: Access


class AccessChangeEntry(_Model):
    entity: Literal["item", "container", "group"]
    id: Id
    version: Version
    baseVersion: Version
    add: Grants = None
    remove: Grants = None

    @model_validator(mode="after")
    def _some_change(self) -> Self:
        if self.version <= self.baseVersion:
            raise _about("version", "version must be higher than baseVersion")

        def who(grant: UserGrant | GroupGrant | OrgGrant) -> tuple[str, str]:
            # ASCII only, as addresses are compared
            name = grant.email.encode().lower().decode() if grant.type == "user" else getattr(grant, "id", "")
            return grant.type, name

        if {who(g) for g in self.add or []} & {who(g) for g in self.remove or []}:
            raise _about("remove", "the same reader is in add and in remove")
        changes = [*(self.add or []), *(self.remove or [])]
        if not 1 <= len(changes) <= LIMITS["changeEntries"]:
            raise _about("add", f"add and remove together hold 1 to {LIMITS['changeEntries']} entries")
        if self.entity == "group":
            for name, grants in (("add", self.add), ("remove", self.remove)):
                for i, grant in enumerate(grants or []):
                    if grant.type != "user":
                        raise _about(f"{name}.{i}", "a group holds people only")
        return self


class DeleteEntry(_Model):
    entity: Literal["item", "container", "group"]
    id: Id
    version: Version
    cascade: StrictBool = False


class UploadEntry(_Model):
    entity: Literal["item"]
    id: Id
    fileName: _matching(FILE_NAME_PATTERN, 1, LIMITS["fileNameChars"])
    size: Annotated[StrictInt, Field(ge=0, le=MAX_SAFE_INTEGER)]
    sha256: _matching(SHA256_PATTERN)


UploadId = Annotated[str, Field(min_length=1, max_length=256)]

# ---- batch requests ---------------------------------------------------------

Entries = Annotated[list[Any], Field(max_length=LIMITS["itemsPerRequest"], fail_fast=True)]


#: The full sync a push belongs to.
SessionId = Annotated[str, Field(min_length=1, max_length=64)]


class GroupsRequest(_Model):
    session: SessionId = None
    groups: Entries


class ContainersRequest(_Model):
    session: SessionId = None
    containers: Entries


class ItemsRequest(_Model):
    session: SessionId = None
    items: Entries


class ItemAccessRequest(_Model):
    items: Entries


class SessionRequest(_Model):
    syncId: _matching(TEXT_PATTERN, 1, 256)


_Count = Annotated[StrictInt, Field(ge=0, le=MAX_SAFE_INTEGER)]


class SessionCounts(_Model):
    groups: _Count
    containers: _Count
    items: _Count


class FullSyncDecisionRequest(_Model):
    decision: Literal["approve", "reject"]


class SessionCompleteRequest(_Model):
    counts: SessionCounts


class AccessChangesRequest(_Model):
    changes: Entries


class DeleteRequest(_Model):
    deletes: Entries


class UploadsRequest(_Model):
    uploads: Entries


class UploadIdsRequest(_Model):
    """``/uploads/complete`` and ``/uploads/abort``."""

    uploads: Annotated[list[UploadId], Field(max_length=LIMITS["itemsPerRequest"], fail_fast=True)]


Ids = Annotated[list[Id], Field(max_length=LIMITS["itemsPerRequest"], fail_fast=True)]


class StatusRequest(_Model):
    items: Ids = None
    containers: Ids = None
    groups: Ids = None

    @model_validator(mode="after")
    def _how_many(self) -> Self:
        asked = len(self.items or []) + len(self.containers or []) + len(self.groups or [])
        if not 1 <= asked <= LIMITS["itemsPerRequest"]:
            raise ValueError(f"ask for 1 to {LIMITS['itemsPerRequest']} ids")
        return self


#: Route under ``/ingest``: its envelope, the envelope's list and the model of one entry.
BATCHES: dict[str, tuple[type[_Model], str, type[_Model]]] = {
    "/groups": (GroupsRequest, "groups", GroupEntry),
    "/containers": (ContainersRequest, "containers", ContainerEntry),
    "/items": (ItemsRequest, "items", ItemEntry),
    "/items/access": (ItemAccessRequest, "items", ItemAccessEntry),
    "/access/changes": (AccessChangesRequest, "changes", AccessChangeEntry),
    "/delete": (DeleteRequest, "deletes", DeleteEntry),
    "/uploads": (UploadsRequest, "uploads", UploadEntry),
}


#: A value list makes sense only for these: few values, or one bucket an item.
FACETABLE_TYPES = frozenset({"ENUM", "ENUM_LIST", "BOOL", "STRING", "STRING_LIST"})
ENUM_TYPES = frozenset({"ENUM", "ENUM_LIST"})
#: The only attribute names a source may not declare: what ``fields`` and ``kind`` of an item are filtered as.
#: Compared without regard to case, like every name, label and alias.
_STANDARD_NAMES = frozenset(name.lower() for name in (*Fields.model_fields, "kind"))
#: The labels those are shown under; no attribute of a source's own may be labelled or also called so.
STANDARD_LABELS = (
    "Kind", "Status", "State", "Priority", "Item type", "Labels", "Components", "Releases", "Iterations",
    "Milestone", "Organization", "Path", "Points", "Progress", "Health", "Amount", "Outcome", "Start", "Due",
    "Resolved", "Close",
)
#: One schema, as JSON: its texts are read by people and by assistants.
SCHEMA_BYTES = 64 * 1024

# Characters that show as nothing and are none of the categories below: fillers, blanks and variation selectors.
_INVISIBLE = re.compile(
    "[\u034f\u115f\u1160\u17b4\u17b5\u180b-\u180f\u2800\u3164\ufe00-\ufe0f\uffa0\U000e0100-\U000e01ef]"
)


# Zero width non-joiner and joiner change how letters connect in Arabic and Indic writing, and nowhere else.
_JOINERS = "\u200c\u200d"
_JOINING_SCRIPTS = re.compile("[\u0600-\u06ff\u0750-\u077f\u08a0-\u08ff\u0900-\u0dff\ufb50-\ufdff\ufe70-\ufefc]")


def _joins(char: str) -> bool:
    return bool(_JOINING_SCRIPTS.match(char)) and unicodedata.category(char)[0] in "LM"


def _compared(text: str) -> str:
    """As two texts are told apart by a reader."""
    return text.translate(dict.fromkeys(map(ord, _JOINERS))).strip().casefold()


def _readable(text: str, *, joiners: bool = True) -> bool:
    """Whether a reader sees all of ``text``: not blank, one line, nothing hidden or reordering it. A joiner is
    taken only between two letters or marks of a script that uses it, where ``joiners`` allows one at all."""
    if joiners:
        text = "".join(
            char for i, char in enumerate(text)
            if not (char in _JOINERS and 0 < i < len(text) - 1 and _joins(text[i - 1]) and _joins(text[i + 1]))
        )
    return bool(text.strip()) and not _INVISIBLE.search(text) and not any(
        unicodedata.category(c) in ("Cc", "Cf", "Cn", "Co", "Cs", "Zl", "Zp") for c in text
    )


class EnumValue(_Model):
    #: What an item sends and a filter asks for.
    value: _matching(TEXT_PATTERN, 1, MAX_STRING_BYTES)
    #: The name of the value; left out, the value itself.
    label: _matching(TEXT_PATTERN, 1, 256) = None


class SchemaProperty(_Model):
    name: _matching(PROPERTY_NAME_PATTERN)
    type: Literal[
        "STRING", "STRING_LIST", "ENUM", "ENUM_LIST", "BOOL", "INT", "FLOAT", "DATE", "DATETIME", "DURATION",
    ]
    displayLabel: _matching(TEXT_PATTERN, 1, 256)
    description: _matching(TEXT_PATTERN, 1, 512) = None
    aliases: Annotated[list[_matching(TEXT_PATTERN, 1, 64)], Field(max_length=10, fail_fast=True)] = Field(default_factory=list)
    unit: _matching(TEXT_PATTERN, 1, 16) = None
    filterable: StrictBool = False
    facetable: StrictBool = False
    searchable: StrictBool = False
    retrievable: StrictBool = True
    enumValues: Annotated[list[EnumValue], Field(max_length=256, fail_fast=True)] = Field(default_factory=list)

    @model_validator(mode="after")
    def _consistent(self) -> Self:
        if self.name.lower() in _STANDARD_NAMES:
            raise _about("name", "is a standard field: send it in `fields` (`kind` on the item)")
        texts = {
            "displayLabel": [self.displayLabel], "description": [self.description], "aliases": self.aliases,
            "unit": [self.unit], "enumValues": [option.label for option in self.enumValues],
        }
        for field, values in texts.items():
            exact = [option.value for option in self.enumValues] if field == "enumValues" else []
            if not (all(text is None or _readable(text) for text in values)
                    and all(_readable(value, joiners=False) for value in exact)):
                raise _about(field, "is one line of visible text: no control, direction or invisible characters")
        if self.searchable:
            raise PydanticCustomError(
                "not_supported_yet", "{message}",
                {"field": "searchable", "message": "searching by words in attributes is not supported yet"},
            )
        if self.facetable and self.type not in FACETABLE_TYPES:
            raise _about("facetable", f"{self.type} cannot be facetable")
        if self.facetable and not self.retrievable:
            raise _about("facetable", "a list of values would show what `retrievable: false` hides")
        if self.facetable and "filterable" in self.model_fields_set and not self.filterable:
            raise _about("filterable", "a facetable attribute is filterable")
        if self.unit is not None and self.type not in ("INT", "FLOAT"):
            raise _about("unit", "only INT and FLOAT have a unit")
        if (self.type in ENUM_TYPES) != bool(self.enumValues):
            raise _about("enumValues", "ENUM and ENUM_LIST need them, no other type takes them")
        if len({option.value for option in self.enumValues}) != len(self.enumValues):
            raise _about("enumValues", "a value is repeated")
        return self


class SchemaRequest(_Model):
    properties: Annotated[list[SchemaProperty], Field(max_length=MAX_PROPERTIES, fail_fast=True)]

    @model_validator(mode="after")
    def _unique(self) -> Self:
        seen: set[str] = set()
        for index, prop in enumerate(self.properties):
            if prop.name.lower() in seen:
                raise _about(f"properties.{index}.name", "is declared twice (case does not tell names apart)")
            seen.add(prop.name.lower())
        # A label or an alias that reads as another attribute would let one pass for the other.
        # A standard label stays taken also when an attribute has it as its name.
        owners: dict[str, int] = {prop.name.casefold(): index for index, prop in enumerate(self.properties)}
        owners |= {label.casefold(): -1 for label in STANDARD_LABELS}
        for index, prop in enumerate(self.properties):
            for field, text in [("displayLabel", prop.displayLabel), *(("aliases", alias) for alias in prop.aliases)]:
                if owners.setdefault(_compared(text), index) != index:
                    raise _about(
                        f"properties.{index}.{field}",
                        "reads as another attribute or a standard field (name, label or alias, in any case)",
                    )
        if _json_bytes([prop.model_dump(exclude_none=True) for prop in self.properties]) > SCHEMA_BYTES:
            raise _about("properties", f"the schema is larger than {SCHEMA_BYTES} bytes")
        return self


# ---- admin requests ---------------------------------------------------------

class SettingsRequest(_Model):
    itemsPerSource: Annotated[StrictInt, Field(ge=1, le=MAX_SAFE_INTEGER)] | None


class RevokeAndCloseRequest(_Model):
    since: Time


class ReopenRequest(_Model):
    pass


class ConfirmHeldEmailRequest(_Model):
    email: Email
    #: ``seen`` of the address in the list: what the administrator looked at.
    seen: Annotated[str, Field(min_length=1, max_length=128)]


class ReadersRequest(_Model):
    entity: Literal["item", "container", "group"]
    id: Id
    cursor: Annotated[str, Field(min_length=1, max_length=4096)] = None
    limit: Annotated[StrictInt, Field(ge=1, le=LIMITS["pageSize"])] = LIMITS["pageSize"]


class ExplainRequest(_Model):
    email: Email
    entity: Literal["item"]
    id: Id
