import asyncio
import builtins
import json
import logging
import os
from collections.abc import Awaitable, Callable, Iterable, Mapping
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Dict, List, Literal, Optional, TypeVar
from urllib.parse import quote
from uuid import uuid4

from pydantic import (
    BaseModel,
    Field,
    PrivateAttr,
    StrictInt,
    field_validator,
    model_validator,
)

from app.config.constants.arangodb import (
    AccessRule,
    CollectionNames,
    Connectors,
    DeleteSource,
    MimeTypes,
    OriginTypes,
    PermissionModel,
    ProgressStatus,
    RecordRelations,
)
from app.connectors.sources.localKB.push.contract import PUSH_ORIGIN_FIELD
from app.models._model_rebuild import rebuild_all_models
from app.models.blocks import (
    BlocksContainer,
    SemanticMetadata,
)
from app.models.citation_source import is_live_record_id
from app.models.mail_fields import MAIL_FIELD_PROPERTIES, writes_mail_fields
from app.models.mail_state import MAIL_STATE_PROPERTIES
from app.models.page_labels import (
    PAGE_LABEL_MAX_LENGTH,
    PAGE_LABELS_PROPERTY,
    PAGE_LABELS_READ_AT_PROPERTY,
    PAGE_LABELS_STORED_MAX,
)
from app.models.source_dates import (
    SOURCE_TIMESTAMP_ORIGIN_FIELD,
    SOURCE_VERSION_FIELDS,
    SOURCE_VERSION_PENDING_FIELD,
    SOURCE_VERSION_REVISION_FIELD,
    SOURCE_VERSION_TIME_FIELD,
    STATED_DOCUMENT_DATE_BY_FIELD,
    STATED_DOCUMENT_DATE_FIELDS,
    STATED_DOCUMENT_DATE_VIA_FIELD,
    STATED_DOCUMENT_TIMESTAMP_FIELD,
    RecordDates,
    VersionTimeState,
    served_version_time,
    stated_day_ms,
    version_time_state,
)
from app.models.stamps import StampedOnce
from app.models.work_state import StateCategory, state_category_of
from app.modules.attributes.claims import encode_map
from app.modules.indexing.record_diagnostics import STORED_RUN_FIELDS
from app.services.graph_db import attr_rev
from app.utils.jinja_templates import one_line
from app.utils.text_fragments.cache import TtlCache
from app.utils.time_conversion import (
    format_day_for_llm,
    format_epoch_ms_for_llm,
    get_epoch_timestamp_in_ms,
)
from app.utils.time_ordered_id import new_time_ordered_id

# Type variable for enum classes (must be after Enum import)
EnumType = TypeVar('EnumType', bound=Enum)

_logger = logging.getLogger(__name__)


def read_access_rule(doc: dict) -> AccessRule:
    """Read ``accessRule`` off a stored document.

    Absent means OPEN: a node written before the field existed, or by a
    connector that declares nothing. An *unrecognised* value (corruption, or a
    writer that does not share this enum) reads as RESTRICTED so it fails
    closed, matching the traversal, where an unknown string matches no branch
    and hides the node.
    """
    raw = doc.get("accessRule")
    if raw is None:
        return AccessRule.OPEN
    try:
        return AccessRule(raw)
    except ValueError:
        _logger.error(
            "Unknown accessRule %r on %s; reading as RESTRICTED",
            raw,
            doc.get("_key") or doc.get("id"),
        )
        return AccessRule.RESTRICTED


def shown_weburl(doc: Mapping[str, Any]) -> str | None:
    """A stored record or group document's ``webUrl``; None unless ``hideWeburl`` is absent or false (any other value hides it)."""
    return None if bool(doc.get("hideWeburl")) else doc.get("webUrl")


def resolve_weburl(weburl: str | None, frontend_url: str | None) -> str | None:
    """Normalize a record's weburl into an absolute URL.

    Relative paths are prefixed with *frontend_url*; already-absolute URLs
    pass through unchanged.  Returns ``None`` when *weburl* is falsy, or when
    a relative path cannot be resolved — a guessed host would produce a link
    that does not work in the deployment. A value that is not a string (a corrupt document) gives none.
    """
    if not weburl or not isinstance(weburl, str):
        return None
    if weburl.startswith("http"):
        return weburl
    if not frontend_url:
        return None
    return f"{frontend_url.rstrip('/')}/{weburl.lstrip('/')}"


def _sources(*names: str) -> frozenset[str]:
    # By name: a build may ship without some connectors.
    return frozenset(c.value for name in names if (c := getattr(Connectors, name, None)) is not None)


#: Sources whose access is never finer than the container a record sits in (a bucket, a repository, a collection,
#: one person's own account), so their source link is answered as stored, and their stored path (which some readers
#: open locally) to a reader of the record's containers; any other reader gets a path rebuilt from their own trail
#: (``app/api/record_parents.py``). Not on it: SMB/CIFS (permissions can be set on
#: each file), GitLab (links carry the group path, and a project member's view of a private parent
#: group is not proven), the demo fixtures (links are whatever a fixture holds).
SOURCE_PATH_AS_STORED = _sources(
    "KNOWLEDGE_BASE", "NEXTCLOUD", "DROPBOX_PERSONAL", "S3", "MINIO", "CLOUDFLARE_R2", "GCS", "AZURE_BLOB", "AZURE_FILES",
    "GITHUB", "GITHUB_TEAMS", "GITLAB_PERSONAL", "SNOWFLAKE", "POSTGRESQL", "MARIADB", "REDSHIFT", "LOCAL_FS",
    "LOCAL_REPO", "CODING_SANDBOX", "DATABASE_SANDBOX", "ATTACHMENTS", "WEB", "RSS",
)

#: Sources whose stored link names only the item itself and containers every reader of the item can read, each
#: proved where the connector builds the link (paths under ``app/connectors/sources/``). Any other source (OneDrive
#: and SharePoint: Graph's ``webUrl`` spells folders, site and subsite; Dropbox: its home-path fallback; BookStack: the
#: book's slug; GitLab, demo; anything unknown or new) gives every reader the record's own page instead.
#: - BOX ``box/connector.py:1261``: ``app.box.com/file/<id>``, the item's own id.
#: - DRIVE, DRIVE WORKSPACE ``google/drive/{individual,team}/connector.py:608, :4241``: ``webViewLink``, the own id.
#: - CONFLUENCE ``atlassian/confluence_cloud/connector.py:3578``: ``_links.webui``, ``/spaces/KEY/pages/ID/Title``
#:   (comments ``?focusedCommentId=`` and attachments name only the page they hang on and share its access).
#: - CONFLUENCE DATA CENTER (and PERSONAL) ``atlassian/confluence_datacenter/connector.py:2279``: ``/display/KEY/Title``
#:   or ``viewpage.action?pageId=``; no ancestor titles.
#: - JIRA, JIRA CLOUD PERSONAL ``atlassian/jira_cloud/connector.py:1671``; JIRA DATA CENTER (and PERSONAL)
#:   ``atlassian/jira_data_center/connector.py:4006``: ``/browse/KEY-N``, the project key is the issue's own.
#: - SLACK, SLACK WORKSPACE ``slack/team/connector.py:3115``: ``/archives/<channel>/p<ts>``, the message's own channel.
#: - GMAIL, GMAIL WORKSPACE ``google/gmail/team/connector.py:605``: ``#all/<message id>``, no label.
#: - OUTLOOK, OUTLOOK PERSONAL ``microsoft/outlook/connector.py:2894``: Graph ``webLink`` (``?ItemID=``), no folder;
#:   a group post names only its own group mailbox (``:4405``).
#: - NOTION, NOTION PERSONAL ``notion/connector.py:5801``: ``notion.so/<own title>-<id>``, no parent or workspace.
#: - ZENDESK ``zendesk/connector.py:3595``: ``/agent/tickets/<id>``, articles ``/hc/<locale>/articles/<id>-<title>``.
#: - SERVICENOW ``servicenow/servicenow/constants.py:142``: ``kb_article_view&sysparm_article=<number>``.
#: - ZAMMAD ``zammad/connector.py:2106``: ``#ticket/zoom/<id>``, ``#knowledge_base/<kb>/.../answer/<id>``.
#: - LINEAR ``linear/connector.py:1798``: ``linear.app/<org>/issue/TEAM-N/<own slug>``.
#: - ZOOM ``zoom/connector.py:1127``: a fixed listing URL with the meeting's own topic.
#: - SALESFORCE ``salesforce/connector.py:2122``: ``<instance>/<record id>``.
#: - DRUPAL WIKI ``drupal_wiki/connector.py:1383``: ``/node/<id>``.
#: - CUSTOM SOURCE: the link is the one sent with the item itself, never built from its containers. Its sender may
#:   still spell folder names into it, and every reader of the item sees it whole.
ITEM_ONLY_LINKS = _sources(
    "BOX", "GOOGLE_DRIVE", "GOOGLE_DRIVE_WORKSPACE", "CONFLUENCE", "CONFLUENCE_DATA_CENTER",
    "CONFLUENCE_DATA_CENTER_PERSONAL", "JIRA", "JIRA_CLOUD_PERSONAL", "JIRA_DATA_CENTER", "JIRA_DATA_CENTER_PERSONAL",
    "SLACK", "SLACK_WORKSPACE", "GOOGLE_MAIL", "GOOGLE_MAIL_WORKSPACE", "OUTLOOK", "OUTLOOK_INDIVIDUAL", "NOTION",
    "NOTION_PERSONAL", "ZENDESK", "SERVICENOW", "ZAMMAD", "LINEAR", "ZOOM", "SALESFORCE", "DRUPAL_WIKI",
    "CUSTOM_SOURCE",
)


def _spelled(name: str) -> str:
    return name.replace("_", " ").upper()


# An app type spells its connector with spaces or underscores in any case ("Local FS" is a LOCAL_FS app), so both
# sides are compared in one spelling and the connector's own value is returned.
_CONNECTOR_BY_SPELLING = {_spelled(c.value): c.value for c in Connectors}


def app_source(app_type: object) -> str | None:
    """The connector name an app's type stands for: an app of type "SharePoint Online" holds SHAREPOINT ONLINE records,
    one of type "Local FS" LOCAL_FS records. A type that names no connector is returned in that one spelling."""
    if not isinstance(app_type, str) or not app_type.strip():
        return None
    spelled = _spelled(app_type)
    return _CONNECTOR_BY_SPELLING.get(spelled, spelled)


# The type of each app (connector instance) by its id, read from the store by ``learn_app_types``. A record write can
# change the source name a record holds but never its app, so the link rule reads the app. A type that names no
# connector (a stub app not yet registered) and a missing app are asked again soon; a real type does not change.
_app_types = TtlCache(maxsize=50_000, ttl_seconds=3600.0)
_app_type_misses = TtlCache(maxsize=50_000, ttl_seconds=30.0)
_CONNECTOR_NAMES = frozenset(c.value for c in Connectors)
APP_TYPE_LOOKUP_TIMEOUT_SECONDS = 2.0


def app_type_of(connector_id: object) -> str | None:
    """The app type ``learn_app_types`` read for an app id, or None when it is not known (the link rule fails closed)."""
    if not isinstance(connector_id, str) or not connector_id:
        return None
    hit, app_type = _app_types.get(connector_id)
    return app_type if hit else None


async def learn_app_types(graph_provider: object, connector_ids: Iterable[object]) -> None:
    """Read the type of each app not yet known from the store (``get_document`` on the apps collection, which every
    store answers by id), before a reader-facing link is decided. A failed or slow read leaves the app unknown."""
    wanted = sorted({c for c in connector_ids if isinstance(c, str) and c and not app_type_of(c)
                     and not _app_type_misses.get(c)[0]})
    if not wanted or graph_provider is None:
        return
    async def read(connector_id: str) -> object:
        return await asyncio.wait_for(graph_provider.get_document(connector_id, CollectionNames.APPS.value),
                                      APP_TYPE_LOOKUP_TIMEOUT_SECONDS)

    found = await asyncio.gather(*(read(c) for c in wanted), return_exceptions=True)
    for connector_id, app in zip(wanted, found):
        app_type = app.get("type") if isinstance(app, dict) else None
        if not isinstance(app_type, str) or not app_type:
            _app_type_misses.set(connector_id, None)
            continue
        if app_source(app_type) in _CONNECTOR_NAMES:
            _app_types.set(connector_id, app_type)
        else:
            _app_type_misses.set(connector_id, None)


def remember_app_types(types: dict[str, str]) -> None:
    """Record app types already read from the store (tests, and a caller that read the app itself)."""
    for connector_id, app_type in types.items():
        _app_types.set(connector_id, app_type)


def forget_app_types() -> None:
    _app_types.clear()
    _app_type_misses.clear()


def keeps_source_link(connector_name: object, connector_id: object) -> bool:
    """Whether a record keeps its stored link: its app (``connector_id``) is of a source that keeps links, and the
    source name the record holds is that app's. A missing, unknown or other name, or an app not known, keeps none: a
    write can change the name, and a parser reads a missing one as the knowledge base."""
    name = getattr(connector_name, "value", connector_name)
    # A name that is not a string (a corrupt document) keeps nothing.
    return (isinstance(name, str) and name == app_source(app_type_of(connector_id))
            and (name in SOURCE_PATH_AS_STORED or name in ITEM_ONLY_LINKS))


def hides_web_url(hide_weburl: object, connector_name: object, connector_id: object) -> bool:
    """Whether a record's source link is withheld: its own ``hideWeburl``, or a source not known to keep its link."""
    return bool(hide_weburl) or not keeps_source_link(connector_name, connector_id)


def record_page(record_id: str) -> str:
    """The record's own page in the app, the link given in place of a withheld source link."""
    return f"/record/{record_id}"


def own_page(record_id: object) -> str | None:
    """The record's own page, or None when there is none to give: no id, or a live record (read from its source by a
    tool and never saved, so the app has no page for it)."""
    if not record_id or not isinstance(record_id, str) or is_live_record_id(record_id):
        return None
    return record_page(record_id)


def answered_link(
    web_url: str | None, hide_weburl: object, connector_name: object, node_id: str | None, *, connector_id: object,
    is_record: bool = True,
) -> str | None:
    """A stored link as answered to a reader: none when hidden or absent; for a source whose links may spell folders,
    a record's own page (a group or app has none); the stored link otherwise. A link that is not a string gives none."""
    if hide_weburl or not web_url:
        return None
    if not keeps_source_link(connector_name, connector_id):
        return own_page(node_id) if is_record else None
    return web_url if isinstance(web_url, str) else None


def stored_link_fields(doc: dict[str, Any], record_id: str) -> dict[str, Any]:
    """A record document's ``webUrl`` and ``hideWeburl`` as answered to a reader: the record's page, hidden, when the
    record hides its link or its source may not keep it; its own otherwise."""
    if hides_web_url(doc.get("hideWeburl"), doc.get("connectorName"), doc.get("connectorId")):
        return {"webUrl": own_page(record_id), "hideWeburl": True}
    return {"webUrl": doc.get("webUrl"), "hideWeburl": False}


def shown_web_url(
    web_url: str | None, hide_weburl: object, connector_name: object, record_id: str | None, frontend_url: str | None,
    *, connector_id: object,
) -> str | None:
    """The link a reader is given for a record: none when it hides its link, its own page unless its source keeps
    its link, else the source link (absolute)."""
    if hide_weburl:
        return None
    if not keeps_source_link(connector_name, connector_id):
        page = own_page(record_id)
        # Relative when the app's address is unknown: the page is the app's own, never a guessed host.
        return (resolve_weburl(page, frontend_url) or page) if page else None
    return resolve_weburl(web_url, frontend_url)


# Shared Gmail mailboxes are synced once but opened by many users, so those
# connectors store this placeholder and each read path fills in the viewer's email.
USER_EMAIL_PLACEHOLDER = "{user.email}"
_GMAIL_CONNECTORS = frozenset({
    Connectors.GOOGLE_MAIL.value,
    Connectors.GOOGLE_MAIL_WORKSPACE.value,
})


def substitute_user_email(
    weburl: str | None,
    user_email: str | None,
    connector_name: str | None,
) -> str | None:
    if connector_name not in _GMAIL_CONNECTORS:
        return weburl
    if not weburl or not user_email or USER_EMAIL_PLACEHOLDER not in weburl:
        return weburl
    return weburl.replace(USER_EMAIL_PLACEHOLDER, quote(user_email, safe="@"))


class LlmTextContent(BaseModel):
    """A single text item of LLM message content."""

    type: Literal["text"]
    text: str


class RecordGroupType(str, Enum):
    SLACK_CHANNEL = "SLACK_CHANNEL"
    SLACK_THREAD = "SLACK_THREAD"   # Thread under a Slack message
    CONFLUENCE_SPACES = "CONFLUENCE_SPACES"
    KB = "KB"
    NOTION_WORKSPACE = "NOTION_WORKSPACE"
    DRIVE = "DRIVE"
    PROJECT = "PROJECT"
    SHAREPOINT_SITE = "SHAREPOINT_SITE"
    SHAREPOINT_SUBSITE = "SHAREPOINT_SUBSITE"
    USER_GROUP = "USER_GROUP"
    SERVICENOWKB = "SERVICENOWKB"
    SERVICENOW_CATEGORY = "SERVICENOW_CATEGORY"
    BUCKET = "BUCKET"
    FILE_SHARE = "FILE_SHARE"
    REPOSITORY = "REPOSITORY"
    MAILBOX = "MAILBOX"
    GROUP_MAILBOX = "GROUP_MAILBOX"
    WEB = "WEB"
    SHELF = "SHELF"
    BOOK = "BOOK"
    CHAPTER = "CHAPTER"
    DRUPAL_WIKI_SPACE = "DRUPAL_WIKI_SPACE"
    RSS_FEED = "RSS_FEED"
    SALESFORCE_FILE = "SALESFORCE_FILE"
    PRODUCT = "PRODUCT"
    DEAL = "DEAL"
    CASE = "CASE"
    TASK = "TASK"
    SALESFORCE_ORG = "SALESFORCE_ORG"
    SQL_DATABASE = "SQL_DATABASE"
    SQL_NAMESPACE = "SQL_NAMESPACE"
    STAGE = "STAGE"
    CONTAINER = "CONTAINER"     # of a custom source, whose own word for it is not a PipesHub type

class RecordType(str, Enum):
    FILE = "FILE"
    DRIVE = "DRIVE"
    WEBPAGE = "WEBPAGE"
    DATABASE = "DATABASE"
    DATASOURCE = "DATASOURCE"
    MESSAGE = "MESSAGE"
    MAIL = "MAIL"
    GROUP_MAIL = "GROUP_MAIL"
    TICKET = "TICKET"
    COMMENT = "COMMENT"
    INLINE_COMMENT = "INLINE_COMMENT"
    CONFLUENCE_PAGE = "CONFLUENCE_PAGE"
    CONFLUENCE_BLOGPOST = "CONFLUENCE_BLOGPOST"
    SHAREPOINT_PAGE = "SHAREPOINT_PAGE"
    SHAREPOINT_LIST = "SHAREPOINT_LIST"
    SHAREPOINT_LIST_ITEM = "SHAREPOINT_LIST_ITEM"
    SHAREPOINT_DOCUMENT_LIBRARY = "SHAREPOINT_DOCUMENT_LIBRARY"
    LINK = "LINK"
    PROJECT = "PROJECT"
    # A version or milestone, and a sprint or cycle: stored as projects are, in
    # the container they belong to, so they have its audience.
    RELEASE = "RELEASE"
    ITERATION = "ITERATION"
    PULL_REQUEST = "PULL_REQUEST"
    MEETING = "MEETING"
    PRODUCT = "PRODUCT"
    DEAL = "DEAL"
    CASE = "CASE"
    TASK = "TASK"
    ARTIFACT = "ARTIFACT"
    CODE_FILE = "CODE_FILE"
    SQL_TABLE = "SQL_TABLE"
    SQL_COLUMN = "SQL_COLUMN"
    SQL_VIEW = "SQL_VIEW"
    OTHERS = "OTHERS"


# Records whose fields are all there is: the record query and the graph read them, and indexing marks them done
# without parsing, classifying or embedding them. A large tracker holds thousands of sprints and versions, and a
# model call for each would find nothing a field does not.
FIELDS_ONLY_RECORD_TYPES: frozenset[str] = frozenset({RecordType.RELEASE.value, RecordType.ITERATION.value})


# The record types that carry files: a file synced under one of them is its attachment (``ATTACHMENT``), a file under
# any other record (a folder) its child. The processor writes by this list and the record query reads by it, so a
# condition on attachments covers what the sync wrote.
ATTACHMENT_CARRIER_TYPES: tuple[RecordType, ...] = (
    RecordType.MAIL,
    RecordType.GROUP_MAIL,
    RecordType.WEBPAGE,
    RecordType.CONFLUENCE_PAGE,
    RecordType.CONFLUENCE_BLOGPOST,
    RecordType.SHAREPOINT_PAGE,
    RecordType.PROJECT,
    RecordType.LINK,
    RecordType.TICKET,
    RecordType.DEAL,
    RecordType.CASE,
    RecordType.TASK,
    RecordType.MESSAGE,
)


def is_fields_only(record_doc: Mapping[str, Any]) -> bool:
    """Whether a stored record has nothing but its fields to index. A custom source's release or iteration that
    came with content has that too: whoever pushed it expects to find it."""
    return record_doc.get("recordType") in FIELDS_ONLY_RECORD_TYPES and not (
        record_doc.get("connectorName") == Connectors.CUSTOM_SOURCE.value and record_doc.get("storageDocumentId")
    )


def is_judged_by_name(record_doc: Mapping[str, Any]) -> bool:
    """Whether indexing takes a code file by the ending of its name alone, as for a repository, whose walker labels
    anything text/plain. A custom source states the type of the content it stored and gives the item a title, which
    need not be a file name."""
    return record_doc.get("recordType") == RecordType.CODE_FILE.value and (
        record_doc.get("connectorName") != Connectors.CUSTOM_SOURCE.value
    )


def labels_that_type(connector_name: object, record_name: str, file_path: str | None = None) -> tuple[str, str | None]:
    """The name and path that may say how a file is read: neither for a custom source, whose items have a title and
    are read by the type of what was stored."""
    return ("", None) if connector_name == Connectors.CUSTOM_SOURCE.value else (record_name, file_path)


class LinkPublicStatus(str, Enum):
    """Status of link accessibility"""
    TRUE = "true"
    FALSE = "false"
    UNKNOWN = "unknown"


class Priority(str, Enum):
    """Standard priority values for all connectors"""
    LOWEST = "LOWEST"
    LOW = "LOW"
    MEDIUM = "MEDIUM"
    HIGH = "HIGH"
    HIGHEST = "HIGHEST"
    CRITICAL = "CRITICAL"
    BLOCKER = "BLOCKER"
    # The source holds a priority that maps to none of the above. An item whose source sets no priority stores no value,
    # so the record query counts it as missing; but the shared mapper still maps a "none" / "no priority" / "0" / "p0"
    # value to UNKNOWN (GitHub's "No priority" option). Zendesk stored it for a ticket without a priority before it stored
    # no value; the record query reads that older form as not known (``record_fields.OLDER_NO_VALUE_FORMS``).
    UNKNOWN = "UNKNOWN"


class Status(str, Enum):
    """Standard status values for all connectors"""
    NEW = "NEW"
    OPEN = "OPEN"
    IN_PROGRESS = "IN_PROGRESS"
    RESOLVED = "RESOLVED"
    CLOSED = "CLOSED"
    CANCELLED = "CANCELLED"
    REOPENED = "REOPENED"
    PENDING = "PENDING"
    WAITING = "WAITING"
    BLOCKED = "BLOCKED"
    DONE = "DONE"
    QA = "QA"
    UNKNOWN = "UNKNOWN"  # For unmapped or missing status values


class ItemType(str, Enum):
    """Standard item type values for all connectors"""
    TASK = "TASK"
    BUG = "BUG"
    STORY = "STORY"
    EPIC = "EPIC"
    FEATURE = "FEATURE"
    SUBTASK = "SUBTASK"
    INCIDENT = "INCIDENT"
    # The root cause that incidents are linked to (Zendesk's "problem" ticket type).
    PROBLEM = "PROBLEM"
    IMPROVEMENT = "IMPROVEMENT"
    QUESTION = "QUESTION"
    DOCUMENTATION = "DOCUMENTATION"
    TEST = "TEST"
    ISSUE = "ISSUE"
    SUB_ISSUE = "SUB_ISSUE"
    UNKNOWN = "UNKNOWN"


class DeliveryStatus(str, Enum):
    """Standard delivery status values for all connectors"""
    ON_TRACK = "ON_TRACK"
    AT_RISK = "AT_RISK"
    OFF_TRACK = "OFF_TRACK"
    HIGH_RISK = "HIGH_RISK"
    SOME_RISK = "SOME_RISK"
    UNKNOWN = "UNKNOWN"


class RelatedExternalRecord(BaseModel):
    """Structured model for related external records to create record relations.

    This model ensures type safety and validation for related external records.
    Only external_record_id and record_type are required; relation_type defaults to LINKED_TO.
    Optional weburl names the related record by its web address instead (see the field).
    Optional source_column, target_column, constraint_name are used for SQL FK edges.
    """
    external_record_id: str = Field(description="External ID of the related record")
    record_type: RecordType = Field(description="Type of the related record")
    record_name: Optional[str] = Field(default=None, description="Human-readable name for the related record placeholder (e.g., table name for SQL FK targets). Defaults to external_record_id if not provided.")
    # Set when the related record is named by its web address, as a pasted link
    # names it. It is then looked up by that address in every connector of the
    # org, and no placeholder is made when it is not there yet.
    weburl: Optional[str] = Field(default=None, description="Web address of the related record, looked up across connectors; never creates a placeholder")
    # Set when the related record is a Jira issue named only by its key, as a pull
    # request title names one ("PA-12: fix export"). Looked up on every Jira site
    # the org syncs; never creates a placeholder.
    issue_key: Optional[str] = Field(default=None, description="Jira issue key of the related record, looked up on every synced Jira site; never creates a placeholder")
    relation_type: RecordRelations = Field(
        default=RecordRelations.LINKED_TO,
        description="Type of relation to create (e.g., BLOCKS, CLONES, etc.)"
    )
    source_column: Optional[str] = Field(default=None, description="Source column name (e.g. for SQL foreign keys)")
    target_column: Optional[str] = Field(default=None, description="Target column name (e.g. for SQL foreign keys)")
    child_table_name: Optional[str] = Field(default=None, description="Child table name (e.g. for SQL foreign keys)")
    parent_table_name: Optional[str] = Field(default=None, description="Parent table name (e.g. for SQL foreign keys)")
    constraint_name: Optional[str] = Field(default=None, description="Constraint name (e.g. FK constraint name)")


# Fields an edition keeps on a record (``SourceMetadataReader``), by its own keys; stored as one ``editionFields``
# map, which Neo4j holds as a JSON string.
EditionFields = dict[str, Any]
EDITION_FIELDS_KEY = "editionFields"


def clean_edition_fields(value: object) -> EditionFields:
    """``value`` as edition fields: a map (or its JSON text) without the keys whose value is ``None``."""
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return {}
    if not isinstance(value, dict):
        return {}
    return {k: v for k, v in value.items() if isinstance(k, str) and v is not None}


def edition_fields_of(doc: dict) -> EditionFields | None:
    """A stored record's edition fields; ``None`` when it holds none."""
    return clean_edition_fields(doc.get(EDITION_FIELDS_KEY)) or None


class SourcePerson(BaseModel):
    """A person as the source system names them, for authorship links.

    Connectors fill it from vendor data; nothing downstream sees a vendor
    shape. At least one of ``source_id`` (the connector's own user id) and
    ``email`` identifies the person; ``display_name`` is for display only and
    is never used to match.
    """

    model_config = {"frozen": True}

    source_id: str | None = None
    email: str | None = None
    display_name: str | None = None
    # Bots, apps and system accounts: never linked as a document's person.
    is_service_account: bool = False
    # False when ``source_id`` was read from a field other than the source's account id (an Atlassian Cloud payload
    # without ``accountId``): such an id keeps a per-connector person key (``connector/identity.py``).
    is_account_id: bool = True

    @property
    def identifiable(self) -> bool:
        return not self.is_service_account and bool(self.source_id or self.email)


class Commenter(SourcePerson):
    """A person who wrote a comment on a record that every reader of the record can see, and when they last did."""

    last_commented_at: int | None = None


#: The connectors whose records are written with ``sourceAttributes`` values, and whose values answer a query: one
#: connector joins at a time, in a reviewed one-line change. Empty in the release whose record schema first accepts the
#: field: a schema change is expand-then-contract, so a process of the previous release, which validates what it writes
#: against a schema without the field, never meets one it would reject. A connector joins in a later release. Taking one
#: off stops its writes and its answers together (``writes_values`` is read by both sides), so a stored value that is no
#: longer refreshed reads as unknown, never as a current one. Read only through ``writes_values``.
SOURCE_ATTRIBUTE_WRITERS: frozenset[Connectors] = frozenset()


def writes_values(connector: object) -> bool:
    """Whether ``connector`` (a ``Connectors`` member or its value) writes its records' source attribute values, and
    whether a query may read them as answered. A name that is no connector writes none."""
    if not isinstance(connector, Connectors):
        try:
            connector = Connectors(getattr(connector, "value", connector))
        except ValueError:
            return False
    return connector in SOURCE_ATTRIBUTE_WRITERS


def stores_values(connector: object) -> bool:
    """Whether ``connector``'s records store source attribute values that are kept current: a listed connector
    (``writes_values``), or a custom source, which writes its own whatever the list holds. The writer and every reader
    that decides whether a value answers ask this one question, so they never disagree."""
    return writes_values(connector) or getattr(connector, "value", connector) == Connectors.CUSTOM_SOURCE.value

#: The connectors whose values reach ``sourceAttributes`` through the claim writer once ``attr_rev.ATTR_REV_WRITE`` is on: their
#: upsert records only the source version, and the claim writer merges the values after it commits. Any other connector's upsert
#: keeps writing the map itself, so turning the switch on loses none of its values.
CLAIM_WRITING_CONNECTORS = frozenset({
    Connectors.JIRA, Connectors.LINEAR, Connectors.NOTION, Connectors.NOTION_PERSONAL, Connectors.ZENDESK,
    Connectors.GITHUB,
})


def writes_claims(connector: object) -> bool:
    """Whether ``connector``'s values go through the claim writer (it writes values, the store-wide change marker is
    on, and the connector is listed)."""
    return writes_values(connector) and attr_rev.ATTR_REV_WRITE and connector in CLAIM_WRITING_CONNECTORS


def parse_source_attributes(raw: object) -> dict[str, Any] | None:
    """``TicketRecord.source_attributes`` from its stored JSON text; None when absent or unreadable."""
    if isinstance(raw, dict):
        return raw
    if not isinstance(raw, str) or not raw:
        return None
    try:
        parsed = json.loads(raw)
    except ValueError:
        return None
    return parsed if isinstance(parsed, dict) else None

# What a rename or a move changes on a stored record, by the key it is stored under.
_PLACE_FIELDS = {"record_name": "recordName", "parent_external_record_id": "externalParentId"}
# What a replace or an indexing run changes.
_CONTENT_FIELDS = {
    "storage_document_id": "storageDocumentId", "size_in_bytes": "sizeInBytes", "md5_hash": "md5Checksum",
    "external_revision_id": "externalRevisionId", "version": "version", "mime_type": "mimeType",
    "source_created_at": "sourceCreatedAtTimestamp", "source_updated_at": "sourceLastModifiedTimestamp",
    "source_timestamp_origin": SOURCE_TIMESTAMP_ORIGIN_FIELD,
}
_KEPT_FIELDS = {**_PLACE_FIELDS, **_CONTENT_FIELDS}
# What to read of a stored row for ``Record.keep_content_stored_since``.
STORED_CONTENT_FIELDS = ("_key", "orgId", *_KEPT_FIELDS.values())


def _field_line(line: str) -> str:
    return " ".join(line.splitlines())


def _context_block(base: str, *added: str) -> str:
    """`base`, a block already built, then each of `added` kept on one line. A `to_llm_context()` block is read
    line by line (by the model, the listing and the MCP server), so a value's own line breaks must not start a
    header line, a row or a heading."""
    return "\n".join([base, *map(_field_line, added)])


class Record(StampedOnce):
    # Core record properties
    id: str = Field(description="Unique identifier for the record", default_factory=new_time_ordered_id)
    org_id: str = Field(description="Unique identifier for the organization", default="")
    record_name: str = Field(description="Human-readable name for the record")
    record_type: RecordType = Field(description="Type/category of the record")
    record_status: ProgressStatus = Field(default=ProgressStatus.NOT_STARTED)
    parent_record_type: RecordType | None = Field(default=None, description="Type of the parent record")
    record_group_type: RecordGroupType | None = Field(default=None, description="Type of the record group")
    external_record_id: str = Field(description="Unique identifier for the record in the external system")
    external_revision_id: str | None = Field(default=None, description="Unique identifier for the revision of the record in the external system")
    external_record_group_id: str | None = Field(default=None, description="Unique identifier for the record group in the external system")
    record_group_id: str | None = Field(default=None, description="Internal identifier for the record group (UUID)")
    root_record_group_id: str | None = Field(default=None, description="Internal identifier of the top-most record group in this record's chain (UUID)")
    parent_external_record_id: str | None = Field(default=None, description="Unique identifier for the parent record in the external system")
    version: int = Field(description="Version of the record")
    origin: OriginTypes = Field(description="Origin of the record")
    connector_name: Connectors = Field(description="Name of the connector used to create the record")
    # The connectorName a stored document held, set only by the parsers: they read a missing or unknown name as a
    # default source so the record still loads, and that default (the knowledge base) keeps its link. Never written.
    stored_connector_name: object = Field(default=None, exclude=True, repr=False)
    connector_id: str = Field(description="Unique identifier for the connector configuration instance")
    virtual_record_id: str | None = Field(description="Virtual record identifier", default=None)
    summary_document_id: str | None = Field(description="Summary document identifier", default=None)
    md5_hash: str | None = Field(default=None, description="MD5 hash of the record content")
    size_in_bytes: int | None = Field(default=None, description="Size of the record content in bytes")
    mime_type: str = Field(default=MimeTypes.UNKNOWN.value, description="MIME type of the record")
    inherit_permissions: bool = Field(default=True, description="Inherit permissions from parent record") # Used in backend only to determine if the record should have a inherit permissions relation from its parent record
    # Write-time only. Set when a record's parent is not its permission parent.
    inherit_permissions_from_group: bool = Field(default=False)
    # Write-time only. The external id of a record group the record takes its access from (a Jira
    # issue's security level): it inherits that group, hangs under it, and inherits nothing it is
    # filed under. None: no such group is named (one stored is kept); "": none, so a stored one goes.
    access_group_external_id: str | None = Field(default=None)
    # Write-time only. When set, this save replaces the record's permission edges.
    rewrite_permissions: bool = Field(default=False)
    # Write-time only. When set, this save's permissions are some of the record's (one user's view of it):
    # they are added, and never replace the stored ones, not even on a full sync's first write. A save that
    # brings the record back from the trash still replaces them: nothing followed its sharing there.
    adds_permissions: bool = Field(default=False)
    # Read by the permission traversal on every visited node, so unlike
    # inherit_permissions — which is expressed as an edge — this is stored.
    # OPEN by default: a connector that says nothing gets the permissive
    # reading, and only sources that need every ancestor checked opt in.
    access_rule: AccessRule = Field(default=AccessRule.OPEN, description="How this record's own permissions combine with its ancestors': OPEN, STRICT, RESTRICTED or PARENT_AND_GRANT")
    # What an edition read of the item at its source (``SourceMetadataReader``), by its own keys; ``None`` when it
    # read none, so a record's dump (journaled with a live read) carries no empty map. A ``None`` value inside is
    # written as null so the store drops a value the source no longer gives (the upserts merge).
    edition_fields: EditionFields | None = Field(default=None, description="Edition-owned fields read from the source")
    parsing_status: str = Field(default=ProgressStatus.NOT_STARTED.value, description="Parsing status for the record (parse phase, ahead of indexing/extraction)")
    indexing_status: str = Field(default=ProgressStatus.QUEUED.value, description="Indexing status for the record")
    extraction_status: str = Field(default=ProgressStatus.NOT_STARTED.value, description="Extraction status for the record")
    reason: str | None = Field(default=None, description="Reason for the record status")
    uploaded_by: str | None = Field(default=None, description="External userId of the uploader")
    # Epoch Timestamps
    created_at: int = Field(default_factory=get_epoch_timestamp_in_ms, description="Epoch timestamp in milliseconds of the record creation")
    updated_at: int = Field(default_factory=get_epoch_timestamp_in_ms, description="Epoch timestamp in milliseconds of the record update")
    incarnation_id: str | None = Field(default=None, description="Names the life of the stored vertex: minted by the graph store at insert, changed only by a restore from the trash. None for a record stored before it existed.")
    source_created_at: int | None = Field(default=None, description="Epoch timestamp in milliseconds of the record creation in the source system")
    source_updated_at: int | None = Field(default=None, description="Epoch timestamp in milliseconds of the record update in the source system")
    source_version: int | None = Field(default=None, description="A claims writer's version stamp of this read: the upsert's sourceVersion, which its chunk reads carry. Kept apart from source_updated_at, which such a connector may hold back to its last complete read. None: source_updated_at")
    source_timestamp_origin: str | None = Field(default=None, description="Knowledge-base uploads only: what set the source timestamps (app.models.source_dates.SourceTimestampOrigin)")
    source_version_at: int | None = Field(default=None, description="Epoch ms the source system saved the content version this record holds (a file version, a revision, a commit, an object's content write). Valid only while source_version_revision equals external_revision_id")
    source_version_revision: str | None = Field(default=None, description="The external_revision_id source_version_at was read for. Internal: never returned by the API")
    source_version_pending_at: int | None = Field(default=None, description="Set while a read of the version time is owed for the current revision; orders the reads. Internal: never returned by the API")
    stated_document_at: StrictInt | None = Field(default=None, description="Knowledge-base uploads only: a day the uploader stated for the document, epoch ms at 00:00 UTC of that day (date-only; the API answers it as statedDocumentDate, YYYY-MM-DD in UTC). Internal as stored. Never a version time")
    stated_document_date_by: str | None = Field(default=None, description="The user who stated stated_document_at, or None when an app stated it. Internal: never returned by the API")
    stated_document_date_via: Literal["user", "app"] | None = Field(default=None, description="How stated_document_at was stated: a person's session or token (user), or an app or service token (app)")
    processing_started_at: int | None = Field(default=None, description="Epoch ms when parse/index processing began for the current attempt; null when idle")
    queued_at: int | None = Field(default=None, description="Epoch ms the platform last put this record in line for indexing. Platform-owned, unlike updated_at, which connectors may fill with source-system time; the stranded-record sweep ages on it")
    strand_republish: bool | None = Field(default=None, description="True on an upload the stranded-record sweep may re-send (a pushed record, a replaced file). Internal: never returned by the API; the sweep seeks uploads by it")
    first_queued_at: int | None = Field(default=None, description="Epoch ms the record first went in line for its current processing run. Internal: never returned by the API; set by the writer, not read back from the stored doc, so an entity round-trip does not write it")
    clear_rebuild_claim: bool = Field(default=False, exclude=True, description="This save queues a record that carries a vector-store reindex claim, so it removes the claim")
    indexing_attempts: int | None = Field(default=None, description="How many times processing has been attempted for the record. Internal: never returned by the API; set by the writer, not read back from the stored doc, so an entity round-trip does not write it")
    # What the stored document said about the record's current run when it was read. Never serialised: it only lets the
    # save path decide, from the stored values, whether a write continues the run or starts a new one.
    _stored_run: dict | None = PrivateAttr(default=None)
    # Write hints from the processor, never stored. ``_known_new``: the vertex is known not to exist, so the ArangoDB
    # store inserts first. ``_promotes_stub``: the stored row is a placeholder this record replaces, so its date is the earlier.
    _known_new: bool = PrivateAttr(default=False)
    # ``contentRev`` of the bytes an upload's file was just replaced with ("" when not known), for the save to compare with
    # the stored row. None on every other save.
    _replacing_content_rev: str | None = PrivateAttr(default=None)
    # The stored fields this write leaves out, because what is stored still holds. Set by the processor on every attempt.
    _left_as_stored: tuple[str, ...] = PrivateAttr(default=())
    # The caller's own values of the fields a save filled from the stored row (``take_from_stored``).
    _own_values: dict = PrivateAttr(default_factory=dict)
    # Set by the processor when this write decides the version time: its three keys are then written even as null, so a
    # stale stored pair or marker is removed (the upserts merge). Otherwise they are written only once set.
    _version_time_written: bool = PrivateAttr(default=False)
    # Set by the link write path (``prepare_record_links``) on the record it prepared: the link digests are written
    # only then. A record that was only read from the store carries the digests it read, and putting them back could
    # undo a save that committed new link facts after the read.
    _link_digests_written: bool = PrivateAttr(default=False)

    @field_validator("stated_document_at")
    @classmethod
    def _a_stated_day(cls, value: int | None) -> int | None:
        if value is not None and stated_day_ms(value) is None:
            raise ValueError("stated_document_at must be epoch ms at 00:00 UTC of a day from 1900-01-01 on")
        return value
    _promotes_stub: bool = PrivateAttr(default=False)
    # Set after the write's commit when a record change listener asked that the indexing outcome of this write be
    # reported: its indexing request then carries ``recordEvents``. Never stored.
    _record_events: bool = PrivateAttr(default=False)

    # Source information
    weburl: str | None = None
    signed_url: str | None = None
    fetch_signed_url: str | None = None
    storage_document_id: str | None = Field(default=None, description="Storage service document ID for stored content (e.g. web crawl HTML)")
    preview_renderable: bool | None = True
    # The source's own fields (custom fields), by attribute catalog key: what the record index files
    # under that key. Stored on the record as JSON text, which every graph store holds. A source that hides a
    # field per user must register that attribute restricted, so its values are never indexed.
    source_attributes: dict[str, Any] | None = None
    is_shared: bool | None = False
    shared_with_me_record_group_ids: list[str] = Field(default_factory=list)
    # Write-time only. The connector listed every group the record is shared into,
    # so one it no longer lists is left; otherwise a shorter list removes nothing.
    shared_groups_complete: bool = Field(default=False)
    hide_weburl: bool = Field(default=False, description="Flag indicating if web URL should be hidden")
    is_internal: bool = Field(default=False, description="Flag indicating if record is internal")
    is_placeholder: bool = Field(default=False, description="Stub parent created for a not-yet-synced or out-of-scope ancestor; reconciled when the real record syncs")
    read_content: dict[str, Any] | None = Field(
        default=None, exclude=True, repr=False,
        description="Document id, size, checksum and revision as read from the store; None for a new object",
    )
    push_origin: bool = Field(default=False, description="Created by an API push; indexing never fetches a remote image for it")
    # Digests of where the record lives and what it refers to (record_refs); a save whose digests did not change writes
    # no link fact. Internal: never returned by an API.
    link_keys_digest: str | None = Field(default=None, description="Digest of the link keys the record lives at")
    link_refs_digest: str | None = Field(default=None, description="Digest of the references the record stores")

    # Processing flags
    is_vlm_ocr_processed: bool | None = Field(default=False, description="Flag indicating if VLM OCR processing has been used to process the record")

    # Soft delete
    is_deleted: bool = Field(default=False, description="True while the record is in the trash")
    deleted_at: int | None = Field(default=None, description="Epoch ms the record entered the trash; the purge ages on it")
    deleted_by_user_id: str | None = Field(default=None, description="User who deleted the record; None for connector or system deletes")
    delete_source: DeleteSource | None = Field(default=None, description="Who deleted the record")
    delete_batch_id: str | None = Field(default=None, description="Shared by every record one delete action trashed, so a restore brings back the same set")
    purge_attempts: int | None = Field(default=None, description="Failed purge attempts")
    purge_last_error: str | None = Field(default=None, description="Last purge error, shortened")
    purge_last_failed_at: int | None = Field(default=None, description="Epoch ms of the last failed purge")
    trashed_external_record_id: str | None = Field(default=None, description="External id this trashed record held before a live record moved onto it; restore puts it back")
    # Who made and changed the record, as the source reports it for the current
    # version. ``authored_by`` only when the source says this person wrote the
    # content (a Drive file's creator); ``created_by`` when it says only who
    # brought it in (a file uploaded to a collection). Read by record_people;
    # not stored on the record node.
    authored_by: SourcePerson | None = Field(default=None)
    created_by: SourcePerson | None = Field(default=None)
    last_modified_by: SourcePerson | None = Field(default=None)
    owners: list[SourcePerson] = Field(default_factory=list)
    # People the file is shared with directly. None: the connector did not read
    # the shares, so the stored SHARED_WITH edges stay; []: shared with nobody.
    shared_with: list[SourcePerson] | None = Field(default=None)
    # People who wrote a comment on the record that every reader of it can see, from the same comments its text
    # shows, in the order of their first such comment. None: the connector did not read them all this time, so the
    # stored COMMENTED_BY edges and commenterCount stay; []: read, and nobody did (``data_processor/commenters.py``).
    commenters: list[Commenter] | None = Field(default=None)
    # Commenters the text does not name as themselves (an alias in place of an agent's name): counted, never linked.
    commenters_unlinked: int = Field(default=0, ge=0)
    # Person edge types (AUTHORED_BY, OWNED_BY, ...) whose people the connector
    # could not tell this time: their stored edges stay and nothing is linked.
    people_unknown: list[str] = Field(default_factory=list)

    # Content blocks
    block_containers: BlocksContainer = Field(default_factory=BlocksContainer, description="List of block containers in this record")
    semantic_metadata: SemanticMetadata | None = None
    # Relationships
    parent_record_id: str | None = None
    child_record_ids: list[str] | None = Field(default_factory=list)
    related_record_ids: list[str] | None = Field(default_factory=list)

    # Related external records (for connectors to specify relations by external IDs)
    related_external_records: list[RelatedExternalRecord] | None = Field(default_factory=list, description="List of related external records to create LINKED_TO relations (not persisted)")
    # Hierarchy fields
    is_dependent_node: bool = Field(default=False, description="True for dependent records, False for root records")
    parent_node_id: str | None = Field(default=None, description="Internal record ID of the parent node")

    # Runtime-only; injected at retrieval for to_llm_context. Not persisted (exclude=True).
    location: str | None = Field(
        default=None,
        exclude=True,
        description=(
            "Runtime-only Location trail for LLM context (not stored in DB), e.g. "
            "'Confluence (App ID: <id>) -> Software Development (Record Group ID: <id>) "
            "-> Agent Loop Implementation (Record ID: <id>)'."
        ),
    )

    def _format_timestamp(self, epoch_ms: int | None) -> str:
        if epoch_ms is None:
            return "N/A"
        # UTC as before, then the user's local time with its weekday, which
        # the model otherwise guesses when asked for "Mon, Jul 27, 3:45 PM".
        return format_epoch_ms_for_llm(epoch_ms)

    def source_dates(self) -> RecordDates:
        return RecordDates.resolve(
            connector_name=self.connector_name,
            origin=self.origin,
            stored_origin=self.source_timestamp_origin,
            created_ms=self.source_created_at,
            modified_ms=self.source_updated_at,
            # A record built without its stored createdAtTimestamp has the
            # time it was built there, which is no upload time.
            uploaded_ms=self.created_at if "created_at" in self.model_fields_set else None,
            version_ms=served_version_time(self._version_time_doc()),
            stated_document_at=self.stated_document_at,
        )

    def version_time_state(self) -> VersionTimeState:
        return version_time_state(self._version_time_doc())

    def _version_time_doc(self) -> dict[str, Any]:
        return {
            "externalRevisionId": self.external_revision_id,
            SOURCE_VERSION_TIME_FIELD: self.source_version_at,
            SOURCE_VERSION_REVISION_FIELD: self.source_version_revision,
            SOURCE_VERSION_PENDING_FIELD: self.source_version_pending_at,
        }

    def mark_version_time_written(self) -> None:
        self._version_time_written = True

    def mark_link_digests_written(self) -> None:
        self._link_digests_written = True

    def _format_person(self, name: str | None, email: str | None) -> str:
        """Helper to format a person with name and/or email"""
        if name and email:
            return f"{name} ({email})"
        return name or email or "N/A"

    def status_summary(self) -> str | None:
        """Where this record stands, in one short phrase: "Merged 2026-09-25 by
        alice", "DONE (Jira: Done), resolved 2026-06-06, assignee Bo".

        Shown beside a search entry and beside every record linked to one, so
        that "was it merged, and when?" is answered without opening it. None
        for a record with no state of its own (a page, a message, a file).
        """
        return None

    @property
    def link_source(self) -> object:
        """The source name the link rule reads: the name a parsed document held (a missing or unknown one keeps no
        link), else the record's own ``connector_name``."""
        if "stored_connector_name" in self.model_fields_set:
            return self.stored_connector_name
        return self.connector_name

    @property
    def source_label(self) -> str:
        """The source the header names: the record's app type, else the name its document held. Never the knowledge
        base a parser defaults a missing or unknown name to."""
        source = app_source(app_type_of(self.connector_id)) or getattr(self.link_source, "value", self.link_source)
        return source if isinstance(source, str) and source else "unknown"

    def to_llm_context(self, frontend_url: str | None = None, *, include_full_semantic: bool = True) -> str:
        lines = [
            f"Record ID: {self.id}",
            f"Name: {self.record_name}",
            f"Connector: {self.source_label}",
            f"Type: {self.record_type.value}",
            f"External ID: {self.external_record_id}",
            *self.source_dates().header_lines(self._format_timestamp),
            f"Connector ID: {self.connector_id if self.connector_id else 'N/A'}",
            # No parent id: a reader of the record may not read its folder. The Location
            # line names the parents this reader may see.
        ]
        if self.location:
            lines.append(f"Location: {self.location}")
        if self.mime_type:
            lines.append(f"MIME Type: {self.mime_type}")

        weburl = shown_web_url(self.weburl, self.hide_weburl, self.link_source, self.id, frontend_url,
                               connector_id=self.connector_id)
        if weburl:
            lines.append(f"Web URL: {weburl}")

        if self.edition_fields:
            # Imported here: that module imports this one.
            from app.connectors.core.base.source_metadata import (
                shown_edition_fields,
                source_metadata,
            )

            # Each on one line here too: the values are the source's words, and a line break in one would start a header line.
            # NEL as well, which ``str.splitlines`` breaks a line on.
            reader_lines = source_metadata().context_lines(shown_edition_fields(self.edition_fields, self.org_id))
            lines.extend(one_line(line).replace("\x85", "\\x85") for line in reader_lines)

        if self.semantic_metadata:
            if include_full_semantic:
                lines.extend(self.semantic_metadata.to_llm_context())
            elif self.semantic_metadata.summary:
                lines.append(f"Summary: {self.semantic_metadata.summary}")

        lines = [_field_line(line) for line in lines]
        return "\n".join(lines)

    def to_llm_linked_context(self, frontend_url: str | None = None) -> str:
        """Returns metadata + type-specific fields + Summary only (no Topics/Category)."""
        return self.to_llm_context(frontend_url, include_full_semantic=False)

    def to_arango_base_record(self) -> dict:
        base = {
            "_key": self.id,
            "orgId": self.org_id,
            "recordName": self.record_name,
            "recordType": self.record_type.value,
            "externalRecordId": self.external_record_id,
            "externalRevisionId": self.external_revision_id,
            "externalGroupId": self.external_record_group_id,
            "externalParentId": self.parent_external_record_id,
            "recordGroupId": self.record_group_id,
            "rootRecordGroupId": self.root_record_group_id,
            "version": self.version,
            "origin": self.origin.value,
            "connectorName": self.connector_name.value,
            "connectorId": self.connector_id,
            "mimeType": self.mime_type,
            "webUrl": self.weburl,
            "createdAtTimestamp": self.created_at,
            "updatedAtTimestamp": self.updated_at,
            "sourceCreatedAtTimestamp": self.source_created_at,
            "sourceLastModifiedTimestamp": self.source_updated_at,
            "processingStartedAt": self.processing_started_at,
            "parsingStatus": self.parsing_status,
            "indexingStatus": self.indexing_status,
            "extractionStatus": self.extraction_status,
            "reason": self.reason,
            "isDeleted": self.is_deleted,
            "isArchived": False,
            "deletedByUserId": self.deleted_by_user_id,
            "previewRenderable": self.preview_renderable,
            "isShared": self.is_shared,
            "isVLMOcrProcessed": self.is_vlm_ocr_processed,
            "md5Checksum": self.md5_hash,
            "sizeInBytes": self.size_in_bytes,
            "isDependentNode": self.is_dependent_node,
            "parentNodeId": self.parent_node_id,
            "hideWeburl": self.hide_weburl,
            "isInternal": self.is_internal,
            "isPlaceholder": self.is_placeholder,
            "accessRule": self.access_rule.value,
            "storageDocumentId": self.storage_document_id,
        }
        # A parser reads a missing or unknown stored name as the knowledge base. That default is never written back over
        # what the document held: every store merges an update, so an omitted name stays as stored.
        if "stored_connector_name" in self.model_fields_set and self.stored_connector_name != self.connector_name.value:
            del base["connectorName"]
        # Omitted rather than null: the Neo4j upsert is `SET n +=`, where a null
        # key deletes the stored value, and most writers never set this field.
        # ``incarnationId`` is never written from a record: the graph store mints it when it inserts the vertex and a restore
        # replaces it. A copy carried from a stored record could otherwise start a new vertex under the id of a deleted one.
        if self.queued_at is not None:
            base["queuedAtTimestamp"] = self.queued_at
        if self.strand_republish is not None:
            base["strandRepublish"] = self.strand_republish
        if self.first_queued_at is not None:
            base["firstQueuedAt"] = self.first_queued_at
        if self.clear_rebuild_claim:
            base["rebuildClaimToken"] = None
        if self.indexing_attempts is not None:
            base["indexingAttempts"] = self.indexing_attempts
        for name in self._left_as_stored:
            base.pop(name, None)
        # Only written once set: a pod still on the old strict Arango schema
        # rejects these keys, even as null, during a rolling upgrade.
        delete_state = {
            "deletedAtTimestamp": self.deleted_at,
            "deleteSource": self.delete_source.value if self.delete_source else None,
            "deleteBatchId": self.delete_batch_id,
            "purgeAttempts": self.purge_attempts,
            "purgeLastError": self.purge_last_error,
            "purgeLastFailedAt": self.purge_last_failed_at,
            "trashedExternalRecordId": self.trashed_external_record_id,
        }
        base.update({k: v for k, v in delete_state.items() if v is not None})
        if self.uploaded_by:
            base["uploadedBy"] = self.uploaded_by
        # Only written once set, as the delete state: a pod on the old strict schema rejects the key.
        if self.edition_fields:
            base[EDITION_FIELDS_KEY] = dict(self.edition_fields)
        if self.source_timestamp_origin:
            base[SOURCE_TIMESTAMP_ORIGIN_FIELD] = self.source_timestamp_origin
        # Written once set, or when the processor decided them for this write (``_version_time_written``): a pod on the
        # old strict schema rejects the keys.
        version = self._version_time_doc()
        if self._version_time_written or any(version[k] is not None for k in SOURCE_VERSION_FIELDS):
            base.update({k: version[k] for k in SOURCE_VERSION_FIELDS})
        stated = dict(zip(STATED_DOCUMENT_DATE_FIELDS, (self.stated_document_at, self.stated_document_date_by, self.stated_document_date_via), strict=True))
        if any(v is not None for v in stated.values()):
            base.update(stated)
        # Written only when set: an older Arango schema rejects the key, even as false.
        if self.push_origin:
            base[PUSH_ORIGIN_FIELD] = True
        # Omitted unless the link write path prepared this record and set them, so every other writer leaves the
        # stored digests (Neo4j `SET n +=`), including one that read them before a newer save.
        if self._link_digests_written:
            if self.link_keys_digest is not None:
                base["linkKeysDigest"] = self.link_keys_digest
            if self.link_refs_digest is not None:
                base["linkRefsDigest"] = self.link_refs_digest
        # None leaves what is stored (the writer did not read the source's fields); an empty mapping clears it.
        # A custom source writes them already: its records name a connector the previous release's schema refuses
        # anyway, so the field adds no new way for a rolled-back release to fail on them.
        if stores_values(self.connector_name) and self.source_attributes is not None:
            if writes_claims(self.connector_name):
                # The claim writer owns the map: it merges the values after this upsert commits, so a write here would
                # replace the keys of every other chunk. The upsert records the version its fields were read at.
                base["sourceVersion"] = self.source_version if self.source_version is not None else self.source_updated_at
            else:
                # The claim writer's encoding: the stores' attribute prune reads this text as the reader compares it.
                base["sourceAttributes"] = encode_map(self.source_attributes)
        return base

    @staticmethod
    def progress_state_from_arango(
        record_doc: dict, indexing_default: str = ProgressStatus.QUEUED.value,
    ) -> dict[str, Any]:
        """Constructor kwargs for the indexing and extraction status of a stored record. Without them a typed record
        kept the field defaults, so an indexed record read by id reported itself QUEUED ("not indexed")."""
        return {
            "indexing_status": record_doc.get("indexingStatus", indexing_default),
            "extraction_status": record_doc.get("extractionStatus", ProgressStatus.NOT_STARTED.value),
        }

    @staticmethod
    def delete_state_from_arango(record_doc: dict) -> dict[str, Any]:
        """Constructor kwargs for the soft-delete fields of a stored record."""
        delete_source = record_doc.get("deleteSource")
        try:
            delete_source = DeleteSource(delete_source) if delete_source else None
        except ValueError:
            delete_source = None
        return {
            "is_deleted": record_doc.get("isDeleted") is True,
            "deleted_at": record_doc.get("deletedAtTimestamp"),
            "deleted_by_user_id": record_doc.get("deletedByUserId"),
            "delete_source": delete_source,
            "delete_batch_id": record_doc.get("deleteBatchId"),
            "purge_attempts": record_doc.get("purgeAttempts"),
            "purge_last_error": record_doc.get("purgeLastError"),
            "purge_last_failed_at": record_doc.get("purgeLastFailedAt"),
            "trashed_external_record_id": record_doc.get("trashedExternalRecordId"),
        }

    def take_from_stored(self, name: str, value: object) -> None:
        """Fill a field from the stored row for this attempt of a save only. The next save puts the caller's own value
        back, also over one the caller has set in between: a caller sets what it wants before the first save."""
        self._own_values = {name: getattr(self, name), **self._own_values}
        setattr(self, name, value)

    def forget_what_was_taken(self) -> None:
        """Run when a save starts: what an earlier attempt took from the row may have been replaced since."""
        for name, own in self._own_values.items():
            setattr(self, name, own)
        self._own_values = {}

    def keep_content_stored_since(self, stored: Mapping[str, Any]) -> None:
        """Run before a record that was read back is saved: what nobody changed since the read is taken from the
        stored row, so that a save does not undo a replace or an indexing run that happened in between."""
        if self.read_content is None:
            return
        read = dict(self.read_content)
        for name, key in _KEPT_FIELDS.items():
            if name not in read or getattr(self, name) != read[name]:
                continue
            value = stored.get(key)
            # An old file has its size on the file document only.
            if value is None and name == "size_in_bytes":
                continue
            setattr(self, name, value)
            read[name] = value
        self.read_content = read

    def content_replaced(self) -> None:
        """New content was put on this record: its save writes exactly what the caller sets. No checksum known so
        far describes it, and a new size equal to the one that was read must not be taken for an unchanged one."""
        self.md5_hash = None
        # The name and the parent are not content: a rename or move made since the read is still kept.
        if self.read_content is not None:
            self.read_content = {name: value for name, value in self.read_content.items() if name in _PLACE_FIELDS}

    @staticmethod
    def stored_content_from_arango(record_doc: dict, *, file_size: int | None = None) -> dict[str, Any]:
        """Constructor kwargs for what a stored record says about its content, which every record type reads back:
        a typed record without them has no stored document to open, and saving it again empties them. Whoever puts
        new content on a record that was read sets or clears the size and checksum itself."""
        document_id, checksum = record_doc.get("storageDocumentId"), record_doc.get("md5Checksum")
        size = record_doc.get("sizeInBytes")
        if size is None:
            size = file_size
        return {
            "storage_document_id": document_id,
            "size_in_bytes": size,
            "md5_hash": checksum,
            "push_origin": record_doc.get(PUSH_ORIGIN_FIELD) is True,
            "read_content": {
                **{name: record_doc.get(key) for name, key in _KEPT_FIELDS.items()},
                "size_in_bytes": size,
            },
        }

    @staticmethod
    def dates_from_arango(record_doc: dict) -> dict[str, Any]:
        """Constructor kwargs for the version time and the stated document date of a stored record."""
        via = record_doc.get(STATED_DOCUMENT_DATE_VIA_FIELD)
        return {
            # Read back so a rewrite of the stored record (a close, an access rewrite) keeps the version its claims were
            # read at; without it the upsert fell back to source_updated_at, which such a rewrite may set to 0.
            "source_version": record_doc.get("sourceVersion"),
            "source_version_at": record_doc.get(SOURCE_VERSION_TIME_FIELD),
            "source_version_revision": record_doc.get(SOURCE_VERSION_REVISION_FIELD),
            "source_version_pending_at": record_doc.get(SOURCE_VERSION_PENDING_FIELD),
            "stated_document_at": stated_day_ms(record_doc.get(STATED_DOCUMENT_TIMESTAMP_FIELD)),
            "stated_document_date_by": record_doc.get(STATED_DOCUMENT_DATE_BY_FIELD),
            "stated_document_date_via": via if via in ("user", "app") else None,
        }

    @staticmethod
    def from_arango_base_record(arango_base_record: dict) -> "Record":
        # Handle connectorName which might be missing for uploaded files
        conn_name_value = arango_base_record.get("connectorName")
        try:
            connector_name = (
                Connectors(conn_name_value)
                if conn_name_value is not None
                else Connectors.KNOWLEDGE_BASE
            )
        except ValueError:
            connector_name = Connectors.KNOWLEDGE_BASE

        parsed = Record(
            id=arango_base_record.get("id", arango_base_record.get("_key")),
            org_id=arango_base_record["orgId"],
            record_name=arango_base_record["recordName"],
            record_type=RecordType(arango_base_record["recordType"]),
            record_group_type=arango_base_record.get("recordGroupType"),
            external_revision_id=arango_base_record.get("externalRevisionId"),
            external_record_id=arango_base_record["externalRecordId"],
            external_record_group_id=arango_base_record.get("externalGroupId"),
            record_group_id=arango_base_record.get("recordGroupId"),
            source_attributes=parse_source_attributes(arango_base_record.get("sourceAttributes")),
            root_record_group_id=arango_base_record.get("rootRecordGroupId"),
            parent_external_record_id=arango_base_record.get("externalParentId"),
            version=arango_base_record["version"],
            origin=OriginTypes(arango_base_record["origin"]),
            connector_name=connector_name,
            stored_connector_name=conn_name_value,
            connector_id=arango_base_record.get("connectorId"),
            mime_type=arango_base_record.get("mimeType", MimeTypes.UNKNOWN.value),
            weburl=arango_base_record.get("webUrl"),
            created_at=arango_base_record.get("createdAtTimestamp"),
            incarnation_id=arango_base_record.get("incarnationId"),
            updated_at=arango_base_record.get("updatedAtTimestamp"),
            source_created_at=arango_base_record.get("sourceCreatedAtTimestamp"),
            source_updated_at=arango_base_record.get("sourceLastModifiedTimestamp"),
            processing_started_at=arango_base_record.get("processingStartedAt"),
            virtual_record_id=arango_base_record.get("virtualRecordId"),
            parsing_status=arango_base_record.get("parsingStatus", ProgressStatus.NOT_STARTED.value),
            **Record.progress_state_from_arango(arango_base_record),
            preview_renderable=arango_base_record.get("previewRenderable", True),
            is_shared=arango_base_record.get("isShared", False),
            is_vlm_ocr_processed=arango_base_record.get("isVLMOcrProcessed", False),
            is_dependent_node=arango_base_record.get("isDependentNode", False),
            parent_node_id=arango_base_record.get("parentNodeId"),
            hide_weburl=bool(arango_base_record.get("hideWeburl")),
            is_internal=arango_base_record.get("isInternal", False),
            is_placeholder=arango_base_record.get("isPlaceholder", False),

            edition_fields=edition_fields_of(arango_base_record),
            reason=arango_base_record.get("reason"),
            # Must round-trip: dropping this on read would silently reset a
            # node to OPEN on the next write, widening access rather than
            # narrowing it.
            access_rule=read_access_rule(arango_base_record),
            uploaded_by=arango_base_record.get("uploadedBy"),
            source_timestamp_origin=arango_base_record.get(SOURCE_TIMESTAMP_ORIGIN_FIELD),
            link_keys_digest=arango_base_record.get("linkKeysDigest"),
            link_refs_digest=arango_base_record.get("linkRefsDigest"),
            **Record.delete_state_from_arango(arango_base_record),
            **Record.stored_content_from_arango(arango_base_record),
            **Record.dates_from_arango(arango_base_record),
        )
        parsed._stored_run = {
            name: arango_base_record.get(name) for name in STORED_RUN_FIELDS if name in arango_base_record
        }
        return parsed

    def to_kafka_record(self) -> dict:
        raise NotImplementedError("Implement this method in the subclass")

def link_source_of(record: object) -> object:
    """The source name the link rule reads for a record: ``Record.link_source``, else a record-like object's own."""
    return record.link_source if isinstance(record, Record) else getattr(record, "connector_name", None)


def held_name(value: object) -> object:
    """The stored source name a record dict carries. A ``Connectors`` member comes from a model dump, which has lost the
    name the document held (a parser's knowledge-base default stands in for it), so it counts as none."""
    return None if isinstance(value, Connectors) else value


def parsed_connector(stored: object) -> Connectors:
    """The ``connector_name`` a parser gives a stored name: a missing or unknown one reads as the knowledge base so the
    record still loads. Pass ``stored`` as ``stored_connector_name`` too, or that default decides the link."""
    try:
        return Connectors(stored) if stored else Connectors.KNOWLEDGE_BASE
    except ValueError:
        return Connectors.KNOWLEDGE_BASE


class FileRecord(Record):
    is_file: bool
    extension: str | None = None
    path: str | None = None
    local_fs_relative_path: str | None = None
    etag: str | None = None
    ctag: str | None = None
    quick_xor_hash: str | None = None
    crc32_hash: str | None = None
    sha1_hash: str | None = None
    sha256_hash: str | None = None

    def to_llm_context(self, frontend_url: str | None = None, *, include_full_semantic: bool = True) -> str:
        """Returns formatted file-specific metadata for LLM context"""
        base = super().to_llm_context(frontend_url=frontend_url, include_full_semantic=include_full_semantic)
        lines = [base]

        specific_lines = []
        if self.extension:
            specific_lines.append(f"* Extension: {self.extension}")

        if specific_lines:
            lines.append("File Information:")
            lines.extend(specific_lines)

        return _context_block(*lines)

    def to_arango_record(self) -> dict:
        return {
            "_key": self.id,
            "orgId": self.org_id,
            "name": self.record_name,
            "isFile": self.is_file,
            "extension": self.extension,
            "etag": self.etag,
            "ctag": self.ctag,
            "md5Checksum": self.md5_hash,
            "quickXorHash": self.quick_xor_hash,
            "crc32Hash": self.crc32_hash,
            "sha1Hash": self.sha1_hash,
            "sha256Hash": self.sha256_hash,
            "path": self.path,
            "localFsRelativePath": self.local_fs_relative_path,
        }

    @staticmethod
    def from_arango_record(arango_base_file_record: dict, arango_base_record: dict) -> "FileRecord":
        # Handle connectorName which might be missing for KB uploaded files
        conn_name_value = arango_base_record.get("connectorName")
        try:
            connector_name = Connectors(conn_name_value) if conn_name_value else Connectors.KNOWLEDGE_BASE
        except ValueError:
            connector_name = Connectors.KNOWLEDGE_BASE

        return FileRecord(
            id=arango_base_record.get("id", arango_base_record.get("_key")),
            org_id=arango_base_record["orgId"],
            record_name=arango_base_record["recordName"],
            record_type=RecordType(arango_base_record["recordType"]),
            external_revision_id=arango_base_record.get("externalRevisionId"),
            external_record_id=arango_base_record["externalRecordId"],
            version=arango_base_record["version"],
            origin=OriginTypes(arango_base_record["origin"]),
            connector_name=connector_name,
            stored_connector_name=conn_name_value,
            connector_id=arango_base_record.get("connectorId"),
            mime_type=arango_base_record.get("mimeType", MimeTypes.UNKNOWN.value),
            weburl=arango_base_record.get("webUrl"),
            hide_weburl=bool(arango_base_record.get("hideWeburl")),
            external_record_group_id=arango_base_record.get("externalGroupId"),
            record_group_id=arango_base_record.get("recordGroupId"),
            source_attributes=parse_source_attributes(arango_base_record.get("sourceAttributes")),
            root_record_group_id=arango_base_record.get("rootRecordGroupId"),
            parent_external_record_id=arango_base_record.get("externalParentId"),
            created_at=arango_base_record["createdAtTimestamp"],
            updated_at=arango_base_record["updatedAtTimestamp"],
            source_created_at=arango_base_record.get("sourceCreatedAtTimestamp"),
            source_updated_at=arango_base_record.get("sourceLastModifiedTimestamp"),
            preview_renderable=arango_base_record.get("previewRenderable", True),
            is_dependent_node=arango_base_record.get("isDependentNode", False),
            parent_node_id=arango_base_record.get("parentNodeId"),
            is_internal=arango_base_record.get("isInternal", False),
            is_placeholder=arango_base_record.get("isPlaceholder", False),

            edition_fields=edition_fields_of(arango_base_record),
            is_file=arango_base_file_record.get("isFile", True),
            extension=arango_base_file_record.get("extension"),
            path=arango_base_file_record.get("path"),
            local_fs_relative_path=arango_base_file_record.get("localFsRelativePath"),
            etag=arango_base_file_record.get("etag"),
            ctag=arango_base_file_record.get("ctag"),
            quick_xor_hash=arango_base_file_record.get("quickXorHash"),
            crc32_hash=arango_base_file_record.get("crc32Hash"),
            sha1_hash=arango_base_file_record.get("sha1Hash"),
            sha256_hash=arango_base_file_record.get("sha256Hash"),
            virtual_record_id=arango_base_record.get("virtualRecordId"),
            access_rule=read_access_rule(arango_base_record),
            uploaded_by=arango_base_record.get("uploadedBy"),
            source_timestamp_origin=arango_base_record.get(SOURCE_TIMESTAMP_ORIGIN_FIELD),
            **Record.delete_state_from_arango(arango_base_record),
            # A file written before the record carried its own size keeps it on the file document.
            **Record.stored_content_from_arango(arango_base_record, file_size=arango_base_file_record.get("sizeInBytes")),
            **Record.dates_from_arango(arango_base_record),
            **Record.progress_state_from_arango(arango_base_record),
        )

    def to_kafka_record(self) -> dict:
        return {
            "recordId": self.id,
            "orgId": self.org_id,
            "recordName": self.record_name,
            "recordType": self.record_type.value,
            "externalRecordId": self.external_record_id,
            "version": self.version,
            "origin": self.origin.value,
            "connectorName": self.connector_name.value,
            "connectorId": self.connector_id,
            "mimeType": self.mime_type,
            "webUrl": self.weburl,
            "createdAtTimestamp": self.created_at,
            "updatedAtTimestamp": self.updated_at,
            "sourceCreatedAtTimestamp": self.source_created_at,
            "sourceLastModifiedTimestamp": self.source_updated_at,
            "extension": self.extension,
            "sizeInBytes": self.size_in_bytes,
            "signedUrl": self.signed_url,
            "signedUrlRoute": self.fetch_signed_url,
            "externalRevisionId": self.external_revision_id,
            "externalGroupId": self.external_record_group_id,
            "parentExternalRecordId": self.parent_external_record_id,
            "isFile": self.is_file,
            "storageDocumentId": self.storage_document_id,
        }

class MessageRecord(Record):
    """
    Generic message record for all messaging platforms (Slack, Teams, Discord, WhatsApp, etc.)

    Generic fields that apply across platforms:
    - thread_id: Thread/conversation identifier (platform-agnostic)
    - has_replies: True if this message is a thread parent with one or more replies
    - is_reply: True if this message record belongs to a thread (reply context)
    - mentioned_user_ids: list of mentioned user IDs
    - mentioned_group_ids: list of mentioned channel/group/room IDs (platform-agnostic)
    - is_edited: True if message was edited
    - author_id: User ID who sent the message (platform-agnostic)
    - author_email: Email of the user who sent the message
    """
    content: str | None = None  # In-memory only during sync; not persisted (streamed as blocks)
    thread_id: str | None = None
    has_replies: bool = False
    is_reply: bool = False
    # Whether the record is part of a thread at its source; None when this save did not read it, and then not written.
    # Kept apart from is_reply, which older records hold as a False they never read.
    in_thread: bool | None = None
    mentioned_user_ids: list[str] = Field(default_factory=list)
    mentioned_group_ids: list[str] = Field(default_factory=list)
    is_edited: bool = False
    author_id: str | None = None
    author_email: str | None = None
    # Burst tracking timestamps (string Slack ts values, e.g. "1620000000.000100")
    start_ts: str | None = None  # ts of the first message in the burst / thread
    end_ts: str | None = None    # ts of the last message in the burst / thread
    # Source user IDs of all users who authored messages in a burst/single record
    # Used by the processor to create INVOLVED_IN entity relations
    involved_user_source_ids: list[str] = Field(default_factory=list)
    # Who wrote the messages the record holds (a burst holds several writers), linked as AUTHORED_BY. None when
    # this save did not read them, so the stored author edges stay. Not stored on the record.
    authors: list[SourcePerson] | None = None
    # Whether any message the record holds carries a file, a web link, or an edit. None when this save did not decide it:
    # left out of the stored document, so a record saved before the flags existed reads as not known.
    has_attachments: bool | None = None
    has_links: bool | None = None
    has_edits: bool | None = None
    # Who posted the messages (HUMAN, APP or MIXED), and the posting apps' keys with their names at the same index;
    # [] for a record people wrote. Once read (``writers_read``, or a kind is set) all three are written, a None as
    # null: a burst re-saved with an app that names no key must not keep the apps an earlier save stored. Not read:
    # none is written and the stored ones stay.
    writer_kind: str | None = None
    app_ids: list[str] | None = None
    app_names: list[str] | None = None
    writers_read: bool = False

    def to_llm_context(self, frontend_url: str | None = None, *, include_full_semantic: bool = True) -> str:
        """Returns formatted message-specific metadata for LLM context"""
        base = super().to_llm_context(frontend_url=frontend_url, include_full_semantic=include_full_semantic)
        lines = [base]

        specific_lines = []

        if self.thread_id:
            specific_lines.append(f"* Thread ID: {self.thread_id}")
        if self.start_ts:
            dt = datetime.fromtimestamp(float(self.start_ts), tz=timezone.utc)
            start_iso = dt.isoformat().replace("+00:00", "Z")
            specific_lines.append(f"* Start Message ID: {start_iso}")
        if self.end_ts:
            dt = datetime.fromtimestamp(float(self.end_ts), tz=timezone.utc)
            end_iso = dt.isoformat().replace("+00:00", "Z")
            specific_lines.append(f"* End Message ID: {end_iso}")
        specific_lines.append(f"* Has Replies: {self.has_replies}")
        if self.is_reply:
            specific_lines.append("* Is Reply: True")
        if self.is_edited:
            specific_lines.append(f"* Edited: True")
        if specific_lines:
            lines.append("Message Details:")
            lines.extend(specific_lines)
        return _context_block(*lines)

    def to_arango_record(self) -> dict[str, Any]:
        return {
            "_key": self.id,
            "orgId": self.org_id,
            "threadId": self.thread_id,
            "hasReplies": self.has_replies,
            "isReply": self.is_reply,
            **({"inThread": self.in_thread} if self.in_thread is not None else {}),
            "isEdited": self.is_edited,
            "authorId": self.author_id,
            "authorEmail": self.author_email,
            # Burst / thread range timestamps
            "startTs": self.start_ts,
            "endTs": self.end_ts,
            # "involvedUserSourceIds": self.involved_user_source_ids,
            # Written only when read: a save that could not tell keeps the stored flag.
            **({"hasAttachments": self.has_attachments} if self.has_attachments is not None else {}),
            **({"hasLinks": self.has_links} if self.has_links is not None else {}),
            **({"hasEdits": self.has_edits} if self.has_edits is not None else {}),
            **({"writerKind": self.writer_kind, "appIds": self.app_ids if self.app_names is not None else None,
                "appNames": self.app_names if self.app_ids is not None else None}
               if self.writers_read or self.writer_kind is not None else {}),
        }

    @staticmethod
    def from_arango_record(message_doc: dict[str, Any], record_doc: dict[str, Any]) -> "MessageRecord":
        """Create MessageRecord from ArangoDB documents (records + messages collections)"""
        conn_name_value = record_doc.get("connectorName")
        try:
            connector_name = (
                Connectors(conn_name_value)
                if conn_name_value is not None
                else Connectors.KNOWLEDGE_BASE
            )
        except ValueError:
            connector_name = Connectors.KNOWLEDGE_BASE

        return MessageRecord(
            id=record_doc.get("id", record_doc.get("_key")),
            org_id=record_doc["orgId"],
            record_name=record_doc["recordName"],
            record_type=RecordType(record_doc["recordType"]),
            # Legacy message docs may still carry recordGroupType; base records do not.
            record_group_type=message_doc.get("recordGroupType"),
            external_record_id=record_doc["externalRecordId"],
            external_revision_id=record_doc.get("externalRevisionId"),
            external_record_group_id=record_doc.get("externalGroupId"),
            record_group_id=record_doc.get("recordGroupId"),
            source_attributes=parse_source_attributes(record_doc.get("sourceAttributes")),
            root_record_group_id=record_doc.get("rootRecordGroupId"),
            parent_external_record_id=record_doc.get("externalParentId"),
            version=record_doc["version"],
            origin=OriginTypes(record_doc["origin"]),
            connector_name=connector_name,
            stored_connector_name=conn_name_value,
            connector_id=record_doc.get("connectorId"),
            mime_type=record_doc.get("mimeType", MimeTypes.UNKNOWN.value),
            weburl=record_doc.get("webUrl"),
            hide_weburl=bool(record_doc.get("hideWeburl")),
            created_at=record_doc.get("createdAtTimestamp"),
            updated_at=record_doc.get("updatedAtTimestamp"),
            source_created_at=record_doc.get("sourceCreatedAtTimestamp"),
            source_updated_at=record_doc.get("sourceLastModifiedTimestamp"),
            virtual_record_id=record_doc.get("virtualRecordId"),
            is_dependent_node=record_doc.get("isDependentNode", False),
            parent_node_id=record_doc.get("parentNodeId", None),
            thread_id=message_doc.get("threadId"),
            has_replies=message_doc.get(
                "hasReplies", message_doc.get("isThreadParent", False)
            ),
            is_reply=message_doc.get("isReply", False),
            has_attachments=message_doc.get("hasAttachments"),
            has_links=message_doc.get("hasLinks"),
            has_edits=message_doc.get("hasEdits"),
            writer_kind=message_doc.get("writerKind"),
            app_ids=message_doc.get("appIds"),
            app_names=message_doc.get("appNames"),
            in_thread=message_doc.get("inThread"),
            is_edited=message_doc.get("isEdited", False),
            author_id=message_doc.get("authorId"),
            author_email=message_doc.get("authorEmail"),
            # Burst / thread range timestamps
            start_ts=message_doc.get("startTs"),
            end_ts=message_doc.get("endTs"),
            involved_user_source_ids=message_doc.get("involvedUserSourceIds", []),
            access_rule=read_access_rule(record_doc),
            **Record.delete_state_from_arango(record_doc),
            **Record.stored_content_from_arango(record_doc),
            **Record.dates_from_arango(record_doc),
            **Record.progress_state_from_arango(record_doc),
        )

    def to_kafka_record(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "recordId": self.id,
            "orgId": self.org_id,
            "recordName": self.record_name,
            "recordType": self.record_type.value,
            "connectorName": self.connector_name.value,
            "connectorId": self.connector_id,
            "mimeType": self.mime_type,
            "createdAtTimestamp": self.created_at,
            "updatedAtTimestamp": self.updated_at,
            "sourceCreatedAtTimestamp": self.source_created_at,
            "sourceLastModifiedTimestamp": self.source_updated_at,
        }
        return payload

class MailRecord(Record):
    subject: str | None = None
    from_email: str | None = None
    to_emails: list[str] | None = None
    cc_emails: list[str] | None = None
    bcc_emails: list[str] | None = None
    thread_id: str | None = None
    is_parent: bool = False
    internet_message_id: str | None = None
    conversation_index: str | None = None
    label_ids: list[str] | None = None
    # Shared mail fields (app.models.mail_fields); None is unknown and is never written.
    from_address: str | None = None
    from_domain: str | None = None
    to_addresses: list[str] | None = None
    cc_addresses: list[str] | None = None
    recipient_domains: list[str] | None = None
    has_attachments: bool | None = None
    is_draft: bool | None = None
    received_at_timestamp: int | None = None
    mailbox_id: str | None = None
    recipients_partial: bool | None = None
    # The mail's own state (app.models.mail_state); None is unknown. Not written to the store yet: the rule that
    # accepts them ships a release before any connector writes them, and a writer leaves out every None.
    is_read: bool | None = None
    flag_status: str | None = None
    importance: str | None = None
    attachment_names: list[str] | None = None
    list_id: str | None = None

    def to_llm_context(self, frontend_url: str | None = None, *, include_full_semantic: bool = True) -> str:
        """Returns formatted email-specific metadata for LLM context"""
        base = super().to_llm_context(frontend_url=frontend_url, include_full_semantic=include_full_semantic)
        lines = [base]

        specific_lines = []
        if self.subject:
            specific_lines.append(f"* Subject: {self.subject}")

        if self.from_email:
            specific_lines.append(f"* From: {self.from_email}")

        if self.to_emails:
            specific_lines.append(f"* To: {', '.join(self.to_emails)}")

        if self.cc_emails:
            specific_lines.append(f"* CC: {', '.join(self.cc_emails)}")

        if self.bcc_emails:
            specific_lines.append(f"* BCC: {', '.join(self.bcc_emails)}")

        if specific_lines:
            lines.append("Email Information:")
            lines.extend(specific_lines)

        return _context_block(*lines)

    def to_arango_record(self) -> dict:
        doc = {
            "_key": self.id,
            "threadId": self.thread_id or "",
            "isParent": self.is_parent,
            "subject": self.subject or "",
            "from": self.from_email or "",
            "to": self.to_emails or [],
            "cc": self.cc_emails or [],
            "bcc": self.bcc_emails or [],
            "messageIdHeader": self.internet_message_id,
            "webUrl": self.weburl or "",
            "conversationIndex": self.conversation_index,
            "labelIds": self.label_ids or [],
        }
        if writes_mail_fields(self.connector_name):
            for attribute, prop in MAIL_FIELD_PROPERTIES.items():
                value = getattr(self, attribute)
                if value is not None:
                    doc[prop] = value
        return doc


    def to_kafka_record(self) -> dict:
        return {
            "recordId": self.id,
            "orgId": self.org_id,
            "connectorName": self.connector_name.value,
            "connectorId": self.connector_id,
            "recordName": self.record_name,
            "recordType": self.record_type.value,
            "mimeType": self.mime_type,
            "subject": self.subject,
        }

    @staticmethod
    def from_arango_record(mail_doc: dict, record_doc: dict) -> "MailRecord":
        """Create MailRecord from ArangoDB documents (records + mails collections)"""
        conn_name_value = record_doc.get("connectorName")
        try:
            connector_name = Connectors(conn_name_value) if conn_name_value else Connectors.KNOWLEDGE_BASE
        except ValueError:
            connector_name = Connectors.KNOWLEDGE_BASE

        return MailRecord(
            id=record_doc.get("id", record_doc.get("_key")),
            org_id=record_doc["orgId"],
            record_name=record_doc["recordName"],
            record_type=RecordType(record_doc["recordType"]),
            external_record_id=record_doc["externalRecordId"],
            external_revision_id=record_doc.get("externalRevisionId"),
            external_record_group_id=record_doc.get("externalGroupId"),
            record_group_id=record_doc.get("recordGroupId"),
            source_attributes=parse_source_attributes(record_doc.get("sourceAttributes")),
            root_record_group_id=record_doc.get("rootRecordGroupId"),
            parent_external_record_id=record_doc.get("externalParentId"),
            version=record_doc["version"],
            origin=OriginTypes(record_doc["origin"]),
            connector_name=connector_name,
            stored_connector_name=conn_name_value,
            connector_id=record_doc.get("connectorId"),
            mime_type=record_doc.get("mimeType", MimeTypes.UNKNOWN.value),
            weburl=mail_doc.get("webUrl"),
            hide_weburl=bool(record_doc.get("hideWeburl")),
            created_at=record_doc.get("createdAtTimestamp"),
            updated_at=record_doc.get("updatedAtTimestamp"),
            source_created_at=record_doc.get("sourceCreatedAtTimestamp"),
            source_updated_at=record_doc.get("sourceLastModifiedTimestamp"),
            virtual_record_id=record_doc.get("virtualRecordId"),
            subject=mail_doc.get("subject"),
            from_email=mail_doc.get("from"),
            to_emails=mail_doc.get("to", []),
            cc_emails=mail_doc.get("cc", []),
            bcc_emails=mail_doc.get("bcc", []),
            thread_id=mail_doc.get("threadId"),
            is_parent=mail_doc.get("isParent", False),
            internet_message_id=mail_doc.get("messageIdHeader"),
            conversation_index=mail_doc.get("conversationIndex"),
            label_ids=mail_doc.get("labelIds", []),
            **{attribute: mail_doc.get(prop) for attribute, prop in MAIL_FIELD_PROPERTIES.items()},
            **{attribute: mail_doc.get(prop) for attribute, prop in MAIL_STATE_PROPERTIES.items()},
            access_rule=read_access_rule(record_doc),
            **Record.delete_state_from_arango(record_doc),
            **Record.stored_content_from_arango(record_doc),
            **Record.dates_from_arango(record_doc),
            **Record.progress_state_from_arango(record_doc),
        )

class WebpageRecord(Record):
    # None: the connector did not read the page's links on this save, so the stored ones are kept. A connector that
    # reads a page's body for links (Confluence) sets the list; every other webpage holds no links.
    related_external_records: list[RelatedExternalRecord] | None = Field(default=None, description="Related records the page names; None keeps the stored ones (not persisted)")
    # None: not read on this save, so the stored list is kept; [] is a known "no labels" (app.models.page_labels).
    labels: list[str] | None = Field(default=None, description="The page's global labels; None keeps the stored ones")
    # When the request that read ``labels`` was sent, epoch ms: set exactly when ``labels`` is, as the webpages rule holds.
    labels_read_at: int | None = Field(default=None, ge=0, strict=True, description="When the labels were read (epoch ms)")

    @model_validator(mode="after")
    def _labels_with_their_read_time(self) -> "WebpageRecord":
        """The webpages rule refuses labels without their read time and a read time without labels: refused here, where
        the record is built, rather than by the store on save."""
        if (self.labels is None) != (self.labels_read_at is None):
            raise ValueError("page labels and their read time go together")
        return self

    @field_validator("labels")
    @classmethod
    def _labels_within_the_rule(cls, labels: list[str] | None) -> list[str] | None:
        """The webpages rule refuses a repeated, empty or over-long label and a list over its bound; a list that breaks
        it is refused here, where it is built, rather than by the store on save."""
        if labels is None:
            return None
        kept = list(dict.fromkeys(labels))
        if len(kept) > PAGE_LABELS_STORED_MAX or any(not 1 <= len(name) <= PAGE_LABEL_MAX_LENGTH for name in kept):
            raise ValueError("page labels outside the webpages rule")
        return kept

    def to_kafka_record(self) -> dict:
        return {
            "recordId": self.id,
            "orgId": self.org_id,
            "recordName": self.record_name,
            "recordType": self.record_type.value,
            "connectorName": self.connector_name.value,
            "connectorId": self.connector_id,
            "mimeType": self.mime_type,
            "createdAtTimestamp": self.created_at,
            "updatedAtTimestamp": self.updated_at,
            "sourceCreatedAtTimestamp": self.source_created_at,
            "sourceLastModifiedTimestamp": self.source_updated_at,
            "signedUrl": self.signed_url,
            "signedUrlRoute": self.fetch_signed_url,
        }

    def to_arango_record(self) -> dict:
        return {
            "_key": self.id,
            "orgId": self.org_id,
            # The literal key lets the schema audit read it (tests/unit/schema/test_writer_payload_audit.py).
            **({"labels": list(self.labels), "labelsReadAt": self.labels_read_at} if self.labels is not None else {}),
        }

    @staticmethod
    def from_arango_record(webpage_doc: dict, record_doc: dict) -> "WebpageRecord":
        """Create WebpageRecord from ArangoDB documents (records + webpages collections)"""
        conn_name_value = record_doc.get("connectorName")
        try:
            connector_name = Connectors(conn_name_value) if conn_name_value else Connectors.KNOWLEDGE_BASE
        except ValueError:
            connector_name = Connectors.KNOWLEDGE_BASE

        stored_labels = (webpage_doc or {}).get(PAGE_LABELS_PROPERTY)
        read_at = (webpage_doc or {}).get(PAGE_LABELS_READ_AT_PROPERTY)
        if not isinstance(stored_labels, list) or isinstance(read_at, bool) or not isinstance(read_at, int) or read_at < 0:
            # A list whose read time is not stored is not known; loaded as neither, so a save of this record writes neither.
            stored_labels = read_at = None
        return WebpageRecord(
            id=record_doc.get("id", record_doc.get("_key")),
            org_id=record_doc["orgId"],
            record_name=record_doc["recordName"],
            record_type=RecordType(record_doc["recordType"]),
            external_record_id=record_doc["externalRecordId"],
            external_revision_id=record_doc.get("externalRevisionId"),
            external_record_group_id=record_doc.get("externalGroupId"),
            record_group_id=record_doc.get("recordGroupId"),
            source_attributes=parse_source_attributes(record_doc.get("sourceAttributes")),
            root_record_group_id=record_doc.get("rootRecordGroupId"),
            parent_external_record_id=record_doc.get("externalParentId"),
            version=record_doc["version"],
            origin=OriginTypes(record_doc["origin"]),
            connector_name=connector_name,
            stored_connector_name=conn_name_value,
            connector_id=record_doc.get("connectorId"),
            mime_type=record_doc.get("mimeType", MimeTypes.UNKNOWN.value),
            weburl=record_doc.get("webUrl"),
            hide_weburl=bool(record_doc.get("hideWeburl")),
            created_at=record_doc.get("createdAtTimestamp"),
            updated_at=record_doc.get("updatedAtTimestamp"),
            source_created_at=record_doc.get("sourceCreatedAtTimestamp"),
            source_updated_at=record_doc.get("sourceLastModifiedTimestamp"),
            virtual_record_id=record_doc.get("virtualRecordId"),
            preview_renderable=record_doc.get("previewRenderable", True),
            is_dependent_node=record_doc.get("isDependentNode", False),
            parent_node_id=record_doc.get("parentNodeId"),
            labels=stored_labels,
            labels_read_at=read_at,
            is_placeholder=record_doc.get("isPlaceholder", False),
            access_rule=read_access_rule(record_doc),
            edition_fields=edition_fields_of(record_doc),
            **Record.delete_state_from_arango(record_doc),
            **Record.stored_content_from_arango(record_doc),
            **Record.dates_from_arango(record_doc),
            **Record.progress_state_from_arango(record_doc),
        )

class LinkRecord(Record):
    """
    Link record for URLs and attachments.

    Fields:
    - url: The link URL (required)
    - title: Link title (optional)
    - is_public: Whether the link is publicly accessible (no auth required)
    - linked_record_id: Internal record ID of a record that has the same weburl (optional)
    """
    url: str
    title: str | None = None
    is_public: LinkPublicStatus = Field(description="Link public accessibility status")
    linked_record_id: str | None = Field(default=None, description="Internal record ID of linked record with same weburl")

    def to_llm_context(self, frontend_url: str | None = None, *, include_full_semantic: bool = True) -> str:
        """Returns formatted link-specific metadata for LLM context"""
        base = super().to_llm_context(frontend_url=frontend_url, include_full_semantic=include_full_semantic)
        lines = [base]

        specific_lines = []
        if self.url:
            specific_lines.append(f"* URL: {self.url}")

        if self.title:
            specific_lines.append(f"* Title: {self.title}")

        if self.is_public:
            public_status = self.is_public.value if isinstance(self.is_public, Enum) else self.is_public
            specific_lines.append(f"* Public Access: {public_status}")

        if self.linked_record_id:
            specific_lines.append(f"* Linked Record ID: {self.linked_record_id}")

        if specific_lines:
            lines.append("Link Information:")
            lines.extend(specific_lines)

        return _context_block(*lines)

    def to_kafka_record(self) -> dict:
        return {
            "recordId": self.id,
            "orgId": self.org_id,
            "recordName": self.record_name,
            "recordType": self.record_type.value,
            "connectorName": self.connector_name.value,
            "connectorId": self.connector_id,
            "mimeType": self.mime_type,
            "createdAtTimestamp": self.created_at,
            "updatedAtTimestamp": self.updated_at,
            "sourceCreatedAtTimestamp": self.source_created_at,
            "sourceLastModifiedTimestamp": self.source_updated_at,
            "signedUrl": self.signed_url,
            "signedUrlRoute": self.fetch_signed_url,
            "webUrl": self.weburl,
        }

    def to_arango_record(self) -> dict:
        return {
            "_key": self.id,
            "orgId": self.org_id,
            "url": self.url,
            "title": self.title,
            "isPublic": self.is_public.value,
            "linkedRecordId": self.linked_record_id,
        }

    @staticmethod
    def from_arango_record(link_doc: dict, record_doc: dict) -> "LinkRecord":
        """Create LinkRecord from ArangoDB documents (records + links collections)"""
        conn_name_value = record_doc.get("connectorName")
        try:
            connector_name = Connectors(conn_name_value) if conn_name_value else Connectors.KNOWLEDGE_BASE
        except ValueError:
            connector_name = Connectors.KNOWLEDGE_BASE

        return LinkRecord(
            id=record_doc.get("id", record_doc.get("_key")),
            org_id=record_doc["orgId"],
            record_name=record_doc["recordName"],
            record_type=RecordType(record_doc["recordType"]),
            external_record_id=record_doc["externalRecordId"],
            external_revision_id=record_doc.get("externalRevisionId"),
            external_record_group_id=record_doc.get("externalGroupId"),
            record_group_id=record_doc.get("recordGroupId"),
            source_attributes=parse_source_attributes(record_doc.get("sourceAttributes")),
            root_record_group_id=record_doc.get("rootRecordGroupId"),
            parent_external_record_id=record_doc.get("externalParentId"),
            version=record_doc["version"],
            origin=OriginTypes(record_doc["origin"]),
            connector_name=connector_name,
            stored_connector_name=conn_name_value,
            connector_id=record_doc.get("connectorId"),
            mime_type=record_doc.get("mimeType", MimeTypes.UNKNOWN.value),
            weburl=record_doc.get("webUrl"),
            hide_weburl=bool(record_doc.get("hideWeburl")),
            created_at=record_doc.get("createdAtTimestamp"),
            updated_at=record_doc.get("updatedAtTimestamp"),
            source_created_at=record_doc.get("sourceCreatedAtTimestamp"),
            source_updated_at=record_doc.get("sourceLastModifiedTimestamp"),
            virtual_record_id=record_doc.get("virtualRecordId"),
            url=link_doc["url"],
            title=link_doc.get("title"),
            is_public=LinkPublicStatus(link_doc.get("isPublic", "unknown")),
            linked_record_id=link_doc.get("linkedRecordId"),
            preview_renderable=record_doc.get("previewRenderable", True),
            is_dependent_node=record_doc.get("isDependentNode", False),
            parent_node_id=record_doc.get("parentNodeId"),
            access_rule=read_access_rule(record_doc),
            **Record.delete_state_from_arango(record_doc),
            **Record.stored_content_from_arango(record_doc),
            **Record.dates_from_arango(record_doc),
            **Record.progress_state_from_arango(record_doc),
        )

class CommentRecord(Record):
    """
    Comment record for page comments (footer and inline).

    Fields:
    - author_source_id: User accountId who created the comment
    - resolution_status: Status of the comment (e.g., "resolved", "open", None)
    - comment_selection: For inline comments, the original text selection (HTML)
    """
    author_source_id: str
    resolution_status: str | None = None
    comment_selection: str | None = None

    def to_llm_context(self, frontend_url: str | None = None, *, include_full_semantic: bool = True) -> str:
        """Returns formatted comment-specific metadata for LLM context"""
        base = super().to_llm_context(frontend_url=frontend_url, include_full_semantic=include_full_semantic)
        lines = [base]

        specific_lines = []
        if self.resolution_status:
            specific_lines.append(f"* Resolution Status: {self.resolution_status}")

        if specific_lines:
            lines.append("Comment Information:")
            lines.extend(specific_lines)

        return _context_block(*lines)

    def to_kafka_record(self) -> dict:
        return {
            "recordId": self.id,
            "orgId": self.org_id,
            "recordName": self.record_name,
            "recordType": self.record_type.value,
            "connectorName": self.connector_name.value,
            "connectorId": self.connector_id,
            "mimeType": self.mime_type,
            "createdAtTimestamp": self.created_at,
            "updatedAtTimestamp": self.updated_at,
            "sourceCreatedAtTimestamp": self.source_created_at,
            "sourceLastModifiedTimestamp": self.source_updated_at,
        }

    def to_arango_record(self) -> dict:
        return {
            "_key": self.id,
            "authorSourceId": self.author_source_id,
            "resolutionStatus": self.resolution_status,
            "commentSelection": self.comment_selection,
        }

    @staticmethod
    def from_arango_record(comment_doc: dict, record_doc: dict) -> "CommentRecord":
        """Create CommentRecord from ArangoDB documents (records + comments collections)"""
        conn_name_value = record_doc.get("connectorName")
        try:
            connector_name = Connectors(conn_name_value) if conn_name_value else Connectors.KNOWLEDGE_BASE
        except ValueError:
            connector_name = Connectors.KNOWLEDGE_BASE

        return CommentRecord(
            id=record_doc.get("id", record_doc.get("_key")),
            org_id=record_doc["orgId"],
            record_name=record_doc["recordName"],
            record_type=RecordType(record_doc["recordType"]),
            external_record_id=record_doc["externalRecordId"],
            external_revision_id=record_doc.get("externalRevisionId"),
            external_record_group_id=record_doc.get("externalGroupId"),
            record_group_id=record_doc.get("recordGroupId"),
            source_attributes=parse_source_attributes(record_doc.get("sourceAttributes")),
            root_record_group_id=record_doc.get("rootRecordGroupId"),
            parent_external_record_id=record_doc.get("externalParentId"),
            version=record_doc["version"],
            origin=OriginTypes(record_doc["origin"]),
            connector_name=connector_name,
            stored_connector_name=conn_name_value,
            connector_id=record_doc.get("connectorId"),
            mime_type=record_doc.get("mimeType", MimeTypes.UNKNOWN.value),
            weburl=record_doc.get("webUrl"),
            hide_weburl=bool(record_doc.get("hideWeburl")),
            created_at=record_doc.get("createdAtTimestamp"),
            updated_at=record_doc.get("updatedAtTimestamp"),
            source_created_at=record_doc.get("sourceCreatedAtTimestamp"),
            source_updated_at=record_doc.get("sourceLastModifiedTimestamp"),
            virtual_record_id=record_doc.get("virtualRecordId"),
            preview_renderable=record_doc.get("previewRenderable", True),
            is_dependent_node=record_doc.get("isDependentNode", False),
            parent_node_id=record_doc.get("parentNodeId"),
            author_source_id=comment_doc.get("authorSourceId") or comment_doc.get("authorId") or "unknown",
            resolution_status=comment_doc.get("resolutionStatus"),
            comment_selection=comment_doc.get("commentSelection"),
            access_rule=read_access_rule(record_doc),
            **Record.delete_state_from_arango(record_doc),
            **Record.stored_content_from_arango(record_doc),
            **Record.dates_from_arango(record_doc),
            **Record.progress_state_from_arango(record_doc),
        )

# How a ticket's source is named beside its own status name ("Status: NEW
# (Jira: Backlog)").
_SOURCE_STATUS_LABELS: dict[Connectors, str] = {
    Connectors.GITHUB: "GitHub",
    Connectors.GITHUB_TEAMS: "GitHub",
    Connectors.JIRA: "Jira",
    Connectors.JIRA_PERSONAL: "Jira",
    Connectors.JIRA_CLOUD_PERSONAL: "Jira",
    Connectors.JIRA_DATA_CENTER: "Jira",
    Connectors.JIRA_DATA_CENTER_PERSONAL: "Jira",
    Connectors.ZENDESK: "Zendesk",
}


class TicketRecord(Record):
    status: Status | str | None = None
    # The status name as the source tool shows it (Jira's "Backlog"), kept
    # beside `status`, which the value mapper normalises ("Backlog" -> NEW).
    source_status: str | None = None
    priority: Priority | str | None = None
    type: ItemType | str | None = None
    delivery_status: DeliveryStatus | str | None = None
    assignee: str | None = None
    reporter_email: str | None = None
    assignee_email: str | None = None
    reporter_name: str | None = None
    creator_email: str | None = None
    creator_name: str | None = None
    # Connector-provided timestamps for when relationships were established
    assignee_source_timestamp: int | None = None
    creator_source_timestamp: int | None = None
    reporter_source_timestamp: int | None = None
    labels: list[str] | None = Field(default_factory=list)
    # The source's milestone (GitHub), by its title: often the release an item is aimed at.
    milestone: str | None = None
    is_email_hidden: bool = False # this means reporters, assignees... emails are hidden and represents connector's native id
    assignee_source_id: list[str] | None = Field(default_factory=list) # this means reporters  source ids in the connector system
    reporter_source_id:str | None=None
    # Source ids above that are not the source's account id (see ``SourcePerson.is_account_id``). Set by the connector
    # for the write it is making; never stored.
    local_source_ids: frozenset[str] = Field(default_factory=frozenset, exclude=True, repr=False)
    # Epoch ms the ticket was resolved or closed in the source (Jira's
    # resolution date, GitHub's and GitLab's closed_at); None while open.
    resolved_at: int | None = None
    # Epoch ms of midnight UTC on the due date: a calendar date, no time.
    due_date: int | None = None
    # The source's own category when it has one; None lets the normalised
    # status decide when the record is stored.
    state_category: StateCategory | None = None
    # Jira fix versions, by name.
    fix_versions: list[str] | None = Field(default_factory=list)
    # Functional areas the source files it under (Jira components), by name.
    components: list[str] | None = Field(default_factory=list)
    # Timeboxes it was scheduled in (Jira sprints, Linear cycles), the current one first.
    iterations: list[str] | None = Field(default_factory=list)
    # The external record ids of those timeboxes' ITERATION records, in the same order: names can repeat (two
    # sprints of one name), the ids cannot. Empty where the connector does not record them.
    iteration_ids: list[str] | None = Field(default_factory=list)
    # The source's size estimate (story points, Linear estimate).
    story_points: float | None = None

    def _status_value(self) -> str | None:
        if not self.status:
            return None
        return self.status.value if isinstance(self.status, Enum) else str(self.status)

    def _resolved_word(self) -> str:
        """"closed" for a ticket closed without being done, else "resolved"."""
        status_val = (self._status_value() or "").upper()
        return "closed" if status_val in (Status.CLOSED.value, Status.CANCELLED.value) else "resolved"

    def status_summary(self) -> str | None:
        parts: list[str] = []
        status_val = self._status_value()
        if status_val:
            parts.append(f"{status_val}{self._source_status_suffix(status_val)}")
        if self.resolved_at:
            parts.append(f"{self._resolved_word()} {format_day_for_llm(self.resolved_at)}")
        elif self.due_date:
            parts.append(f"due {format_day_for_llm(self.due_date, calendar_date=True)}")
        assignee = self.assignee or self.assignee_email
        if assignee:
            parts.append(f"assignee {assignee}")
        priority_val = self.priority.value if isinstance(self.priority, Enum) else self.priority
        if priority_val and priority_val != Priority.UNKNOWN.value:
            parts.append(f"priority {priority_val}")
        return ", ".join(parts) or None

    def to_llm_context(self, frontend_url: str | None = None, *, include_full_semantic: bool = True) -> str:
        """Returns formatted ticket-specific metadata for LLM context"""
        base = super().to_llm_context(frontend_url=frontend_url, include_full_semantic=include_full_semantic)
        lines = [base]

        specific_lines = []
        status_val = self._status_value()
        if status_val:
            specific_lines.append(f"* Status: {status_val}{self._source_status_suffix(status_val)}")

        # The labels Jira's live fields use (field_registry.SYSTEM_FIELD_LABELS),
        # so a fetch that adds them live keeps one line each, not two.
        if self.resolved_at:
            specific_lines.append(f"* Resolved: {format_day_for_llm(self.resolved_at)}")

        if self.due_date:
            specific_lines.append(f"* Due Date: {format_day_for_llm(self.due_date, calendar_date=True)}")

        if self.priority:
            priority_val = self.priority.value if isinstance(self.priority, Enum) else self.priority
            specific_lines.append(f"* Priority: {priority_val}")

        if self.type:
            type_val = self.type.value if isinstance(self.type, Enum) else self.type
            specific_lines.append(f"* Type: {type_val}")

        if self.assignee or self.assignee_email:
            specific_lines.append(f"* Assignee: {self._format_person(self.assignee, self.assignee_email)}")

        if self.delivery_status:
            delivery_val = self.delivery_status.value if isinstance(self.delivery_status, Enum) else self.delivery_status
            specific_lines.append(f"* Delivery Status: {delivery_val}")

        if self.reporter_name or self.reporter_email:
            specific_lines.append(f"* Reporter: {self._format_person(self.reporter_name, self.reporter_email)}")

        if self.creator_name or self.creator_email:
            specific_lines.append(f"* Creator: {self._format_person(self.creator_name, self.creator_email)}")

        if self.labels:
            specific_lines.append(f"* Labels: {', '.join(self.labels)}")

        if self.milestone:
            specific_lines.append(f"* Milestone: {self.milestone}")

        # The labels Jira's live fields use (field_registry.SYSTEM_FIELD_LABELS),
        # so a fetch that adds them live keeps one line each.
        if self.fix_versions:
            specific_lines.append(f"* Fix Versions: {', '.join(self.fix_versions)}")
        if self.components:
            specific_lines.append(f"* Components: {', '.join(self.components)}")
        if self.iterations:
            specific_lines.append(f"* Sprint: {', '.join(self.iterations)}")
        if self.story_points is not None:
            specific_lines.append(f"* Story Points: {self.story_points:g}")
        category = state_category_of(self.status, self.state_category)
        if category:
            specific_lines.append(f"* State category: {category.replace('_', ' ')}")

        if specific_lines:
            lines.append("Ticket Information:")
            lines.extend(specific_lines)

        return _context_block(*lines)

    def _source_status_suffix(self, status_val: str) -> str:
        """`` (Jira: Backlog)`` when the source's own status name says more.

        The normalised status alone misleads: Jira's "Backlog" and "To Do" are
        both stored as NEW, and "In Review" and "Testing" both as QA, so a
        reader asked for an issue's status would answer "NEW" where Jira says
        "Backlog". Left out when the two differ only in case or spacing
        ("In Progress" / IN_PROGRESS).
        """
        if not self.source_status:
            return ""

        def _norm(value: str) -> str:
            return " ".join(value.replace("_", " ").replace("-", " ").lower().split())

        if _norm(self.source_status) == _norm(status_val):
            return ""
        source = _SOURCE_STATUS_LABELS.get(self.connector_name, "source")
        return f" ({source}: {self.source_status})"

    async def to_llm_context_with_live_fields(
        self,
        frontend_url: str | None = None,
        config_service: Any = None,
        readable_issue_ids: Callable[[str, set[str], set[str]], Awaitable[set[str]]] | None = None,
        public_only_for: Callable[[str], Awaitable[bool]] | None = None,
    ) -> str:
        """Return ticket LLM context with live Jira fields when connector is Jira Cloud/DC.

        ``readable_issue_ids(connector_id, issue_ids, only_linked)`` gives the issues the viewer may read.
        """
        base = self.to_llm_context(frontend_url=frontend_url)
        if not config_service:
            return base
        try:
            from app.connectors.sources.atlassian.jira.enrichment.service import (
                enrich_ticket_llm_context,
                is_jira_connector,
            )
            if not is_jira_connector(self.connector_name):
                return base
            return await enrich_ticket_llm_context(
                base, self, config_service, readable_issue_ids, public_only_for
            )
        except Exception:
            return base

    def to_arango_record(self) -> dict:
        def _get_value(field_value: Enum | str | None) -> str | None:
            """Extract string value from enum or return original string"""
            if field_value is None:
                return None
            if isinstance(field_value, Enum):
                return field_value.value
            return str(field_value)

        return {
            "_key": self.id,
            "orgId": self.org_id,
            "status": _get_value(self.status),
            "sourceStatus": self.source_status,
            "priority": _get_value(self.priority),
            "type": _get_value(self.type),
            "deliveryStatus": _get_value(self.delivery_status),
            "assignee": self.assignee,
            "reporterEmail": self.reporter_email,
            "reporterName": self.reporter_name,
            "assigneeEmail": self.assignee_email,
            "creatorEmail": self.creator_email,
            "creatorName": self.creator_name,
            "assigneeSourceTimestamp": self.assignee_source_timestamp,
            "creatorSourceTimestamp": self.creator_source_timestamp,
            "reporterSourceTimestamp": self.reporter_source_timestamp,
            "labels":self.labels ,
            "milestone": self.milestone,
            "assignee_source_id": self.assignee_source_id ,
            "reporter_source_id": self.reporter_source_id,
            "is_email_hidden": self.is_email_hidden,
            "resolvedAtTimestamp": self.resolved_at,
            "dueDateTimestamp": self.due_date,
            "stateCategory": state_category_of(self.status, self.state_category),
            "fixVersions": self.fix_versions or [],
            "components": self.components or [],
            "iterations": self.iterations or [],
            "iterationIds": self.iteration_ids or [],
            "storyPoints": self.story_points,
        }

    @staticmethod
    def _safe_enum_parse(value: str | None, enum_class: builtins.type[EnumType]) -> EnumType | str | None:
        """Safely parse enum value, returning original string if invalid (preserves connector-specific values)"""
        if not value:
            return None
        try:
            return enum_class(value)
        except (ValueError, KeyError):
            # If value doesn't match enum, try to find by value (case-insensitive)
            value_upper = value.upper()
            for enum_item in enum_class:
                if enum_item.value.upper() == value_upper:
                    return enum_item
            # If still no match, return original value instead of UNKNOWN to preserve connector-specific values
            return value

    @staticmethod
    def fields_from_arango(ticket_doc: dict) -> dict[str, Any]:
        """The ticket's own fields from its tickets document; every path that
        rebuilds a ticket from the store reads them here, so none drops one."""
        return {
            "status": TicketRecord._safe_enum_parse(ticket_doc.get("status"), Status),
            "source_status": ticket_doc.get("sourceStatus"),
            "priority": TicketRecord._safe_enum_parse(ticket_doc.get("priority"), Priority),
            "type": TicketRecord._safe_enum_parse(ticket_doc.get("type"), ItemType),
            "delivery_status": TicketRecord._safe_enum_parse(ticket_doc.get("deliveryStatus"), DeliveryStatus),
            "assignee": ticket_doc.get("assignee"),
            "reporter_email": ticket_doc.get("reporterEmail"),
            "assignee_email": ticket_doc.get("assigneeEmail"),
            "reporter_name": ticket_doc.get("reporterName"),
            "creator_email": ticket_doc.get("creatorEmail"),
            "creator_name": ticket_doc.get("creatorName"),
            "assignee_source_timestamp": ticket_doc.get("assigneeSourceTimestamp"),
            "creator_source_timestamp": ticket_doc.get("creatorSourceTimestamp"),
            "reporter_source_timestamp": ticket_doc.get("reporterSourceTimestamp"),
            "labels": ticket_doc.get("labels"),
            "milestone": ticket_doc.get("milestone"),
            # With it lost, the email fields (then the source's user ids) read as emails.
            "is_email_hidden": bool(ticket_doc.get("is_email_hidden", False)),
            "assignee_source_id": ticket_doc.get("assignee_source_id") or [],
            "reporter_source_id": ticket_doc.get("reporter_source_id"),
            "resolved_at": ticket_doc.get("resolvedAtTimestamp"),
            "due_date": ticket_doc.get("dueDateTimestamp"),
            "state_category": ticket_doc.get("stateCategory"),
            "fix_versions": ticket_doc.get("fixVersions") or [],
            "components": ticket_doc.get("components") or [],
            "iterations": ticket_doc.get("iterations") or [],
            "iteration_ids": ticket_doc.get("iterationIds") or [],
            "story_points": ticket_doc.get("storyPoints"),
        }

    @staticmethod
    def from_arango_record(ticket_doc: dict, record_doc: dict) -> "TicketRecord":
        """Create TicketRecord from ArangoDB documents (records + tickets collections)"""
        conn_name_value = record_doc.get("connectorName")
        try:
            connector_name = Connectors(conn_name_value) if conn_name_value else Connectors.KNOWLEDGE_BASE
        except ValueError:
            connector_name = Connectors.KNOWLEDGE_BASE

        return TicketRecord(
            id=record_doc.get("id", record_doc.get("_key")),
            org_id=record_doc["orgId"],
            record_name=record_doc["recordName"],
            record_type=RecordType(record_doc["recordType"]),
            external_record_id=record_doc["externalRecordId"],
            external_revision_id=record_doc.get("externalRevisionId"),
            external_record_group_id=record_doc.get("externalGroupId"),
            record_group_id=record_doc.get("recordGroupId"),
            source_attributes=parse_source_attributes(record_doc.get("sourceAttributes")),
            root_record_group_id=record_doc.get("rootRecordGroupId"),
            parent_external_record_id=record_doc.get("externalParentId"),
            version=record_doc["version"],
            origin=OriginTypes(record_doc["origin"]),
            connector_name=connector_name,
            stored_connector_name=conn_name_value,
            connector_id=record_doc.get("connectorId"),
            mime_type=record_doc.get("mimeType", MimeTypes.UNKNOWN.value),
            weburl=record_doc.get("webUrl"),
            hide_weburl=bool(record_doc.get("hideWeburl")),
            created_at=record_doc.get("createdAtTimestamp"),
            updated_at=record_doc.get("updatedAtTimestamp"),
            source_created_at=record_doc.get("sourceCreatedAtTimestamp"),
            source_updated_at=record_doc.get("sourceLastModifiedTimestamp"),
            virtual_record_id=record_doc.get("virtualRecordId"),
            preview_renderable=record_doc.get("previewRenderable", True),
            is_dependent_node=record_doc.get("isDependentNode", False),
            parent_node_id=record_doc.get("parentNodeId"),
            is_placeholder=record_doc.get("isPlaceholder", False),

            edition_fields=edition_fields_of(record_doc),
            **TicketRecord.fields_from_arango(ticket_doc),
            access_rule=read_access_rule(record_doc),
            **Record.delete_state_from_arango(record_doc),
            **Record.stored_content_from_arango(record_doc),
            **Record.dates_from_arango(record_doc),
            **Record.progress_state_from_arango(record_doc),
        )

    def to_kafka_record(self) -> dict:

        return {
            "recordId": self.id,
            "orgId": self.org_id,
            "recordName": self.record_name,
            "recordType": self.record_type.value,
            "connectorName": self.connector_name.value,
            "connectorId": self.connector_id,
            "mimeType": self.mime_type,
            "createdAtTimestamp": self.created_at,
            "updatedAtTimestamp": self.updated_at,
            "signedUrl": self.signed_url,
            "signedUrlRoute": self.fetch_signed_url,
            "origin": self.origin.value,
            "webUrl": self.weburl,
            "sourceCreatedAtTimestamp": self.source_created_at,
            "sourceLastModifiedTimestamp": self.source_updated_at,
        }

_PROJECT_KIND_LABELS = {RecordType.RELEASE: "Release", RecordType.ITERATION: "Iteration"}


class ProjectRecord(Record):
    """A project, or a release or iteration (record type RELEASE / ITERATION), which carry the same fields."""
    status: str | None = None
    priority: str | None = None
    lead_id: str | None = None
    lead_name: str | None = None
    lead_email: str | None = None
    # As the source reports it (Linear's project health); None when it has none.
    health: DeliveryStatus | str | None = None
    # Share of the project's work done, 0 to 1, as the source computes it.
    progress: float | None = None
    # Epoch ms; the target is a calendar date (midnight UTC).
    start_date: int | None = None
    target_date: int | None = None
    completed_at: int | None = None
    # The source's own category, else None.
    state_category: StateCategory | None = None

    def _health_value(self) -> str | None:
        if not self.health:
            return None
        return self.health.value if isinstance(self.health, Enum) else str(self.health)

    def status_summary(self) -> str | None:
        parts = [str(self.status)] if self.status else []
        health = self._health_value()
        if health and health != DeliveryStatus.UNKNOWN.value:
            parts.append(f"health {health}")
        if self.progress is not None:
            parts.append(f"{round(self.progress * 100)}% done")
        if self.completed_at:
            parts.append(f"completed {format_day_for_llm(self.completed_at)}")
        elif self.target_date:
            parts.append(f"target {format_day_for_llm(self.target_date, calendar_date=True)}")
        return ", ".join(parts) or None

    def to_llm_context(self, frontend_url: str | None = None, *, include_full_semantic: bool = True) -> str:
        """Returns formatted project-specific metadata for LLM context"""
        base = super().to_llm_context(frontend_url=frontend_url, include_full_semantic=include_full_semantic)
        lines = [base]

        specific_lines = []
        if self.status:
            specific_lines.append(f"* Status: {self.status}")
        health = self._health_value()
        if health:
            specific_lines.append(f"* Health: {health}")
        if self.progress is not None:
            specific_lines.append(f"* Progress: {round(self.progress * 100)}% done")
        if self.start_date:
            specific_lines.append(f"* Start date: {format_day_for_llm(self.start_date, calendar_date=True)}")
        if self.target_date:
            specific_lines.append(f"* Target date: {format_day_for_llm(self.target_date, calendar_date=True)}")
        if self.completed_at:
            specific_lines.append(f"* Completed: {format_day_for_llm(self.completed_at)}")

        if self.priority:
            specific_lines.append(f"* Priority: {self.priority}")

        if self.lead_name or self.lead_email:
            specific_lines.append(f"* Lead: {self._format_person(self.lead_name, self.lead_email)}")

        if specific_lines:
            lines.append(f"{_PROJECT_KIND_LABELS.get(self.record_type, 'Project')} Information:")
            lines.extend(specific_lines)

        return _context_block(*lines)

    def to_arango_record(self) -> dict:
        return {
            "_key": self.id,
            "orgId": self.org_id,
            "status": self.status,
            "priority": self.priority,
            "leadId": self.lead_id,
            "leadName": self.lead_name,
            "leadEmail": self.lead_email,
            "health": self._health_value(),
            "progress": self.progress,
            "startDateTimestamp": self.start_date,
            "targetDateTimestamp": self.target_date,
            "completedAtTimestamp": self.completed_at,
            "stateCategory": state_category_of(None, self.state_category),
        }

    @staticmethod
    def fields_from_arango(project_doc: dict) -> dict[str, Any]:
        """The project's own fields from its projects document; every path that
        rebuilds a project from the store reads them here, so none drops one."""
        return {
            "status": project_doc.get("status"),
            "priority": project_doc.get("priority"),
            "lead_id": project_doc.get("leadId"),
            "lead_name": project_doc.get("leadName"),
            "lead_email": project_doc.get("leadEmail"),
            "health": project_doc.get("health"),
            "progress": project_doc.get("progress"),
            "start_date": project_doc.get("startDateTimestamp"),
            "target_date": project_doc.get("targetDateTimestamp"),
            "completed_at": project_doc.get("completedAtTimestamp"),
            "state_category": project_doc.get("stateCategory"),
        }

    @staticmethod
    def from_arango_record(project_doc: dict, record_doc: dict) -> "ProjectRecord":
        """Create ProjectRecord from ArangoDB documents (records + projects collections)"""
        conn_name_value = record_doc.get("connectorName")
        try:
            connector_name = Connectors(conn_name_value) if conn_name_value else Connectors.KNOWLEDGE_BASE
        except ValueError:
            connector_name = Connectors.KNOWLEDGE_BASE

        return ProjectRecord(
            id=record_doc.get("id", record_doc.get("_key")),
            org_id=record_doc["orgId"],
            record_name=record_doc["recordName"],
            record_type=RecordType(record_doc["recordType"]),
            external_record_id=record_doc["externalRecordId"],
            external_revision_id=record_doc.get("externalRevisionId"),
            external_record_group_id=record_doc.get("externalGroupId"),
            record_group_id=record_doc.get("recordGroupId"),
            source_attributes=parse_source_attributes(record_doc.get("sourceAttributes")),
            root_record_group_id=record_doc.get("rootRecordGroupId"),
            parent_external_record_id=record_doc.get("externalParentId"),
            version=record_doc["version"],
            origin=OriginTypes(record_doc["origin"]),
            connector_name=connector_name,
            stored_connector_name=conn_name_value,
            connector_id=record_doc.get("connectorId"),
            mime_type=record_doc.get("mimeType", MimeTypes.UNKNOWN.value),
            weburl=record_doc.get("webUrl"),
            hide_weburl=bool(record_doc.get("hideWeburl")),
            created_at=record_doc.get("createdAtTimestamp"),
            updated_at=record_doc.get("updatedAtTimestamp"),
            source_created_at=record_doc.get("sourceCreatedAtTimestamp"),
            source_updated_at=record_doc.get("sourceLastModifiedTimestamp"),
            virtual_record_id=record_doc.get("virtualRecordId"),
            preview_renderable=record_doc.get("previewRenderable", True),
            is_dependent_node=record_doc.get("isDependentNode", False),
            parent_node_id=record_doc.get("parentNodeId"),
            is_placeholder=record_doc.get("isPlaceholder", False),

            edition_fields=edition_fields_of(record_doc),
            **ProjectRecord.fields_from_arango(project_doc),
            access_rule=read_access_rule(record_doc),
            **Record.delete_state_from_arango(record_doc),
            **Record.stored_content_from_arango(record_doc),
            **Record.dates_from_arango(record_doc),
            **Record.progress_state_from_arango(record_doc),
        )

    def to_kafka_record(self) -> dict:
        return {
            "recordId": self.id,
            "orgId": self.org_id,
            "recordName": self.record_name,
            "recordType": self.record_type.value,
            "connectorName": self.connector_name.value,
            "connectorId": self.connector_id,
            "mimeType": self.mime_type,
            "createdAtTimestamp": self.created_at,
            "updatedAtTimestamp": self.updated_at,
            "signedUrl": self.signed_url,
            "signedUrlRoute": self.fetch_signed_url,
            "origin": self.origin.value,
            "webUrl": self.weburl,
            "sourceCreatedAtTimestamp": self.source_created_at,
            "sourceLastModifiedTimestamp": self.source_updated_at,
        }


class ProductRecord(Record):
    """Record class for products with Name, ProductCode, ProductFamily."""

    product_code: str | None = Field(default=None, description="Product code")
    product_family: str | None = Field(default=None, description="Product family")
    is_active: bool | None = Field(default=None, description="Whether the product is active")
    sku: str | None = Field(default=None, description="Stock keeping unit")
    list_price: float | None = Field(default=None, description="Standard list price from pricebook")

    def to_arango_record(self) -> dict:
        return {
            "_key": self.id,
            "orgId": self.org_id,
            "productCode": self.product_code,
            "productFamily": self.product_family,
            "isActive": self.is_active,
            "sku": self.sku,
            "listPrice": self.list_price,
        }

    @staticmethod
    def from_arango_record(product_doc: dict, record_doc: dict) -> "ProductRecord":
        """Create ProductRecord from ArangoDB documents (records + products collections)."""
        conn_name_value = record_doc.get("connectorName")
        try:
            connector_name = Connectors(conn_name_value) if conn_name_value else Connectors.KNOWLEDGE_BASE
        except ValueError:
            connector_name = Connectors.KNOWLEDGE_BASE

        return ProductRecord(
            id=record_doc.get("id", record_doc.get("_key")),
            org_id=record_doc["orgId"], #required
            record_name=record_doc["recordName"], #required
            record_type=RecordType(record_doc["recordType"]), #required
            external_record_id=record_doc["externalRecordId"], #required
            external_revision_id=record_doc.get("externalRevisionId"),#optional
            external_record_group_id=record_doc.get("externalGroupId"),#optional
            record_group_id=record_doc.get("recordGroupId"),#optional
            source_attributes=parse_source_attributes(record_doc.get("sourceAttributes")),
            root_record_group_id=record_doc.get("rootRecordGroupId"),
            parent_external_record_id=record_doc.get("externalParentId"), #optional
            version=record_doc["version"], #required
            origin=OriginTypes(record_doc["origin"]), #required
            connector_name=connector_name, #required
            stored_connector_name=conn_name_value,
            connector_id=record_doc.get("connectorId"), #required
            mime_type=record_doc.get("mimeType", MimeTypes.MARKDOWN.value), #required use MimeTypes.MARKDOWN for markdown files
            weburl=record_doc.get("webUrl"), #optional
            hide_weburl=bool(record_doc.get("hideWeburl")),
            created_at=record_doc.get("createdAtTimestamp"),
            updated_at=record_doc.get("updatedAtTimestamp"),
            source_created_at=record_doc.get("sourceCreatedAtTimestamp"), #optional, default is None
            source_updated_at=record_doc.get("sourceLastModifiedTimestamp"), #optional, default is None
            virtual_record_id=record_doc.get("virtualRecordId"), #optional, default is None
            preview_renderable=record_doc.get("previewRenderable", False), #optional, default is False
            is_dependent_node=record_doc.get("isDependentNode", False), #optional, default is False
            parent_node_id=record_doc.get("parentNodeId", None), #optional, default is None
            product_code=product_doc.get("productCode"),
            product_family=product_doc.get("productFamily"),
            is_active=product_doc.get("isActive"),
            sku=product_doc.get("sku"),
            list_price=product_doc.get("listPrice"),
            access_rule=read_access_rule(record_doc),
            **Record.delete_state_from_arango(record_doc),
            **Record.stored_content_from_arango(record_doc),
            **Record.dates_from_arango(record_doc),
            **Record.progress_state_from_arango(record_doc),
        )

    def to_kafka_record(self) -> dict:
        return {
            "recordId": self.id,
            "orgId": self.org_id,
            "recordName": self.record_name,
            "recordType": self.record_type.value,
            "connectorName": self.connector_name.value,
            "connectorId": self.connector_id,
            "mimeType": self.mime_type,
            "createdAtTimestamp": self.created_at,
            "updatedAtTimestamp": self.updated_at,
            "signedUrl": self.signed_url,
            "origin": self.origin.value,
            "webUrl": self.weburl,
            "sourceCreatedAtTimestamp": self.source_created_at,
            "sourceLastModifiedTimestamp": self.source_updated_at,
        }

    def to_llm_context(
        self,
        frontend_url: str | None = None,
        *,
        include_full_semantic: bool = True,
    ) -> str:
        """Returns formatted product-specific metadata for LLM context."""
        base = super().to_llm_context(frontend_url=frontend_url, include_full_semantic=include_full_semantic)
        lines = [base]

        specific_lines = []
        if self.product_code:
            specific_lines.append(f"* Product Code: {self.product_code}")
        if self.product_family:
            specific_lines.append(f"* Product Family: {self.product_family}")
        if self.is_active is not None:
            specific_lines.append(f"* Active: {self.is_active}")
        if self.sku:
            specific_lines.append(f"* SKU: {self.sku}")
        if self.list_price is not None:
            specific_lines.append(f"* List Price: {self.list_price}")

        if specific_lines:
            lines.append("Product Information:")
            lines.extend(specific_lines)
        return _context_block(*lines)


class DealRecord(Record):
    """Record class for deals/opportunities with sales pipeline information."""

    name: str | None = Field(default=None, description="Deal name")
    amount: float | None = Field(default=None, description="Deal amount")
    expected_revenue: float | None = Field(default=None, description="Expected revenue")
    expected_close_date: str | None = Field(default=None, description="Expected close date")
    conversion_probability: float | None = Field(default=None, description="Conversion probability")
    type: str | None = Field(default=None, description="Deal type")
    owner_id: str | None = Field(default=None, description="Owner ID")
    is_won: bool | None = Field(default=None, description="Is deal won")
    is_closed: bool | None = Field(default=None, description="Is deal closed")
    created_date: str | None = Field(default=None, description="Created date")
    close_date: str | None = Field(default=None, description="Close date")

    @staticmethod
    async def fetch_deal_info_edges_to_deal(graph_provider: Any, record_id: str) -> list[dict[str, Any]]:
        """Load dealInfo edges whose graph target (_to) is this deal record (Org → Deal)."""
        node_id = f"{CollectionNames.RECORDS.value}/{record_id}"
        return await graph_provider.get_edges_to_node(
            node_id=node_id,
            edge_collection=CollectionNames.DEAL_INFO.value,
        )

    @staticmethod
    async def fetch_sold_in_edges_with_products_to_deal(
        graph_provider: Any,  # noqa: ANN401
        record_id: str,
        readable_ids: Callable[[set[str]], Awaitable[set[str]]],
    ) -> list[dict[str, Any]]:
        """Load the soldIn edges to this deal whose product ``readable_ids`` keeps, each with its product document.

        All products are asked for at once, before any of their documents is read."""
        node_id = f"{CollectionNames.RECORDS.value}/{record_id}"
        sold_in_edges = await graph_provider.get_edges_to_node(
            node_id=node_id,
            edge_collection=CollectionNames.SOLD_IN.value,
        )

        products: list[tuple[dict[str, Any], str]] = []
        for edge in sold_in_edges:
            from_ref = edge.get("_from") or f"{edge.get('from_collection')}/{edge.get('from_id') or ''}"
            from_collection, _, from_key = from_ref.partition("/")
            if from_collection == CollectionNames.RECORDS.value and from_key:
                products.append((edge, from_key))
        if not products:
            return []
        readable = await readable_ids({key for _, key in products})

        relations: list[dict[str, Any]] = []
        for edge, from_key in products:
            if from_key not in readable:
                continue
            try:
                product_doc = await graph_provider.get_document(
                    document_key=from_key,
                    collection=CollectionNames.RECORDS.value,
                )
            except (ValueError, TypeError, AttributeError):
                product_doc = None
            relations.append({"edge": edge, "product": product_doc})

        return relations

    def _deal_info_edges_to_llm_lines(self, edges: list[dict[str, Any]]) -> list[str]:
        """Format incoming dealInfo edge documents for LLM context (Arango _from/_to or Neo4j generic shape)."""
        lines: list[str] = ["DealInfo relations (incoming to this deal, Org → Deal):"]
        if not edges:
            lines.append("* No incoming dealInfo edges.")
            return lines
        for i, edge in enumerate(edges, start=1):
            from_ref = edge.get("_from")
            if not from_ref:
                fc, fid = edge.get("from_collection"), edge.get("from_id")
                if fc and fid:
                    from_ref = f"{fc}/{fid}"
                elif fid:
                    from_ref = str(fid)
            parts: list[str] = []
            if from_ref:
                parts.append(f"from {from_ref}")
            if edge.get("stage") is not None:
                parts.append(f"stage: {edge['stage']}")
            cat, uat = edge.get("createdAtTimestamp"), edge.get("updatedAtTimestamp")
            if cat is not None:
                parts.append(f"edge created: {self._format_timestamp(cat)}")
            if uat is not None:
                parts.append(f"edge updated: {self._format_timestamp(uat)}")
            lines.append(f"* [{i}] " + ("; ".join(parts) if parts else "(no edge attributes)"))
        return lines

    def _sold_in_edges_products_to_llm_lines(self, relations: list[dict[str, Any]]) -> list[str]:
        """Format soldIn edge + product data for LLM context.
        Each individual line item is emitted as its own numbered instance.
        Without a line item there is no section, whatever the reason."""
        lines: list[str] = []

        counter = 1
        for relation in relations:
            edge = relation.get("edge", {}) or {}
            product = relation.get("product", {}) or {}

            from_ref = edge.get("_from")
            if not from_ref:
                fc, fid = edge.get("from_collection"), edge.get("from_id")
                if fc and fid:
                    from_ref = f"{fc}/{fid}"
                elif fid:
                    from_ref = str(fid)

            product_name = product.get("recordName")
            quantities = edge.get("quantities") or []
            unit_prices = edge.get("unitPrices") or []
            total_prices = edge.get("totalPrices") or []
            is_deleted_flags = edge.get("isDeletedFlags") or []
            cat, uat = edge.get("createdAtTimestamp"), edge.get("updatedAtTimestamp")

            count = max(len(quantities), len(unit_prices), len(total_prices), len(is_deleted_flags))
            for i in range(count):
                parts = []
                if from_ref:
                    parts.append(f"from {from_ref}")
                if product_name:
                    parts.append(f"product: {product_name}")
                q = quantities[i] if i < len(quantities) else None
                up = unit_prices[i] if i < len(unit_prices) else None
                tp = total_prices[i] if i < len(total_prices) else None
                is_deleted = is_deleted_flags[i] if i < len(is_deleted_flags) else None
                if q is not None:
                    parts.append(f"qty: {q}")
                if up is not None:
                    parts.append(f"unitPrice: {up}")
                if tp is not None:
                    parts.append(f"totalPrice: {tp}")
                if is_deleted is not None:
                    parts.append(f"isDeleted: {is_deleted}")
                if cat is not None:
                    parts.append(f"edge created: {self._format_timestamp(cat)}")
                if uat is not None:
                    parts.append(f"edge updated: {self._format_timestamp(uat)}")
                lines.append(f"* [{counter}] " + ("; ".join(parts) if parts else "(no attributes)"))
                counter += 1

        return ["Products in this deal:", *lines] if lines else []

    def to_llm_context(
        self,
        frontend_url: str | None = None,
        *,
        include_full_semantic: bool = True,
    ) -> str:
        """Returns formatted deal/opportunity-specific metadata for LLM context."""
        base = super().to_llm_context(frontend_url=frontend_url, include_full_semantic=include_full_semantic)
        lines = [base]

        specific_lines = []
        if self.name:
            specific_lines.append(f"* Deal Name: {self.name}")
        if self.amount is not None:
            specific_lines.append(f"* Amount: {self.amount}")
        if self.expected_revenue is not None:
            specific_lines.append(f"* Expected Revenue: {self.expected_revenue}")
        if self.expected_close_date:
            specific_lines.append(f"* Expected Close Date: {self.expected_close_date}")
        if self.conversion_probability is not None:
            specific_lines.append(f"* Conversion Probability: {self.conversion_probability}")
        if self.type:
            specific_lines.append(f"* Deal Type: {self.type}")
        if self.owner_id:
            specific_lines.append(f"* Owner ID: {self.owner_id}")
        if self.is_won is not None:
            specific_lines.append(f"* Won: {self.is_won}")
        if self.is_closed is not None:
            specific_lines.append(f"* Closed: {self.is_closed}")
        if self.created_date:
            specific_lines.append(f"* Created Date: {self.created_date}")
        if self.close_date:
            specific_lines.append(f"* Close Date: {self.close_date}")

        if specific_lines:
            lines.append("Deal Information:")
            lines.extend(specific_lines)

        return _context_block(*lines)

    async def to_llm_context_with_graph(
        self,
        frontend_url: str | None = None,
        graph_provider: Any = None,
        readable_ids: Callable[[set[str]], Awaitable[set[str]]] | None = None,
    ) -> str:
        """
        Returns full deal LLM context including graph-edge data (sales deal
        relationships and sold-in product links).  Callers that have a
        graph_provider should use this method; callers without one can fall
        back to the synchronous to_llm_context().

        ``readable_ids`` gives, of a set of record ids, those the reader can
        open: only these products are listed. Without it, or when it fails,
        no product is.
        """
        base_context = self.to_llm_context(frontend_url=frontend_url)
        if not graph_provider:
            return base_context

        lines = [base_context]

        try:
            deal_info_edges = await self.fetch_deal_info_edges_to_deal(graph_provider, self.id)
            if deal_info_edges is not None:
                lines.extend(self._deal_info_edges_to_llm_lines(deal_info_edges))
        except (ValueError, TypeError, AttributeError):
            pass

        if readable_ids is not None:
            try:
                sold_in_relations = await self.fetch_sold_in_edges_with_products_to_deal(
                    graph_provider, self.id, readable_ids,
                )
                lines.extend(self._sold_in_edges_products_to_llm_lines(sold_in_relations))
            except Exception as exc:  # the deal is still read, without its products
                _logger.warning("Products of deal %s left out: %s", self.id, type(exc).__name__)

        return _context_block(*lines)

    def to_arango_record(self) -> dict:
        return {
            "_key": self.id,
            "orgId": self.org_id,
            "name": self.name,
            "amount": self.amount,
            "expectedRevenue": self.expected_revenue,
            "expectedCloseDate": self.expected_close_date,
            "conversionProbability": self.conversion_probability,
            "type": self.type,
            "ownerId": self.owner_id,
            "isWon": self.is_won,
            "isClosed": self.is_closed,
            "createdDate": self.created_date,
            "closeDate": self.close_date,
        }

    @staticmethod
    def from_arango_record(deal_doc: dict, record_doc: dict) -> "DealRecord":
        """Create DealRecord from ArangoDB documents (records + deals collections)."""
        conn_name_value = record_doc.get("connectorName")
        try:
            connector_name = Connectors(conn_name_value) if conn_name_value else Connectors.KNOWLEDGE_BASE
        except ValueError:
            connector_name = Connectors.KNOWLEDGE_BASE

        return DealRecord(
            id=record_doc.get("id", record_doc.get("_key")),
            org_id=record_doc["orgId"],
            record_name=record_doc["recordName"],
            record_type=RecordType(record_doc["recordType"]),
            external_record_id=record_doc["externalRecordId"],
            external_revision_id=record_doc.get("externalRevisionId"),
            external_record_group_id=record_doc.get("externalGroupId"),
            record_group_id=record_doc.get("recordGroupId"),
            source_attributes=parse_source_attributes(record_doc.get("sourceAttributes")),
            root_record_group_id=record_doc.get("rootRecordGroupId"),
            parent_external_record_id=record_doc.get("externalParentId"),
            version=record_doc["version"],
            origin=OriginTypes(record_doc["origin"]),
            connector_name=connector_name,
            stored_connector_name=conn_name_value,
            connector_id=record_doc.get("connectorId"),
            mime_type=record_doc.get("mimeType", MimeTypes.MARKDOWN.value),
            weburl=record_doc.get("webUrl"),
            hide_weburl=bool(record_doc.get("hideWeburl")),
            created_at=record_doc.get("createdAtTimestamp"),
            updated_at=record_doc.get("updatedAtTimestamp"),
            source_created_at=record_doc.get("sourceCreatedAtTimestamp"),
            source_updated_at=record_doc.get("sourceLastModifiedTimestamp"),
            virtual_record_id=record_doc.get("virtualRecordId"),
            preview_renderable=record_doc.get("previewRenderable", False),
            is_dependent_node=record_doc.get("isDependentNode", False),
            parent_node_id=record_doc.get("parentNodeId", None),
            name=deal_doc.get("name"),
            amount=deal_doc.get("amount"),
            expected_revenue=deal_doc.get("expectedRevenue"),
            expected_close_date=deal_doc.get("expectedCloseDate"),
            conversion_probability=deal_doc.get("conversionProbability"),
            type=deal_doc.get("type"),
            owner_id=deal_doc.get("ownerId"),
            is_won=deal_doc.get("isWon"),
            is_closed=deal_doc.get("isClosed"),
            created_date=deal_doc.get("createdDate"),
            close_date=deal_doc.get("closeDate"),
            access_rule=read_access_rule(record_doc),
            **Record.delete_state_from_arango(record_doc),
            **Record.stored_content_from_arango(record_doc),
            **Record.dates_from_arango(record_doc),
            **Record.progress_state_from_arango(record_doc),
        )

    def to_kafka_record(self) -> dict:
        return {
            "recordId": self.id,
            "orgId": self.org_id,
            "recordName": self.record_name,
            "recordType": self.record_type.value,
            "connectorName": self.connector_name.value,
            "connectorId": self.connector_id,
            "mimeType": self.mime_type,
            "createdAtTimestamp": self.created_at,
            "updatedAtTimestamp": self.updated_at,
            "signedUrl": self.signed_url,
            "origin": self.origin.value,
            "webUrl": self.weburl,
            "sourceCreatedAtTimestamp": self.source_created_at,
            "sourceLastModifiedTimestamp": self.source_updated_at,
        }


class SharePointListRecord(Record):
    """Record class for SharePoint lists"""

    def to_kafka_record(self) -> dict:
        return {
            "recordId": self.id,
            "orgId": self.org_id,
            "recordName": self.record_name,
            "recordType": self.record_type.value,
            "externalRecordId": self.external_record_id,
            "version": self.version,
            "origin": self.origin.value,
            "connectorName": self.connector_name,
            "connectorId": self.connector_id,
            "mimeType": self.mime_type,
            "webUrl": self.weburl,
            "createdAtTimestamp": self.created_at,
            "updatedAtTimestamp": self.updated_at,
            "sourceCreatedAtTimestamp": self.source_created_at,
            "sourceLastModifiedTimestamp": self.source_updated_at,
            "externalRevisionId": self.external_revision_id,
            "externalGroupId": self.external_record_group_id,
            "parentExternalRecordId": self.parent_external_record_id,
        }

class SharePointListItemRecord(Record):
    """Record class for SharePoint list items"""

    def to_kafka_record(self) -> dict:
        return {
            "recordId": self.id,
            "orgId": self.org_id,
            "recordName": self.record_name,
            "recordType": self.record_type.value,
            "externalRecordId": self.external_record_id,
            "version": self.version,
            "origin": self.origin.value,
            "connectorName": self.connector_name,
            "connectorId": self.connector_id,
            "mimeType": self.mime_type,
            "webUrl": self.weburl,
            "createdAtTimestamp": self.created_at,
            "updatedAtTimestamp": self.updated_at,
            "sourceCreatedAtTimestamp": self.source_created_at,
            "sourceLastModifiedTimestamp": self.source_updated_at,
            "externalRevisionId": self.external_revision_id,
            "externalGroupId": self.external_record_group_id,
            "parentExternalRecordId": self.parent_external_record_id,
        }

class SharePointDocumentLibraryRecord(Record):
    """Record class for SharePoint document libraries"""

    def to_kafka_record(self) -> dict:
        return {
            "recordId": self.id,
            "orgId": self.org_id,
            "recordName": self.record_name,
            "recordType": self.record_type.value,
            "externalRecordId": self.external_record_id,
            "version": self.version,
            "origin": self.origin.value,
            "connectorName": self.connector_name.value,
            "connectorId": self.connector_id,
            "mimeType": self.mime_type,
            "webUrl": self.weburl,
            "createdAtTimestamp": self.created_at,
            "updatedAtTimestamp": self.updated_at,
            "sourceCreatedAtTimestamp": self.source_created_at,
            "sourceLastModifiedTimestamp": self.source_updated_at,
            "externalRevisionId": self.external_revision_id,
            "externalGroupId": self.external_record_group_id,
            "parentExternalRecordId": self.parent_external_record_id,
        }

class SharePointPageRecord(Record):
    """Record class for SharePoint pages"""

    def to_arango_record(self) -> dict:
        return {
            "_key": self.id,
            "orgId": self.org_id,
        }

    def to_kafka_record(self) -> dict:
        return {
            "recordId": self.id,
            "orgId": self.org_id,
            "recordName": self.record_name,
            "recordType": self.record_type.value,
            "externalRecordId": self.external_record_id,
            "version": self.version,
            "origin": self.origin.value,
            "connectorName": self.connector_name.value,
            "connectorId": self.connector_id,
            "mimeType": self.mime_type,
            "webUrl": self.weburl,
            "createdAtTimestamp": self.created_at,
            "updatedAtTimestamp": self.updated_at,
            "sourceCreatedAtTimestamp": self.source_created_at,
            "sourceLastModifiedTimestamp": self.source_updated_at,
            "externalRevisionId": self.external_revision_id,
            "externalGroupId": self.external_record_group_id,
            "parentExternalRecordId": self.parent_external_record_id,
        }


class SQLViewRecord(Record):
    """Record class for SQL views (Snowflake, etc.)"""
    database_name: Optional[str] = Field(default=None, description="Database containing the view")
    schema_name: Optional[str] = Field(default=None, description="Schema containing the view")
    fqn: Optional[str] = Field(default=None, description="Fully qualified name: database.schema.view")
    definition: Optional[str] = Field(default=None, description="SQL definition of the view")
    source_tables: Optional[List[str]] = Field(default_factory=list, description="Tables referenced by this view")
    is_secure: bool = Field(default=False, description="Whether this is a secure view")
    comment: Optional[str] = Field(default=None, description="View description/comment")
    ddl: str | None = Field(default=None, description="CREATE VIEW DDL, or synthetic column-based DDL when unavailable")

    def to_arango_record(self) -> Dict:
        return {
            "_key": self.id,
            "orgId": self.org_id,
            "name": self.record_name,
            "databaseName": self.database_name,
            "schemaName": self.schema_name,
            "fqn": self.fqn,
            "definition": self.definition,
            "sourceTables": self.source_tables,
            "isSecure": self.is_secure,
            "comment": self.comment,
            "ddl": self.ddl,
        }

    @staticmethod
    def from_arango_record(view_doc: dict, record_doc: dict) -> "SQLViewRecord":
        """Create SQLViewRecord from ArangoDB documents (records + sqlViews collections)."""
        conn_name_value = record_doc.get("connectorName")
        try:
            connector_name = Connectors(conn_name_value) if conn_name_value else Connectors.KNOWLEDGE_BASE
        except ValueError:
            connector_name = Connectors.KNOWLEDGE_BASE

        return SQLViewRecord(
            id=record_doc.get("id", record_doc.get("_key")),
            org_id=record_doc["orgId"],
            record_name=record_doc["recordName"],
            record_type=RecordType(record_doc["recordType"]),
            external_record_id=record_doc["externalRecordId"],
            external_revision_id=record_doc.get("externalRevisionId"),
            external_record_group_id=record_doc.get("externalGroupId"),
            parent_external_record_id=record_doc.get("externalParentId"),
            record_group_id=record_doc.get("recordGroupId"),
            source_attributes=parse_source_attributes(record_doc.get("sourceAttributes")),
            root_record_group_id=record_doc.get("rootRecordGroupId"),
            version=record_doc["version"],
            origin=OriginTypes(record_doc["origin"]),
            connector_name=connector_name,
            stored_connector_name=conn_name_value,
            connector_id=record_doc.get("connectorId"),
            mime_type=record_doc.get("mimeType", MimeTypes.UNKNOWN.value),
            weburl=record_doc.get("webUrl"),
            hide_weburl=bool(record_doc.get("hideWeburl")),
            created_at=record_doc.get("createdAtTimestamp"),
            updated_at=record_doc.get("updatedAtTimestamp"),
            source_created_at=record_doc.get("sourceCreatedAtTimestamp"),
            source_updated_at=record_doc.get("sourceLastModifiedTimestamp"),
            virtual_record_id=record_doc.get("virtualRecordId"),
            preview_renderable=record_doc.get("previewRenderable", True),
            is_dependent_node=record_doc.get("isDependentNode", False),
            parent_node_id=record_doc.get("parentNodeId"),
            database_name=view_doc.get("databaseName"),
            schema_name=view_doc.get("schemaName"),
            fqn=view_doc.get("fqn"),
            definition=view_doc.get("definition"),
            source_tables=view_doc.get("sourceTables") or [],
            is_secure=view_doc.get("isSecure", False),
            comment=view_doc.get("comment"),
            access_rule=read_access_rule(record_doc),
            ddl=view_doc.get("ddl"),
            **Record.delete_state_from_arango(record_doc),
            **Record.stored_content_from_arango(record_doc),
            **Record.dates_from_arango(record_doc),
            **Record.progress_state_from_arango(record_doc),
        )

    def to_kafka_record(self) -> Dict:
        return {
            "recordId": self.id,
            "orgId": self.org_id,
            "recordName": self.record_name,
            "recordType": self.record_type.value,
            "externalRecordId": self.external_record_id,
            "version": self.version,
            "origin": self.origin.value,
            "connectorName": self.connector_name.value,
            "connectorId": self.connector_id,
            "mimeType": self.mime_type,
            "webUrl": self.weburl,
            "createdAtTimestamp": self.created_at,
            "updatedAtTimestamp": self.updated_at,
            "sourceCreatedAtTimestamp": self.source_created_at,
            "sourceLastModifiedTimestamp": self.source_updated_at,
            "externalRevisionId": self.external_revision_id,
            "externalGroupId": self.external_record_group_id,
            "parentExternalRecordId": self.parent_external_record_id,
        }


class SQLTableRecord(Record):
    """Record class for SQL tables (Snowflake, etc.)"""
    database_name: Optional[str] = Field(default=None, description="Database containing the table")
    schema_name: Optional[str] = Field(default=None, description="Schema containing the table")
    fqn: Optional[str] = Field(default=None, description="Fully qualified name: database.schema.table")
    row_count: Optional[int] = Field(default=None, description="Number of rows in the table")
    db_row_count: int | None = Field(default=None, description="Exact row count from COUNT(*) in the database")
    indexed_row_count: int | None = Field(default=None, description="Number of rows indexed (capped by max rows per table)")
    size_bytes: Optional[int] = Field(default=None, description="Size of the table in bytes")
    column_count: Optional[int] = Field(default=None, description="Number of columns in the table")
    ddl: Optional[str] = Field(default=None, description="CREATE TABLE DDL statement")
    primary_keys: Optional[List[str]] = Field(default_factory=list, description="Primary key column names")
    foreign_keys: Optional[List[Dict]] = Field(default_factory=list, description="Foreign key definitions")
    comment: Optional[str] = Field(default=None, description="Table description/comment")

    def to_arango_record(self) -> Dict:
        return {
            "_key": self.id,
            "orgId": self.org_id,
            "name": self.record_name,
            "databaseName": self.database_name,
            "schemaName": self.schema_name,
            "fqn": self.fqn,
            "rowCount": self.row_count,
            "dbRowCount": self.db_row_count,
            "indexedRowCount": self.indexed_row_count,
            "sizeInBytes": self.size_bytes,
            "columnCount": self.column_count,
            "ddl": self.ddl,
            "primaryKeys": self.primary_keys,
            "foreignKeys": self.foreign_keys,
            "comment": self.comment,
        }

    @staticmethod
    def from_arango_record(table_doc: dict, record_doc: dict) -> "SQLTableRecord":
        """Create SQLTableRecord from ArangoDB documents (records + sqlTables collections)."""
        conn_name_value = record_doc.get("connectorName")
        try:
            connector_name = Connectors(conn_name_value) if conn_name_value else Connectors.KNOWLEDGE_BASE
        except ValueError:
            connector_name = Connectors.KNOWLEDGE_BASE

        return SQLTableRecord(
            id=record_doc.get("id", record_doc.get("_key")),
            org_id=record_doc["orgId"],
            record_name=record_doc["recordName"],
            record_type=RecordType(record_doc["recordType"]),
            external_record_id=record_doc["externalRecordId"],
            external_revision_id=record_doc.get("externalRevisionId"),
            external_record_group_id=record_doc.get("externalGroupId"),
            parent_external_record_id=record_doc.get("externalParentId"),
            record_group_id=record_doc.get("recordGroupId"),
            source_attributes=parse_source_attributes(record_doc.get("sourceAttributes")),
            root_record_group_id=record_doc.get("rootRecordGroupId"),
            version=record_doc["version"],
            origin=OriginTypes(record_doc["origin"]),
            connector_name=connector_name,
            stored_connector_name=conn_name_value,
            connector_id=record_doc.get("connectorId"),
            mime_type=record_doc.get("mimeType", MimeTypes.UNKNOWN.value),
            weburl=record_doc.get("webUrl"),
            hide_weburl=bool(record_doc.get("hideWeburl")),
            created_at=record_doc.get("createdAtTimestamp"),
            updated_at=record_doc.get("updatedAtTimestamp"),
            source_created_at=record_doc.get("sourceCreatedAtTimestamp"),
            source_updated_at=record_doc.get("sourceLastModifiedTimestamp"),
            virtual_record_id=record_doc.get("virtualRecordId"),
            preview_renderable=record_doc.get("previewRenderable", True),
            is_dependent_node=record_doc.get("isDependentNode", False),
            parent_node_id=record_doc.get("parentNodeId"),
            database_name=table_doc.get("databaseName"),
            schema_name=table_doc.get("schemaName"),
            fqn=table_doc.get("fqn"),
            row_count=table_doc.get("rowCount"),
            db_row_count=table_doc.get("dbRowCount"),
            indexed_row_count=table_doc.get("indexedRowCount"),
            size_bytes=table_doc.get("sizeInBytes"),
            column_count=table_doc.get("columnCount"),
            ddl=table_doc.get("ddl"),
            primary_keys=table_doc.get("primaryKeys") or [],
            foreign_keys=table_doc.get("foreignKeys") or [],
            comment=table_doc.get("comment"),
            access_rule=read_access_rule(record_doc),
            **Record.delete_state_from_arango(record_doc),
            **Record.stored_content_from_arango(record_doc),
            **Record.dates_from_arango(record_doc),
            **Record.progress_state_from_arango(record_doc),
        )

    def to_kafka_record(self) -> Dict:
        return {
            "recordId": self.id,
            "orgId": self.org_id,
            "recordName": self.record_name,
            "recordType": self.record_type.value,
            "externalRecordId": self.external_record_id,
            "version": self.version,
            "origin": self.origin.value,
            "connectorName": self.connector_name.value,
            "connectorId": self.connector_id,
            "mimeType": self.mime_type,
            "webUrl": self.weburl,
            "createdAtTimestamp": self.created_at,
            "updatedAtTimestamp": self.updated_at,
            "sourceCreatedAtTimestamp": self.source_created_at,
            "sourceLastModifiedTimestamp": self.source_updated_at,
            "externalRevisionId": self.external_revision_id,
            "externalGroupId": self.external_record_group_id,
            "parentExternalRecordId": self.parent_external_record_id,
        }


class SQLColumnRecord(Record):
    """Record for a column on a synced SQL table."""

    fqn: str | None = Field(default=None, description="Fully qualified name: table_fqn.column_name")
    table_fqn: str | None = Field(default=None, description="Parent table FQN")
    data_type: str | None = Field(default=None)
    nullable: bool = Field(default=False)
    is_primary_key: bool = Field(default=False)
    is_unique: bool = Field(default=False)
    is_part_of_composite_primary_key: bool = Field(default=False)
    is_part_of_composite_unique: bool = Field(default=False)
    default: str | None = Field(default=None)
    ordinal_position: int | None = Field(default=None)
    distinct_count: int | None = Field(default=None)
    null_count: int | None = Field(default=None)
    cardinality_ratio: float | None = Field(default=None)
    confidence_score: str | None = Field(default=None)
    # Value profile. Values and frequencies are parallel lists because Neo4j
    # cannot store a list of maps as a property.
    top_values: list[str] | None = Field(default=None, description="Most common values, descending")
    top_value_frequencies: list[float] | None = Field(
        default=None, description="Fraction of non-null rows for each of top_values, same order"
    )
    min_value: str | None = Field(default=None)
    max_value: str | None = Field(default=None)
    numeric_text: bool | None = Field(
        default=None, description="Text column whose observed values all parse as numbers"
    )
    profiled_at: int | None = Field(default=None, description="Epoch ms of the value profile")

    def to_arango_record(self) -> dict:
        return {
            "_key": self.id,
            "orgId": self.org_id,
            "name": self.record_name,
            "fqn": self.fqn,
            "tableFqn": self.table_fqn,
            "dataType": self.data_type,
            "nullable": self.nullable,
            "isPrimaryKey": self.is_primary_key,
            "isUnique": self.is_unique,
            "isPartOfCompositePrimaryKey": self.is_part_of_composite_primary_key,
            "isPartOfCompositeUnique": self.is_part_of_composite_unique,
            "default": self.default,
            "ordinalPosition": self.ordinal_position,
            "distinctCount": self.distinct_count,
            "nullCount": self.null_count,
            "cardinalityRatio": self.cardinality_ratio,
            "confidenceScore": self.confidence_score,
            "topValues": self.top_values,
            "topValueFrequencies": self.top_value_frequencies,
            "minValue": self.min_value,
            "maxValue": self.max_value,
            "numericText": self.numeric_text,
            "profiledAt": self.profiled_at,
        }

    @staticmethod
    def from_arango_record(column_doc: dict, record_doc: dict) -> "SQLColumnRecord":
        conn_name_value = record_doc.get("connectorName")
        try:
            connector_name = Connectors(conn_name_value) if conn_name_value else Connectors.KNOWLEDGE_BASE
        except ValueError:
            connector_name = Connectors.KNOWLEDGE_BASE

        return SQLColumnRecord(
            id=record_doc.get("id", record_doc.get("_key")),
            org_id=record_doc["orgId"],
            record_name=record_doc["recordName"],
            record_type=RecordType(record_doc["recordType"]),
            external_record_id=record_doc["externalRecordId"],
            external_revision_id=record_doc.get("externalRevisionId"),
            external_record_group_id=record_doc.get("externalGroupId"),
            parent_external_record_id=record_doc.get("externalParentId"),
            record_group_id=record_doc.get("recordGroupId"),
            source_attributes=parse_source_attributes(record_doc.get("sourceAttributes")),
            version=record_doc["version"],
            origin=OriginTypes(record_doc["origin"]),
            connector_name=connector_name,
            stored_connector_name=conn_name_value,
            connector_id=record_doc.get("connectorId"),
            mime_type=record_doc.get("mimeType", MimeTypes.UNKNOWN.value),
            weburl=record_doc.get("webUrl"),
            hide_weburl=bool(record_doc.get("hideWeburl")),
            created_at=record_doc.get("createdAtTimestamp"),
            updated_at=record_doc.get("updatedAtTimestamp"),
            source_created_at=record_doc.get("sourceCreatedAtTimestamp"),
            source_updated_at=record_doc.get("sourceLastModifiedTimestamp"),
            is_dependent_node=record_doc.get("isDependentNode", False),
            parent_node_id=record_doc.get("parentNodeId"),
            is_internal=record_doc.get("isInternal", False),
            **Record.progress_state_from_arango(record_doc, indexing_default=ProgressStatus.AUTO_INDEX_OFF.value),
            fqn=column_doc.get("fqn"),
            table_fqn=column_doc.get("tableFqn"),
            data_type=column_doc.get("dataType"),
            nullable=column_doc.get("nullable", False),
            is_primary_key=column_doc.get("isPrimaryKey", False),
            is_unique=column_doc.get("isUnique", False),
            is_part_of_composite_primary_key=column_doc.get("isPartOfCompositePrimaryKey", False),
            is_part_of_composite_unique=column_doc.get("isPartOfCompositeUnique", False),
            default=column_doc.get("default"),
            ordinal_position=column_doc.get("ordinalPosition"),
            distinct_count=column_doc.get("distinctCount"),
            null_count=column_doc.get("nullCount"),
            cardinality_ratio=column_doc.get("cardinalityRatio"),
            confidence_score=column_doc.get("confidenceScore"),
            top_values=column_doc.get("topValues"),
            top_value_frequencies=column_doc.get("topValueFrequencies"),
            min_value=column_doc.get("minValue"),
            max_value=column_doc.get("maxValue"),
            numeric_text=column_doc.get("numericText"),
            profiled_at=column_doc.get("profiledAt"),
            access_rule=read_access_rule(record_doc),
            **Record.delete_state_from_arango(record_doc),
            **Record.stored_content_from_arango(record_doc),
            **Record.dates_from_arango(record_doc),
        )

    def to_kafka_record(self) -> dict:
        return {
            "recordId": self.id,
            "orgId": self.org_id,
            "recordName": self.record_name,
            "recordType": self.record_type.value,
            "externalRecordId": self.external_record_id,
            "version": self.version,
            "origin": self.origin.value,
            "connectorName": self.connector_name.value,
            "connectorId": self.connector_id,
            "mimeType": self.mime_type,
            "parentExternalRecordId": self.parent_external_record_id,
        }


# What the GitHub connector stores as a pull request's status, spelled out.
# `_status_from_pr` (connectors/sources/github_teams/pull_requests.py) writes
# DONE for a merged PR, CANCELLED for one closed without merging, and OPEN for
# the rest. "DONE" alone does not tell a reader the PR was merged. Any other
# value (GitLab stores its own state words, such as "merged") is shown as stored.
_PULL_REQUEST_STATUS_LABELS: dict[str, str] = {
    Status.DONE.value: "Merged",
    Status.CANCELLED.value: "Closed without merging",
    Status.OPEN.value: "Open",
}


def pull_request_state_category(status: str | None, source_category: StateCategory | str | None = None) -> str | None:
    """A pull request's state category; the record query uses it too for one stored without one.

    Only the normalised statuses the GitHub connector writes may decide: GitLab
    stores its own words, and its "closed" is a merge request dropped unmerged,
    which the ticket rule would call done."""
    return state_category_of(status if status in _PULL_REQUEST_STATUS_LABELS else None, source_category)

# GitHub's `requested_reviewers` drops a person once they submit a review, so
# the list the GitHub connector stores is only who is still being asked.
# GitLab's `reviewers` keeps them after they review, so plain "Reviewers" fits.
_REQUESTED_REVIEWER_CONNECTORS: frozenset[Connectors] = frozenset({
    Connectors.GITHUB,
    Connectors.GITHUB_TEAMS,
})



class PullRequestRecord(Record):
    """Record class for Github Pull Request"""
    status: str | None = None
    assignee: list[str] | None = Field(default_factory=list)
    assignee_email: list[str] | None = Field(default_factory=list)
    creator_email: str | None = None
    creator_name: str | None = None
    review_email: list[str] | None = Field(default_factory=list)
    review_name: list[str] | None = Field(default_factory=list)
    mergeable: str | None = None
    merged_by: str | None = None
    labels: list[str] | None = Field(default_factory=list)
    # The source's milestone (GitHub), by its title: often the release a PR is aimed at.
    milestone: str | None = None
    last_commit_sha: str | None = Field(default=None)
    # Epoch ms the source merged the PR, or closed it unmerged; None while open.
    merged_at: int | None = None
    closed_at: int | None = None
    # The source's own category (merged: done, closed unmerged: cancelled);
    # None lets the normalised status decide when the record is stored.
    state_category: StateCategory | None = None
    # The PR's people by the source's own account id, email where known. A source that exposes no emails (GitHub)
    # would otherwise link nobody. None: the connector names them by the email lists above only. Read by
    # record_people; not stored on the pull request node.
    author_person: SourcePerson | None = Field(default=None, exclude=True)
    assignee_people: list[SourcePerson] | None = Field(default=None, exclude=True)
    reviewer_people: list[SourcePerson] | None = Field(default=None, exclude=True)

    def _status_label(self) -> str | None:
        if not self.status:
            return None
        return _PULL_REQUEST_STATUS_LABELS.get(self.status, self.status)

    def _state_category_value(self) -> str | None:
        return pull_request_state_category(self.status, self.state_category)

    def status_summary(self) -> str | None:
        label = self._status_label()
        if self.merged_at:
            label = f"{label or 'Merged'} {format_day_for_llm(self.merged_at)}"
            if self.merged_by:
                label = f"{label} by {self.merged_by}"
        elif self.closed_at:
            label = f"{label or 'Closed'} {format_day_for_llm(self.closed_at)}"
        return label

    def to_llm_context(self, frontend_url: str | None = None, *, include_full_semantic: bool = True) -> str:
        """Returns formatted pull-request-specific metadata for LLM context.

        Without this the model sees only the base header (name, type, dates,
        URL) and has to guess whether a PR was merged.
        """
        base = super().to_llm_context(frontend_url=frontend_url, include_full_semantic=include_full_semantic)
        lines = [base]

        specific_lines = []
        if self.status:
            specific_lines.append(f"* Status: {self._status_label()}")

        if self.creator_name or self.creator_email:
            specific_lines.append(f"* Author: {self._format_person(self.creator_name, self.creator_email)}")

        if self.merged_at:
            specific_lines.append(f"* Merged: {format_day_for_llm(self.merged_at)}")
        elif self.closed_at:
            specific_lines.append(f"* Closed: {format_day_for_llm(self.closed_at)}")

        if self.merged_by:
            specific_lines.append(f"* Merged By: {self.merged_by}")

        # Names and emails are separate lists, and the email list only holds
        # the people whose address is known, so the two cannot be paired up.
        assignees = self.assignee or self.assignee_email
        if assignees:
            specific_lines.append(f"* Assignees: {', '.join(assignees)}")

        reviewers = self.review_name or self.review_email
        if reviewers:
            label = (
                "Requested Reviewers"
                if self.connector_name in _REQUESTED_REVIEWER_CONNECTORS
                else "Reviewers"
            )
            specific_lines.append(f"* {label}: {', '.join(reviewers)}")

        if self.labels:
            specific_lines.append(f"* Labels: {', '.join(self.labels)}")

        if self.milestone:
            specific_lines.append(f"* Milestone: {self.milestone}")

        category = self._state_category_value()
        if category:
            specific_lines.append(f"* State category: {category.replace('_', ' ')}")

        if specific_lines:
            lines.append("Pull Request Information:")
            lines.extend(specific_lines)

        return _context_block(*lines)

    def to_kafka_record(self) -> dict:
        return {
            "recordId": self.id,
            "orgId": self.org_id,
            "recordName": self.record_name,
            "recordType": self.record_type.value,
            "connectorName": self.connector_name.value,
            "connectorId": self.connector_id,
            "mimeType": self.mime_type,
            "createdAtTimestamp": self.created_at,
            "updatedAtTimestamp": self.updated_at,
            "origin": self.origin.value,
            "webUrl": self.weburl,
            "sourceCreatedAtTimestamp": self.source_created_at,
            "sourceLastModifiedTimestamp": self.source_updated_at,
            "lastCommitSha": self.last_commit_sha,
        }
    def to_arango_record(self) -> dict:
        return {
            "_key": self.id,
            "orgId": self.org_id,
            "status": self.status,
            "assignee": self.assignee,
            "assigneeEmail": self.assignee_email ,
            "creatorEmail": self.creator_email,
            "creatorName": self.creator_name,
            "reviewEmail": self.review_email ,
            "reviewName": self.review_name ,
            "mergeable": self.mergeable,
            "mergedBy": self.merged_by,
            "labels":self.labels ,
            "milestone": self.milestone,
            "lastCommitSha": self.last_commit_sha,
            "mergedAtTimestamp": self.merged_at,
            "closedAtTimestamp": self.closed_at,
            "stateCategory": self._state_category_value(),
        }

    @staticmethod
    def from_arango_record(pr_doc: dict, record_doc: dict) -> "PullRequestRecord":
        """Create PullRequestRecord from ArangoDB documents (records + prs collections)."""
        conn_name_value = record_doc.get("connectorName")
        try:
            connector_name = Connectors(conn_name_value) if conn_name_value else Connectors.KNOWLEDGE_BASE
        except ValueError:
            connector_name = Connectors.KNOWLEDGE_BASE

        return PullRequestRecord(
            id=record_doc.get("id", record_doc.get("_key")),
            org_id=record_doc["orgId"],
            record_name=record_doc["recordName"],
            record_type=RecordType(record_doc["recordType"]),
            external_record_id=record_doc["externalRecordId"],
            external_revision_id=record_doc.get("externalRevisionId"),
            external_record_group_id=record_doc.get("externalGroupId"),
            record_group_id=record_doc.get("recordGroupId"),
            source_attributes=parse_source_attributes(record_doc.get("sourceAttributes")),
            root_record_group_id=record_doc.get("rootRecordGroupId"),
            parent_external_record_id=record_doc.get("externalParentId"),
            version=record_doc["version"],
            origin=OriginTypes(record_doc["origin"]),
            connector_name=connector_name,
            stored_connector_name=conn_name_value,
            connector_id=record_doc.get("connectorId"),
            mime_type=record_doc.get("mimeType", MimeTypes.UNKNOWN.value),
            weburl=record_doc.get("webUrl"),
            hide_weburl=bool(record_doc.get("hideWeburl")),
            created_at=record_doc.get("createdAtTimestamp", get_epoch_timestamp_in_ms()),
            updated_at=record_doc.get("updatedAtTimestamp", get_epoch_timestamp_in_ms()),
            source_created_at=record_doc.get("sourceCreatedAtTimestamp"),
            source_updated_at=record_doc.get("sourceLastModifiedTimestamp"),
            virtual_record_id=record_doc.get("virtualRecordId"),
            preview_renderable=record_doc.get("previewRenderable", True),
            is_dependent_node=record_doc.get("isDependentNode", False),
            parent_node_id=record_doc.get("parentNodeId"),
            status=pr_doc.get("status"),
            assignee=pr_doc.get("assignee"),
            assignee_email=pr_doc.get("assigneeEmail"),
            creator_email=pr_doc.get("creatorEmail"),
            creator_name=pr_doc.get("creatorName"),
            review_email=pr_doc.get("reviewEmail"),
            review_name=pr_doc.get("reviewName"),
            mergeable=pr_doc.get("mergeable"),
            merged_by=pr_doc.get("mergedBy"),
            labels=pr_doc.get("labels"),
            milestone=pr_doc.get("milestone"),
            last_commit_sha=pr_doc.get("lastCommitSha"),
            merged_at=pr_doc.get("mergedAtTimestamp"),
            closed_at=pr_doc.get("closedAtTimestamp"),
            state_category=pr_doc.get("stateCategory"),
            access_rule=read_access_rule(record_doc),
            **Record.delete_state_from_arango(record_doc),
            **Record.stored_content_from_arango(record_doc),
            **Record.dates_from_arango(record_doc),
            **Record.progress_state_from_arango(record_doc),
        )

class LifecycleStatus(str, Enum):
    """Lifecycle status of the artifact"""
    DRAFT = "DRAFT"
    PUBLISHED = "PUBLISHED"
    ARCHIVED = "ARCHIVED"
    REJECTED = "REJECTED"
    UNKNOWN = "UNKNOWN"
    # Made from a record since deleted: its content is gone, the artifact stays as a tombstone.
    SOURCE_REMOVED = "SOURCE_REMOVED"


class ArtifactVisibility(str, Enum):
    """Controls whether an artifact is surfaced to the user.

    VISIBLE (default) — artifact is delivered via live SSE event and
    persisted ``::artifact`` marker so the frontend renders a download card.

    STAGING — artifact is saved to blob storage and the registry (durable,
    lineage-tracked, readable by the agent via ``retrieve_artifact_content``
    and usable as ``run_code`` input) but suppressed from SSE events and
    markers so the user never sees it.  Use for intermediate/pipeline
    artifacts that are only meaningful to the agent itself.  A STAGING
    artifact can later be promoted to VISIBLE via ``promote_artifact``.
    """
    VISIBLE = "VISIBLE"
    STAGING = "STAGING"


class ArtifactType(str, Enum):
    """Type of artifact produced by sandbox code execution."""
    CODE_OUTPUT = "CODE_OUTPUT"
    CHART = "CHART"
    DOCUMENT = "DOCUMENT"
    IMAGE = "IMAGE"
    SPREADSHEET = "SPREADSHEET"
    PRESENTATION = "PRESENTATION"
    DATA_FILE = "DATA_FILE"
    # Source code (LLM/agent-authored, e.g. the `run_code` program that
    # produced other artifacts) — first-class so `DERIVED_FROM` lineage
    # edges always point at a real, versioned, fetchable artifact rather
    # than a copy of the code embedded only in conversation history. See
    # `app/services/artifact_registry/`.
    CODE = "CODE"
    TOOL_RESULT = "TOOL_RESULT"
    # What the tiles of a dashboard showed its maker at one moment (`app/modules/dashboards/report.py`). It has one
    # version, is never copied, and is shared only with people who can open every record in it.
    DASHBOARD_SNAPSHOT = "DASHBOARD_SNAPSHOT"
    OTHER = "OTHER"


def serialize_artifact_versions(versions: list[dict]) -> str:
    """JSON-encode the `versions` registryVersion->storageVersion bookkeeping
    list before it hits a graph doc, so it round-trips identically through
    ArangoDB (native nested storage — this is just belt-and-suspenders there)
    and Neo4j, whose driver rejects list-of-map node properties outright
    (only primitives/arrays-of-primitives are storable). See
    `deserialize_artifact_versions` for the inverse, and
    `neo4j_provider._extract_legacy_record_group_ids` for the same
    stringified-JSON-property pattern used elsewhere in this codebase."""
    return json.dumps(versions or [])


def deserialize_artifact_versions(raw: Any) -> list[dict]:
    """Inverse of `serialize_artifact_versions`. Also accepts a native list
    unchanged — defensive for in-memory graph-provider test doubles that
    store whatever Python value they were given without a real DB
    round-trip."""
    if not raw:
        return []
    if isinstance(raw, list):
        return raw
    try:
        parsed = json.loads(raw)
    except (ValueError, TypeError):
        return []
    return parsed if isinstance(parsed, list) else []


# Key of a `versions` entry naming the run that wrote that version. Present (even as None) means it was recorded.
ARTIFACT_VERSION_RUN_KEY = "runId"


class ArtifactVersionWriter(BaseModel):
    """The run that wrote one version of an artifact; `run_id` is None for a version no run wrote."""

    run_id: str | None = None


def _run_id_value(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def artifact_version_writer(artifact_doc: dict | None, version: int) -> ArtifactVersionWriter | None:
    """Who wrote `version` of the artifact whose `artifacts` document this is, or None when that is not known.

    Version 1 is the creating run's (`runId`, set once at creation). A later version names its run in its
    `versions` entry; an entry without the key (a file versioned before runs were kept per version, or
    bookkeeping rebuilt after a lost write) and a version with no entry are not known.
    """
    doc = artifact_doc or {}
    if version == 1:
        return ArtifactVersionWriter(run_id=_run_id_value(doc.get("runId")))
    if version < 1:
        return None
    for entry in deserialize_artifact_versions(doc.get("versions")):
        if entry.get("registryVersion") == version and ARTIFACT_VERSION_RUN_KEY in entry:
            return ArtifactVersionWriter(run_id=_run_id_value(entry.get(ARTIFACT_VERSION_RUN_KEY)))
    return None


class ArtifactRecord(Record):
    """Record class for Artifacts"""
    description: str = Field(description="Description of the artifact", default="")
    lifecycle_status: LifecycleStatus = Field(description="Lifecycle status of the artifact", default=LifecycleStatus.PUBLISHED)
    artifact_type: ArtifactType = Field(default=ArtifactType.OTHER, description="Type of artifact")
    source_tool: str | None = Field(default=None, description="Tool that generated this artifact (e.g. coding_sandbox.execute_python)")
    conversation_id: str | None = Field(default=None, description="Conversation that produced this artifact")
    run_id: str | None = Field(default=None, description="Node-minted runId of the agent run that created this artifact")
    service_agent_run: bool = Field(default=False, description="Made by a service-account agent's run")
    is_temporary: bool = Field(default=False, description="Whether this artifact is eligible for automatic cleanup")
    expires_at: int | None = Field(default=None, description="Epoch ms timestamp for auto-cleanup of temporary artifacts")
    visibility: ArtifactVisibility = Field(
        default=ArtifactVisibility.VISIBLE,
        description="VISIBLE artifacts are surfaced to the user; STAGING artifacts are saved but suppressed from SSE events and markers",
    )
    # Logical identity within a conversation — stable across versions, used
    # to match a re-run's output file name against an EXISTING artifact
    # instead of a new one (see `VersionManager.resolve_by_logical_name`).
    # Defaults to `record_name` when not set explicitly.
    logical_name: str | None = Field(default=None, description="Stable logical name unique within the conversation, used to identify successive versions of the same artifact")
    # SHA-256 of the CURRENT version's content — enables cheap dedup: a
    # re-run producing byte-identical content skips the version bump
    # entirely (see `VersionManager.add_version`).
    content_hash: str | None = Field(default=None, description="SHA-256 hex digest of the current version's content")
    result_schema: dict | None = Field(default=None, description="JSON Schema describing the tool result structure, for TOOL_RESULT artifacts")
    # Explicit registryVersion -> storageVersion bookkeeping, one entry per
    # version that has been given a durable blob index (see
    # `VersionManager.add_version`). Never derive this mapping
    # arithmetically from `version` — Node's `versionHistory` numbering can
    # shift (lazy v0, out-of-band `isDocumentChanged` snapshots), so each
    # entry records what actually happened at write time. Each entry:
    # {"registryVersion": int, "storageVersion": int, "contentHash": str,
    #  "sizeBytes": int, "createdAt": int}.
    versions: list[dict] = Field(default_factory=list, description="Explicit per-version storage index bookkeeping")

    def to_arango_artifact_record(self) -> dict:
        """Return artifact sub-record for the ``artifacts`` collection."""
        _, ext = os.path.splitext(self.record_name) if self.record_name else ("", "")
        return {
            "_key": self.id,
            "orgId": self.org_id,
            "name": self.record_name,
            "extension": ext.lstrip(".") if ext else None,
            "mimeType": self.mime_type,
            "sizeInBytes": self.size_in_bytes,
            "description": self.description,
            "lifecycleStatus": self.lifecycle_status.value,
            "artifactType": self.artifact_type.value,
            "sourceTool": self.source_tool,
            "conversationId": self.conversation_id,
            "runId": self.run_id,
            "isTemporary": self.is_temporary,
            "expiresAt": self.expires_at,
            "visibility": self.visibility.value,
            "logicalName": self.logical_name or self.record_name,
            "contentHash": self.content_hash,
            "resultSchema": self.result_schema,
            "versions": serialize_artifact_versions(self.versions) if self.versions else None,
            # Only when set: a collection whose schema predates the field still takes every other artifact.
            **({"serviceAgentRun": True} if self.service_agent_run else {}),
        }

    @staticmethod
    def from_arango_record(artifact_doc: dict, record_doc: dict) -> "ArtifactRecord":
        """Create ArtifactRecord from ArangoDB documents (records + artifacts collections)."""
        conn_name_value = record_doc.get("connectorName")
        try:
            connector_name = Connectors(conn_name_value) if conn_name_value else Connectors.CODING_SANDBOX
        except ValueError:
            connector_name = Connectors.CODING_SANDBOX

        lifecycle_raw = artifact_doc.get("lifecycleStatus")
        try:
            lifecycle = LifecycleStatus(lifecycle_raw) if lifecycle_raw else LifecycleStatus.PUBLISHED
        except ValueError:
            lifecycle = LifecycleStatus.PUBLISHED

        artifact_type_raw = artifact_doc.get("artifactType")
        try:
            artifact_type = ArtifactType(artifact_type_raw) if artifact_type_raw else ArtifactType.OTHER
        except ValueError:
            artifact_type = ArtifactType.OTHER

        visibility_raw = artifact_doc.get("visibility")
        try:
            visibility = ArtifactVisibility(visibility_raw) if visibility_raw else ArtifactVisibility.VISIBLE
        except ValueError:
            visibility = ArtifactVisibility.VISIBLE

        return ArtifactRecord(
            id=record_doc.get("id", record_doc.get("_key")),
            org_id=record_doc["orgId"],
            record_name=record_doc["recordName"],
            record_type=RecordType(record_doc["recordType"]),
            external_record_id=record_doc["externalRecordId"],
            external_revision_id=record_doc.get("externalRevisionId"),
            external_record_group_id=record_doc.get("externalGroupId"),
            record_group_id=record_doc.get("recordGroupId"),
            source_attributes=parse_source_attributes(record_doc.get("sourceAttributes")),
            root_record_group_id=record_doc.get("rootRecordGroupId"),
            parent_external_record_id=record_doc.get("externalParentId"),
            version=record_doc["version"],
            origin=OriginTypes(record_doc["origin"]),
            connector_name=connector_name,
            stored_connector_name=conn_name_value,
            connector_id=record_doc.get("connectorId"),
            mime_type=record_doc.get("mimeType"),
            weburl=record_doc.get("webUrl"),
            created_at=record_doc.get("createdAtTimestamp"),
            updated_at=record_doc.get("updatedAtTimestamp"),
            source_created_at=record_doc.get("sourceCreatedAtTimestamp"),
            source_updated_at=record_doc.get("sourceLastModifiedTimestamp"),
            virtual_record_id=record_doc.get("virtualRecordId"),
            preview_renderable=record_doc.get("previewRenderable", True),
            hide_weburl=bool(record_doc.get("hideWeburl")),
            description=artifact_doc.get("description", ""),
            lifecycle_status=lifecycle,
            artifact_type=artifact_type,
            source_tool=artifact_doc.get("sourceTool"),
            conversation_id=artifact_doc.get("conversationId"),
            run_id=artifact_doc.get("runId"),
            service_agent_run=artifact_doc.get("serviceAgentRun") is True,
            is_temporary=artifact_doc.get("isTemporary", False),
            expires_at=artifact_doc.get("expiresAt"),
            visibility=visibility,
            logical_name=artifact_doc.get("logicalName"),
            content_hash=artifact_doc.get("contentHash"),
            result_schema=artifact_doc.get("resultSchema"),
            versions=deserialize_artifact_versions(artifact_doc.get("versions")),
            access_rule=read_access_rule(record_doc),
            **Record.delete_state_from_arango(record_doc),
            **Record.stored_content_from_arango(record_doc),
            **Record.dates_from_arango(record_doc),
            **Record.progress_state_from_arango(record_doc),
        )

        
def repo_key(name: str | None) -> str | None:
    """A record group's name as a repo is looked up by it: the last ``/`` segment, casefolded. A name and a repo match only if their keys do
    (``code_graph.ops._repo_matches``), so the key finds every candidate group by an index."""
    return None if name is None else name.rsplit("/", 1)[-1].casefold()


class RecordGroup(StampedOnce):
    id: str = Field(description="Unique identifier for the record group", default_factory=lambda: str(uuid4()))
    org_id: str = Field(description="Unique identifier for the organization", default="")
    name: str = Field(description="Name of the record group")
    short_name: str | None = Field(default=None, description="Short name of the record group")
    description: str | None = Field(default=None, description="Description of the record group")
    external_group_id: str | None = Field(description="External identifier for the record group")
    parent_external_group_id: str | None = Field(default=None, description="External identifier for the parent record group")
    parent_record_group_id: str | None = Field(default=None, description="Internal identifier for the parent record group")
    connector_name: Connectors = Field(description="Name of the connector used to create the record group")
    # The name the stored document held, set by the parser (as on Record): a missing one reads as the knowledge base.
    stored_connector_name: object = Field(default=None, exclude=True, repr=False)
    connector_id: str = Field(description="Unique identifier for the connector configuration instance")
    web_url: str | None = Field(default=None, description="Web URL of the record group")
    # None leaves hideWeburl out of the stored group: a store whose record-group schema predates it refuses a group that carries it.
    hide_weburl: bool | None = Field(default=None, description="Flag indicating if web URL should be hidden; None when the group does not set it")
    # A chat conversation's kind (PUBLIC, PRIVATE, DM, GROUP_DM) and sharing (EXTERNAL, ORG, NONE); None when the source
    # did not say, so a save that did not read them keeps what an earlier one stored.
    channel_type: str | None = Field(default=None, description="A chat conversation's kind; None when not read")
    channel_sharing: str | None = Field(default=None, description="A chat conversation's sharing; None when not read")
    group_type: RecordGroupType | None = Field(description="Type of the record group")
    created_at: int = Field(default_factory=get_epoch_timestamp_in_ms, description="Epoch timestamp in milliseconds of the record group creation")
    updated_at: int = Field(default_factory=get_epoch_timestamp_in_ms, description="Epoch timestamp in milliseconds of the record group update")
    source_created_at: int | None = Field(default=None, description="Epoch timestamp in milliseconds of the record group creation in the source system")
    source_updated_at: int | None = Field(default=None, description="Epoch timestamp in milliseconds of the record group update in the source system")
    inherit_permissions: bool | None = Field(default=False, description="Permissions for the record group")
    # As on Record: read per node by the traversal, so stored rather than
    # inferred from an edge. A Confluence space is RESTRICTED — it carries its
    # own permission list, so inheriting from the App is never enough alone.
    access_rule: AccessRule = Field(default=AccessRule.OPEN, description="How this group's own permissions combine with its ancestors': OPEN, STRICT, RESTRICTED or PARENT_AND_GRANT")
    is_internal: bool | None = Field(default=False, description="Flag indicating if the record group is for internal use")
    hide_children: bool | None = Field(
        default=False,
        description="When true, child records are hidden in the knowledge-base tree UI",
    )
    access_only: bool = Field(
        default=False,
        description="Carries access only (a Jira security level): never a Knowledge Hub row, its records are listed where they are filed",
    )
    is_deleted_at_source: bool = Field(
        default=False,
        description="Gone at the source and kept only while records in the trash belong to it",
    )
    permission_model: PermissionModel | None = Field(
        default=None,
        description=(
            "RECORD_GROUP_LEVEL when the source guarantees every record under this "
            "group carries the group's permissions, so search may trust the "
            "group without re-checking each record. Left unset the record is "
            "verified individually, which is always correct and never over-shares "
        ),
    )

    def to_arango_base_record_group(self) -> dict:
        doc = {
            "_key": self.id,
            "orgId": self.org_id,
            "groupName": self.name,
            "repoKey": repo_key(self.name),
            "shortName": self.short_name,
            "description": self.description,
            "externalGroupId": self.external_group_id,
            "parentExternalGroupId": self.parent_external_group_id,
            "connectorName": self.connector_name.value,
            "connectorId": self.connector_id,
            "groupType": self.group_type.value,
            "isInternal": self.is_internal,
            "hideChildren": self.hide_children,
            "accessOnly": self.access_only,
            "accessRule": self.access_rule.value,
            "permissionModel": (self.permission_model.value if self.permission_model else None),
            "webUrl": self.web_url,
            **({"hideWeburl": self.hide_weburl} if self.hide_weburl is not None else {}),
            **({"channelType": self.channel_type} if self.channel_type is not None else {}),
            **({"channelSharing": self.channel_sharing} if self.channel_sharing is not None else {}),
            "createdAtTimestamp": self.created_at,
            "updatedAtTimestamp": self.updated_at,
            "sourceCreatedAtTimestamp": self.source_created_at,
            "sourceLastModifiedTimestamp": self.source_updated_at,
            # A source that lists the group again takes back a group kept only for the trash.
            "isDeletedAtSource": False,
            "deletedAtSourceTimestamp": None,
        }
        # A parser's default is never written back over what the document held; every store merges an update.
        if "stored_connector_name" in self.model_fields_set and self.stored_connector_name != self.connector_name.value:
            del doc["connectorName"]
        return doc

    @staticmethod
    def from_arango_base_record_group(arango_base_record_group: dict) -> "RecordGroup":
        stored = arango_base_record_group.get("connectorName")
        return RecordGroup(
            id=arango_base_record_group.get("id", arango_base_record_group.get("_key")),
            org_id=arango_base_record_group.get("orgId", ""),
            name=arango_base_record_group.get("groupName"),
            short_name=arango_base_record_group.get("shortName"),
            description=arango_base_record_group.get("description"),
            external_group_id=arango_base_record_group.get("externalGroupId"),
            parent_external_group_id=arango_base_record_group.get("parentExternalGroupId"),
            connector_name=stored if stored is not None else Connectors.KNOWLEDGE_BASE,
            stored_connector_name=stored,
            connector_id=arango_base_record_group.get("connectorId"),
            is_internal=arango_base_record_group.get("isInternal", False),
            hide_children=arango_base_record_group.get("hideChildren", False),
            access_only=bool(arango_base_record_group.get("accessOnly", False)),
            group_type=arango_base_record_group.get("groupType", RecordGroupType.KB),
            web_url=arango_base_record_group.get("webUrl"),
            hide_weburl=None if (hide := arango_base_record_group.get("hideWeburl")) is None else bool(hide),
            channel_type=arango_base_record_group.get("channelType"),
            channel_sharing=arango_base_record_group.get("channelSharing"),
            created_at=arango_base_record_group.get("createdAtTimestamp", get_epoch_timestamp_in_ms()),
            updated_at=arango_base_record_group.get("updatedAtTimestamp", get_epoch_timestamp_in_ms()),
            source_created_at=arango_base_record_group.get("sourceCreatedAtTimestamp"),
            source_updated_at=arango_base_record_group.get("sourceLastModifiedTimestamp"),
            permission_model=arango_base_record_group.get("permissionModel"),
            access_rule=read_access_rule(arango_base_record_group),
            is_deleted_at_source=arango_base_record_group.get("isDeletedAtSource") is True,
        )

class ArtifactsRecordGroup(RecordGroup):
    """Record group class for Artifacts"""
    description: str = Field(description="Description of the artifact", default="")

class CodeFileRecord(Record):
    """Record class for Code Files"""

    file_path: str | None = None
    file_hash: str | None = None
    extension: str | None = None
    language: str | None = None
    # source | test | config | build | migration | script | type_definition |
    # generated. Classified by the connector from the path alone; the resolver
    # reads it instead of re-deriving "is this a test?" from the path.
    file_role: str | None = None
    # The connector's "Index Generated Code" switch for this save (GitHub/GitLab; None: no generated-outcome rule). Never stored or sent.
    _generated_ok: bool | None = PrivateAttr(default=None)
    # The commit this version of the file was synced at (P-8).
    commit_sha: str | None = None
    # The connector found the file larger than it will download (its size was never read: the host left it out of a
    # size-filtered fetch). Kept on the code-file document, not on the record, and cleared by every write of the file.
    source_over_size_limit: bool | None = None

    def to_llm_context(self, frontend_url: str | None = None, *, include_full_semantic: bool = True) -> str:
        """Adds the repo-relative path the code-graph tools address files by.

        `Name` is a bare basename and `External ID` is a connector-specific URL,
        so without this line a search hit carries no argument `get_neighbour`/
        `read_code` accept — the only way left to obtain one is a
        `query_code_graph` listing, which is why traces show every traversal
        preceded by one.
        """
        base = super().to_llm_context(
            frontend_url=frontend_url, include_full_semantic=include_full_semantic,
        )
        if not self.file_path:
            return base
        return _context_block(base, f"Path: {one_line(self.file_path)}")

    def to_kafka_record(self) -> dict:
        return {
            "recordId": self.id,
            "orgId": self.org_id,
            "recordName": self.record_name,
            "recordType": self.record_type.value,
            "connectorName": self.connector_name.value,
            "connectorId": self.connector_id,
            "mimeType": self.mime_type,
            "extension": self.extension,
            "createdAtTimestamp": self.created_at,
            "updatedAtTimestamp": self.updated_at,
            "origin": self.origin.value,
            "webUrl": self.weburl,
            "sourceCreatedAtTimestamp": self.source_created_at,
            "sourceLastModifiedTimestamp": self.source_updated_at,
            "filePath": self.file_path,
            "fileHash": self.file_hash,
            "language": self.language,
            "fileRole": self.file_role,
            "commitSha": self.commit_sha,
        }

    def to_arango_record(self) -> dict:
        return {
            "_key": self.id,
            "orgId": self.org_id,
            "name": self.record_name,
            "filePath": self.file_path,
            "fileHash": self.file_hash,
            "extension": self.extension,
            "language": self.language,
            # Left out when unknown: the stores merge a code-file write, so the stored role is kept.
            **({"fileRole": self.file_role} if self.file_role is not None else {}),
            "commitSha": self.commit_sha,
            # The record's scope, so a path is looked up within a connector and a repo, not across the organisation.
            "connectorId": self.connector_id,
            "recordGroupId": self.record_group_id,
            # Always written (null when unknown): the stores merge a code-file write, so a missing key would keep an earlier marker.
            "sourceOverSizeLimit": self.source_over_size_limit,
        }

    @staticmethod
    def from_arango_record(
        arango_base_code_file_record: dict, arango_base_record: dict
    ) -> "CodeFileRecord":
        """Create CodeFileRecord from ArangoDB documents (records + codeFiles collections)"""
        conn_name_value = arango_base_record.get("connectorName")
        try:
            connector_name = Connectors(conn_name_value) if conn_name_value else Connectors.KNOWLEDGE_BASE
        except ValueError:
            connector_name = Connectors.KNOWLEDGE_BASE
        extension = arango_base_code_file_record.get("extension")
        if not extension:
            # Older code-file docs omitted extension; derive from name for reindex.
            name = arango_base_record.get("recordName") or ""
            base = name.rsplit("/", 1)[-1]
            if "." in base:
                extension = base.rsplit(".", 1)[-1].lower()
        return CodeFileRecord(
            id=arango_base_record.get("id", arango_base_record.get("_key")),
            org_id=arango_base_record["orgId"],
            record_name=arango_base_record["recordName"],
            record_type=RecordType(arango_base_record["recordType"]),
            external_record_id=arango_base_record["externalRecordId"],
            external_revision_id=arango_base_record.get("externalRevisionId"),
            external_record_group_id=arango_base_record.get("externalGroupId"),
            record_group_id=arango_base_record.get("recordGroupId"),
            source_attributes=parse_source_attributes(arango_base_record.get("sourceAttributes")),
            root_record_group_id=arango_base_record.get("rootRecordGroupId"),
            parent_external_record_id=arango_base_record.get("externalParentId"),
            record_group_type=arango_base_record.get("recordGroupType"),
            version=arango_base_record.get("version", 0),
            origin=OriginTypes(arango_base_record["origin"]),
            connector_name=connector_name,
            stored_connector_name=conn_name_value,
            connector_id=arango_base_record.get("connectorId") or "",
            mime_type=arango_base_record.get("mimeType", MimeTypes.UNKNOWN.value),
            weburl=arango_base_record.get("webUrl"),
            created_at=arango_base_record.get("createdAtTimestamp"),
            updated_at=arango_base_record.get("updatedAtTimestamp"),
            source_created_at=arango_base_record.get("sourceCreatedAtTimestamp"),
            source_updated_at=arango_base_record.get("sourceLastModifiedTimestamp"),
            processing_started_at=arango_base_record.get("processingStartedAt"),
            virtual_record_id=arango_base_record.get("virtualRecordId"),
            parsing_status=arango_base_record.get("parsingStatus", ProgressStatus.NOT_STARTED.value),
            **Record.progress_state_from_arango(arango_base_record),
            preview_renderable=arango_base_record.get("previewRenderable", True),
            is_shared=arango_base_record.get("isShared", False),
            is_vlm_ocr_processed=arango_base_record.get("isVLMOcrProcessed", False),
            is_dependent_node=arango_base_record.get("isDependentNode", False),
            parent_node_id=arango_base_record.get("parentNodeId"),
            hide_weburl=bool(arango_base_record.get("hideWeburl")),
            is_internal=arango_base_record.get("isInternal", False),
            is_placeholder=arango_base_record.get("isPlaceholder", False),

            edition_fields=edition_fields_of(arango_base_record),
            reason=arango_base_record.get("reason"),
            file_path=arango_base_code_file_record.get("filePath"),
            file_hash=arango_base_code_file_record.get("fileHash"),
            extension=extension,
            language=arango_base_code_file_record.get("language"),
            file_role=arango_base_code_file_record.get("fileRole"),
            commit_sha=arango_base_code_file_record.get("commitSha"),
            source_over_size_limit=arango_base_code_file_record.get("sourceOverSizeLimit"),
            access_rule=read_access_rule(arango_base_record),
            **Record.delete_state_from_arango(arango_base_record),
            **Record.stored_content_from_arango(arango_base_record),
            **Record.dates_from_arango(arango_base_record),
        )


class Anyone(StampedOnce):
    id: str = Field(description="Unique identifier for the anyone", default_factory=lambda: str(uuid4()))
    name: str = Field(description="Name of the anyone")
    created_at: int = Field(default_factory=get_epoch_timestamp_in_ms, description="Epoch timestamp in milliseconds of the anyone creation")
    updated_at: int = Field(default_factory=get_epoch_timestamp_in_ms, description="Epoch timestamp in milliseconds of the anyone update")
    source_created_at: int | None = Field(default=None, description="Epoch timestamp in milliseconds of the anyone creation in the source system")
    source_updated_at: int | None = Field(default=None, description="Epoch timestamp in milliseconds of the anyone update in the source system")
    org_id: str = Field(default="", description="Unique identifier for the organization")

class AnyoneWithLink(StampedOnce):
    id: str = Field(description="Unique identifier for the anyone with link", default_factory=lambda: str(uuid4()))
    name: str = Field(description="Name of the anyone with link")
    created_at: int = Field(default_factory=get_epoch_timestamp_in_ms, description="Epoch timestamp in milliseconds of the anyone with link creation")
    updated_at: int = Field(default_factory=get_epoch_timestamp_in_ms, description="Epoch timestamp in milliseconds of the anyone with link update")
    source_created_at: int | None = Field(default=None, description="Epoch timestamp in milliseconds of the anyone with link creation in the source system")
    source_updated_at: int | None = Field(default=None, description="Epoch timestamp in milliseconds of the anyone with link update in the source system")
    org_id: str = Field(default="", description="Unique identifier for the organization")

class AnyoneSameOrg(StampedOnce):
    id: str = Field(description="Unique identifier for the anyone same org", default_factory=lambda: str(uuid4()))
    name: str = Field(description="Name of the anyone same org")
    created_at: int = Field(default_factory=get_epoch_timestamp_in_ms, description="Epoch timestamp in milliseconds of the anyone same org creation")
    updated_at: int = Field(default_factory=get_epoch_timestamp_in_ms, description="Epoch timestamp in milliseconds of the anyone same org update")
    source_created_at: int | None = Field(default=None, description="Epoch timestamp in milliseconds of the anyone same org creation in the source system")
    source_updated_at: int | None = Field(default=None, description="Epoch timestamp in milliseconds of the anyone same org update in the source system")
    org_id: str = Field(default="", description="Unique identifier for the organization")

class Org(StampedOnce):
    id: str = Field(description="Unique identifier for the organization", default_factory=lambda: str(uuid4()))
    name: str = Field(description="Name of the organization")
    created_at: int = Field(default_factory=get_epoch_timestamp_in_ms, description="Epoch timestamp in milliseconds of the organization creation")
    updated_at: int = Field(default_factory=get_epoch_timestamp_in_ms, description="Epoch timestamp in milliseconds of the organization update")
    source_created_at: int | None = Field(default=None, description="Epoch timestamp in milliseconds of the organization creation in the source system")
    source_updated_at: int | None = Field(default=None, description="Epoch timestamp in milliseconds of the organization update in the source system")
    org_id: str = Field(default="", description="Unique identifier for the organization")
    account_type: str | None = Field(default=None, description="Account type - individual or enterprise")
    is_external: bool | None = Field(default=None, description="Whether the org is an external account (e.g. Salesforce account)")
    is_active: bool | None = Field(default=None, description="Whether the organization is active")
    website: str | None = Field(default=None, description="Organization website URL")
    industry: str | None = Field(default=None, description="Industry sector")
    ownership_type: str | None = Field(default=None, description="Ownership type: public, private, subsidiary, government, other")
    phone: str | None = Field(default=None, description="Organization phone number")
    duns_id: str | None = Field(default=None, description="DUNS number (Data Universal Numbering System)")
    parent_org_id: str | None = Field(default=None, description="The org an external organisation belongs to")

    def to_arango_org(self) -> dict[str, Any]:
        """Convert Org model to ArangoDB document format. Output matches orgs_schema (no extra fields)."""
        return {
            "_key": self.id,
            "name": self.name,
            "accountType": self.account_type if self.account_type is not None else "enterprise",
            "isActive": self.is_active if self.is_active is not None else True,
            "isExternal": self.is_external if self.is_external is not None else False,
            "website": self.website,
            "industry": self.industry,
            "ownershipType": self.ownership_type,
            "phone": self.phone,
            "dunsId": self.duns_id,
            "createdAtTimestamp": self.created_at,
            "updatedAtTimestamp": self.updated_at,
            "sourceCreatedAtTimestamp": self.source_created_at,
            "sourceLastModifiedTimestamp": self.source_updated_at,
            **({"parentOrgId": self.parent_org_id} if self.parent_org_id else {}),
            **({"normalizedName": self._organization_key()} if self.is_external else {}),
        }

    def _organization_key(self) -> str:
        # Imported here: app.modules.entity_resolution imports this module.
        from app.modules.entity_resolution.organizations import organization_key

        return organization_key(self.name)

    @staticmethod
    def from_arango_org(data: dict[str, Any]) -> 'Org':
        """Create Org model from ArangoDB document."""
        return Org(
            id=data.get("id", data.get("_key")),
            name=data.get("name", ""),
            created_at=data.get("createdAtTimestamp", get_epoch_timestamp_in_ms()),
            updated_at=data.get("updatedAtTimestamp", get_epoch_timestamp_in_ms()),
            source_created_at=data.get("sourceCreatedAtTimestamp"),
            source_updated_at=data.get("sourceLastModifiedTimestamp"),
            org_id=data.get("orgId", ""),
            account_type=data.get("accountType"),
            is_external=data.get("isExternal", False),
            is_active=data.get("isActive"),
            website=data.get("website"),
            industry=data.get("industry"),
            ownership_type=data.get("ownershipType"),
            phone=data.get("phone"),
            duns_id=data.get("dunsId"),
            parent_org_id=data.get("parentOrgId"),
        )

class Domain(StampedOnce):
    id: str = Field(description="Unique identifier for the domain", default_factory=lambda: str(uuid4()))
    name: str = Field(description="Name of the domain")
    created_at: int = Field(default_factory=get_epoch_timestamp_in_ms, description="Epoch timestamp in milliseconds of the domain creation")
    updated_at: int = Field(default_factory=get_epoch_timestamp_in_ms, description="Epoch timestamp in milliseconds of the domain update")
    source_created_at: int | None = Field(default=None, description="Epoch timestamp in milliseconds of the domain creation in the source system")
    source_updated_at: int | None = Field(default=None, description="Epoch timestamp in milliseconds of the domain update in the source system")
    org_id: str = Field(default="", description="Unique identifier for the organization")

class AnyOneWithLink(StampedOnce):
    id: str = Field(description="Unique identifier for the anyone with link", default_factory=lambda: str(uuid4()))
    name: str = Field(description="Name of the anyone with link")
    created_at: int = Field(default_factory=get_epoch_timestamp_in_ms, description="Epoch timestamp in milliseconds of the anyone with link creation")
    updated_at: int = Field(default_factory=get_epoch_timestamp_in_ms, description="Epoch timestamp in milliseconds of the anyone with link update")
    source_created_at: int | None = Field(default=None, description="Epoch timestamp in milliseconds of the anyone with link creation in the source system")
    source_updated_at: int | None = Field(default=None, description="Epoch timestamp in milliseconds of the anyone with link update in the source system")
    org_id: str = Field(default="", description="Unique identifier for the organization")


class User(BaseModel):
    id: str = Field(description="Unique identifier for the user", default_factory=lambda: str(uuid4()))
    email: str
    source_user_id: str | None = None
    org_id: str | None = None
    user_id: str | None = None
    is_active: bool | None = None
    first_name: str | None = None
    middle_name: str | None = None
    last_name: str | None = None
    full_name: str | None = None
    title: str | None = None


    def to_arango_base_record(self) -> dict[str, Any]:
        return {
            "email": self.email,
            "fullName": self.full_name,
            "isActive": self.is_active,
        }

    def validate(self) -> bool:
        return self.email is not None and self.email != ""

    def key(self) -> str:
        return self.email

    @staticmethod
    def from_arango_user(data: dict[str, Any]) -> 'User':
        return User(
            id=data.get("id", data.get("_key")),
            email=data.get("email", ""),
            org_id=data.get("orgId", ""),
            user_id=data.get("userId"),
            is_active=data.get("isActive", False),
            first_name=data.get("firstName"),
            middle_name=data.get("middleName"),
            last_name=data.get("lastName"),
            full_name=data.get("fullName"),
            title=data.get("title"),
        )


class UserGroup(BaseModel):
    source_user_group_id: str
    name: str
    mail: str | None = None
    id: str | None = None
    description: str | None = None
    created_at_timestamp: float | None = None
    updated_at_timestamp: float | None = None
    last_sync_timestamp: float | None = None
    source_created_at_timestamp: float | None = None
    source_last_modified_timestamp: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "created_at_timestamp": self.created_at_timestamp,
            "updated_at_timestamp": self.updated_at_timestamp,
            "last_sync_timestamp": self.last_sync_timestamp,
            "source_created_at_timestamp": self.source_created_at_timestamp,
            "source_last_modified_timestamp": self.source_last_modified_timestamp
        }

    def validate(self) -> bool:
        return True

    def key(self) -> str:
        return self.id


class Person(StampedOnce):
    """Someone who is not an organization member: an external collaborator,
    or a person a connector names (a document's author) without an account.

    Keyed by (org_id, email). A source that names a person only by its own
    user id (Jira, Notion) gives no email; such a node is keyed by
    (org_id, source_key) instead, ``source_key`` being ``"<connector id>:<source user id>"``, or
    ``"<namespace>:<source user id>"`` for a connector whose ids are global across a source's products
    (``connectors/core/interfaces/connector/identity.py``).
    """
    id: str = Field(description="Unique identifier", default_factory=lambda: str(uuid4()))
    email: str | None = Field(default=None, description="Email address")
    source_key: str | None = Field(default=None, description="'<connector id or identity namespace>:<source user id>' when there is no email")
    org_id: str | None = Field(default=None, description="Owning org for this Person")
    created_at: int = Field(default_factory=get_epoch_timestamp_in_ms, description="Creation timestamp")
    updated_at: int = Field(default_factory=get_epoch_timestamp_in_ms, description="Update timestamp")
    full_name: str | None = Field(default=None, description="Display name")
    # Salesforce contact fields
    first_name: str | None = Field(default=None, description="First name")
    last_name: str | None = Field(default=None, description="Last name")
    phone: str | None = Field(default=None, description="Phone number")

    def to_arango_person(self) -> dict[str, Any]:
        doc = {
            "_key": self.id,
            "orgId": self.org_id,
            "createdAtTimestamp": self.created_at,
            "updatedAtTimestamp": self.updated_at,
            "fullName": self.full_name,
            "firstName": self.first_name,
            "lastName": self.last_name,
            "phone": self.phone,
        }
        # Only the keys that are set: an older pod's strict schema (email
        # required, no sourceKey) must still accept an email person mid-rollout.
        if self.email:
            # (orgId, email) is the business key; upserts match on exact equality,
            # so the stored form must be normalised or Foo@x.com and foo@x.com
            # become two nodes.
            doc["email"] = self.email.lower()
        if self.source_key:
            doc["sourceKey"] = self.source_key
        return doc

    @staticmethod
    def from_arango_person(data: dict[str, Any]) -> 'Person':
        return Person(
            id=data.get("_key"),
            email=data.get("email"),
            source_key=data.get("sourceKey"),
            org_id=data.get("orgId"),
            created_at=data.get("createdAtTimestamp", get_epoch_timestamp_in_ms()),
            updated_at=data.get("updatedAtTimestamp", get_epoch_timestamp_in_ms()),
            full_name=data.get("fullName"),
            first_name=data.get("firstName"),
            last_name=data.get("lastName"),
            phone=data.get("phone"),
        )


class AppUser(StampedOnce):
    app_name: Connectors = Field(description="Name of the app")
    connector_id: str = Field(description="Unique identifier for the connector")
    id: str = Field(description="Unique identifier for the user", default_factory=lambda: str(uuid4()))
    source_user_id: str = Field(description="Unique identifier for the user in the source system")
    org_id: str = Field(default="", description="Unique identifier for the organization")
    email: str = Field(description="Email of the user")
    full_name: str = Field(description="Name of the user")
    created_at: int = Field(default_factory=get_epoch_timestamp_in_ms, description="Epoch timestamp in milliseconds of the user creation")
    updated_at: int = Field(default_factory=get_epoch_timestamp_in_ms, description="Epoch timestamp in milliseconds of the user update")
    source_created_at: int | None = Field(default=None, description="Epoch timestamp in milliseconds of the user creation in the source system")
    source_updated_at: int | None = Field(default=None, description="Epoch timestamp in milliseconds of the user update in the source system")
    is_active: bool = Field(default=False, description="Whether the user is active")
    is_disabled: bool = Field(default=False, description="Whether an admin has switched the user's account off here; read only, never stored from here")
    title: str | None = Field(default=None, description="Title of the user")
    is_guest: bool = Field(default=False, description="Whether the source directory lists the user as a guest; a synced guest is not made an org member")
    source_role: str | None = Field(default=None, description="The user's administrative role in the source (e.g. team admin); not a job title and not stored")

    def to_arango_base_user(self) -> dict:
        return {
            "_key": self.id,
            "orgId": self.org_id,
            "email": self.email,
            "fullName": self.full_name,
            "userId": self.source_user_id,
            "isActive": self.is_active,
            "createdAtTimestamp": self.created_at,
            "updatedAtTimestamp": self.updated_at,
            # "designation" is the graph user field the schema already allows; it rejects null.
            **({"designation": self.title} if self.title else {}),
        }

    @staticmethod
    def from_arango_user(data: dict[str, Any]) -> 'AppUser':
        return AppUser(
            id=data.get("id", data.get("_key")),
            email=data.get("email", ""),
            org_id=data.get("orgId", ""),
            user_id=data.get("userId"),
            is_active=data.get("isActive", False),
            is_disabled=data.get("isDisabled") is True,
            full_name=data.get("fullName"),
            title=data.get("designation") or data.get("title"),
            source_user_id=data.get("sourceUserId", ""),
            app_name=Connectors(data.get("appName", Connectors.UNKNOWN.value).replace("_", " ").upper()),
            connector_id=data.get("connectorId", ""),
        )

class AppUserGroup(StampedOnce):
    id: str = Field(description="Unique identifier for the user group", default_factory=lambda: str(uuid4()))
    app_name: Connectors = Field(description="Name of the app")
    connector_id: str = Field(description="Unique identifier for the connector")
    source_user_group_id: str = Field(description="Unique identifier for the user group in the source system")
    name: str = Field(description="Name of the user group")
    created_at: int = Field(default_factory=get_epoch_timestamp_in_ms, description="Epoch timestamp in milliseconds of the user group creation")
    updated_at: int = Field(default_factory=get_epoch_timestamp_in_ms, description="Epoch timestamp in milliseconds of the user group update")
    source_created_at: int | None = Field(default=None, description="Epoch timestamp in milliseconds of the user group creation in the source system")
    source_updated_at: int | None = Field(default=None, description="Epoch timestamp in milliseconds of the user group update in the source system")
    org_id: str = Field(default="", description="Unique identifier for the organization")
    description: str | None = Field(default=None, description="Description of the user group")

    def to_arango_base_user_group(self) -> dict[str, Any]:
        """
        Converts the AppUserGroup model to a dictionary that matches the ArangoDB schema.
        """
        return {
            "_key": self.id,
            "orgId": self.org_id,
            "name": self.name,
            "appName": self.app_name.value,
            "externalGroupId": self.source_user_group_id,
            "connectorName": self.app_name.value,
            "connectorId": self.connector_id,
            "createdAtTimestamp": self.created_at,
            "updatedAtTimestamp": self.updated_at,
            "sourceCreatedAtTimestamp": self.source_created_at,
            "sourceLastModifiedTimestamp": self.source_updated_at,

        }

    @staticmethod
    def from_arango_base_user_group(arango_doc: dict[str, Any]) -> "AppUserGroup":
        return AppUserGroup(
            id=arango_doc.get("id", arango_doc.get("_key")),
            org_id=arango_doc.get("orgId", ""),
            name=arango_doc["name"],
            source_user_group_id=arango_doc["externalGroupId"],
            app_name=Connectors(arango_doc["connectorName"]),
            connector_id=arango_doc.get("connectorId"),
            created_at=arango_doc["createdAtTimestamp"],
            updated_at=arango_doc["updatedAtTimestamp"],
            source_created_at=arango_doc.get("sourceCreatedAtTimestamp"),
            source_updated_at=arango_doc.get("sourceLastModifiedTimestamp"),
        )

class AppRole(StampedOnce):
    id: str = Field(description="Unique identifier for the role", default_factory=lambda: str(uuid4()))
    app_name: Connectors = Field(description="Name of the app")
    connector_id: str = Field(description="Unique identifier for the connector")
    source_role_id: str = Field(description="Unique identifier for the role in the source system")
    name: str = Field(description="Name of the role")
    created_at: int = Field(default_factory=get_epoch_timestamp_in_ms, description="Epoch timestamp in milliseconds of the role creation")
    updated_at: int = Field(default_factory=get_epoch_timestamp_in_ms, description="Epoch timestamp in milliseconds of the role update")
    source_created_at: int | None = Field(default=None, description="Epoch timestamp in milliseconds of the role creation in the source system")
    source_updated_at: int | None = Field(default=None, description="Epoch timestamp in milliseconds of the role update in the source system")
    org_id: str = Field(default="", description="Unique identifier for the organization")
    parent_role_id: str | None = Field(default=None, description="ArangoDB ID of the parent role for role hierarchy")

    def to_arango_base_role(self) -> dict[str, Any]:
        """
        Converts the AppRole model to a dictionary that matches the ArangoDB schema.
        """
        return {
            "_key": self.id,
            "orgId": self.org_id,
            "name": self.name,
            "externalRoleId": self.source_role_id,
            "connectorName": self.app_name.value,
            "connectorId": self.connector_id,
            "createdAtTimestamp": self.created_at,
            "updatedAtTimestamp": self.updated_at,
            "sourceCreatedAtTimestamp": self.source_created_at,
            "sourceLastModifiedTimestamp": self.source_updated_at,
            "parentRoleId": self.parent_role_id if self.parent_role_id else None,
        }

    @staticmethod
    def from_arango_base_role(arango_doc: dict[str, Any]) -> "AppRole":
        return AppRole(
            id=arango_doc.get("id", arango_doc.get("_key")),
            org_id=arango_doc.get("orgId", ""),
            name=arango_doc["name"],
            source_role_id=arango_doc["externalRoleId"],
            app_name=Connectors(arango_doc["connectorName"]),
            connector_id=arango_doc.get("connectorId"),
            created_at=arango_doc["createdAtTimestamp"],
            updated_at=arango_doc["updatedAtTimestamp"],
            source_created_at=arango_doc.get("sourceCreatedAtTimestamp"),
            source_updated_at=arango_doc.get("sourceLastModifiedTimestamp"),
            parent_role_id=arango_doc.get("parentRoleId"),
        )


class AppMetadata(BaseModel):
    """Represents an App/Connector document from the database."""
    connector_id: str = Field(description="Unique identifier for the connector (_key)")
    name: str = Field(description="Name of the app")
    type: str = Field(description="Type of the app")
    app_group: str = Field(description="App group")
    auth_type: str | None = Field(default=None, description="Authentication type")
    scope: str = Field(description="Connector scope (personal/team)")
    is_active: bool = Field(default=True, description="Whether the app is active")
    is_agent_active: bool = Field(default=False, description="Whether the agent is active")
    is_configured: bool = Field(default=False, description="Whether the app is configured")
    is_authenticated: bool = Field(default=False, description="Whether the app is authenticated")
    created_by: str | None = Field(default=None, description="User ID who created the app")
    updated_by: str | None = Field(default=None, description="User ID who last updated the app")
    authenticated_by: str | None = Field(default=None, description="User ID who supplied the credentials the app runs with")
    last_synced_by: str | None = Field(default=None, description="User ID who last triggered a sync")
    created_at_timestamp: int = Field(description="Epoch timestamp in milliseconds of app creation")
    updated_at_timestamp: int = Field(description="Epoch timestamp in milliseconds of app update")
    status: str | None = Field(default=None, description="Current sync status")
    is_locked: bool | None = Field(default=None, description="Whether the app is locked")
    permission_model: str | None = Field(default=None, description="How the connector's records derive per-user visibility (PermissionModel: APP_LEVEL or RECORD_LEVEL)")
    access_limit: str | None = Field(default=None, description="Who reaches the connector while it is limited (AccessLimit: CREATOR, ORG or NONE); None when it is not limited")
    vector_membership_backfilled: bool = Field(
        default=False,
        description="Whether indexed vectors for this connector have connectorIds/recordGroupIds",
    )
    vector_membership_backfill_after_key: str | None = Field(
        default=None,
        description="Keyset cursor for an in-progress vector membership backfill",
    )
    owner_device_id: str | None = Field(
        default=None,
        description="Local FS: desktop device that owns the connector, claimed on first enable",
    )
    owner_device_name: str | None = Field(
        default=None, description="Local FS: display name of the owner device"
    )

    @staticmethod
    def from_db_document(doc: dict[str, Any]) -> "AppMetadata":
        """Convert database document to AppMetadata model."""
        return AppMetadata(
            connector_id=doc.get("_key", ""),
            name=doc.get("name", ""),
            type=doc.get("type", ""),
            app_group=doc.get("appGroup", ""),
            auth_type=doc.get("authType"),
            scope=doc.get("scope", "personal"),
            is_active=doc.get("isActive", True),
            is_agent_active=doc.get("isAgentActive", False),
            is_configured=doc.get("isConfigured", False),
            is_authenticated=doc.get("isAuthenticated", False),
            created_by=doc.get("createdBy"),
            updated_by=doc.get("updatedBy"),
            authenticated_by=doc.get("authenticatedBy"),
            last_synced_by=doc.get("lastSyncedBy"),
            created_at_timestamp=doc.get("createdAtTimestamp", 0),
            updated_at_timestamp=doc.get("updatedAtTimestamp", 0),
            status=doc.get("status"),
            is_locked=doc.get("isLocked"),
            permission_model=doc.get("permissionModel"),
            access_limit=doc.get("accessLimit"),
            vector_membership_backfilled=bool(
                doc.get("vectorMembershipBackfilled", False)
            ),
            vector_membership_backfill_after_key=doc.get(
                "vectorMembershipBackfillAfterKey"
            ),
            owner_device_id=doc.get("ownerDeviceId"),
            owner_device_name=doc.get("ownerDeviceName"),
        )

class MeetingRecord(Record):
    """Record model for a Zoom meeting synced via user past-meetings report APIs.

    Fields that are already covered by the base Record are intentionally omitted:
    - record_name  → meeting topic
    - external_record_id → meeting UUID (used for live transcript fetch in stream_record)
    - weburl → transcript listing page with #:~:text= fragment for the meeting topic
    - source_created_at / source_updated_at → derived from meeting start_time

    Transcript text is NOT stored; it is fetched live via stream_record().
    """

    host_email: str | None = Field(default=None, description="Email of the meeting host")
    host_id: str | None = Field(default=None, description="Zoom user ID of the host")
    meeting_type: int | None = Field(
        default=None,
        description="Zoom meeting type code (e.g. 1=instant, 2=scheduled, 3/8=recurring)",
    )
    duration_minutes: int | None = Field(default=None, description="Meeting duration in minutes")
    start_time: str | None = Field(default=None, description="Meeting start time ISO-8601 UTC")
    end_time: str | None = Field(default=None, description="Meeting end time ISO-8601 UTC")
    timezone: str | None = Field(default=None, description="Timezone reported by Zoom")
    recording_url: str | None = Field(
        default=None,
        description="Cloud recording share URL (https://zoom.us/rec/share/...). "
                    "Available only when cloud recording exists for the meeting.",
    )

    def to_llm_context(self, frontend_url: str | None = None, *, include_full_semantic: bool = True) -> str:
        base = super().to_llm_context(frontend_url=frontend_url, include_full_semantic=include_full_semantic)
        lines = [base]
        specific_lines = []
        if self.host_email:
            specific_lines.append(f"* Host: {self.host_email}")
        if self.start_time:
            specific_lines.append(f"* Start Time: {self.start_time}")
        if self.end_time:
            specific_lines.append(f"* End Time: {self.end_time}")
        if self.duration_minutes is not None:
            specific_lines.append(f"* Duration: {self.duration_minutes} minutes")
        if self.recording_url:
            specific_lines.append(f"* Recording: {self.recording_url}")
        if specific_lines:
            lines.append("Meeting Information:")
            lines.extend(specific_lines)
        return _context_block(*lines)

    def to_arango_record(self) -> dict:
        return {
            "_key": self.id,
            "hostEmail": self.host_email,
            "hostId": self.host_id,
            "meetingType": self.meeting_type,
            "durationMinutes": self.duration_minutes,
            "startTime": self.start_time,
            "endTime": self.end_time,
            "timezone": self.timezone,
            "recordingUrl": self.recording_url,
        }

    @staticmethod
    def from_arango_record(meeting_doc: dict, record_doc: dict) -> "MeetingRecord":
        """Create MeetingRecord from ArangoDB documents (records + meetings collections)"""
        conn_name_value = record_doc.get("connectorName")
        try:
            connector_name = Connectors(conn_name_value) if conn_name_value else Connectors.KNOWLEDGE_BASE
        except ValueError:
            connector_name = Connectors.KNOWLEDGE_BASE

        return MeetingRecord(
            id=record_doc.get("id", record_doc.get("_key")),
            org_id=record_doc["orgId"],
            record_name=record_doc["recordName"],
            record_type=RecordType(record_doc["recordType"]),
            external_record_id=record_doc["externalRecordId"],
            external_revision_id=record_doc.get("externalRevisionId"),
            external_record_group_id=record_doc.get("externalGroupId"),
            record_group_id=record_doc.get("recordGroupId"),
            source_attributes=parse_source_attributes(record_doc.get("sourceAttributes")),
            root_record_group_id=record_doc.get("rootRecordGroupId"),
            parent_external_record_id=record_doc.get("externalParentId"),
            version=record_doc["version"],
            origin=OriginTypes(record_doc["origin"]),
            connector_name=connector_name,
            stored_connector_name=conn_name_value,
            connector_id=record_doc.get("connectorId"),
            mime_type=record_doc.get("mimeType", MimeTypes.UNKNOWN.value),
            weburl=record_doc.get("webUrl"),
            hide_weburl=bool(record_doc.get("hideWeburl")),
            created_at=record_doc.get("createdAtTimestamp"),
            updated_at=record_doc.get("updatedAtTimestamp"),
            source_created_at=record_doc.get("sourceCreatedAtTimestamp"),
            source_updated_at=record_doc.get("sourceLastModifiedTimestamp"),
            virtual_record_id=record_doc.get("virtualRecordId"),
            host_email=meeting_doc.get("hostEmail"),
            host_id=meeting_doc.get("hostId"),
            meeting_type=meeting_doc.get("meetingType"),
            duration_minutes=meeting_doc.get("durationMinutes"),
            start_time=meeting_doc.get("startTime"),
            end_time=meeting_doc.get("endTime"),
            timezone=meeting_doc.get("timezone"),
            recording_url=meeting_doc.get("recordingUrl"),
            access_rule=read_access_rule(record_doc),
            **Record.delete_state_from_arango(record_doc),
            **Record.stored_content_from_arango(record_doc),
            **Record.dates_from_arango(record_doc),
            **Record.progress_state_from_arango(record_doc),
        )

    def to_kafka_record(self) -> dict:
        return {
            "recordId": self.id,
            "orgId": self.org_id,
            "recordName": self.record_name,
            "recordType": self.record_type.value,
            "externalRecordId": self.external_record_id,
            "externalRevisionId": self.external_revision_id,
            "externalGroupId": self.external_record_group_id,
            "recordGroupId": self.record_group_id,
            "virtualRecordId": self.virtual_record_id,
            "version": self.version,
            "origin": self.origin.value,
            "connectorName": self.connector_name.value,
            "connectorId": self.connector_id,
            "mimeType": self.mime_type,
            "webUrl": self.weburl,
            "createdAtTimestamp": self.created_at,
            "updatedAtTimestamp": self.updated_at,
            "sourceCreatedAtTimestamp": self.source_created_at,
            "sourceLastModifiedTimestamp": self.source_updated_at,
            "hostEmail": self.host_email,
            "hostId": self.host_id,
            "meetingType": self.meeting_type,
            "durationMinutes": self.duration_minutes,
            "startTime": self.start_time,
            "endTime": self.end_time,
            "timezone": self.timezone,
            "recordingUrl": self.recording_url,
        }


# ---------------------------------------------------------------------------
# Entity Vector Store models (for knowledge graph entity embedding)
# ---------------------------------------------------------------------------

class EntityType(str, Enum):
    """Types of knowledge graph entities that are synced to the vector store."""
    CATEGORY = "category"
    SUBCATEGORY = "subcategory"
    TOPIC = "topic"
    DEPARTMENT = "department"
    RECORD = "record"
    RECORD_GROUP = "record_group"
    CONNECTOR = "connector"
    LANGUAGE = "language"
    # An organisation member named by records (KG-13); keyed by the user id.
    PERSON = "person"
    # An external organisation (a CRM account) records belong to (KG-13).
    ORGANIZATION = "organization"
    RELATIONSHIP = "relationship"
    # A domain concept a knowledge extractor names (a business term, a metric) that records describe.
    CONCEPT = "concept"
    CUSTOM = "custom"
    NAMED_ENTITY = "named_entity"


class EntityTypeCategory(str, Enum):
    """How an entity's type was derived — mirrors the extraction-routing mode
    (see knowledge-graph rebuild plan §Part B) so filter reliability can be
    tracked per category at query time."""
    PREDEFINED = "predefined"
    ONTOLOGY = "ontology"
    DOMAIN_SCHEMA_FREE = "domain_schema_free"
    GENERIC_SCHEMA_FREE = "generic_schema_free"


class EntityRecord(BaseModel):
    """
    A knowledge graph entity to be synced to the vector store.

    The `page_content` embedded by EntityVectorStore is the canonical
    ``name`` only (see ``embedding_text``); aliases live in the payload.

    Kept intentionally slim: only fields needed for embedding text and for
    server-side filtering live here. Operational/provenance data (reference
    counts, connector lists, timestamps, summaries) belongs on the graph node,
    not on the vector payload — the vector store is a search index, not the
    system of record.
    """

    entity_id: str = Field(description="Graph DB node key (_key in Arango, id in Neo4j)")
    entity_type: EntityType = Field(description="Type of the entity")
    name: str = Field(description="Display name (used as the primary embedding text)")
    org_id: str = Field(default="", description="Organization ID for multi-tenant isolation")

    # Optional semantic enrichment
    canonical_name: str = Field(default="", description="Resolution-time canonical display name (defaults to name)")
    description: str = Field(default="", description="Optional context appended to name for richer embedding")
    aliases: list[str] = Field(default_factory=list, description="Alternative names for better recall")

    # Scoping
    domain: str | None = Field(default=None, description="Domain-specific scope (e.g. 'legal', 'finance') for domain-aware extraction")
    type_category: EntityTypeCategory = Field(default=EntityTypeCategory.PREDEFINED, description="How the entity's type was derived")
    connector_ids: list[str] = Field(default_factory=list, description="Connector instances that reference this entity; used for targeted disconnect cleanup")
    record_group_ids: list[str] = Field(default_factory=list, description="Record groups (e.g. folders, Jira projects) of records that reference this entity")
    level: str | None = Field(default=None, description="Subcategory level (\"1\", \"2\" or \"3\"); None for every other entity type. Subcategories only resolve against their own level.")
    kind: str | None = Field(default=None, description="Named-entity kind. Set only for entity_type named_entity.")
    # What tells apart the domain-pack kinds entity search finds (``KindRule``);
    # stored upper case so a filter matches whatever case the source used.
    record_type: str | None = Field(default=None, description="A record point's recordType.")
    item_type: str | None = Field(default=None, description="A ticket record point's item type (EPIC, STORY, ...).")
    group_type: str | None = Field(default=None, description="A record group point's groupType.")

    @property
    def embedding_text(self) -> str:
        """The text embedded for this entity: the canonical name only.

        Aliases and description are payload, never embedded. Folding merged
        spellings into the text would move the vector with every merge and
        make one point match every query that shares a token with any
        alias; the name alone keeps the vector stable and targeted.
        """
        return self.name.strip()

    @classmethod
    def for_record(
        cls, record_id: str, name: str, org_id: str, connector_id: str | None,
        record_group_id: str | None, *, record_type: object = None, item_type: object = None,
    ) -> "EntityRecord":
        """A record's title point. Its membership is exactly its own connector
        and group, so it is written with ``merge_membership=False``."""
        return cls(
            entity_id=record_id,
            entity_type=EntityType.RECORD,
            name=name,
            org_id=org_id,
            connector_ids=[connector_id] if connector_id else [],
            record_group_ids=[record_group_id] if record_group_id else [],
            type_category=EntityTypeCategory.PREDEFINED,
            record_type=facet_value(record_type),
            item_type=facet_value(item_type),
        )

    @classmethod
    def for_record_group(
        cls, group_id: str, name: str, org_id: str, connector_id: str | None, *, group_type: object = None,
    ) -> "EntityRecord":
        """A record group's point. It lists itself as a record group so users
        with group-level (not connector-level) access can reach it."""
        return cls(
            entity_id=group_id,
            entity_type=EntityType.RECORD_GROUP,
            name=name,
            org_id=org_id,
            connector_ids=[connector_id] if connector_id else [],
            record_group_ids=[group_id],
            type_category=EntityTypeCategory.PREDEFINED,
            group_type=facet_value(group_type),
        )

    @property
    def facets(self) -> dict[str, str]:
        """The payload fields that tell kinds apart, only those set."""
        return {
            key: value
            for key, value in (
                ("recordType", self.record_type), ("itemType", self.item_type), ("groupType", self.group_type),
            )
            if value
        }

    @classmethod
    def for_linked(
        cls, entity_type: EntityType, entity_id: str, name: str, org_id: str,
        connector_id: str | None, record_group_id: str | None,
    ) -> "EntityRecord":
        """The point of an entity a record links to over ``entityRelations``
        (a person, an organisation), from one such record. Written with
        ``merge_membership=True``: the entity spans many records, connectors
        and groups."""
        return cls(
            entity_id=entity_id,
            entity_type=entity_type,
            name=name,
            org_id=org_id,
            connector_ids=[connector_id] if connector_id else [],
            record_group_ids=[record_group_id] if record_group_id else [],
            type_category=EntityTypeCategory.PREDEFINED,
        )

    @classmethod
    def for_person(
        cls, user_id: str, name: str, org_id: str, connector_id: str | None, record_group_id: str | None,
    ) -> "EntityRecord":
        """A member's point (KG-13)."""
        return cls.for_linked(EntityType.PERSON, user_id, name, org_id, connector_id, record_group_id)

    @classmethod
    def for_named_entity(
        cls, entity_id: str, name: str, org_id: str, kind: str,
        connector_id: str | None, record_group_id: str | None,
    ) -> "EntityRecord":
        """A named entity's point, from one record that mentions it. Like a
        linked entity it spans records, so it is written with
        ``merge_membership=True``."""
        return cls.for_linked(
            EntityType.NAMED_ENTITY, entity_id, name, org_id, connector_id, record_group_id,
        ).model_copy(update={"kind": kind})

    def to_vector_payload(self) -> dict:
        """Serialise to the flat metadata dict stored on each vector point.

        Kept to exactly the fields needed for embedding recall and server-side
        filtering — see knowledge-graph rebuild plan Part D "Slim vector payload".

        ``connectorIds``/``recordGroupIds`` are deliberately excluded: they are
        stored as top-level payload siblings of ``metadata`` (not nested in
        it), matching the records collection's ``VectorChunkPayload`` — see
        ``EntityVectorStore.upsert_entities_batch``.
        """
        payload = {
            "entityId": self.entity_id,
            "entityType": self.entity_type.value,
            "orgId": self.org_id,
            "name": self.name,
            "canonicalName": self.canonical_name or self.name,
            "domain": self.domain,
            "typeCategory": self.type_category.value,
            "aliases": self.aliases,
            "level": self.level,
        }
        if self.kind:
            payload["kind"] = self.kind
        # Only when set, so the points of every other entity keep the payload they have.
        payload.update(self.facets)
        return payload


ENTITY_FACET_FIELDS: tuple[str, ...] = ("recordType", "itemType", "groupType")


def facet_value(value: object) -> str | None:
    """A record type, item type or group type as an entity point stores it."""
    raw = getattr(value, "value", value)
    text = raw.strip().upper() if isinstance(raw, str) else ""
    return text or None


# Rebuild models to resolve forward references after all imports are complete
# Call rebuild function after all models are defined to avoid circular import issues
rebuild_all_models()
