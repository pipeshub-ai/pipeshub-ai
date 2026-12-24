import asyncio
import json
import logging
import threading
from typing import Coroutine, List, Optional, Tuple

from app.agent_loop_lib.tools.base import ParameterType, Tag, ToolParameter
from app.agent_loop_lib.tools.decorators import tool
from app.connectors.core.registry.auth_builder import (
    AuthBuilder,
    AuthType,
)
from app.connectors.core.registry.connector_builder import CommonFields
from app.connectors.core.registry.tool_builder import (
    ToolDefinition,
    ToolProvider,
    ToolsetBuilder,
    ToolsetCategory,
)
from app.sources.client.posthog.posthog import PostHogClient
from app.sources.external.posthog.posthog import PostHogDataSource
from app.utils.error_class import error_text

logger = logging.getLogger(__name__)

# Define tools
tools: List[ToolDefinition] = [
    ToolDefinition(
        name="capture_event",
        description="Capture an event",
        parameters=[
            {"name": "event_name", "type": "string", "description": "Event name", "required": True},
            {"name": "properties", "type": "object", "description": "Event properties", "required": False}
        ],
        tags=["events", "capture"]
    ),
    ToolDefinition(
        name="get_event",
        description="Get event details",
        parameters=[
            {"name": "event_id", "type": "string", "description": "Event ID", "required": True}
        ],
        tags=["events", "read"]
    ),
    ToolDefinition(
        name="get_person",
        description="Get person details",
        parameters=[
            {"name": "person_id", "type": "string", "description": "Person ID", "required": True}
        ],
        tags=["persons", "read"]
    ),
    ToolDefinition(
        name="update_person",
        description="Update person properties",
        parameters=[
            {"name": "person_id", "type": "string", "description": "Person ID", "required": True},
            {"name": "properties", "type": "object", "description": "Person properties", "required": True}
        ],
        tags=["persons", "update"]
    ),
    ToolDefinition(
        name="delete_person",
        description="Delete a person",
        parameters=[
            {"name": "person_id", "type": "string", "description": "Person ID", "required": True}
        ],
        tags=["persons", "delete"]
    ),
    ToolDefinition(
        name="search_events",
        description="Search for events",
        parameters=[
            {"name": "query", "type": "string", "description": "Search query", "required": True}
        ],
        tags=["events", "search"]
    ),
]


# Register PostHog toolset
@ToolsetBuilder("PostHog", provider=ToolProvider.CONNECTOR)\
    .in_group("Analytics")\
    .with_description("PostHog integration for product analytics and event tracking")\
    .with_category(ToolsetCategory.APP)\
    .with_auth([
        AuthBuilder.type(AuthType.API_TOKEN).fields([
            CommonFields.api_token("PostHog API Key", "phc_your-api-key"),
            CommonFields.api_token("PostHog Project API Key", "phx_your-project-key", field_name="projectApiKey")
        ])
    ])\
    .with_tools(tools)\
    .configure(lambda builder: builder.with_icon("/assets/icons/connectors/posthog.svg"))\
    .build_decorator()
class PostHog:
    """PostHog tools exposed to agents using PostHogDataSource.

    This provides CRUD operations for PostHog events and persons, plus search functionality,
    following the same pattern as Confluence and Google Meet tools.
    """

    def __init__(self, client: PostHogClient) -> None:
        """Initialize the PostHog tool with a data source wrapper.

        Args:
            client: An initialized `PostHogClient` instance
        """
        self.client = PostHogDataSource(client)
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

    def _run_async(self, coro: Coroutine[None, None, object]) -> object:
        """Run a coroutine safely from sync context via a dedicated loop."""
        future = asyncio.run_coroutine_threadsafe(coro, self._bg_loop)
        return future.result()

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
            logger.warning(f"PostHog shutdown encountered an issue: {error_text(exc)}")

    def _handle_response(
        self,
        response,
        success_message: str
    ) -> Tuple[bool, str]:
        """Handle PostHog response and return standardized format."""
        try:
            if hasattr(response, 'success') and response.success:
                return True, json.dumps({
                    "message": success_message,
                    "data": response.data or {}
                })
            else:
                error_msg = getattr(response, 'error', 'Unknown error')
                return False, json.dumps({"error": error_msg})
        except Exception as e:
            logger.error(f"Error handling response: {error_text(e)}")
            return False, json.dumps({"error": str(e)})

    @tool(
        path="/tools/posthog/capture_event",
        short_description="Capture a new event in PostHog",
        description="Capture a new event in PostHog with event name, distinct ID, and optional properties/timestamp.",
        parameters=[
            ToolParameter(
                name="event",
                type=ParameterType.STRING,
                description="Event name"
            ),
            ToolParameter(
                name="distinct_id",
                type=ParameterType.STRING,
                description="Distinct ID of the user"
            ),
            ToolParameter(
                name="properties",
                type=ParameterType.STRING,
                description="JSON object with event properties",
                required=False
            ),
            ToolParameter(
                name="timestamp",
                type=ParameterType.STRING,
                description="Event timestamp (ISO format)",
                required=False
            )
        ],
        tags=[Tag(key="category", value="analytics"), Tag(key="type", value="create"), Tag(key="effect", value="write")],
    )
    def capture_event(
        self,
        event: str,
        distinct_id: str,
        properties: Optional[str] = None,
        timestamp: Optional[str] = None
    ) -> Tuple[bool, str]:
        """Capture a new event in PostHog."""
        try:
            # Parse properties if provided
            properties_dict = None
            if properties:
                try:
                    properties_dict = json.loads(properties)
                    if not isinstance(properties_dict, dict):
                        raise ValueError("properties must be a JSON object")
                except json.JSONDecodeError as exc:
                    return False, json.dumps({"error": f"Invalid JSON for properties: {exc}"})

            response = self._run_async(
                self.client.capture_event(
                    event=event,
                    distinct_id=distinct_id,
                    properties=properties_dict,
                    timestamp=timestamp
                )
            )
            return self._handle_response(response, "Event captured successfully")
        except Exception as e:
            logger.error(f"Error capturing event: {error_text(e)}")
            return False, json.dumps({"error": str(e)})

    @tool(
        path="/tools/posthog/get_event",
        short_description="Get a single event by ID from PostHog",
        description="Get a single event by its ID from PostHog.",
        parameters=[
            ToolParameter(
                name="event_id",
                type=ParameterType.STRING,
                description="Event ID"
            )
        ],
        tags=[Tag(key="category", value="analytics"), Tag(key="type", value="read"), Tag(key="effect", value="read")],
    )
    async def get_event(self, event_id: str) -> Tuple[bool, str]:
        """Get a single event by ID from PostHog."""
        try:
            response = self._run_async(
                self.client.event(id=event_id)
            )
            return self._handle_response(response, "Event retrieved successfully")
        except Exception as e:
            logger.error(f"Error getting event: {error_text(e)}")
            return False, json.dumps({"error": str(e)})

    @tool(
        path="/tools/posthog/get_person",
        short_description="Get a person by ID from PostHog",
        description="Get a person by their ID from PostHog.",
        parameters=[
            ToolParameter(
                name="person_id",
                type=ParameterType.STRING,
                description="Person ID"
            )
        ],
        tags=[Tag(key="category", value="analytics"), Tag(key="type", value="read"), Tag(key="effect", value="read"), Tag(key="people", value="resolve")],
    )
    async def get_person(self, person_id: str) -> Tuple[bool, str]:
        """Get a person by ID from PostHog."""
        try:
            response = self._run_async(
                self.client.person(id=person_id)
            )
            return self._handle_response(response, "Person retrieved successfully")
        except Exception as e:
            logger.error(f"Error getting person: {error_text(e)}")
            return False, json.dumps({"error": str(e)})

    @tool(
        path="/tools/posthog/update_person",
        short_description="Update person properties in PostHog",
        description="Update person properties in PostHog by person ID.",
        parameters=[
            ToolParameter(
                name="person_id",
                type=ParameterType.STRING,
                description="Person ID"
            ),
            ToolParameter(
                name="properties",
                type=ParameterType.STRING,
                description="JSON object with person properties to update"
            )
        ],
        tags=[Tag(key="category", value="analytics"), Tag(key="type", value="update"), Tag(key="effect", value="write")],
    )
    def update_person(
        self,
        person_id: str,
        properties: str
    ) -> Tuple[bool, str]:
        """Update person properties in PostHog."""
        try:
            # Parse properties
            try:
                properties_dict = json.loads(properties)
                if not isinstance(properties_dict, dict):
                    raise ValueError("properties must be a JSON object")
            except json.JSONDecodeError as exc:
                return False, json.dumps({"error": f"Invalid JSON for properties: {exc}"})

            response = self._run_async(
                self.client.person_update(
                    id=person_id,
                    properties=properties_dict
                )
            )
            return self._handle_response(response, "Person updated successfully")
        except Exception as e:
            logger.error(f"Error updating person: {error_text(e)}")
            return False, json.dumps({"error": str(e)})

    @tool(
        path="/tools/posthog/delete_person",
        short_description="Delete a person from PostHog",
        description="Delete a person from PostHog by their ID.",
        parameters=[
            ToolParameter(
                name="person_id",
                type=ParameterType.STRING,
                description="Person ID to delete"
            )
        ],
        tags=[Tag(key="category", value="analytics"), Tag(key="type", value="delete"), Tag(key="effect", value="write")],
    )
    async def delete_person(self, person_id: str) -> Tuple[bool, str]:
        """Delete a person from PostHog."""
        try:
            response = self._run_async(
                self.client.person_delete(id=person_id)
            )
            return self._handle_response(response, "Person deleted successfully")
        except Exception as e:
            logger.error(f"Error deleting person: {error_text(e)}")
            return False, json.dumps({"error": str(e)})

    @tool(
        path="/tools/posthog/search_events",
        short_description="Search for events in PostHog with filtering",
        description="Search for events in PostHog with optional filtering by distinct ID, event name, properties, and pagination.",
        parameters=[
            ToolParameter(
                name="after",
                type=ParameterType.STRING,
                description="Cursor for pagination (after)",
                required=False
            ),
            ToolParameter(
                name="before",
                type=ParameterType.STRING,
                description="Cursor for pagination (before)",
                required=False
            ),
            ToolParameter(
                name="distinct_id",
                type=ParameterType.STRING,
                description="Filter by distinct ID",
                required=False
            ),
            ToolParameter(
                name="event",
                type=ParameterType.STRING,
                description="Filter by event name",
                required=False
            ),
            ToolParameter(
                name="properties",
                type=ParameterType.STRING,
                description="JSON object with properties to filter by",
                required=False
            ),
            ToolParameter(
                name="limit",
                type=ParameterType.INTEGER,
                description="Maximum number of events to return",
                required=False
            )
        ],
        tags=[Tag(key="category", value="analytics"), Tag(key="type", value="search"), Tag(key="effect", value="read")],
    )
    def search_events(
        self,
        after: Optional[str] = None,
        before: Optional[str] = None,
        distinct_id: Optional[str] = None,
        event: Optional[str] = None,
        properties: Optional[str] = None,
        limit: Optional[int] = None
    ) -> Tuple[bool, str]:
        """Search for events in PostHog with filtering."""
        try:
            # Parse properties if provided
            properties_dict = None
            if properties:
                try:
                    properties_dict = json.loads(properties)
                    if not isinstance(properties_dict, dict):
                        raise ValueError("properties must be a JSON object")
                except json.JSONDecodeError as exc:
                    return False, json.dumps({"error": f"Invalid JSON for properties: {exc}"})

            response = self._run_async(
                self.client.events(
                    after=after,
                    before=before,
                    distinct_id=distinct_id,
                    event=event,
                    properties=properties_dict,
                    limit=limit
                )
            )
            return self._handle_response(response, "Events search completed successfully")
        except Exception as e:
            logger.error(f"Error searching events: {error_text(e)}")
            return False, json.dumps({"error": str(e)})
