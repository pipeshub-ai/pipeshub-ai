import re
from enum import Enum

from app.config import file_types


class DepartmentNames(Enum):
    LEGAL = "Legal"
    COMPLIANCE_RISK = "Compliance/Risk Management"
    IT_SECURITY = "IT & Security"
    PRODUCT_MANAGEMENT = "Product Management"
    SALES = "Sales"
    ENGINEERING = "Engineering/Technology"
    HR = "Human Resources"
    PROCUREMENT = "Procurement"
    FINANCE = "Finance"
    OPERATIONS = "Operations"
    RND = "Research and Development"
    EXECUTIVE = "Executive Leadership"
    QA = "Quality Assurance"
    DEVOPS = "Devops/Site Reliability Engineering"
    LEGAL_PATENT = "Legal/Patent Management"
    FACILITIES_ADMIN = "Facilities / Administration"
    DATA_ANALYTICS = "Data Analytics / Insights"
    BUSINESS_DEV = "Business Development / Partnerships"
    ESG = "Environmental, Social, and Governance"
    TRAINING = "Training and Enablement"
    MARKETING = "Marketing"
    INVESTOR_RELATIONS = "Investor Relations"
    CUSTOMER_SUCCESS = "Customer Success"
    OTHERS = "Others"


class Connectors(Enum):
    GOOGLE_DRIVE = "DRIVE"
    GOOGLE_DRIVE_WORKSPACE = "DRIVE WORKSPACE"
    GOOGLE_MAIL = "GMAIL"
    GOOGLE_MAIL_WORKSPACE = "GMAIL WORKSPACE"
    GOOGLE_CALENDAR = "CALENDAR"

    ONEDRIVE = "ONEDRIVE"
    SHAREPOINT_ONLINE = "SHAREPOINT ONLINE"
    OUTLOOK = "OUTLOOK"
    OUTLOOK_INDIVIDUAL = "OUTLOOK PERSONAL"
    OUTLOOK_CALENDAR = "OUTLOOK CALENDAR"
    MICROSOFT_TEAMS = "MICROSOFT TEAMS"

    NOTION = "NOTION"
    NOTION_PERSONAL = "NOTION PERSONAL"
    SLACK = "SLACK"
    SLACK_WORKSPACE = "SLACK WORKSPACE"

    KNOWLEDGE_BASE = "KB"

    # A source an outside system pushes into. Its app document's ``type`` is "Custom Source".
    CUSTOM_SOURCE = "CUSTOM SOURCE"

    CONFLUENCE = "CONFLUENCE"
    CONFLUENCE_DATA_CENTER = "CONFLUENCE DATA CENTER"
    CONFLUENCE_DATA_CENTER_PERSONAL = "CONFLUENCE DATA CENTER PERSONAL"
    JIRA = "JIRA"
    JIRA_PERSONAL = "JIRA PERSONAL"
    JIRA_CLOUD_PERSONAL = "JIRA CLOUD PERSONAL"
    JIRA_DATA_CENTER = "JIRA DATA CENTER"
    JIRA_DATA_CENTER_PERSONAL = "JIRA DATA CENTER PERSONAL"
    BOX = "BOX"
    BOX_PERSONAL = "BOX PERSONAL"
    NEXTCLOUD = "NEXTCLOUD"
    DROPBOX = "DROPBOX"
    DROPBOX_PERSONAL = "DROPBOX PERSONAL"
    WEB = "WEB"
    BOOKSTACK = "BOOKSTACK"
    DRUPAL_WIKI = "DRUPAL WIKI"
    GITHUB = "GITHUB"
    GITHUB_TEAMS = "GITHUB TEAMS"
    SERVICENOW = "SERVICENOW"
    SALESFORCE = "SALESFORCE"
    S3 = "S3"
    MINIO = "MINIO"
    CLOUDFLARE_R2 = "CLOUDFLARE R2"
    GCS = "GCS"
    AZURE_BLOB = "AZURE BLOB"
    AZURE_FILES = "AZURE FILES"
    LINEAR = "LINEAR"
    ZAMMAD = "ZAMMAD"
    ZENDESK = "ZENDESK"
    ZOOM = "ZOOM"

    GITLAB = "GITLAB"
    GITLAB_PERSONAL = "GITLAB PERSONAL"
    SNOWFLAKE = "SNOWFLAKE"
    POSTGRESQL = "POSTGRESQL"
    MARIADB = "MARIADB"

    UNKNOWN = "UNKNOWN"

    RSS = "RSS"
    LOCAL_FS = "LOCAL_FS"
    LOCAL_REPO = "LOCAL REPOSITORY"
    DEMO = "DEMO"
    SMB = "SMB"
    CIFS = "CIFS"

    CODING_SANDBOX = "CODING_SANDBOX"
    DATABASE_SANDBOX = "DATABASE_SANDBOX"
    IMAGE_GENERATION = "IMAGE_GENERATION"
    ATTACHMENTS = "ATTACHMENTS"


#: Connectors whose own attributes are kept on the record and given back to the source, and copied nowhere else.
CONNECTORS_WITH_STORED_ONLY_ATTRIBUTES = frozenset({Connectors.CUSTOM_SOURCE.value})


class PermissionModel(Enum):
    """How a record derives its per-user visibility, declared on its container.

    ``APP_LEVEL``: reaching the app implies reaching every record it syncs.
    ``RECORD_LEVEL``: the source has real per-record ACLs. Both are declared per
    connector; ``RECORD_LEVEL`` is the default, since assuming per-record ACLs
    can only under-share.

    ``RECORD_GROUP_LEVEL`` is set on a RecordGroup, not a connector, and lets
    search skip the per-record check for records in that group. Only safe when
    every record under the group really inherits from it: ``recordGroupIds`` is
    built from ``belongsTo`` (always written) while inheritance follows
    ``INHERIT_PERMISSIONS`` (conditional), so one ``inherit_permissions=False``
    record in the group makes it over-share. Leave unset to verify each record.
    """

    APP_LEVEL = "APP_LEVEL"
    RECORD_LEVEL = "RECORD_LEVEL"
    RECORD_GROUP_LEVEL = "RECORD_GROUP_LEVEL"


class AccessLimit(Enum):
    """Who may still reach a connector while it is limited: the App's
    ``accessLimit``. Absent means no limit.

    ``CREATOR``: only the user in the App's ``createdBy``, and only what they
    could already read: they still need a link to the connector, and its
    ``permissionModel`` stays its type's, so each record is checked as before.
    ``ORG``: every user of the App's org, whatever links exist. The App's
    ``permissionModel`` is written ``APP_LEVEL`` with it, so they read every
    record. Nothing in the product sets it.
    ``NONE``: nobody, the creator included. A sync never lifts it.
    """

    CREATOR = "CREATOR"
    ORG = "ORG"
    NONE = "NONE"


class AccessRule(Enum):
    """How a node's own permissions combine with its ancestors'.

    ``OPEN``: inheritance from an accessible parent, or a direct grant, is
    enough — nothing above the parent is consulted.
    ``STRICT``: every ancestor up to the App must be accessible as well.
    ``RESTRICTED``: implies strict, and inheritance alone is not sufficient —
    the node's own grant is required on top of it.
    ``PARENT_AND_GRANT``: the node must inherit from its parent, the parent
    must be accessible (by its own rule, which for ``STRICT`` consults the
    ancestors above it), and the node needs its own grant. The rule adds no
    requirement of its own on the ancestors above the parent, so, as for
    ``OPEN``, a parent read only through its own direct grant counts. For
    content only some readers of its parent may see (a comment restricted to
    a group). The node is never readable through its grant alone.

    A missing value reads as ``OPEN`` (a connector that declares nothing gets
    the permissive reading), but an *unrecognised* value reads as
    ``RESTRICTED``, so corruption or a foreign writer fails closed rather than
    exposing a node.
    """

    OPEN = "OPEN"
    STRICT = "STRICT"
    RESTRICTED = "RESTRICTED"
    PARENT_AND_GRANT = "PARENT_AND_GRANT"


class AppGroups(Enum):
    GOOGLE_WORKSPACE = "Google Workspace"
    NOTION = "Notion"
    ATLASSIAN = "Atlassian"
    MICROSOFT = "Microsoft"
    DROPBOX = "Dropbox"
    BOX = "Box"
    SERVICENOW = "Servicenow"
    SALESFORCE = "Salesforce"
    NEXTCLOUD = "Nextcloud"
    WEB = "Web"
    BOOKSTACK = "BookStack"
    DRUPAL_WIKI = "Drupal Wiki"
    GITHUB = "Github"
    S3 = "S3"
    MINIO = "MinIO"
    CLOUDFLARE_R2 = "Cloudflare R2"
    GOOGLE_CLOUD = "Google Cloud"
    AZURE = "Azure"
    LINEAR = "Linear"
    SLACK = "Slack"
    ZAMMAD = "Zammad"
    ZENDESK = "Zendesk"
    ZOOM = "Zoom"
    LOCAL_STORAGE = "Local Storage"
    DEMO = "Demo"
    RSS = "RSS"
    GITLAB = "GitLab"

    SNOWFLAKE = "Snowflake"
    POSTGRESQL = "PostgreSQL"
    MARIADB = "MariaDB"
    SMB = "SMB"
    CIFS = "CIFS"

class OriginTypes(Enum):
    CONNECTOR = "CONNECTOR"
    UPLOAD = "UPLOAD"


class LegacyCollectionNames(Enum):
    KNOWLEDGE_BASE = "knowledgeBase"
    PERMISSIONS_TO_KNOWLEDGE_BASE = "permissionsToKnowledgeBase"
    BELONGS_TO_KNOWLEDGE_BASE = "belongsToKnowledgeBase"
    BELONGS_TO_KB = "belongsToKB"
    PERMISSIONS = "permissions"
    PERMISSIONS_TO_KB = "permissionsToKB"


class LegacyGraphNames(Enum):
    FILE_ACCESS_GRAPH = "fileAccessGraph"


class GraphNames(Enum):
    KNOWLEDGE_GRAPH = "knowledgeGraph"


class CollectionNames(Enum):
    # Records and Record relations
    RECORDS = "records"
    NODE_RELATIONS = "nodeRelations"
    # Links between records (BLOCKS, FOREIGN_KEY, SIBLING, ...), apart from the
    # hierarchy. Shared code addresses them through NODE_RELATIONS.
    RECORD_LINKS = "recordLinks"
    RECORD_GROUPS = "recordGroups"
    SYNC_POINTS = "syncPoints"
    INHERIT_PERMISSIONS = "inheritPermissions"

    # Knowledge base
    IS_OF_TYPE = "isOfType"
    PERMISSION = "permission"

    # Drive related
    DRIVES = "drives"
    USER_DRIVE_RELATION = "userDriveRelation"

    # Record types
    FILES = "files"
    LINKS = "links"
    MAILS = "mails"
    MESSAGES = "messages"
    WEBPAGES = "webpages"
    COMMENTS = "comments"
    TICKETS = "tickets"
    ENTITY_RELATIONS = "entityRelations"
    PROJECTS = "projects"
    PULLREQUESTS = "prs"
    MEETINGS = "meetings"
    PRODUCTS = "products"
    DEALS = "deals"
    ARTIFACTS = "artifacts"
    CODE_FILES = "codeFiles"
    SQL_TABLES = "sqlTables"
    SQL_COLUMNS = "sqlColumns"
    SQL_VIEWS = "sqlViews"

    # Users and groups
    PEOPLE = "person"
    USERS = "users"
    # One account of a source directory, per (org, connector, source user id); a user reads its grants through authenticatedAs
    SOURCE_ACCOUNTS = "sourceAccounts"
    GROUPS = "groups"
    ROLES = "roles"
    ORGS = "organizations"
    # No grant type writes these nodes; kept for the queries that still read them.
    ANYONE = "anyone"
    BELONGS_TO = "belongsTo"
    TEAMS = "teams"

    # Departments
    DEPARTMENTS = "departments"
    BELONGS_TO_DEPARTMENT = "belongsToDepartment"
    CATEGORIES = "categories"
    BELONGS_TO_CATEGORY = "belongsToCategory"
    LANGUAGES = "languages"
    BELONGS_TO_LANGUAGE = "belongsToLanguage"
    TOPICS = "topics"
    BELONGS_TO_TOPIC = "belongsToTopic"
    NAMED_ENTITIES = "namedEntities"
    MENTIONS_ENTITY = "mentionsEntity"
    VALUE_MENTIONS = "valueMentions"
    NAMED_ENTITY_PERSIST_RETRIES = "namedEntityPersistRetries"
    SUBCATEGORIES1 = "subcategories1"
    SUBCATEGORIES2 = "subcategories2"
    SUBCATEGORIES3 = "subcategories3"
    INTER_CATEGORY_RELATIONS = "interCategoryRelations"

    # Other
    CHANNEL_HISTORY = "channelHistory"
    PAGE_TOKENS = "pageTokens"

    APPS = "apps"
    ORG_APP_RELATION = "orgAppRelation"
    USER_APP_RELATION = "userAppRelation"
    AUTHENTICATED_AS = "authenticatedAs"  # User -> User or SourceAccount: a user -> a source account whose grants they read inside connectorId
    ORG_DEPARTMENT_RELATION = "orgDepartmentRelation"
    PROSPECT = "prospect"  # Org -> Org: prospect/account relationship
    CUSTOMER = "customer"  # Org -> Org: customer relationship
    LEAD = "lead"  # Org -> Person: lead (until converted to contact)
    CONTACT = "contact"  # Org -> Person: contact relationship
    DEAL_INFO = "dealInfo"  # Org -> Deal: opportunity/deal relationship
    DEAL_OF = "dealOf"  # Deal -> Org: deal belongs to organization
    SOLD_IN = "soldIn"  # Product -> Deal: lineItems [{quantity, unitPrice}, ...] per product–deal
    MEMBER_OF = "memberOf"  # Person -> Org: membership with Title, Department

    BLOCKS = "blocks"

    # WEBPAGE_RECORD="webpageRecord"
    # WEBPAGE_COMMENT_RECORD="webpageCommentRecord"

    # NOTION_DATABASE_RECORD="notionDatabaseRecord"
    BELONGS_TO_RECORD_GROUP = "belongsToRecordGroup"

    # Storage mappings
    VIRTUAL_RECORD_TO_DOC_ID_MAPPING = "virtualRecordToDocIdMapping"
    STAGE_STATES = "stageStates"
    # Link keys: the key nodes references and targets meet at, each holder's link state, and the edges between
    # records and key nodes (kinds REFERS_TO, LIVES_AT, LIVED_AT). Written and read by the connectors service only.
    LINK_KEYS = "linkKeys"
    LINK_STATES = "linkStates"
    LINK_REFS = "linkRefs"
    # Agent Builder collections
    AGENT_TEMPLATES = "agentTemplates"
    AGENT_INSTANCES = "agentInstances"
    # Immutable published versions of an agent (OWD-14); the agent document is the draft.
    AGENT_VERSIONS = "agentVersions"

    # Agent Builder Graph collections
    AGENT_KNOWLEDGE = "agentKnowledge"
    AGENT_TOOLSETS = "agentToolsets"
    AGENT_TOOLS = "agentTools"
    AGENT_MCP_SERVERS = "agentMcpServers"

    # Agent Builder Graph edges
    AGENT_HAS_KNOWLEDGE = "agentHasKnowledge"
    AGENT_HAS_TOOLSET = "agentHasToolset"
    TOOLSET_HAS_TOOL = "toolsetHasTool"
    AGENT_HAS_MCP_SERVER = "agentHasMcpServer"
    MCP_SERVER_HAS_TOOL = "mcpServerHasTool"

    # Agent Skills collections (agent_loop_lib SkillManager — GraphSkillStore)
    AGENT_SKILLS = "agentSkills"
    AGENT_SKILL_VERSIONS = "agentSkillVersions"
    AGENT_SKILL_CANDIDATES = "agentSkillCandidates"

    # Agent Skills Graph edge — skill-to-skill connectedness (related/requires/replaced_by)
    AGENT_SKILL_RELATION = "agentSkillRelation"

    # Agent -> Skill assignment edge (Agent Builder), mirrors AGENT_HAS_TOOLSET
    AGENT_HAS_SKILL = "agentHasSkill"

    # Addresses a custom source lists that nobody was given an entry for (services/graph_db/push_rows.py). Not graph
    # nodes; listed here so that every row, which carries orgId, goes with its org.
    INGEST_WAITING = "ingestWaiting"

    # Knowledge publications (D21): container -publishedVia-> publication
    KNOWLEDGE_PUBLICATIONS = "knowledgePublications"
    PUBLISHED_VIA = "publishedVia"

    # A custom source's own rows (services/graph_db/ingest_rows.py). Not graph nodes: no edge, never in
    # NODE_COLLECTIONS. Listed here so that every row, which carries orgId, goes with its org.
    INGEST_LEDGER = "ingestLedger"
    INGEST_DETAILS = "ingestDetails"
    INGEST_SESSIONS = "ingestSessions"
    INGEST_UPLOADS = "ingestUploads"


class QdrantCollectionNames(Enum):
    RECORDS = "records"
    ENTITIES = "entities"


class ExtensionTypes(Enum):
    PDF = "pdf"
    DOCX = "docx"
    DOC = "doc"
    PPTX = "pptx"
    PPT = "ppt"
    XLSX = "xlsx"
    XLS = "xls"
    CSV = "csv"
    TSV = "tsv"
    TXT = "txt"
    MD = "md"
    MARKDOWN = "markdown"
    MDX = "mdx"
    HTML = "html"
    PNG = "png"
    JPG = "jpg"
    JPEG = "jpeg"
    WEBP = "webp"
    SVG = "svg"
    GIF = "gif"
    BMP = "bmp"
    TIFF = "tiff"
    TIF = "tif"
    HEIC = "heic"
    HEIF = "heif"
    EPUB = "epub"
    SQL_TABLE = "sql_table"
    SQL_VIEW = "sql_view"
    # Registry key for the tree-sitter code parser; not a file extension.
    CODE = "code"
    PY = "py"
    JS = "js"
    JSX = "jsx"
    MJS = "mjs"
    CJS = "cjs"
    TS = "ts"
    TSX = "tsx"
    JAVA = "java"
    C = "c"
    H = "h"
    CPP = "cpp"
    CC = "cc"
    CXX = "cxx"
    HPP = "hpp"
    HXX = "hxx"
    CS = "cs"
    GO = "go"
    RS = "rs"
    RB = "rb"
    PHP = "php"
    SWIFT = "swift"
    KT = "kt"
    KTS = "kts"
    DART = "dart"
    SH = "sh"
    BASH = "bash"
    PYI = "pyi"
    PYX = "pyx"
    PXD = "pxd"
    MTS = "mts"
    CTS = "cts"
    SCALA = "scala"
    GROOVY = "groovy"
    GRADLE = "gradle"
    LUA = "lua"
    HTM = "htm"
    BLOCKS = "blocks"
    JSON = "json"
    YAML = "yaml"
    YML = "yml"
    MSG = "msg"
    EML = "eml"
    ODT = "odt"
    RTF = "rtf"
    XLSM = "xlsm"
    LOG = "log"
    CFG = "cfg"
    DOCM = "docm"
    DOTX = "dotx"
    POTX = "potx"
    PPTM = "pptm"

# Common file types PipesHub cannot index. Sync filters offer them so a user can
# exclude them (Not in); they are kept out of ExtensionTypes because that enum
# lists the types that can be indexed.
EXCLUDABLE_FILE_EXTENSIONS: tuple[str, ...] = file_types.EXCLUDE_ONLY_EXTENSIONS

class MimeTypes(Enum):
    PDF = "application/pdf"
    GMAIL = "text/gmail_content"
    GOOGLE_SLIDES = "application/vnd.google-apps.presentation"
    GOOGLE_DOCS = "application/vnd.google-apps.document"
    GOOGLE_SHEETS = "application/vnd.google-apps.spreadsheet"
    GOOGLE_DRIVE_FOLDER = "application/vnd.google-apps.folder"
    FOLDER = "text/directory"
    DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    DOC = "application/msword"
    PPTX = "application/vnd.openxmlformats-officedocument.presentationml.presentation"
    PPT = "application/vnd.ms-powerpoint"
    XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    XLS = "application/vnd.ms-excel"
    CSV = "text/csv"
    TSV = "text/tab-separated-values"
    BIN = "application/octet-stream"
    NOTION_TEXT = "notion/text"
    NOTION_PAGE_COMMENT_TEXT = "notion/pageCommentText"
    HTML = "text/html"
    PLAIN_TEXT = "text/plain"
    MARKDOWN = "text/markdown"
    MDX = "text/mdx"
    GENESIS_32X_ROM = "application/x-genesis-32x-rom"
    JSON = "application/json"
    BLOCKS = "application/blocks"
    XML = "application/xml"
    YAML = "application/yaml"
    UNKNOWN = "application/unknown"
    PNG = "image/png"
    JPG = "image/jpg"
    JPEG = "image/jpeg"
    WEBP = "image/webp"
    SVG = "image/svg+xml"
    HEIC = "image/heic"
    HEIF = "image/heif"
    ZIP = "application/zip"
    GIF = "image/gif"
    BMP = "image/bmp"
    TIFF = "image/tiff"
    EPUB = "application/epub+zip"
    PYTHON = "text/x-python"
    PYTHON_SCRIPT = "text/x-python-script"
    PYTHON_SCRIPT_X = "text/x-script.python"
    JAVA_SOURCE = "text/x-java-source"
    C_SOURCE = "text/x-c"
    CPP = "text/x-c++"
    PHP = "text/x-php"
    JAVASCRIPT = "application/javascript"
    JAVASCRIPT_TEXT = "text/javascript"
    TYPESCRIPT = "application/typescript"
    CSHARP = "text/x-csharp"
    GO = "text/x-go"
    RUST = "text/x-rust"
    RUBY = "text/x-ruby"
    SWIFT = "text/x-swift"
    KOTLIN = "text/x-kotlin"
    DART = "application/dart"
    SHELL = "application/x-sh"
    SHELL_TEXT = "text/x-sh"
    SHELLSCRIPT = "text/x-shellscript"
    SQL_TABLE = "application/vnd.sql.table"  
    SQL_VIEW = "application/vnd.sql.view"  
    SQL_COLUMN = "application/vnd.sql.column"
    MSG = "application/vnd.ms-outlook"
    EML = "message/rfc822"
    ODT = "application/vnd.oasis.opendocument.text"
    RTF = "application/rtf"
    XLSM = "application/vnd.ms-excel.sheet.macroEnabled.12"
    DOCM = "application/vnd.ms-word.document.macroEnabled.12"
    DOTX = "application/vnd.openxmlformats-officedocument.wordprocessingml.template"
    POTX = "application/vnd.openxmlformats-officedocument.presentationml.template"
    PPTM = "application/vnd.ms-powerpoint.presentation.macroEnabled.12"
    LOG = "text/x-log"
    CFG = "text/x-cfg"

    @classmethod
    def _missing_(cls, value: object) -> "MimeTypes | None":
        # Mime types are case-insensitive, and connectors build members from guessed or
        # server-sent spellings ("application/vnd.ms-excel.sheet.macroenabled.12").
        if isinstance(value, str):
            lowered = value.lower()
            for member in cls:
                if member.value.lower() == lowered:
                    return member
        return None


# Every mimeType a folder record has been written with. Folders are written as
# MimeTypes.FOLDER only; readers accept the older values too, so a folder the
# startup migration has not rewritten yet still reads as a folder.
FOLDER_MIME_TYPES = [
    MimeTypes.FOLDER.value,
    "application/vnd.folder",  # older collection folders
    MimeTypes.GOOGLE_DRIVE_FOLDER.value,  # older Google Drive folders
]

CODE_FILE_MIME_TYPE_VALUES = file_types.CODE_MIMES

# Parsed by the code parser; test_code_file_extensions keeps this a superset of
# lang_config's, which it had drifted from (P-3).
CODE_FILE_EXTENSION_VALUES = file_types.GRAMMAR_EXTENSIONS

# MIME type mapping for common file extensions
FILE_MIME_TYPES = {f".{ext}": MimeTypes(mime) for ext, mime in file_types.FILE_MIME_MAP.items()}


def normalize_file_extension(extension: str | None) -> str:
    """Lower-case extension without a leading dot."""
    if not extension:
        return ""
    return extension.lower().lstrip(".")


# RFC 9110 token characters: a type and a subtype are each one token.
_TOKEN = r"[A-Za-z0-9!#$%&'*+\-.^_`|~]+"
_MEDIA_TYPE = re.compile(rf"{_TOKEN}/{_TOKEN}")
_CHARSET = re.compile(_TOKEN)


def normalize_media_type(value: object) -> str | None:
    """The bare ``type/subtype`` of a MIME type a source reported, or None.

    Sources hand back what an email client wrote, such as
    ``'text/plain;\\r\\n name=a.lic; charset=utf-8'``: a folded header whose line break
    makes it an illegal HTTP header value, so a response carrying it is dropped
    after it has started. A value that is not one whole ``type/subtype`` before its
    parameters is None, never a truncated type. Case is kept: stored types are
    compared exactly (``macroEnabled.12``).
    """
    if not isinstance(value, str) or not value:
        return None
    match = _MEDIA_TYPE.fullmatch(value.split(";", 1)[0].strip())
    return match.group(0) if match else None


def sanitize_content_type(value: object) -> str | None:
    """A MIME type safe to store and send as ``Content-Type``: its bare type plus its
    ``charset``, if that is a valid token; every other parameter is dropped.

    The charset is kept because the bytes are served as they are: without it the
    server declares ``text/*`` as UTF-8, which misreads an ISO-8859-1 file.
    """
    media_type = normalize_media_type(value)
    if media_type is None:
        return None
    params = _media_type_parameters(str(value).split(";", 1)[1] if ";" in str(value) else "")
    charset = params.get("charset")
    if charset is not None and _CHARSET.fullmatch(charset):
        return f"{media_type}; charset={charset}"
    return media_type


def _media_type_parameters(text: str) -> dict[str, str]:
    """``name=value`` pairs after a media type, lower-cased names, first one wins.

    A quoted value is one value (RFC 9110): its ``;`` and ``\\"`` do not end it, so a
    filename such as ``"a; charset=utf-8.lic"`` is never read as a parameter.
    """
    params: dict[str, str] = {}
    i, n = 0, len(text)
    while i < n:
        end = i
        while end < n and text[end] not in ";=":
            end += 1
        name = text[i:end].strip().lower()
        i = end
        value = ""
        if i < n and text[i] == "=":
            i += 1
            while i < n and text[i] in " \t\r\n":
                i += 1
            if i < n and text[i] == '"':
                i += 1
                chars: list[str] = []
                while i < n and text[i] != '"':
                    if text[i] == "\\" and i + 1 < n:
                        i += 1
                    chars.append(text[i])
                    i += 1
                i += 1
                value = "".join(chars)
                while i < n and text[i] != ";":
                    i += 1
            else:
                start = i
                while i < n and text[i] != ";":
                    i += 1
                value = text[start:i].strip()
        if name and name not in params:
            params[name] = value
        i += 1
    return params


def get_mime_type_for_extension(
    extension: str | None,
    *,
    fallback: str | None = None,
) -> str | None:
    """Resolve a MIME type string from a file extension using ``FILE_MIME_TYPES``.

    The ``fallback`` is usually the source's own MIME type, so it is normalized
    (see ``normalize_media_type``); a value that is not one at all is returned as given.
    """
    normalized = normalize_file_extension(extension)
    mapped = FILE_MIME_TYPES.get(f".{normalized}") if normalized else None
    if mapped is not None:
        return mapped.value
    return sanitize_content_type(fallback) or fallback


RECONCILIATION_ENABLED_MIME_TYPES = file_types.RECONCILED_MIMES

RECONCILIATION_ENABLED_EXTENSIONS = file_types.RECONCILED_EXTENSIONS

# Extensions that make a repository blob a CODE_FILE record. Connectors that walk
# a git tree (GitLab, GitHub) classify each blob against this set; anything outside
# it is an ordinary FILE record and is gated by the generic mime/extension allowlist
# instead. Text-based only — a binary listed here would be fed to the code parser.
SUPPORTED_CODE_FILE_EXTENSIONS = file_types.REPO_CODE_EXTENSIONS


class ProgressStatus(Enum):
    NOT_STARTED = "NOT_STARTED"
    PAUSED = "PAUSED"
    IN_PROGRESS = "IN_PROGRESS"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    FILE_TYPE_NOT_SUPPORTED = "FILE_TYPE_NOT_SUPPORTED"
    AUTO_INDEX_OFF = "AUTO_INDEX_OFF"
    EMPTY = "EMPTY"
    ENABLE_MULTIMODAL_MODELS = "ENABLE_MULTIMODAL_MODELS"
    QUEUED = "QUEUED"
    # A stage that does not apply to this record (policy off, nothing to process).
    SKIPPED = "SKIPPED"
    # The file needs a password to open. Terminal: only a new version of the
    # file (or, later, a password) changes the outcome, so nothing retries it.
    PASSWORD_PROTECTED = "PASSWORD_PROTECTED"


# The statuses a record waits in for its indexing event: what `get_waiting_record_page` pages.
WAITING_RECORD_STATUSES = (ProgressStatus.QUEUED.value, ProgressStatus.NOT_STARTED.value)


# Where indexing leaves a record it has finished with: every status but the ones still waiting or running, and FAILED,
# which the pipeline may take up again.
INDEXING_SETTLED_STATUSES = [
    status.value
    for status in ProgressStatus
    if status
    not in (
        ProgressStatus.NOT_STARTED,
        ProgressStatus.QUEUED,
        ProgressStatus.PAUSED,
        ProgressStatus.IN_PROGRESS,
        ProgressStatus.FAILED,
    )
]


# Where indexing leaves a record whose content cannot be found in search; the statuses of the second list are found, not due,
# or still being worked on. Every status is in one of the two (a test holds it).
UNSEARCHABLE_STATUSES = (
    ProgressStatus.FAILED.value,
    ProgressStatus.FILE_TYPE_NOT_SUPPORTED.value,
    ProgressStatus.EMPTY.value,
    ProgressStatus.ENABLE_MULTIMODAL_MODELS.value,
    ProgressStatus.PASSWORD_PROTECTED.value,
)
SEARCHABLE_OR_PENDING_STATUSES = (
    ProgressStatus.NOT_STARTED.value,
    ProgressStatus.QUEUED.value,
    ProgressStatus.IN_PROGRESS.value,
    ProgressStatus.PAUSED.value,
    ProgressStatus.COMPLETED.value,
    ProgressStatus.SKIPPED.value,  # written to the parsing and extraction status only
    ProgressStatus.AUTO_INDEX_OFF.value,  # switched off, or an entry sent without content
)


class DeleteSource(str, Enum):
    """Who moved a record to the trash. Decides whether a sync may restore it."""

    USER = "USER"
    CONNECTOR = "CONNECTOR"
    SYSTEM = "SYSTEM"


class RecordTypes(Enum):
    FILE = "FILE"
    ATTACHMENT = "ATTACHMENT"
    LINK = "LINK"
    MAIL = "MAIL"
    GROUP_MAIL = "GROUP_MAIL"
    DRIVE = "DRIVE"
    WEBPAGE = "WEBPAGE"
    DATABASE = "DATABASE"
    DATASOURCE = "DATASOURCE"
    COMMENT = "COMMENT"
    TICKET = "TICKET"
    PRODUCT = "PRODUCT"
    DEAL = "DEAL"
    MESSAGE = "MESSAGE"
    WEBPAGE_COMMENT = "WEBPAGE_COMMENT"
    SHAREPOINT_LIST = "SHAREPOINT_LIST"
    SHAREPOINT_PAGE = "SHAREPOINT_PAGE"
    PULL_REQUEST = "PULL_REQUEST"
    MEETING = "MEETING"
    CASE = "CASE"
    TASK = "TASK"
    ARTIFACT = "ARTIFACT"
    CODE_FILE = "CODE_FILE"


class RecordRelations(Enum):
    PARENT_CHILD = "PARENT_CHILD"
    SIBLING = "SIBLING"
    ATTACHMENT = "ATTACHMENT"
    OTHERS = "OTHERS"
    LINKED_TO = "LINKED_TO"
    BLOCKS = "BLOCKS"
    DUPLICATES = "DUPLICATES"
    DEPENDS_ON = "DEPENDS_ON"
    CLONES = "CLONES"
    IMPLEMENTS = "IMPLEMENTS"
    # A concrete method and the interface/abstract method it satisfies. Written
    # by the code-graph edge pass, never by the parser: at parse time a base is
    # only a name, and whether it is an interface is known once it resolves.
    OVERRIDES = "OVERRIDES"
    REVIEWS = "REVIEWS"
    CAUSES = "CAUSES"
    # Inverse of CAUSES. A link edge always runs from the record being synced, so a
    # source that names the cause on the effect (Zendesk's problem_id) needs this.
    CAUSED_BY = "CAUSED_BY"
    RELATED = "RELATED"
    FOREIGN_KEY = "FOREIGN_KEY"
    # An output artifact (chart, PDF, spreadsheet, ...) was produced by
    # running a specific version of a CODE artifact. Auto-captured by the
    # harness (`sandbox_bridge.py`'s POST_TOOL_USE hook) — never asserted
    # by the model — carrying `sourceVersion`/`derivedVersion` custom
    # properties (see `record_links_schema`, which allows additional
    # properties). A link like any other type outside the hierarchy: stored on
    # RECORD_LINK in Neo4j and in recordLinks in Arango.
    DERIVED_FROM = "DERIVED_FROM"
    # A pull or merge request changed this code file: pull request -> code-file record, written where the
    # PR's file list is read (the index/stream path), with its own per-PR cleanup -- not among the processor's
    # LINK_RELATION_TYPES, which every PR save deletes and rewrites. A link: RECORD_LINK / recordLinks.
    MODIFIES = "MODIFIES"

    # --- code knowledge graph ---
    # Structural, written at parse time because both endpoints are in one file.
    CONTAINS = "CONTAINS"      # record -> block, or block group -> block
    DEFINES = "DEFINES"        # class -> field
    METHOD = "METHOD"          # class -> method
    # Cross-file, written by the edge-resolution pass once a repo is indexed.
    CALLS = "CALLS"
    # A function named as a value (a callback, a table entry, a returned handler):
    # it may run later, which is not a call, so it is never written as CALLS.
    INDIRECT_CALL = "INDIRECT_CALL"
    # An implementation in one language bound to its declaration in another (a JNI C function to its Java
    # `native` method, a pybind11-registered C++ function to its `.pyi` stub): inferred, never a proven call.
    BINDS = "BINDS"
    IMPORTS = "IMPORTS"            # file -> imported symbol
    IMPORTS_FROM = "IMPORTS_FROM"  # file -> imported module file
    RE_EXPORTS = "RE_EXPORTS"
    EXPORTS = "EXPORTS"
    INHERITS = "INHERITS"


#: The relation types that are hierarchy. Every other type is a link, stored
#: apart from the hierarchy.
HIERARCHY_RELATION_TYPES = frozenset({RecordRelations.PARENT_CHILD.value, RecordRelations.ATTACHMENT.value})


class EntityRelations(Enum):
    """Standard edge types for entity relationships"""

    ASSIGNED_TO = "ASSIGNED_TO"
    REPORTED_BY = "REPORTED_BY"
    CREATED_BY = "CREATED_BY"
    LEAD_BY = "LEAD_BY"
    RELATED_TO_PERSON = "RELATED_TO_PERSON"
    MENTIONED_IN = "MENTIONED_IN"  # User mentioned in a message/record
    INVOLVED_IN = "INVOLVED_IN"
    # Record -> member edges written by record_people (KG-13)
    AUTHORED_BY = "AUTHORED_BY"
    # Who last changed the record's current version (source-reported)
    LAST_MODIFIED_BY = "LAST_MODIFIED_BY"
    ADDRESSED_TO = "ADDRESSED_TO"
    REVIEWED_BY = "REVIEWED_BY"
    OWNED_BY = "OWNED_BY"
    # Record -> the CRM account (external organisation) it belongs to (KG-13).
    FOR_ACCOUNT = "FOR_ACCOUNT"
    # Record -> an organisation its content names (KG-13 slice 3b, EXTRACTED).
    MENTIONS = "MENTIONS"
    # Record -> a person the source says it is shared with (not the owner).
    SHARED_WITH = "SHARED_WITH"
    # Record -> a person who wrote a comment on it that every reader of the record can see.
    COMMENTED_BY = "COMMENTED_BY"


class EntityOrigin(str, Enum):
    """Where a record -> entity link came from (KG-13). Stored as ``origin``
    on ``entityRelations`` edges; an edge without one predates the field
    and came from a connector."""

    # Taken directly from a connector's structured data.
    INFERRED = "INFERRED"
    # Produced by a model or agent while indexing or building knowledge.
    EXTRACTED = "EXTRACTED"


class EventTypes(Enum):
    NEW_RECORD = "newRecord"
    UPDATE_RECORD = "updateRecord"
    DELETE_RECORD = "deleteRecord"
    REINDEX_RECORD = "reindexRecord"
    REINDEX_FAILED = "reindexFailed"
    BULK_DELETE_RECORDS = "bulkDeleteRecords"
    DELETE_CONNECTOR_EMBEDDINGS = "deleteConnectorEmbeddings"
    DELETE_CONNECTOR_ENTITIES = "deleteConnectorEntities"
    SYNC_VECTOR_MEMBERSHIP = "syncVectorMembership"
    DELETE_VECTOR_COLLECTION = "deleteVectorCollection"
    # Vectors-only cleanup for records moved to the trash; never touches blob or Mongo.
    SOFT_DELETE_RECORDS = "softDeleteRecords"
    DELETE_STORED_DOCUMENTS = "deleteStoredDocuments"
    # The delayed second purge of a deleted record's stored model outputs.
    PURGE_PAID_RESULTS = "purgePaidResults"
    PURGE_PAID_RESULTS_BATCH = "purgePaidResultsBatch"
    BUILD_CODE_EDGES = "buildCodeEdges"
    # A record that stays but is no longer indexed: its vectors, entity point and stored content go.
    DEINDEX_RECORD = "deindexRecord"


class AccountType(Enum):
    INDIVIDUAL = "individual"
    ENTERPRISE = "enterprise"
    BUSINESS = "business"
    ADMIN = "admin"


class ConnectorScopes(Enum):
    PERSONAL = "personal"
    TEAM = "team"


class AppStatus(Enum):
    IDLE = "IDLE"
    FULL_SYNCING = "FULL_SYNCING"
    SYNCING = "SYNCING"
    QUEUED = "QUEUED"


RECORD_TYPE_COLLECTION_MAPPING = {
    "FILE": CollectionNames.FILES.value,
    "MAIL": CollectionNames.MAILS.value,
    "GROUP_MAIL": CollectionNames.MAILS.value,
    "MESSAGE": CollectionNames.MESSAGES.value,
    "WEBPAGE": CollectionNames.WEBPAGES.value,
    "SHAREPOINT_PAGE": CollectionNames.WEBPAGES.value,
    "CONFLUENCE_PAGE": CollectionNames.WEBPAGES.value,
    "CONFLUENCE_BLOGPOST": CollectionNames.WEBPAGES.value,
    "TICKET": CollectionNames.TICKETS.value,
    "CASE": CollectionNames.TICKETS.value,
    "TASK": CollectionNames.TICKETS.value,
    "COMMENT": CollectionNames.COMMENTS.value,
    "INLINE_COMMENT": CollectionNames.COMMENTS.value,
    "LINK": CollectionNames.LINKS.value,
    "PROJECT": CollectionNames.PROJECTS.value,
    "RELEASE": CollectionNames.PROJECTS.value,
    "ITERATION": CollectionNames.PROJECTS.value,
    "PRODUCT": CollectionNames.PRODUCTS.value,
    "DEAL": CollectionNames.DEALS.value,
    "DATABASE": CollectionNames.WEBPAGES.value,
    "DATASOURCE": CollectionNames.WEBPAGES.value,
    "MEETING": CollectionNames.MEETINGS.value,
    "ARTIFACT": CollectionNames.ARTIFACTS.value,
    "CODE_FILE": CollectionNames.CODE_FILES.value,
    "PULL_REQUEST":CollectionNames.PULLREQUESTS.value,
    "SQL_TABLE": CollectionNames.SQL_TABLES.value,
    "SQL_COLUMN": CollectionNames.SQL_COLUMNS.value,
    "SQL_VIEW": CollectionNames.SQL_VIEWS.value,
    # Note: MESSAGE, DRIVE, SHAREPOINT_*, and other types are stored only in records collection
}


# Person -> User promotion (see docs/external-user-support-plan.md, D4).
#
# One definition for both graph backends so they cannot drift: a Person that carries any
# CRM edge is a Salesforce contact as well as a collaborator, so the two identities split
# rather than merge - the collaborator edges move to the User and the Person survives
# holding only its CRM edges. A Person with no CRM edge migrates outright and is deleted.
#
# Direction matters and differs: the transferable edges always have the Person as _from,
# while `lead`/`contact` point AT the Person and only `memberOf` points away from it - so
# the CRM check has to look both ways.
PERSON_TRANSFERABLE_EDGES = (
    CollectionNames.PERMISSION.value,
    CollectionNames.USER_APP_RELATION.value,
)

PERSON_CRM_EDGES_OUTBOUND = (CollectionNames.MEMBER_OF.value,)
PERSON_CRM_EDGES_INBOUND = (
    CollectionNames.LEAD.value,
    CollectionNames.CONTACT.value,
)
PERSON_CRM_EDGES = PERSON_CRM_EDGES_OUTBOUND + PERSON_CRM_EDGES_INBOUND


class PersonMigrationMode:
    """Outcome of migrate_person_to_user. Distinguished so callers can log which of the
    two very different things happened."""

    MIGRATED = "migrated"  # no CRM edges: everything moved, Person node deleted
    SPLIT = "split"  # CRM edges present: collaborator edges moved, Person kept
