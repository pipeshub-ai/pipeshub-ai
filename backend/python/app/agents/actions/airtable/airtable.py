import asyncio
import json
import logging
import threading
from typing import Coroutine, Dict, List, Optional, Tuple

from app.agent_loop_lib.tools.base import ParameterType, Tag, ToolParameter
from app.agent_loop_lib.tools.decorators import tool
from app.connectors.core.registry.auth_builder import (
    AuthBuilder,
    AuthType,
    OAuthScopeConfig,
)
from app.connectors.core.registry.connector_builder import CommonFields
from app.connectors.core.registry.tool_builder import (
    ToolDefinition,
    ToolProvider,
    ToolsetBuilder,
    ToolsetCategory,
)
from app.sources.client.airtable.airtable import AirtableClient
from app.sources.external.airtable.airtable import AirtableDataSource
from app.utils.error_class import error_text

logger = logging.getLogger(__name__)

# Define tools
tools: List[ToolDefinition] = [
    ToolDefinition(
        name="create_records",
        description="Create records in a table",
        parameters=[
            {"name": "base_id", "type": "string", "description": "Base ID", "required": True},
            {"name": "table_name", "type": "string", "description": "Table name", "required": True},
            {"name": "records", "type": "array", "description": "Records to create", "required": True}
        ],
        tags=["records", "create"]
    ),
    ToolDefinition(
        name="get_record",
        description="Get a record by ID",
        parameters=[
            {"name": "base_id", "type": "string", "description": "Base ID", "required": True},
            {"name": "table_name", "type": "string", "description": "Table name", "required": True},
            {"name": "record_id", "type": "string", "description": "Record ID", "required": True}
        ],
        tags=["records", "read"]
    ),
    ToolDefinition(
        name="list_records",
        description="List records in a table",
        parameters=[
            {"name": "base_id", "type": "string", "description": "Base ID", "required": True},
            {"name": "table_name", "type": "string", "description": "Table name", "required": True}
        ],
        tags=["records", "list"]
    ),
    ToolDefinition(
        name="update_records",
        description="Update records in a table",
        parameters=[
            {"name": "base_id", "type": "string", "description": "Base ID", "required": True},
            {"name": "table_name", "type": "string", "description": "Table name", "required": True},
            {"name": "records", "type": "array", "description": "Records to update", "required": True}
        ],
        tags=["records", "update"]
    ),
    ToolDefinition(
        name="delete_records",
        description="Delete records from a table",
        parameters=[
            {"name": "base_id", "type": "string", "description": "Base ID", "required": True},
            {"name": "table_name", "type": "string", "description": "Table name", "required": True},
            {"name": "record_ids", "type": "array", "description": "Record IDs to delete", "required": True}
        ],
        tags=["records", "delete"]
    ),
    ToolDefinition(
        name="search_records",
        description="Search records in a table",
        parameters=[
            {"name": "base_id", "type": "string", "description": "Base ID", "required": True},
            {"name": "table_name", "type": "string", "description": "Table name", "required": True},
            {"name": "query", "type": "string", "description": "Search query", "required": True}
        ],
        tags=["records", "search"]
    ),
]


# Register Airtable toolset
@ToolsetBuilder("Airtable", provider=ToolProvider.CONNECTOR)\
    .in_group("Database")\
    .with_description("Airtable integration for database and record management")\
    .with_category(ToolsetCategory.APP)\
    .with_auth([
        AuthBuilder.type(AuthType.OAUTH).oauth(
            connector_name="Airtable",
            authorize_url="https://airtable.com/oauth2/v1/authorize",
            token_url="https://airtable.com/oauth2/v1/token",
            redirect_uri="toolsets/oauth/callback/airtable",
            scopes=OAuthScopeConfig(
                personal_sync=[],
                team_sync=[],
                agent=[
                    "data.records:read",
                    "data.records:write",
                    "schema.bases:read"
                ]
            ),
            fields=[
                CommonFields.client_id("Airtable OAuth App"),
                CommonFields.client_secret("Airtable OAuth App")
            ],
            icon_path="/assets/icons/connectors/airtable.svg",
            app_group="Database",
            app_description="Airtable OAuth application for agent integration"
        ),
        AuthBuilder.type(AuthType.API_TOKEN).fields([
            CommonFields.api_token("Airtable Personal Access Token", "pat_your-token-here")
        ])
    ])\
    .with_tools(tools)\
    .configure(lambda builder: builder.with_icon("/assets/icons/connectors/airtable.svg"))\
    .build_decorator()
class Airtable:
    """Airtable tools exposed to agents using AirtableDataSource.

    This mirrors the structure used by the Confluence actions, providing
    a small, clean surface area of CRUD operations and a search helper.
    """

    def __init__(self, client: AirtableClient) -> None:
        """Initialize the Airtable tool with a data source wrapper.

        Args:
            client: An initialized `AirtableClient` instance
        """
        self.client = AirtableDataSource(client)
        # Dedicated background event loop for running coroutines from sync context
        self._bg_loop = asyncio.new_event_loop()
        self._bg_loop_thread = threading.Thread(
            target=self._start_background_loop,
            daemon=True
        )
        self._bg_loop_thread.start()

    def _start_background_loop(self) -> None:
        """Start the background event loop."""
        asyncio.set_event_loop(self._bg_loop)
        self._bg_loop.run_forever()

    def shutdown(self) -> None:
        """Gracefully stop the background event loop and thread."""
        try:
            if getattr(self, "_bg_loop", None) is not None and self._bg_loop.is_running():
                self._bg_loop.call_soon_threadsafe(self._bg_loop.stop)
            if getattr(self, "_bg_loop_thread", None) is not None:
                self._bg_loop_thread.join()
            if getattr(self, "_bg_loop", None) is not None:
                self._bg_loop.close()
        except Exception as exc:
            logger.warning(f"Airtable shutdown encountered an issue: {error_text(exc)}")

    def _run_async(self, coro: Coroutine[None, None, object]) -> object:
        """Run a coroutine safely from sync context via a dedicated loop."""
        future = asyncio.run_coroutine_threadsafe(coro, self._bg_loop)
        return future.result()

    def _handle_response(
        self,
        success: bool,
        data: Optional[dict],
        error: Optional[str],
        success_message: str
    ) -> Tuple[bool, str]:
        """Standardize return shape (success flag, JSON string)."""
        if success:
            return True, json.dumps({
                "message": success_message,
                "data": data or {}
            })
        return False, json.dumps({
            "error": error or "Unknown error"
        })

    @tool(
        path="/tools/airtable/create_records",
        short_description="Create records in an Airtable table",
        description="Create one or more records in an Airtable table. Pass records as a JSON array of objects with 'fields' keys.",
        parameters=[
            ToolParameter(
                name="base_id",
                type=ParameterType.STRING,
                description="Base ID (starts with 'app')"
            ),
            ToolParameter(
                name="table_id_or_name",
                type=ParameterType.STRING,
                description="Table ID (starts with 'tbl') or table name"
            ),
            ToolParameter(
                name="records_json",
                type=ParameterType.STRING,
                description="JSON array of record objects: [{\"fields\": { ... }}]"
            ),
            ToolParameter(
                name="typecast",
                type=ParameterType.BOOLEAN,
                description="Enable Airtable typecasting",
                required=False
            )
        ],
        tags=[Tag(key="category", value="database"), Tag(key="type", value="create"), Tag(key="effect", value="write")],
    )
    async def create_records(
        self,
        base_id: str,
        table_id_or_name: str,
        records_json: str,
        typecast: Optional[bool] = None
    ) -> Tuple[bool, str]:
        try:
            try:
                records: List[Dict[str, object]] = json.loads(records_json)
                if not isinstance(records, list):
                    raise ValueError("records_json must be a JSON array")
            except json.JSONDecodeError as exc:
                return False, json.dumps({"error": f"Invalid JSON for records_json: {exc}"})

            resp = self._run_async(
                self.client.create_records(
                    base_id=base_id,
                    table_id_or_name=table_id_or_name,
                    records=records,
                    typecast=typecast
                )
            )
            # resp is AirtableResponse
            return self._handle_response(
                getattr(resp, "success", False),
                getattr(resp, "data", None),
                getattr(resp, "error", None),
                "Records created successfully"
            )
        except Exception as e:
            logger.error(f"Error creating records: {error_text(e)}")
            return False, json.dumps({"error": str(e)})

    @tool(
        path="/tools/airtable/get_record",
        short_description="Retrieve a single Airtable record by ID",
        description="Retrieve a single record by record ID from an Airtable table.",
        parameters=[
            ToolParameter(
                name="base_id",
                type=ParameterType.STRING,
                description="Base ID (starts with 'app')"
            ),
            ToolParameter(
                name="table_id_or_name",
                type=ParameterType.STRING,
                description="Table ID (starts with 'tbl') or table name"
            ),
            ToolParameter(
                name="record_id",
                type=ParameterType.STRING,
                description="Record ID (starts with 'rec')"
            )
        ],
        tags=[Tag(key="category", value="database"), Tag(key="type", value="read"), Tag(key="effect", value="read")],
    )
    async def get_record(
        self,
        base_id: str,
        table_id_or_name: str,
        record_id: str
    ) -> Tuple[bool, str]:
        try:
            resp = self._run_async(
                self.client.get_record(
                    base_id=base_id,
                    table_id_or_name=table_id_or_name,
                    record_id=record_id
                )
            )
            return self._handle_response(
                getattr(resp, "success", False),
                getattr(resp, "data", None),
                getattr(resp, "error", None),
                "Record fetched successfully"
            )
        except Exception as e:
            logger.error(f"Error getting record: {error_text(e)}")
            return False, json.dumps({"error": str(e)})

    @tool(
        path="/tools/airtable/list_records",
        short_description="List records in an Airtable table",
        description="List records with optional view or formula filtering and pagination.",
        parameters=[
            ToolParameter(
                name="base_id",
                type=ParameterType.STRING,
                description="Base ID (starts with 'app')"
            ),
            ToolParameter(
                name="table_id_or_name",
                type=ParameterType.STRING,
                description="Table ID (starts with 'tbl') or table name"
            ),
            ToolParameter(
                name="view",
                type=ParameterType.STRING,
                description="View name or ID to use",
                required=False
            ),
            ToolParameter(
                name="filter_by_formula",
                type=ParameterType.STRING,
                description="Airtable formula for filtering",
                required=False
            ),
            ToolParameter(
                name="page_size",
                type=ParameterType.INTEGER,
                description="Number of records to fetch (max 100)",
                required=False
            )
        ],
        tags=[Tag(key="category", value="database"), Tag(key="type", value="read"), Tag(key="effect", value="read")],
    )
    async def list_records(
        self,
        base_id: str,
        table_id_or_name: str,
        view: Optional[str] = None,
        filter_by_formula: Optional[str] = None,
        page_size: Optional[int] = None
    ) -> Tuple[bool, str]:
        try:
            resp = self._run_async(
                self.client.list_records(
                    base_id=base_id,
                    table_id_or_name=table_id_or_name,
                    view=view,
                    filter_by_formula=filter_by_formula,
                    page_size=page_size
                )
            )
            return self._handle_response(
                getattr(resp, "success", False),
                getattr(resp, "data", None),
                getattr(resp, "error", None),
                "Records fetched successfully"
            )
        except Exception as e:
            logger.error(f"Error listing records: {error_text(e)}")
            return False, json.dumps({"error": str(e)})

    @tool(
        path="/tools/airtable/update_records",
        short_description="Update Airtable records by ID",
        description="Update one or more records by ID in an Airtable table.",
        parameters=[
            ToolParameter(
                name="base_id",
                type=ParameterType.STRING,
                description="Base ID (starts with 'app')"
            ),
            ToolParameter(
                name="table_id_or_name",
                type=ParameterType.STRING,
                description="Table ID (starts with 'tbl') or table name"
            ),
            ToolParameter(
                name="records_json",
                type=ParameterType.STRING,
                description="JSON array of records with id and fields"
            ),
            ToolParameter(
                name="typecast",
                type=ParameterType.BOOLEAN,
                description="Enable Airtable typecasting",
                required=False
            ),
            ToolParameter(
                name="destructive_update",
                type=ParameterType.BOOLEAN,
                description="Clear unspecified cell values",
                required=False
            )
        ],
        tags=[Tag(key="category", value="database"), Tag(key="type", value="update"), Tag(key="effect", value="write")],
    )
    async def update_records(
        self,
        base_id: str,
        table_id_or_name: str,
        records_json: str,
        typecast: Optional[bool] = None,
        destructive_update: Optional[bool] = None
    ) -> Tuple[bool, str]:
        try:
            try:
                records: List[Dict[str, object]] = json.loads(records_json)
                if not isinstance(records, list):
                    raise ValueError("records_json must be a JSON array")
            except json.JSONDecodeError as exc:
                return False, json.dumps({"error": f"Invalid JSON for records_json: {exc}"})

            resp = self._run_async(
                self.client.update_records(
                    base_id=base_id,
                    table_id_or_name=table_id_or_name,
                    records=records,
                    typecast=typecast,
                    destructive_update=destructive_update
                )
            )
            return self._handle_response(
                getattr(resp, "success", False),
                getattr(resp, "data", None),
                getattr(resp, "error", None),
                "Records updated successfully"
            )
        except Exception as e:
            logger.error(f"Error updating records: {error_text(e)}")
            return False, json.dumps({"error": str(e)})

    @tool(
        path="/tools/airtable/delete_records",
        short_description="Delete Airtable records by ID",
        description="Delete one or more records by ID from an Airtable table.",
        parameters=[
            ToolParameter(
                name="base_id",
                type=ParameterType.STRING,
                description="Base ID (starts with 'app')"
            ),
            ToolParameter(
                name="table_id_or_name",
                type=ParameterType.STRING,
                description="Table ID (starts with 'tbl') or table name"
            ),
            ToolParameter(
                name="record_ids",
                type=ParameterType.STRING,
                description="Comma-separated record IDs (e.g. rec1,rec2)"
            )
        ],
        tags=[Tag(key="category", value="database"), Tag(key="type", value="delete"), Tag(key="effect", value="write")],
    )
    async def delete_records(
        self,
        base_id: str,
        table_id_or_name: str,
        record_ids: str
    ) -> Tuple[bool, str]:
        try:
            records = [rid.strip() for rid in record_ids.split(",") if rid.strip()]
            if not records:
                return False, json.dumps({"error": "No record IDs provided"})

            resp = self._run_async(
                self.client.delete_records(
                    base_id=base_id,
                    table_id_or_name=table_id_or_name,
                    records=records
                )
            )
            return self._handle_response(
                getattr(resp, "success", False),
                getattr(resp, "data", None),
                getattr(resp, "error", None),
                "Records deleted successfully"
            )
        except Exception as e:
            logger.error(f"Error deleting records: {error_text(e)}")
            return False, json.dumps({"error": str(e)})

    @tool(
        path="/tools/airtable/search_records",
        short_description="Search Airtable records by formula",
        description="Search records in an Airtable table using an Airtable formula filter.",
        parameters=[
            ToolParameter(
                name="base_id",
                type=ParameterType.STRING,
                description="Base ID (starts with 'app')"
            ),
            ToolParameter(
                name="table_id_or_name",
                type=ParameterType.STRING,
                description="Table ID (starts with 'tbl') or table name"
            ),
            ToolParameter(
                name="filter_by_formula",
                type=ParameterType.STRING,
                description="Airtable formula to filter records"
            ),
            ToolParameter(
                name="page_size",
                type=ParameterType.INTEGER,
                description="Number of records to fetch (max 100)",
                required=False
            )
        ],
        tags=[Tag(key="category", value="database"), Tag(key="type", value="read"), Tag(key="effect", value="read")],
    )
    async def search_records(
        self,
        base_id: str,
        table_id_or_name: str,
        filter_by_formula: str,
        page_size: Optional[int] = None
    ) -> Tuple[bool, str]:
        try:
            resp = self._run_async(
                self.client.list_records(
                    base_id=base_id,
                    table_id_or_name=table_id_or_name,
                    filter_by_formula=filter_by_formula,
                    page_size=page_size
                )
            )
            return self._handle_response(
                getattr(resp, "success", False),
                getattr(resp, "data", None),
                getattr(resp, "error", None),
                "Search completed successfully"
            )
        except Exception as e:
            logger.error(f"Error searching records: {error_text(e)}")
            return False, json.dumps({"error": str(e)})
