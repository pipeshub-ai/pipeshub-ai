"""
Filter Types, Operators, and Models for Connector Filtering System.

This module provides:
1. FilterType - Supported filter data types with fixed operators per type
2. FilterCategory - SYNC (API-level) vs INDEXING (record-level)
3. SyncFilterKey / IndexingFilterKey - Common filter keys for runtime access
4. FilterField - Schema definition for UI (used in add_filter_field decorator)
5. Filter/FilterCollection - Runtime filter parsing from config
"""

import contextlib
import logging
from collections.abc import Callable
from dataclasses import dataclass
from dataclasses import field as dataclass_field
from datetime import datetime, timezone
from enum import Enum
from logging import Logger
from typing import Any, Union

from pydantic import BaseModel, Field, model_validator

from app.config.configuration_service import ConfigurationService
from app.utils.encryption.encryption_service import SecretUnavailable
from app.utils.logging_fields import log_event

# Module logger for filter parsing warnings
_logger = logging.getLogger(__name__)


class FilterSettingsUnavailableError(RuntimeError):
    """A connector's saved filters could not be read, so what they leave out is unknown.

    Raised by a strict read (``read_saved_filters``) instead of answering no filters:
    an exclusion read as "no filters" would sync and index what it excludes. The
    message names the connector and the filter, never a saved value.
    """


@dataclass(frozen=True)
class SyncFilterCheck:
    """What a connector's saved sync filters say of stored records a reindex is about to queue again.

    ``outside``: ids of the records the filters leave out; the reindex removes them instead.
    ``unsure``: ids the connector cannot place now; the reindex neither queues nor removes
    them, and the next sync settles them. Every other record is reindexed.
    """

    outside: frozenset[str] = frozenset()
    unsure: frozenset[str] = frozenset()

# Type alias for filter values (string, bool, list, number, datetime tuple, or None)
# Datetime values are stored as (start, end) tuple of epoch integers in milliseconds
FilterValue = Union[str, bool, int, float, list[str], tuple[int | None, int | None], None]
MAX_DATETIME_TUPLE_LENGTH = 2  # (start, end)

class FilterType(str, Enum):
    """Supported filter data types"""
    STRING = "string"
    BOOLEAN = "boolean"
    DATETIME = "datetime"
    LIST = "list"
    NUMBER = "number"
    MULTISELECT = "multiselect"
    SELECT = "select"


class FilterCategory(str, Enum):
    """Filter categories"""
    SYNC = "sync"          # Applied at API level (what to fetch)
    INDEXING = "indexing"  # Applied at record level (what to index)


class OptionSourceType(str, Enum):
    """How filter options are provided"""
    MANUAL = "manual"      # User types values (LIST/TAGS)
    STATIC = "static"      # Predefined options (MULTISELECT with options list)
    DYNAMIC = "dynamic"    # Fetched via API call (MULTISELECT/LIST with get_filter_options)

@dataclass
class FilterOption:
    """
    Standard format for filter option values.

    Used for MULTISELECT and LIST filters with static or dynamic options.

    Args:
        id: Unique identifier (e.g., space ID, channel ID) - value stored in filter
        label: Display text shown in UI (e.g., space name, channel display name)
    """
    id: str
    label: str

    def to_dict(self) -> dict[str, str]:
        """Convert to dictionary for JSON serialization"""
        return {
            "id": self.id,
            "label": self.label
        }


@dataclass
class FilterOptionsResponse:
    """
    Response format for filter options API.

    Args:
        success: Whether the request was successful
        options: List of filter options
        page: Current page number
        limit: Number of items per page
        has_more: Whether more results are available
        cursor: Optional cursor for cursor-based pagination
        message: Optional error or info message
        missing: For a lookup of saved values (``ids``), the values that name nothing any more; None when the
            connector cannot look its values up
    """
    success: bool
    options: list[FilterOption]
    page: int
    limit: int
    has_more: bool
    cursor: str | None = None
    message: str | None = None
    missing: list[str] | None = None

    def to_dict(self) -> dict[str, Any]:
        """Convert to dictionary for JSON serialization"""
        result = {
            "success": self.success,
            "options": [opt.to_dict() for opt in self.options],
            "page": self.page,
            "limit": self.limit,
            "hasMore": self.has_more
        }
        if self.cursor is not None:
            result["cursor"] = self.cursor
        if self.message is not None:
            result["message"] = self.message
        if self.missing is not None:
            result["missing"] = self.missing
        return result


class FilterOperator:
    # String operators
    IS = "is"
    IS_NOT = "is_not"
    IS_EMPTY = "is_empty"
    IS_NOT_EMPTY = "is_not_empty"
    CONTAINS = "contains"
    DOES_NOT_CONTAIN = "does_not_contain"

    # Datetime operators
    LAST_7_DAYS = "last_7_days"
    LAST_14_DAYS = "last_14_days"
    LAST_30_DAYS = "last_30_days"
    LAST_90_DAYS = "last_90_days"
    LAST_180_DAYS = "last_180_days"
    LAST_365_DAYS = "last_365_days"
    IS_AFTER = "is_after"
    IS_BEFORE = "is_before"
    IS_BETWEEN = "is_between"

    # List operators
    IN = "in"
    NOT_IN = "not_in"

    # Number operators
    GREATER_THAN_OR_EQUAL = "greater_than_or_equal"
    GREATER_THAN = "greater_than"
    EQUAL = "equal"
    LESS_THAN = "less_than"
    LESS_THAN_OR_EQUAL = "less_than_or_equal"


# Type-specific operator enums that reference FilterOperator values
class StringOperator(str, Enum):
    """Operators for STRING type filters"""
    IS = FilterOperator.IS
    IS_NOT = FilterOperator.IS_NOT
    IS_EMPTY = FilterOperator.IS_EMPTY
    IS_NOT_EMPTY = FilterOperator.IS_NOT_EMPTY
    CONTAINS = FilterOperator.CONTAINS
    DOES_NOT_CONTAIN = FilterOperator.DOES_NOT_CONTAIN


class BooleanOperator(str, Enum):
    """Operators for BOOLEAN type filters"""
    IS = FilterOperator.IS
    IS_NOT = FilterOperator.IS_NOT


class DatetimeOperator(str, Enum):
    """Operators for DATETIME type filters"""
    LAST_7_DAYS = FilterOperator.LAST_7_DAYS
    LAST_14_DAYS = FilterOperator.LAST_14_DAYS
    LAST_30_DAYS = FilterOperator.LAST_30_DAYS
    LAST_90_DAYS = FilterOperator.LAST_90_DAYS
    LAST_180_DAYS = FilterOperator.LAST_180_DAYS
    LAST_365_DAYS = FilterOperator.LAST_365_DAYS
    IS_AFTER = FilterOperator.IS_AFTER
    IS_BEFORE = FilterOperator.IS_BEFORE
    IS_BETWEEN = FilterOperator.IS_BETWEEN


class ListOperator(str, Enum):
    """Operators for LIST type filters"""
    IN = FilterOperator.IN
    NOT_IN = FilterOperator.NOT_IN


class MultiselectOperator(str, Enum):
    """Operators for MULTISELECT type filters (select from predefined options)"""
    IN = FilterOperator.IN
    NOT_IN = FilterOperator.NOT_IN


class SelectOperator(str, Enum):
    """Operators for SELECT type filters (single selection from options)"""
    IS = FilterOperator.IN


class NumberOperator(str, Enum):
    """Operators for NUMBER type filters"""
    IS_BETWEEN = FilterOperator.IS_BETWEEN
    GREATER_THAN_OR_EQUAL = FilterOperator.GREATER_THAN_OR_EQUAL
    GREATER_THAN = FilterOperator.GREATER_THAN
    EQUAL = FilterOperator.EQUAL
    LESS_THAN = FilterOperator.LESS_THAN
    LESS_THAN_OR_EQUAL = FilterOperator.LESS_THAN_OR_EQUAL

# Combined operator type for type hints
FilterOperatorType = Union[
    StringOperator,
    BooleanOperator,
    DatetimeOperator,
    ListOperator,
    MultiselectOperator,
    SelectOperator,
    NumberOperator
]


# FILTER KEYS (for runtime access with FilterCollection)
class SyncFilterKey(str, Enum):
    """
    Common sync filter keys for connector data fetching.
    These control what data is fetched from external APIs.
    """
    # Time-based filters
    MODIFIED = "modified"
    CREATED = "created"
    RECEIVED_DATE = "received_date"

    # Container/scope filters
    SPACE_KEYS = "space_keys"
    SPACE_IDS = "space_ids"
    FOLDER_IDS = "folder_ids"
    FOLDERS = "folders"
    CUSTOM_FOLDERS = "custom_folders"
    # Object stores: folder paths (key prefixes) inside a bucket, container or share
    FOLDER_PATHS = "folder_paths"
    PROJECT_IDS = "project_ids"
    PROJECT_KEYS = "project_keys"
    SITE_IDS = "site_ids"
    SITE_NAMES = "site_names"
    CHANNEL_IDS = "channel_ids"
    CHANNEL_TYPES = "channel_types"
    BOOK_IDS = "book_ids"
    GROUP_IDS = "group_ids"
    ORG_IDS = "org_ids"
    REPO_IDS = "repo_ids"
    KNOWLEDGE_BASES = "knowledge_bases"
    # Code repositories: gitignore-style paths whose files get no record
    EXCLUDE_PATHS = "exclude_paths"
    # Code repositories: the branch whose files are synced; unset = default branch
    BRANCH = "branch"
    # Code repositories: per-repository entries `owner/repo#id@revision[~ref]` and `owner/repo#id:spec`
    PINNED_REVISIONS = "pinned_revisions"
    INCLUDE_PATHS = "include_paths"

    # Content filters
    CONTENT_STATUS = "content_status"
    FILE_EXTENSIONS = "file_extensions"
    MAX_FILE_SIZE = "max_file_size"
    # SharePoint: also what readers there see nothing of, as it was never published
    INCLUDE_UNPUBLISHED = "include_unpublished"
    PAGE_IDS = "page_ids"
    DRIVE_IDS = "drive_ids"
    PAGE_NAMES = "page_names"
    BLOGPOST_IDS = "blogpost_ids"

    # User filters
    OWNER_IDS = "owner_ids"
    CREATED_BY = "created_by"
    USERS = "users"
    GROUPS = "groups"
    SHARED_MAILBOXES = "shared_mailboxes"

    # SQL Connectors
    TABLES = "tables"
    SCHEMAS = "schemas"
    DATABASES = "databases"
    VIEWS = "views"
    STAGES = "stages"
    FILES = "files"
    MAX_ROWS_PER_TABLE = "max_rows_per_table"
    DERIVE_CONSTRAINTS = "derive_constraints"


class IndexingFilterKey(str, Enum):
    """
    Common indexing filter keys for record types.
    These control what record types get indexed (boolean filters).
    """
    # Master control for manual sync mode
    ENABLE_MANUAL_SYNC = "enable_manual_sync"

    # Container types
    SPACES = "spaces"
    FOLDERS = "folders"
    PROJECTS = "projects"
    SITES = "sites"
    CHANNELS = "channels"
    LISTS = "lists"

    # Content types
    PAGES = "pages"
    DATABASES = "databases"
    BLOGPOSTS = "blogposts"
    FILES = "files"
    DOCUMENTS = "documents"
    EMAILS = "emails"
    MAILS = "mails"
    MESSAGES = "messages"
    DIRECT_MESSAGES = "direct_messages"
    GROUP_DIRECT_MESSAGES = "group_direct_messages"
    ISSUES = "issues"
    TICKETS = "tickets"
    GROUP_CONVERSATIONS = "group_conversations"
    WEBPAGES = "webpages"
    IMAGES = "images"
    VIDEOS = "videos"

    TABLES = "index_stage_tables"
    VIEWS = "index_stage_views"
    STAGE_FILES = "index_stage_files"
    MAX_ROWS_PER_TABLE = "max_rows_per_table"
    THREADS = "threads"
    BOT_MESSAGES = "bot_messages"
    LINKS = "links"

    # Child content types (generic)
    COMMENTS = "comments"
    ATTACHMENTS = "attachments"

    # Child content types (specific to parent)
    PAGE_COMMENTS = "page_comments"
    PAGE_ATTACHMENTS = "page_attachments"
    BLOGPOST_COMMENTS = "blogpost_comments"
    BLOGPOST_ATTACHMENTS = "blogpost_attachments"
    ISSUE_COMMENTS = "issue_comments"
    ISSUE_ATTACHMENTS = "issue_attachments"

    # GitLab
    MERGE_REQUESTS = "merge_requests"
    CODE_FILES = "code_files"
    TEST_FILES = "test_files"
    GENERATED_FILES = "generated_files"

    # Knowledge base
    KNOWLEDGE_BASE = "knowledge_base"

    SHARED = "shared"
    SHARED_WITH_ME = "shared_with_me"


# Type to operators mapping (for validation and UI)
TYPE_OPERATORS: dict[FilterType, list[str]] = {
    FilterType.STRING: [op.value for op in StringOperator],
    FilterType.BOOLEAN: [op.value for op in BooleanOperator],
    FilterType.DATETIME: [op.value for op in DatetimeOperator],
    FilterType.LIST: [op.value for op in ListOperator],
    FilterType.MULTISELECT: [op.value for op in MultiselectOperator],
    FilterType.SELECT: [op.value for op in SelectOperator],
    FilterType.NUMBER: [op.value for op in NumberOperator],
}


def get_operators_for_type(filter_type: FilterType) -> list[str]:
    """Get allowed operators for a filter type"""
    return TYPE_OPERATORS.get(filter_type, [])


def get_operator_enum_class(filter_type: FilterType) -> type:
    """Get the operator enum class for a filter type"""
    operator_map: dict[FilterType, type] = {
        FilterType.STRING: StringOperator,
        FilterType.BOOLEAN: BooleanOperator,
        FilterType.DATETIME: DatetimeOperator,
        FilterType.LIST: ListOperator,
        FilterType.MULTISELECT: MultiselectOperator,
        FilterType.SELECT: SelectOperator,
        FilterType.NUMBER: NumberOperator,
    }
    return operator_map.get(filter_type)


# FILTER FIELD - SCHEMA DEFINITION (for connector_builder decorator)
@dataclass
class FilterField:
    """
    Schema definition for a filter field (used in add_filter_field).

    This defines what the UI will show to users.

    Args:
        name: Unique identifier for the filter
        display_name: Human-readable name shown in UI
        filter_type: Type of filter (STRING, BOOLEAN, DATETIME, LIST, NUMBER, MULTISELECT)
        category: SYNC or INDEXING
        description: Help text for the field
        required: Whether the field is mandatory
        default_value: Default value for the field
        default_operator: Default operator (must be valid for filter_type)
        options: For MULTISELECT/LIST with static options (option_source_type=STATIC)
        option_source_type: How options are provided (MANUAL, STATIC, DYNAMIC)
        no_implicit_operator_default: When True, connector UI must not fall back to
            the first allowed operator for an empty operator (e.g. datetime fields
            where no date filter should be implied until the user picks an operator).
        allowed_operators: Restrict the operators exposed to the UI to a subset of the
            filter_type's normal operators (e.g. only "in" for a LIST filter that doesn't
            make sense with "not_in" yet). Must be a non-empty subset of the type's
            operators. Defaults to all operators for filter_type.
        fallback_operator: The window the connector applies when this filter is
            not set at all (for example a sync filter that falls back to the last
            30 days). The UI shows it while the filter is cleared, so the
            fallback never becomes invisible. Must be one of the field's operators.
        max_selections: MULTISELECT only: the most values a save or enable accepts
            (``sync_filter_selection_problems``); such a field also takes only ``in``.

    Value types by filter_type:
        STRING      → str
        BOOLEAN     → bool
        DATETIME    → tuple[int] or tuple[int, int] (epoch timestamps)
        LIST        → List[str] (manual tags or dynamic from API)
        MULTISELECT → List[str] (static or dynamic options)
        SELECT      → List[str] holding exactly one id (dropdown in the UI)
        NUMBER      → float (supports decimals)

    Option Source Types:
        MANUAL  → User types values (default for LIST)
        STATIC  → Predefined options list (for MULTISELECT/LIST with options)
        DYNAMIC → Fetched via connector's get_filter_options() method
    """
    name: str
    display_name: str
    filter_type: FilterType
    category: FilterCategory = FilterCategory.SYNC
    description: str = ""
    required: bool = False
    default_value: FilterValue = None
    default_operator: str | None = None
    no_implicit_operator_default: bool = False
    options: list[str] = dataclass_field(default_factory=list)
    option_source_type: OptionSourceType = OptionSourceType.MANUAL
    allowed_operators: list[str] | None = None
    fallback_operator: str | None = None
    # Folder paths only: "posix" (object stores; names as stored) or "windows"
    # (file shares; `\` separates folders and case does not matter).
    path_style: str | None = None
    # Folder paths only: the connector reads `*`, `?` and `**` in them.
    wildcards: bool = False
    max_selections: int | None = None
    def __post_init__(self) -> None:
        """Validate configuration"""

        # Auto-detect option_source_type if not explicitly set
        if self.option_source_type == OptionSourceType.MANUAL and self.options:
            # Has static options defined
            self.option_source_type = OptionSourceType.STATIC

        # Validate option_source_type compatibility
        if self.option_source_type == OptionSourceType.DYNAMIC:
            if self.filter_type not in [FilterType.MULTISELECT, FilterType.SELECT, FilterType.LIST]:
                raise ValueError(
                    f"option_source_type=DYNAMIC only supported for MULTISELECT, SELECT, and LIST, "
                    f"got {self.filter_type}"
                )
        elif self.option_source_type == OptionSourceType.STATIC:
            if not self.options:
                raise ValueError(
                    "option_source_type=STATIC requires options list to be defined"
                )

        # Validate allowed_operators is a non-empty subset of the type's operators
        if self.allowed_operators is not None:
            valid_operators = get_operators_for_type(self.filter_type)
            if not self.allowed_operators:
                raise ValueError("allowed_operators, if provided, must not be empty")
            invalid = [op for op in self.allowed_operators if op not in valid_operators]
            if invalid:
                raise ValueError(
                    f"Invalid allowed_operators {invalid} for type '{self.filter_type.value}'. "
                    f"Valid operators: {valid_operators}"
                )
            if self.default_operator and self.default_operator not in self.allowed_operators:
                raise ValueError(
                    f"default_operator '{self.default_operator}' must be one of allowed_operators "
                    f"{self.allowed_operators}"
                )

        if self.fallback_operator is not None and self.fallback_operator not in self.operators:
            raise ValueError(
                f"fallback_operator '{self.fallback_operator}' must be one of the field's "
                f"operators {self.operators}"
            )

    def _get_default_for_type(self) -> str | bool | list[str] | tuple | None:
        """Get default value based on type"""
        defaults = {
            FilterType.STRING: "",
            FilterType.BOOLEAN: True,
            FilterType.DATETIME: None,  # Tuple will be created from dict/list when parsed
            FilterType.LIST: [],
            FilterType.MULTISELECT: [],
            FilterType.SELECT: [],
            FilterType.NUMBER: None,
        }
        return defaults.get(self.filter_type)

    def _get_default_operator(self) -> str:
        """Get default operator based on type"""
        defaults = {
            FilterType.STRING: StringOperator.IS.value,
            FilterType.BOOLEAN: BooleanOperator.IS.value,
            FilterType.DATETIME: DatetimeOperator.IS_AFTER.value,
            FilterType.LIST: ListOperator.IN.value,
            FilterType.MULTISELECT: MultiselectOperator.IN.value,
            FilterType.SELECT: SelectOperator.IS.value,
            FilterType.NUMBER: NumberOperator.EQUAL.value,
        }
        return defaults.get(self.filter_type, "")

    @property
    def operators(self) -> list[str]:
        """Get allowed operators for this filter type, restricted to allowed_operators if set"""
        if self.allowed_operators is not None:
            return self.allowed_operators
        return get_operators_for_type(self.filter_type)

    def to_schema_dict(self) -> dict[str, Any]:
        """Convert to dict for connector schema/config"""
        schema = {
            "name": self.name,
            "displayName": self.display_name,
            "description": self.description,
            "filterType": self.filter_type.value,
            "category": self.category.value,
            "required": self.required,
            "defaultValue": self.default_value,
            "defaultOperator": self.default_operator,
            "operators": self.operators,
            "optionSourceType": self.option_source_type.value,
        }

        if self.options:
            schema["options"] = self.options

        if self.no_implicit_operator_default:
            schema["noImplicitOperatorDefault"] = True

        if self.fallback_operator is not None:
            schema["fallbackOperator"] = self.fallback_operator

        if self.path_style is not None:
            schema["pathStyle"] = self.path_style

        if self.wildcards:
            schema["folderWildcards"] = True

        if self.max_selections is not None:
            schema["maxSelections"] = self.max_selections

        return schema


# RUNTIME FILTER MODELS (parsed from config)
class Filter(BaseModel):
    """
    Runtime filter value parsed from config.

    Structure in config:
        {
            "key": "space_keys",
            "value": ["DOCS", "ENG"],
            "type": "list",
            "operator": "in"
        }
    """
    key: str
    value: FilterValue = None
    type: FilterType
    operator: FilterOperatorType

    @model_validator(mode='before')
    @classmethod
    def convert_operator_to_enum(cls, data: object) -> dict[str, object]:
        """Convert string operator to appropriate enum and normalize datetime values"""
        if isinstance(data, dict) and 'operator' in data and 'type' in data:
            operator_str = data['operator']
            filter_type_str = data['type']

            # If operator is already an enum, skip conversion
            if isinstance(operator_str, (StringOperator, BooleanOperator, DatetimeOperator, ListOperator, MultiselectOperator, SelectOperator, NumberOperator)):
                pass  # Continue to datetime value conversion
            else:
                # Convert type string to enum if needed
                if isinstance(filter_type_str, str):
                    try:
                        filter_type = FilterType(filter_type_str)
                    except ValueError:
                        return data  # Will be caught in validation
                else:
                    filter_type = filter_type_str

                # Handle legacy operators (backward compatibility)
                operator_migrations = {
                    'equals': {
                        FilterType.BOOLEAN: 'is',
                        FilterType.NUMBER: 'equal',
                        FilterType.STRING: 'is',
                    }
                }

                if isinstance(operator_str, str) and operator_str in operator_migrations:
                    migration_map = operator_migrations[operator_str]
                    if filter_type in migration_map:
                        operator_str = migration_map[filter_type]
                        data['operator'] = operator_str

                # Convert operator string to enum
                if isinstance(operator_str, str):
                    operator_enum_class = get_operator_enum_class(filter_type)
                    if operator_enum_class:
                        try:
                            # Try to find the enum by value
                            for op in operator_enum_class:
                                if op.value == operator_str:
                                    data['operator'] = op
                                    break
                        except (ValueError, AttributeError):
                            pass

            # Convert datetime value to tuple of epoch integers
            # Also extract id from {id, label} objects for LIST and MULTISELECT filters
            if 'value' in data and 'type' in data:
                filter_type_str = data['type']
                if isinstance(filter_type_str, str):
                    try:
                        filter_type = FilterType(filter_type_str)
                    except ValueError:
                        return data
                else:
                    filter_type = filter_type_str

                if filter_type == FilterType.DATETIME and data['value'] is not None:
                    value = data['value']
                    # Convert dict {start, end} to tuple of epoch integers (milliseconds)
                    if isinstance(value, dict):
                        start = value.get('start')
                        end = value.get('end')
                        # Convert to integers (epoch in milliseconds)
                        start = int(start) if start is not None else None
                        end = int(end) if end is not None else None
                        data['value'] = (start, end)
                    else:
                        data['value'] = None
                elif filter_type in (FilterType.LIST, FilterType.MULTISELECT, FilterType.SELECT) and data['value'] is not None:
                    value = data['value']
                    # Legacy configs may store a single id as a string
                    if isinstance(value, str):
                        data['value'] = [value.strip()] if value.strip() else []
                    # Extract id from {id, label} objects if present
                    elif isinstance(value, list):
                        extracted_ids = []
                        for item in value:
                            if isinstance(item, dict) and 'id' in item:
                                # New format: {id, label} object - extract id
                                extracted_ids.append(item['id'])
                            elif isinstance(item, str):
                                # Old format: string id (backward compatibility)
                                extracted_ids.append(item)
                            else:
                                # Fallback: convert to string
                                extracted_ids.append(str(item))
                        data['value'] = extracted_ids
                elif filter_type in (FilterType.NUMBER, FilterType.BOOLEAN) and isinstance(data['value'], str):
                    # UI inputs are cleared to "" (not omitted) when a field is left
                    # unset - treat that the same as "no value" instead of failing
                    # type validation below. Also accept numeric/boolean strings
                    # since form values commonly arrive as strings.
                    stripped = data['value'].strip()
                    if not stripped:
                        data['value'] = None
                    elif filter_type == FilterType.NUMBER:
                        # Left as-is when it is not a number; validation below raises a clear error.
                        with contextlib.suppress(ValueError):
                            data['value'] = float(stripped) if '.' in stripped else int(stripped)
                    elif stripped.lower() in ('true', 'false'):
                        data['value'] = stripped.lower() == 'true'

        return data

    @model_validator(mode='after')
    def validate_filter(self) -> 'Filter':
        """Validate key, operator, and value are valid for the filter type"""
        # Validate key is non-empty
        if not self.key or not self.key.strip():
            raise ValueError("Filter key cannot be empty")

        # Convert operator to enum if it's still a string (fallback)
        if isinstance(self.operator, str):
            operator_enum_class = get_operator_enum_class(self.type)
            if operator_enum_class:
                try:
                    # Try to find the enum by value
                    for op in operator_enum_class:
                        if op.value == self.operator:
                            self.operator = op
                            break
                    else:
                        # Operator not found in enum
                        valid_operators = TYPE_OPERATORS.get(self.type, [])
                        raise ValueError(
                            f"Invalid operator '{self.operator}' for type '{self.type.value}'. "
                            f"Valid operators: {valid_operators}"
                        )
                except (ValueError, AttributeError) as e:
                    valid_operators = TYPE_OPERATORS.get(self.type, [])
                    raise ValueError(
                        f"Invalid operator '{self.operator}' for type '{self.type.value}'. "
                        f"Valid operators: {valid_operators}"
                    ) from e

        # Validate operator is valid for type
        valid_operators = TYPE_OPERATORS.get(self.type, [])
        operator_value = self.operator.value if isinstance(self.operator, Enum) else str(self.operator)
        if operator_value not in valid_operators:
            raise ValueError(
                f"Invalid operator '{operator_value}' for type '{self.type.value}'. "
                f"Valid operators: {valid_operators}"
            )

        # Validate value type (if value is set)
        if self.value is not None:
            if self.type == FilterType.DATETIME:
                # Datetime values are tuples: (start, end) where each is epoch ms or None
                if not isinstance(self.value, tuple):
                    raise ValueError(
                        f"Invalid value type for '{self.type.value}': "
                        f"expected tuple, got {type(self.value).__name__}"
                    )
                # Validate tuple length is exactly 2
                if len(self.value) != MAX_DATETIME_TUPLE_LENGTH:
                    raise ValueError(
                        f"Invalid datetime tuple length: expected 2 elements (start, end), got {len(self.value)}"
                    )
                # Validate tuple elements are integers (epoch ms) or None
                for i, item in enumerate(self.value):
                    if item is not None and not isinstance(item, int):
                        raise ValueError(
                            f"Invalid datetime tuple item at index {i}: expected int (epoch ms), got {type(item).__name__}"
                        )
            else:
                expected_types: dict[FilterType, type | tuple] = {
                    FilterType.STRING: str,
                    FilterType.BOOLEAN: bool,
                    FilterType.LIST: list,
                    FilterType.MULTISELECT: list,
                    FilterType.SELECT: list,
                    FilterType.NUMBER: (int, float),
                }
                expected = expected_types.get(self.type)
                if expected and not isinstance(self.value, expected):
                    raise ValueError(
                        f"Invalid value type for '{self.type.value}': "
                        f"expected {expected}, got {type(self.value).__name__}"
                    )

            # For list-valued types, validate all elements are strings
            if self.type in (FilterType.LIST, FilterType.MULTISELECT, FilterType.SELECT):
                for i, item in enumerate(self.value):
                    if not isinstance(item, str):
                        raise ValueError(
                            f"Invalid list item at index {i}: expected str, got {type(item).__name__}"
                        )

        return self

    def is_empty(self) -> bool:
        """Check if filter value is empty/not set"""
        if self.value is None:
            return True
        if isinstance(self.value, str) and self.value == "":
            return True
        if isinstance(self.value, list) and len(self.value) == 0:
            return True
        if isinstance(self.value, tuple) and len(self.value) == 0:
            return True
        return False

    def as_list(self) -> list[Any]:
        """Get value as list (wraps single values)"""
        if isinstance(self.value, list):
            return self.value
        return [self.value] if self.value is not None else []

    def get_value(self, default: FilterValue | None = None) -> FilterValue:
        """
        Get filter value (raw).

        For datetime filters, returns tuple (start, end) in epoch milliseconds:
        - IS_AFTER: (start_epoch, None)
        - IS_BEFORE: (None, end_epoch)
        - IS_BETWEEN: (start_epoch, end_epoch)

        Args:
            default: Default value to return if value is None or empty (default: None)

        Returns:
            Filter value, or default if value is empty/None
            For datetime filters: tuple[int | None, int | None] (epoch in milliseconds)
        """
        if self.is_empty():
            return default

        return self.value

    def get_operator(self) -> FilterOperatorType:
        """
        Get filter operator as enum.

        Returns:
            FilterOperatorType enum instance (Union of all operator enums)
        """
        return self.operator

    def get_datetime_start(self) -> int | None:
        """
        Get start epoch from datetime filter value.

        Returns:
            Start epoch timestamp (milliseconds), or None if not a datetime filter or value is empty
        """
        if self.type != FilterType.DATETIME or self.is_empty():
            return None
        if isinstance(self.value, tuple) and len(self.value) > 0:
            return self.value[0]
        return None

    def get_datetime_end(self) -> int | None:
        """
        Get end epoch from datetime filter value.

        Returns:
            End epoch timestamp (milliseconds), or None if not a datetime filter, value is empty, or no end date
        """
        if self.type != FilterType.DATETIME or self.is_empty():
            return None
        if isinstance(self.value, tuple) and len(self.value) > 1:
            return self.value[1]
        return None

    @staticmethod
    def _epoch_to_iso(epoch: int | None) -> str | None:
        """Convert epoch timestamp (milliseconds) to ISO format string.

        Args:
            epoch: Epoch timestamp in milliseconds

        Returns:
            ISO format string (e.g., "2025-12-04T10:30:00")
        """
        if epoch is None:
            return None
        # Convert milliseconds to seconds
        epoch_seconds = epoch / 1000
        dt = datetime.fromtimestamp(epoch_seconds, tz=timezone.utc)
        return dt.strftime("%Y-%m-%dT%H:%M:%S")

    def get_datetime_iso(self) -> tuple[str | None, str | None]:
        """
        Get datetime filter value as ISO format strings.

        Value format from JSON is always {start, end} → tuple (start, end)
        - IS_AFTER: {start: epoch, end: None} → (start_iso, None)
        - IS_BEFORE: {start: None, end: epoch} → (None, end_iso)
        - IS_BETWEEN: {start: epoch, end: epoch} → (start_iso, end_iso)

        Returns:
            Tuple of (start_iso, end_iso) where each is an ISO format string or None.
            Returns (None, None) if not a datetime filter or value is empty.
        """
        if self.type != FilterType.DATETIME or self.is_empty():
            return (None, None)

        start_epoch = self.value[0]
        end_epoch = self.value[1]

        return (self._epoch_to_iso(start_epoch), self._epoch_to_iso(end_epoch))

    @property
    def operator_value(self) -> str:
        """Get operator as string value"""
        return self.operator.value if isinstance(self.operator, Enum) else str(self.operator)

class FilterCollection(BaseModel):
    """
    Collection of filters with easy access methods.

    Used for both sync filters and indexing filters.

    Main methods:
        - get(key) → Optional[Filter]: Get full filter object
        - get_value(key, default) → Any: Get value, None if empty
        - is_enabled(key, default=True) → bool: For boolean filters
    """
    filters: list[Filter] = Field(default_factory=list)

    def get(self, key: str | Enum) -> Filter | None:
        """
        Get filter by key.

        Returns None if not found.
        Use this when you need access to operator or type.
        """
        key_str = key.value if isinstance(key, Enum) else key
        for f in self.filters:
            if f.key == key_str:
                return f
        return None

    def get_value(
        self, key: str | Enum, default: FilterValue | None = None
    ) -> FilterValue:
        """
        Get filter value.

        Returns default (None) if:
        - Filter doesn't exist
        - Value is None
        - Value is empty list []
        - Value is empty string ""

        This allows simple truthy checks in connectors:
            space_keys = filters.get_value(SyncFilterKey.SPACE_KEYS)
            if space_keys:
                # Apply filter
        """
        f = self.get(key)
        if f is None or f.is_empty():
            return default
        return f.value

    def is_enabled(self, key: str | Enum, default: bool | None = True) -> bool:
        """
        Check if boolean filter is enabled.

        Args:
            key: Filter key (string or enum)
            default: Value if filter not found (default: True = enabled)

        Returns:
            - True if filter value is truthy (True, non-empty string/list)
            - False if filter value is False
            - default if filter not found or empty

        Use for indexing filters:
            if not indexing_filters.is_enabled(IndexingFilterKey.PAGES):
                record.indexing_status = ProgressStatus.AUTO_INDEX_OFF.value

        Note: For non-boolean filters, this uses Python's truthiness rules:
            - Lists: True if non-empty
            - Strings: True if non-empty
            - Numbers: True if non-zero
        """
        # Get the filter being checked
        f = self.get(key)

        # Convert key to string for comparison
        key_str = key.value if isinstance(key, Enum) else key

        # If checking enable_manual_sync itself, return its value directly
        if key_str == "enable_manual_sync":
            if f is None:
                return default
            if f.is_empty():
                return default
            if f.type == FilterType.BOOLEAN:
                return bool(f.value)
            return True

        # For other indexing filters, check if manual sync is enabled
        # Only apply override if enable_manual_sync filter exists and is explicitly enabled
        manual_sync_filter = self.get("enable_manual_sync")
        if (manual_sync_filter is not None
            and not manual_sync_filter.is_empty()
            and manual_sync_filter.type == FilterType.BOOLEAN
            and manual_sync_filter.value is True):
            # Manual sync is explicitly ON: no auto-indexing
            return False

        # Normal logic: return the specific filter's value
        if f is None:
            return default
        if f.is_empty():
            return default
        if f.type == FilterType.BOOLEAN:
            return bool(f.value)
        return True  # Non-empty non-boolean = enabled

    def keys(self) -> list[str]:
        """Get all filter keys"""
        return [f.key for f in self.filters]

    def __len__(self) -> int:
        return len(self.filters)

    def __bool__(self) -> bool:
        """Returns True if there are any filters"""
        return len(self.filters) > 0

    @classmethod
    def from_dict(
        cls,
        filter_dict: dict[str, Any],
        logger: Logger | None = None,
        *,
        strict: bool = False,
    ) -> 'FilterCollection':
        """
        Create FilterCollection from config dict.

        Args:
            filter_dict: Dict of filter configurations (pass empty dict if no filters)
            logger: Optional logger for warnings (uses module logger if not provided)
            strict: Raise FilterSettingsUnavailableError for a filter that cannot be
                read, instead of logging and skipping it: also one that holds values
                but no operator, and a date value that is not a range. A filter whose
                operator and value are both empty is unset, and is skipped either way.

        Expected format:
            {
                "space_keys": {"value": ["DOCS"], "operator": "in", "type": "list"},
                "modified_after": {"value": "2024-01-01", "operator": "is_after", "type": "datetime"}
            }

        Returns:
            FilterCollection with valid filters. Invalid filters are logged and skipped.
        """
        log = logger or _logger

        if not filter_dict:
            return cls()

        filters: list[Filter] = []
        for key, saved in filter_dict.items():
            val = saved
            try:
                # Validate filter structure
                if not isinstance(val, dict):
                    if strict:
                        raise FilterSettingsUnavailableError(f"The saved filter {key!r} is not a filter entry")
                    log.warning(f"Skipping filter: expected dict, got {type(val).__name__}")
                    continue

                if not strict and key == IndexingFilterKey.ENABLE_MANUAL_SYNC.value and isinstance(val.get("value"), bool):
                    # The toggle says what it means without them. Skipped, "enable manual
                    # indexing: true" reads as off and every record is queued.
                    val = {"operator": BooleanOperator.IS, "type": FilterType.BOOLEAN, **val}

                if "operator" not in val or "type" not in val:
                    if strict:
                        raise FilterSettingsUnavailableError(f"The saved filter {key!r} has no operator or type")
                    log.warning("Skipping filter: missing required 'operator' or 'type'")
                    continue

                operator = val.get("operator")
                if operator is None or (
                    isinstance(operator, str) and not operator.strip()
                ):
                    # The dashboard leaves a row it never configured that way, values empty
                    # (a date range of nulls). One with values was saved some other way: read
                    # as unset, an exclusion would be dropped.
                    if strict and _holds_a_value(val.get("value")):
                        raise FilterSettingsUnavailableError(f"The saved filter {key!r} has values but no operator")
                    log.debug("Skipping filter %s: empty operator (unset)", key)
                    continue

                # The model reads a date value that is not a {start, end} range as no range at all.
                if strict and val.get("type") == FilterType.DATETIME.value and not _is_a_range(val.get("value")):
                    raise FilterSettingsUnavailableError(f"The saved filter {key!r} holds a date value that is not a range")

                # Model validator handles key, operator, and value validation
                filter_data = {"key": key, **val}
                filters.append(Filter.model_validate(filter_data))

            except ValueError as e:
                if strict:
                    # The validation text can quote the saved value; it stays on the cause.
                    raise FilterSettingsUnavailableError(f"The saved filter {key!r} could not be read") from e
                log.warning(f"Invalid filter: {e}")
                continue
            except (TypeError, OverflowError) as e:
                # A date bound int() cannot take: a list, an object, infinity.
                if strict:
                    raise FilterSettingsUnavailableError(f"The saved filter {key!r} could not be read") from e
                raise

        return cls(filters=filters)


def _holds_a_value(value: object) -> bool:
    """Whether a saved filter value holds anything: a blank, an empty list or a range of nulls does not."""
    if value is None:
        return False
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, dict):
        return any(_holds_a_value(v) for v in value.values())
    if isinstance(value, (list, tuple)):
        return any(_holds_a_value(v) for v in value)
    return True


def _is_a_range(value: object) -> bool:
    """Whether a saved date value is a ``{start, end}`` range, or holds nothing: any other value reads as no range."""
    if value is None:
        return True
    if not isinstance(value, dict):
        return False
    return set(value) <= {"start", "end"} or not _holds_a_value(value)


def _passes_list_filter(list_filter: Filter | None, value: str | None, normalise: Callable[[str], str]) -> bool:
    """Whether ``value`` passes a list-valued sync filter, honouring In and Not in; None is kept only by Not in."""
    if list_filter is None or list_filter.is_empty():
        return True
    raw = list_filter.value if isinstance(list_filter.value, list) else [list_filter.value]
    listed = {normalise(str(item)) for item in raw if item}
    operator = list_filter.operator_value
    if operator == FilterOperator.NOT_IN:
        return value is None or normalise(value) not in listed
    if operator == FilterOperator.IN:
        return value is not None and normalise(value) in listed
    return True


def extension_passes_filter(sync_filters: FilterCollection | None, extension: str | None) -> bool:
    """Whether a file passes the file-extensions sync filter, honouring In and Not in.

    ``extension`` is the file's extension without the dot, or None when it has
    none; a file without one is kept only by Not in.
    """
    return _passes_list_filter(
        sync_filters.get(SyncFilterKey.FILE_EXTENSIONS) if sync_filters else None,
        extension, lambda ext: ext.lower().lstrip("."),
    )


def name_passes_filter(sync_filters: FilterCollection | None, key: str, name: str | None) -> bool:
    """Whether a bucket, container or other named scope passes the sync filter ``key``, honouring In and Not in."""
    return _passes_list_filter(sync_filters.get(key) if sync_filters else None, name, lambda n: n)


def included_names(sync_filters: FilterCollection | None, key: str) -> list[str]:
    """The names an In filter ``key`` picks, to sync just those.

    Empty when the filter is unset or Not in: every name the source lists is
    then synced unless ``name_passes_filter`` leaves it out.
    """
    names_filter = sync_filters.get(key) if sync_filters else None
    raw = names_filter.value if names_filter and isinstance(names_filter.value, list) else []
    return [n for n in raw if isinstance(n, str) and n and name_passes_filter(sync_filters, key, n)]


def _selected_ids(raw: Any) -> list[str]:
    """Ids held by a stored list-like value; blanks (``""`` / ``{"id": ""}``) do not count."""
    if isinstance(raw, str):
        items: list[Any] = [raw]
    elif isinstance(raw, list):
        items = raw
    else:
        return []
    ids: list[str] = []
    for item in items:
        candidate = item.get("id") if isinstance(item, dict) else item
        if isinstance(candidate, str) and candidate.strip():
            ids.append(candidate.strip())
    return ids


# The code connectors' repository selection (GitHub, GitLab): a Branch applies only while it holds one repository.
_REPO_SELECTION_KEYS = (SyncFilterKey.REPO_IDS.value, SyncFilterKey.PROJECT_IDS.value)
# The most repositories one GitHub or GitLab connector instance syncs.
MAX_REPOS_PER_INSTANCE = 50


def selected_repo_count(sync_filters: FilterCollection | None) -> int:
    """How many repositories a code connector's parsed sync filters select (0 when none, or not a code connector)."""
    if not sync_filters:
        return 0
    # Blanks do not count, as in the save guard (sync_filter_selection_problems).
    return max((len(_selected_ids(list(v))) for key in _REPO_SELECTION_KEYS
                if isinstance(v := sync_filters.get_value(key, default=None), (list, tuple))), default=0)


def sync_filter_selection_problems(
    schema_fields: list[dict[str, Any]],
    sync_values: dict[str, Any],
    action: str = "enabling this connector",
) -> list[str]:
    """Reasons to refuse ``action``: a required sync filter with no value, a SELECT
    filter holding more than one value, a capped MULTISELECT (``maxSelections``)
    holding more than its cap, a non-``in`` operator on either (possible in configs
    written before the field took its current form), and a Branch set while more
    than one repository is selected (a branch belongs to one repository).

    Called on the enable toggle (a connector can be enabled straight after
    authentication without ever saving filters) and on the filter save routes.
    """
    problems: list[str] = []
    for field in schema_fields:
        name = field.get("name")
        if not name:
            continue
        entry = sync_values.get(name)
        values = _selected_ids(entry.get("value")) if isinstance(entry, dict) else []
        display = str(field.get("displayName") or name)
        is_select = field.get("filterType") == FilterType.SELECT.value
        cap = field.get("maxSelections")
        capped = field.get("filterType") == FilterType.MULTISELECT.value and isinstance(cap, int)
        # Only list-valued fields can be judged: _selected_ids reads lists and strings,
        # so a required boolean, number or datetime would always look empty.
        is_list_like = field.get("filterType") in (
            FilterType.SELECT.value, FilterType.MULTISELECT.value, FilterType.LIST.value,
        )
        if field.get("required") and is_list_like and not values:
            problems.append(
                f"Select a {display.lower()} before {action}. "
                f"Each connector instance syncs exactly one {display.lower()}."
                if is_select else f"Select at least one entry in {display} before {action}."
            )
        elif is_select and len(values) > 1:
            problems.append(
                f"{display} has {len(values)} selections. Narrow it down to one to "
                f"continue, as each connector instance syncs exactly one {display.lower()}."
            )
        elif capped and len(values) > cap:
            problems.append(
                f"{display} has {len(values)} selections; one connector instance syncs at most {cap}. "
                f"Remove {len(values) - cap}, or add another connector instance for the rest."
            )
        elif (is_select or capped) and values:
            operator = str((entry or {}).get("operator") or "")
            if operator != FilterOperator.IN:
                problems.append(
                    f"Re-select the {display.lower()} to continue. The saved "
                    f"configuration uses an unsupported '{operator}' rule."
                )
    repos = max((len(_selected_ids(sync_values[k].get("value"))) for k in _REPO_SELECTION_KEYS
                 if isinstance(sync_values.get(k), dict)), default=0)
    branch = sync_values.get(SyncFilterKey.BRANCH.value)
    if repos > 1 and isinstance(branch, dict) and _selected_ids(branch.get("value")):
        problems.append(
            f"Branch applies only when one repository is selected ({repos} are). Clear Branch to sync each "
            "repository's default branch, or pin a revision per repository in Pinned Revisions."
        )
    return problems


def sync_filter_operator_problems(
    schema_fields: list[dict[str, Any]],
    sync_values: dict[str, Any],
    stored_sync_values: object = None,
) -> list[str]:
    """Reasons to refuse a save: a sync filter whose rule is not one its field offers.

    The sync reads such a filter as an error and stops, or ignores the rule. A rule
    saved before keeps working as it did, so it never blocks a save that keeps it.
    A select field's rule is judged by ``sync_filter_selection_problems``.
    """
    stored = stored_sync_values if isinstance(stored_sync_values, dict) else {}
    problems: list[str] = []
    for field in schema_fields:
        name = field.get("name")
        offered = field.get("operators")
        entry = sync_values.get(name) if name else None
        if not isinstance(entry, dict) or not isinstance(offered, list) or not offered:
            continue
        if field.get("filterType") == FilterType.SELECT.value:
            continue
        operator = entry.get("operator")
        offered = [str(getattr(op, "value", op)) for op in offered]
        if operator in (None, "") or operator in offered:
            continue
        saved = stored.get(name)
        if isinstance(saved, dict) and saved.get("operator") == operator:
            continue
        display = str(field.get("displayName") or name)
        problems.append(f"{display} does not offer the '{operator}' rule. Use one of: {', '.join(offered)}.")
    return problems


def unreadable_sync_filter_problems(
    schema_fields: list[dict[str, Any]],
    sync_values: dict[str, Any],
    stored_sync_values: object = None,
) -> list[str]:
    """Reasons to refuse a save: a sync filter that holds a value the sync could not read.

    Most connectors skip such a filter, so the next sync would take everything the
    filter was to keep out. An entry saved before never blocks a save that keeps it.
    """
    stored = stored_sync_values if isinstance(stored_sync_values, dict) else {}
    problems: list[str] = []
    for field in schema_fields:
        name = field.get("name")
        entry = sync_values.get(name) if name else None
        if entry is None or entry == stored.get(name):
            continue
        if not _holds_a_value(entry.get("value") if isinstance(entry, dict) else entry):
            continue
        try:
            FilterCollection.from_dict({name: entry}, strict=True)
        except FilterSettingsUnavailableError:
            filter_type = getattr(field.get("filterType"), "value", field.get("filterType"))
            offered = ", ".join(str(getattr(op, "value", op)) for op in field.get("operators") or [])
            problems.append(
                f"{field.get('displayName') or name} was not saved because it can't be read. Send it with "
                f"\"type\": \"{filter_type}\", an \"operator\"{f' (one of: {offered})' if offered else ''} and a \"value\"."
            )
    return problems


async def read_saved_filters(
    config_service: ConfigurationService,
    connector_id: str,
    logger: Logger | None = None,
) -> tuple[FilterCollection, FilterCollection]:
    """The connector's saved (sync, indexing) filters, read from the store, never from a cache.

    Raises FilterSettingsUnavailableError when they cannot be read: the store failed,
    the connector has no saved config, a filters section is not what a save writes, or
    a saved filter does not parse. Only a config that holds no filters reads as none.
    Unlike the default ``load_connector_filters``, a config marked disabled is still
    read: being disabled does not lift its filters.
    """
    log = logger or _logger
    try:
        config = await config_service.get_config(
            f"/services/connectors/{connector_id}/config", use_cache=False, raise_on_error=True,
        )
    except Exception as e:
        raise FilterSettingsUnavailableError(f"The saved filters of connector {connector_id} could not be read") from e
    if not isinstance(config, dict):
        raise FilterSettingsUnavailableError(f"Connector {connector_id} has no saved config to read its filters from")
    filters_config = config.get("filters")
    if filters_config is None:
        return FilterCollection(), FilterCollection()
    if not isinstance(filters_config, dict):
        raise FilterSettingsUnavailableError(f"The saved filters of connector {connector_id} are not a filters section")
    collections: list[FilterCollection] = []
    for category in (FilterCategory.SYNC.value, FilterCategory.INDEXING.value):
        section = filters_config.get(category)
        values = section.get("values") if isinstance(section, dict) else None
        if section is None or (isinstance(section, dict) and values is None):
            collections.append(FilterCollection())
            continue
        if not isinstance(values, dict):
            raise FilterSettingsUnavailableError(
                f"The saved {category} filters of connector {connector_id} are not a filters section"
            )
        collections.append(FilterCollection.from_dict(values, log, strict=True))
    return collections[0], collections[1]


async def load_connector_filters(
    config_service: ConfigurationService,
    connector_name: str,
    connector_id: str,
    logger: Logger | None = None,
    *,
    strict: bool = False,
    required: bool = False,
) -> tuple[FilterCollection, FilterCollection]:
    """
    Load sync and indexing filters from config service.

    Args:
        config_service: ConfigurationService instance
        connector_name: Name of connector (e.g., "confluence", "outlook")
        connector_id: ID of connector (e.g., "confluence_123", "outlook_456")
        logger: Optional logger (uses module logger if not provided)
        strict: Read with ``read_saved_filters``: settings that cannot be read raise
            FilterSettingsUnavailableError instead of reading as no filters, so a
            sync that calls this stops rather than syncing what the filters exclude.
        required: A connector with no saved config at all raises too, and the config
            is read past the cache. A config without filters reads as none, and a
            single filter that does not parse is skipped, both as without it. A
            config marked disabled is still read.

    Returns:
        Tuple of (sync_filters, indexing_filters)
        Returns empty collections if config not found, disabled or without filters.
        Raises FilterSettingsUnavailableError when the config cannot be read.

    Expected config structure:
        {
            "filters": {
                "sync": {
                    "values": {
                        "space_keys": {"operator": "in", "value": ["DOCS"]},
                        "modified_after": {"operator": "is_after", "value": "2024-01-01"}
                    }
                },
                "indexing": {
                    "values": {
                        "pages": {"operator": "is", "value": true}
                    }
                }
            }
        }
    """
    log = logger or _logger
    if strict:
        sync_filters, indexing_filters = await read_saved_filters(config_service, connector_id, log)
        if sync_filters or indexing_filters:
            log_event(
                log, "connector_filters.loaded", connector_id=connector_id,
                sync_filters=len(sync_filters), indexing_filters=len(indexing_filters),
            )
        return sync_filters, indexing_filters

    empty_filters = (FilterCollection(), FilterCollection())
    config_path = f"/services/connectors/{connector_id}/config"

    # A failed read must stop the caller, never read as "no filters": no filters
    # means manual indexing off, and the run would queue every record.
    # A missing config still reads as none, as before.
    try:
        # ``required`` reads past the cache, so a just-saved filter is not missed.
        config = await (config_service.get_config(config_path, use_cache=False, raise_on_error=True) if required
                        else config_service.get_config(config_path, raise_on_error=True))
    except SecretUnavailable:
        raise
    except Exception as e:
        raise FilterSettingsUnavailableError("The connector's saved settings could not be read") from e

    # Handle missing or disabled config
    if config is None and required:
        raise FilterSettingsUnavailableError("The connector's saved settings are missing")
    if not config:
        log.debug(f"No config found for {connector_name} {connector_id}")
        return empty_filters

    if not required and not config.get("enabled", True):
        log.debug(f"Connector {connector_name} {connector_id} is disabled")
        return empty_filters

    # Extract filter values from config
    filters_config = config.get("filters", {})
    if not filters_config:
        log.debug(f"No filters configured for {connector_name} {connector_id}")
        return empty_filters

    sync_values = filters_config.get("sync", {}).get("values", {})
    indexing_values = filters_config.get("indexing", {}).get("values", {})

    # Parse filters (from_dict logs warnings for invalid filters)
    sync_filters = FilterCollection.from_dict(sync_values, log)
    indexing_filters = FilterCollection.from_dict(indexing_values, log)

    # Log summary
    if sync_filters or indexing_filters:
        log.info(
            f"Loaded filters for {connector_name} {connector_id}: "
            f"{len(sync_filters)} sync, {len(indexing_filters)} indexing"
        )

    return sync_filters, indexing_filters
