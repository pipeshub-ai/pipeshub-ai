import asyncio
import contextlib
import contextvars
import copy
import sys
import threading
from collections.abc import Awaitable, Callable
from concurrent.futures import Executor
from typing import TYPE_CHECKING, BinaryIO, Dict, List, Optional, TypeVar, Union
from urllib.parse import urlparse

from box_sdk_gen import BoxClient  # type: ignore
from box_sdk_gen.box.errors import BoxAPIError  # type: ignore
from box_sdk_gen.managers.files import (  # type: ignore
    CopyFileParent,
    GetFileThumbnailByIdExtension,
    UpdateFileByIdParent,
    UpdateFileByIdSharedLink,
    UpdateFileByIdSharedLinkAccessField,
)
from box_sdk_gen.managers.folders import (  # type: ignore
    CreateFolderParent,
    UpdateFolderByIdParent,
    UpdateFolderByIdSharedLink,
    UpdateFolderByIdSharedLinkAccessField,
)
from box_sdk_gen.managers.search import SearchForContentScope, SearchForContentType  # type: ignore
from box_sdk_gen.managers.uploads import (  # type: ignore
    PreflightFileUploadCheckParent,
    UploadFileAttributes,
)
from box_sdk_gen.managers.users import GetUsersUserType  # type: ignore

from app.sources.client.box.box import (
    CALLER_REFUSALS,
    BoxResponse,
    IdentityUnusable,
    SignInRefused,
    SingleFlightCCGAuth,
    seconds,
)
from app.sources.client.box.box import BoxClient as CustomBoxClient

if TYPE_CHECKING:
    from app.connectors.sources.box.governor import RateGovernor

T = TypeVar("T")

# Tries for a throttled (429) call that a person waits for, Box's SDK default; Box advises no more than 5. Every other
# retry rule is the governor's (app/connectors/sources/box/governor.py).
MAX_ATTEMPTS = 5
# The folder every Box account has, its All Files.
ALL_FILES_ID = "0"
# The reads whose refusal is judged (``_judge_refusal``).
_COLLABORATOR_READS = frozenset({"collaborations_get_file_collaborations", "collaborations_get_folder_collaborations"})
_CONTENT_READS = _COLLABORATOR_READS | {"files_get_file_by_id", "folders_get_folder_by_id", "folders_get_folder_items"}
# How long an account's All Files, once read after a refusal, answers for its later refused collaborator lists. A share
# that hides its collaborators refuses the list of every item in it, and each would cost a second call. Such a refusal
# drops nothing that is stored; an item or a folder's listing is asked about each time.
ALL_FILES_ANSWERS_FOR = 60.0


def _without_credentials(error: Exception) -> Exception:
    """Blank the bearer token a Box SDK error carries: printing the error prints the request headers."""
    headers = getattr(getattr(error, "request_info", None), "headers", None)
    if isinstance(headers, dict):
        for name in headers:
            if name.lower() == "authorization":
                headers[name] = "[REDACTED]"
    return error


def _error_text(error: Exception) -> str:
    """Box's status and message, without the request dump the SDK error prints."""
    message = getattr(_without_credentials(error), "message", None)
    return message if isinstance(message, str) and message else str(error)


def _status_of(error: Exception) -> Optional[int]:
    if isinstance(error, (IdentityUnusable, SignInRefused)):
        return error.status
    status = getattr(getattr(error, "response_info", None), "status_code", None)
    return status if isinstance(status, int) else None


def _code_of(error: Exception) -> Optional[str]:
    code = getattr(getattr(error, "response_info", None), "code", None)
    return code if isinstance(code, str) and code else None


def _retry_after_of(error: Exception) -> Optional[float]:
    headers = getattr(getattr(error, "response_info", None), "headers", None) or {}
    return seconds(next((v for k, v in headers.items() if str(k).lower() == "retry-after"), None))


def _as_user_of(error: Exception) -> Optional[str]:
    """The As-User the failed request carried, as the SDK recorded the request it sent."""
    headers = getattr(getattr(error, "request_info", None), "headers", None)
    if not isinstance(headers, dict):
        return None
    return next((str(v) for k, v in headers.items() if str(k).lower() == "as-user"), None)


class OwnIdRefused(Exception):
    """Box answered 403 to As-User with what is, or may be, the app's own id.

    Box refuses As-User with the caller's own id, so the refusal is about the header, not the item, and settles
    nothing. It happens when the id kept from an earlier run is out of date, or Box could not say what the id is.
    """

    def __init__(self) -> None:
        super().__init__("Box refused As-User with what may be the app's own id; nothing is settled about the item")


class _RefusalNotJudged(Exception):
    """Box refused a read, and the read that would have said whom the refusal is about failed too (``answer``)."""

    def __init__(self, answer: BoxResponse) -> None:
        super().__init__("Box refused a read, and could not say whether it refuses the account all of its files")
        self.answer = answer


def _of_all_files(error: BoxAPIError) -> bool:
    """Whether the failed request was for the account's All Files, or for what is in it."""
    path = urlparse(str(getattr(getattr(error, "request_info", None), "url", "") or "")).path
    return path.endswith((f"/folders/{ALL_FILES_ID}", f"/folders/{ALL_FILES_ID}/items"))


def _failure(error: Exception) -> BoxResponse:
    """A failed call, with Box's status and Retry-After kept for callers to decide on. A call the governor did not
    send (the bulk cap, an open breaker, a preview that would wait too long) carries the governor's code instead."""
    if isinstance(error, _RefusalNotJudged):
        return error.answer
    refusal_code = getattr(error, "governor_refusal", None)
    if isinstance(refusal_code, str):
        return BoxResponse(
            success=False,
            error=str(error),
            status=getattr(error, "status", None),
            retry_after=getattr(error, "retry_after", None),
            code=refusal_code,
        )
    return BoxResponse(
        success=False,
        error=_error_text(error),
        status=_status_of(error),
        retry_after=_retry_after_of(error),
        identity_unusable=isinstance(error, IdentityUnusable),
        code=_code_of(error),
        about_caller=getattr(error, "about_caller", False) is True,
    )


class _ServiceAccount:
    """The app's own Box user id, shared by every view of one data source.

    It starts as the id an earlier run kept, if one did. Box is asked when there is none, and at most once more a run
    when Box refuses As-User for someone the kept id said was not the app, which is how Box answers its own id.
    """

    def __init__(self, kept: Optional[str]) -> None:
        self.id = kept
        # Box itself gave the id in this run; one from an earlier run may be out of date.
        self.from_box = False
        # Box was asked again in this run after such a refusal, whatever it answered.
        self.checked = False
        self._lock = threading.Lock()

    def new_run(self) -> None:
        """Keep the id; let this run check it once more. A connector, and so this data source, outlives its runs."""
        # Not under the lock, which a check holds across its call to Box: one in flight then sets these again, which
        # is as fresh as asking.
        self.from_box = self.checked = False

    def find(self, client: BoxClient, *, check: bool = False) -> bool:
        """Blocking: callers that ask at the same time wait for one answer from Box. True when the id changed."""
        with self._lock:
            if self.from_box or (self.checked if check else self.id is not None):
                return False
            self.checked = self.checked or check
            user_id = getattr(client.users.get_user_me(), "id", None)
            if not user_id:
                return False
            changed, self.id, self.from_box = str(user_id) != self.id, str(user_id), True
            return changed


class BoxDataSource:
    """
    Complete Box API client wrapper using official Box SDK Gen
    Auto-generated wrapper for Box SDK Gen methods.
    This class provides unified access to all Box SDK manager methods while
    maintaining the official SDK structure and behavior.
    COMPLETE BOX API COVERAGE:
    Core APIs: Files, Folders, Users, Groups
    Collaboration: Sharing, permissions, collaborations
    Content: Comments, tasks, webhooks, web links
    Enterprise: Retention policies, legal holds, classifications
    Advanced: Shield information barriers, sign requests, workflows
    Metadata: Templates, cascade policies, custom fields
    Events: Enterprise events, user events
    Integration: Mappings, terms of service
    Search & Discovery: Advanced content search with filters
    Uploads: File uploads, chunked uploads, versions
    Coverage:
    - Total SDK methods: 133
    - Auto-discovered from official Box Python SDK Gen
    - All Box API managers and endpoints included
    - Enterprise and business features supported
    - Complete file lifecycle management
    - Advanced collaboration and sharing
    - Comprehensive metadata and classification
    - Enterprise governance and compliance
    - Real-time events and webhooks
    - Sign requests and workflow automation
    """

    def __init__(
        self,
        boxClient: CustomBoxClient,
        executor: Executor,
        *,
        service_account_id: Optional[str] = None,
        keep_service_account_id: Optional[Callable[[str], Awaitable[None]]] = None,
        governor: Optional["RateGovernor"] = None,
        judge_refusals: bool = False,
    ) -> None:
        """
        Initialize the Box SDK wrapper.
        Args:
            boxClient (BoxClient): Box client instance
            executor: The thread pool every Box call runs on. The SDK blocks a thread per call, so a Box client
                gets a pool of its own instead of the event loop's default one, which other work shares.
            service_account_id: The app's own Box user id, as an earlier run learned it; None to ask Box when needed.
            keep_service_account_id: Called with the id each time Box gives a different one, so the caller can keep
                it for its next run instead of asking Box again.
            governor: Admits every Box call, once per attempt, and owns every retry of a 429 or a 5xx. Without one,
                each data source gets its own, with Box's default rates and no budget, for calls a person waits on.
            judge_refusals: Tell a refused read of content that is about the caller from one about the item
                (``BoxResponse.about_caller``), at the cost of one more call for a refusal whose code does not say.
        """
        if governor is None:
            # Imported here: the governor's package imports the connector, which imports this module.
            from app.connectors.sources.box.governor import CallClass, RateGovernor

            governor = RateGovernor(default_class=CallClass.INTERACTIVE)
        self._governor = governor
        self._box_client = boxClient
        self._executor = executor
        self._service_account = _ServiceAccount(service_account_id)
        self._keep_service_account_id = keep_service_account_id
        self._as_user: Optional[str] = None
        # The SDK client of this view, once built, and the app's own id it was chosen by; the base data source asks
        # its holder each time.
        self._client: Optional[BoxClient] = None
        self._chosen_by: Optional[str] = None
        self._judge_refusals = judge_refusals
        # When each account's All Files last answered after a refusal, by the governor's clock; every view shares it.
        self._all_files_answered: dict[Optional[str], float] = {}

    def for_user(self, user_id: Optional[str]) -> "BoxDataSource":
        """A view whose calls act as the Box user ``user_id`` (As-User), or as the app's service account for None.

        The view shares this data source's client, token, connections and thread pool, and changes nothing here:
        callers that act as different users at the same time each keep their own identity.
        """
        if user_id is not None and (not isinstance(user_id, str) or not user_id.strip()):
            raise ValueError("for_user takes a Box user id, or None for the service account")
        view = copy.copy(self)
        view._as_user = user_id
        view._client = None
        return view

    @property
    def as_user(self) -> Optional[str]:
        """The Box user this view acts as; None for the app's service account."""
        return self._as_user

    def start_run(self) -> None:
        """A sync run starts: the app's own id may be checked with Box once in it again, for this data source and its
        views. Without this, a check that failed in one run would leave every later refusal unsettled, and one that
        succeeded would hide a new service account until the connector is built again."""
        self._service_account.new_run()

    async def service_account_id(self) -> Optional[str]:
        """The Box id of the user the app signs in as, or None while Box cannot say."""
        return await self._find_service_account(MAX_ATTEMPTS)

    async def _find_service_account(self, attempts: int, *, check: bool = False) -> Optional[str]:
        """The id known, else Box's answer; ``check`` asks Box even when one is known, once a run (start_run)."""
        found = self._service_account
        # A check goes to the lock even after one was asked: one still waiting on Box is then waited for.
        if not found.from_box and (found.id is None or check):
            base = await self._base_client()
            try:
                changed = await self._run(lambda: found.find(base, check=check), attempts=attempts)
            except Exception:
                return found.id
            if changed and found.id and self._keep_service_account_id is not None:
                # An id not kept only costs the next run one question to Box; it never fails this call.
                with contextlib.suppress(Exception):
                    await self._keep_service_account_id(found.id)
        return found.id

    async def _refused_its_own_id(self, error: Exception) -> bool:
        """Whether a 403 to a call sent with As-User may be Box refusing the app's own id.

        An id from an earlier run can be out of date, so Box is asked at most once a run, and only until it has given
        the id itself in this run. If Box cannot say, the refusal may still be of its own id.
        """
        sent = _as_user_of(error)
        if sent is None:
            return False
        own_id = await self._find_service_account(attempts=1, check=True)
        return own_id == sent or not self._service_account.from_box

    def close(self) -> None:
        """Close the HTTP connections of this data source's client, which every view of it shares."""
        close = getattr(self._box_client.get_client(), "close", None)
        if callable(close):
            close()

    async def _base_client(self) -> BoxClient:
        strategy = self._box_client.get_client()
        try:
            client = strategy.get_box_client()
        except RuntimeError:
            client = await strategy.create_client()
        auth = getattr(client, "auth", None)
        if isinstance(auth, SingleFlightCCGAuth) and auth.on_fetch is None:
            auth.on_fetch = self._governor.count_token_request
        return client

    async def _get_client(self) -> BoxClient:
        """The SDK client for this view's identity, chosen again once the app's own id is not the one it was by."""
        if self._client is not None and self._chosen_by == self._service_account.id:
            return self._client
        base = await self._base_client()
        if self._as_user is None:
            return base
        # Box answers 403 to As-User with the caller's own id. One try only: while the id is unknown the
        # view sends As-User, which can only be refused, never read as someone else.
        own_id = await self._find_service_account(attempts=1)
        self._client = base if self._as_user == own_id else base.with_as_user_header(self._as_user)
        self._chosen_by = own_id
        return self._client

    @property
    def governor(self) -> "RateGovernor":
        return self._governor

    def _identity(self) -> Optional[str]:
        """The bucket this view's calls take: As-User, or the service account's (None), which its own id is too."""
        if self._as_user is not None and self._as_user == self._service_account.id:
            return None
        return self._as_user

    async def _run(self, call: Callable[[], T], attempts: Optional[int] = None) -> T:
        """Run a blocking SDK call on this data source's thread pool, in a copy of the caller's context, through the
        governor: each attempt is admitted there, and a 429 or 5xx goes back to it at once, so no call is retried twice
        over. ``attempts`` bounds the tries (1: none again). A 403 to As-User with what may be the app's own id is
        raised as OwnIdRefused, which settles nothing; it is checked outside the governor, which it calls again. So is
        whom a refused read of content is about (``_judge_refusal``).
        """
        loop = asyncio.get_running_loop()
        # The data source method that called: the route its calls are counted under.
        route = sys._getframe(1).f_code.co_name

        async def attempt() -> T:
            return await loop.run_in_executor(self._executor, contextvars.copy_context().run, call)

        try:
            return await self._governor.run(self._identity(), None, attempt, route=route, attempts=attempts)
        except BoxAPIError as error:
            if _status_of(error) == 403 and await self._refused_its_own_id(error):
                raise OwnIdRefused() from _without_credentials(error)
            if self._judge_refusals and route in _CONTENT_READS:
                await self._judge_refusal(error, route)
            raise

    async def _judge_refusal(self, error: BoxAPIError, route: str) -> None:
        """Mark a refused read as about the caller (``BoxResponse.about_caller``) when it is: Box's code says so, or, since
        Box answers a token without the right scope with the code of an item someone lost, Box refuses this account its
        own All Files too. That is asked after the refusal, so one that began part way through a run is told as well.
        When that read fails for another reason nobody knows, and its failure is raised in place of the refusal."""
        status = _status_of(error)
        if status not in (400, 403):
            # A 429 carries one of these codes too, and passes.
            return
        if (_code_of(error) or "").lower() in CALLER_REFUSALS or (status == 403 and _of_all_files(error)):
            error.about_caller = True
            return
        if status != 403:
            return
        identity, clock = self._identity(), self._governor.clock
        answered = self._all_files_answered.get(identity)
        if route in _COLLABORATOR_READS and answered is not None and clock.monotonic() - answered < ALL_FILES_ANSWERS_FOR:
            return
        all_files = await self.folders_get_folder_by_id(ALL_FILES_ID, fields="id")
        if all_files.success:
            self._all_files_answered[identity] = clock.monotonic()
        elif all_files.about_caller:
            error.about_caller = True
        else:
            raise _RefusalNotJudged(all_files) from _without_credentials(error)

    async def files_get_file_by_id(self, file_id: str, fields: Optional[str] = None, **kwargs) -> BoxResponse:
        """Get file information by ID

        API Endpoint: files.get_file_by_id
        Namespace: files

        Args:
            file_id (str, required): The ID of the file
            fields (List[str], optional): The fields to answer instead of Box's standard set

        Returns:
            BoxResponse: SDK response
        """
        try:
            client = await self._get_client()
            manager = getattr(client, 'files', None)
            if manager is None:
                return BoxResponse(success=False, error="Manager 'files' not found")
            # Add kwargs to parameters if provided
            if kwargs:
                # Handle additional parameters from kwargs
                pass
            response = await self._run(
                lambda: manager.get_file_by_id(file_id, fields=fields.split(",") if fields else None),
            )
            return BoxResponse(success=True, data=response)
        except Exception as e:
            return _failure(e)

    async def files_delete_file_by_id(self, file_id: str, **kwargs) -> BoxResponse:
        """Delete a file by ID

        API Endpoint: files.delete_file_by_id
        Namespace: files

        Args:
            file_id (str, required): The ID of the file

        Returns:
            BoxResponse: SDK response
        """
        try:
            client = await self._get_client()
            manager = getattr(client, 'files', None)
            if manager is None:
                return BoxResponse(success=False, error="Manager 'files' not found")
            # Add kwargs to parameters if provided
            if kwargs:
                # Handle additional parameters from kwargs
                pass
            response = await self._run(lambda: manager.delete_file_by_id(file_id))
            return BoxResponse(success=True, data=response)
        except Exception as e:
            return _failure(e)

    async def files_update_file_by_id(self, file_id: str, name: Optional[str] = None, parent: Optional[UpdateFileByIdParent] = None, **kwargs) -> BoxResponse:
        """Update file information

        API Endpoint: files.update_file_by_id
        Namespace: files

        Args:
            file_id (str, required): The ID of the file
            name (str, optional): The new name for the file
            parent (UpdateFileByIdParent, optional): The parent folder

        Returns:
            BoxResponse: SDK response
        """
        try:
            client = await self._get_client()
            manager = getattr(client, 'files', None)
            if manager is None:
                return BoxResponse(success=False, error="Manager 'files' not found")
            # Add kwargs to parameters if provided
            if kwargs:
                # Handle additional parameters from kwargs
                pass
            response = await self._run(lambda: manager.update_file_by_id(file_id, name=name, parent=parent))
            return BoxResponse(success=True, data=response)
        except Exception as e:
            return _failure(e)

    async def files_copy_file(self, file_id: str, parent: CopyFileParent, **kwargs) -> BoxResponse:
        """Copy a file to a new location

        API Endpoint: files.copy_file
        Namespace: files

        Args:
            file_id (str, required): The ID of the file
            parent (CopyFileParent, required): The destination parent folder

        Returns:
            BoxResponse: SDK response
        """
        try:
            client = await self._get_client()
            manager = getattr(client, 'files', None)
            if manager is None:
                return BoxResponse(success=False, error="Manager 'files' not found")
            # Add kwargs to parameters if provided
            if kwargs:
                # Handle additional parameters from kwargs
                pass
            response = await self._run(lambda: manager.copy_file(file_id, parent))
            return BoxResponse(success=True, data=response)
        except Exception as e:
            return _failure(e)

    async def files_get_file_thumbnail_by_id(self, file_id: str, extension: Optional[GetFileThumbnailByIdExtension] = None, **kwargs) -> BoxResponse:
        """Get thumbnail for a file

        API Endpoint: files.get_file_thumbnail_by_id
        Namespace: files

        Args:
            file_id (str, required): The ID of the file
            extension (GetFileThumbnailByIdExtension, optional): The file format

        Returns:
            BoxResponse: SDK response
        """
        try:
            client = await self._get_client()
            manager = getattr(client, 'files', None)
            if manager is None:
                return BoxResponse(success=False, error="Manager 'files' not found")
            # Add kwargs to parameters if provided
            if kwargs:
                # Handle additional parameters from kwargs
                pass
            response = await self._run(lambda: manager.get_file_thumbnail_by_id(file_id, extension=extension))
            return BoxResponse(success=True, data=response)
        except Exception as e:
            return _failure(e)

    async def downloads_get_download_file_url(self, file_id: str, version: Optional[str] = None, access_token: Optional[str] = None, **kwargs) -> BoxResponse:
        """Get download URL for a file (creates shared link if needed, expires in ~24 hours)

        Note: Box's get_download_file_url() creates a temporary shared link visible in Box UI
        with an expiration badge (~24 hours). If the file already has a shared link, returns
        that existing link instead. Similar to Dropbox's get_temporary_link but with different
        expiration time (24 hours vs 4 hours).

        API Endpoint: GET /files/:id/content (returns 302 redirect with download URL)
        Namespace: downloads

        Args:
            file_id (str, required): The ID of the file
            version (str, optional): The file version to download
            access_token (str, optional): Optional pre-auth token for sharing the URL

        Returns:
            BoxResponse: SDK response with download URL (string)

        Raises:
            Exception: SDK errors propagate. This feeds the user-facing streaming path,
                which needs BoxAPIError's status to tell an expired token from a deleted
                file; flattening it to a message made every failure look like a 404.
        """
        try:
            client = await self._get_client()
            manager = getattr(client, 'downloads', None)
            if manager is None:
                return BoxResponse(success=False, error="Manager 'downloads' not found")
            # Get download URL (creates shared link if needed, expires ~24 hours)
            response = await self._run(
                lambda: manager.get_download_file_url(
                    file_id=file_id,
                    version=version,
                    access_token=access_token
                )
            )
        except Exception as e:
            _without_credentials(e)
            raise
        return BoxResponse(success=True, data=response)

    async def files_get_file_content(self, file_id: str, **kwargs) -> BoxResponse:
        """Get file content/download file

        API Endpoint: files.get_file_content
        Namespace: files

        Args:
            file_id (str, required): The ID of the file

        Returns:
            BoxResponse: SDK response
        """
        try:
            client = await self._get_client()
            manager = getattr(client, 'files', None)
            if manager is None:
                return BoxResponse(success=False, error="Manager 'files' not found")
            # Add kwargs to parameters if provided
            if kwargs:
                # Handle additional parameters from kwargs
                pass
            response = await self._run(lambda: manager.get_file_content(file_id))
            return BoxResponse(success=True, data=response)
        except Exception as e:
            return _failure(e)

    async def files_get_file_versions(self, file_id: str, **kwargs) -> BoxResponse:
        """Get all versions of a file

        API Endpoint: files.get_file_versions
        Namespace: files

        Args:
            file_id (str, required): The ID of the file

        Returns:
            BoxResponse: SDK response
        """
        try:
            client = await self._get_client()
            manager = getattr(client, 'files', None)
            if manager is None:
                return BoxResponse(success=False, error="Manager 'files' not found")
            # Add kwargs to parameters if provided
            if kwargs:
                # Handle additional parameters from kwargs
                pass
            response = await self._run(lambda: manager.get_file_versions(file_id))
            return BoxResponse(success=True, data=response)
        except Exception as e:
            return _failure(e)

    async def files_promote_file_version(self, file_id: str, file_version_id: str, **kwargs) -> BoxResponse:
        """Promote a file version to current

        API Endpoint: files.promote_file_version
        Namespace: files

        Args:
            file_id (str, required): The ID of the file
            file_version_id (str, required): The ID of the file version

        Returns:
            BoxResponse: SDK response
        """
        try:
            client = await self._get_client()
            manager = getattr(client, 'files', None)
            if manager is None:
                return BoxResponse(success=False, error="Manager 'files' not found")
            # Add kwargs to parameters if provided
            if kwargs:
                # Handle additional parameters from kwargs
                pass
            response = await self._run(lambda: manager.promote_file_version(file_id, file_version_id))
            return BoxResponse(success=True, data=response)
        except Exception as e:
            return _failure(e)

    async def files_restore_file_version(self, file_id: str, file_version_id: str, **kwargs) -> BoxResponse:
        """Restore a previous file version

        API Endpoint: files.restore_file_version
        Namespace: files

        Args:
            file_id (str, required): The ID of the file
            file_version_id (str, required): The ID of the file version

        Returns:
            BoxResponse: SDK response
        """
        try:
            client = await self._get_client()
            manager = getattr(client, 'files', None)
            if manager is None:
                return BoxResponse(success=False, error="Manager 'files' not found")
            # Add kwargs to parameters if provided
            if kwargs:
                # Handle additional parameters from kwargs
                pass
            response = await self._run(lambda: manager.restore_file_version(file_id, file_version_id))
            return BoxResponse(success=True, data=response)
        except Exception as e:
            return _failure(e)

    async def files_delete_file_version(self, file_id: str, file_version_id: str, **kwargs) -> BoxResponse:
        """Delete a file version

        API Endpoint: files.delete_file_version
        Namespace: files

        Args:
            file_id (str, required): The ID of the file
            file_version_id (str, required): The ID of the file version

        Returns:
            BoxResponse: SDK response
        """
        try:
            client = await self._get_client()
            manager = getattr(client, 'files', None)
            if manager is None:
                return BoxResponse(success=False, error="Manager 'files' not found")
            # Add kwargs to parameters if provided
            if kwargs:
                # Handle additional parameters from kwargs
                pass
            response = await self._run(lambda: manager.delete_file_version(file_id, file_version_id))
            return BoxResponse(success=True, data=response)
        except Exception as e:
            return _failure(e)

    async def folders_get_folder_by_id(self, folder_id: str, fields: Optional[str] = None, **kwargs) -> BoxResponse:
        """Get folder information by ID

        API Endpoint: folders.get_folder_by_id
        Namespace: folders

        Args:
            folder_id (str, required): The ID of the folder

        Returns:
            BoxResponse: SDK response
        """
        try:
            client = await self._get_client()
            manager = getattr(client, 'folders', None)
            if manager is None:
                return BoxResponse(success=False, error="Manager 'folders' not found")
            # Add kwargs to parameters if provided
            if kwargs:
                # Handle additional parameters from kwargs
                pass
            response = await self._run(
                lambda: manager.get_folder_by_id(folder_id, fields=fields.split(",") if fields else None),
            )
            return BoxResponse(success=True, data=response)
        except Exception as e:
            return _failure(e)

    async def folders_delete_folder_by_id(self, folder_id: str, **kwargs) -> BoxResponse:
        """Delete a folder by ID

        API Endpoint: folders.delete_folder_by_id
        Namespace: folders

        Args:
            folder_id (str, required): The ID of the folder

        Returns:
            BoxResponse: SDK response
        """
        try:
            client = await self._get_client()
            manager = getattr(client, 'folders', None)
            if manager is None:
                return BoxResponse(success=False, error="Manager 'folders' not found")
            # Add kwargs to parameters if provided
            if kwargs:
                # Handle additional parameters from kwargs
                pass
            response = await self._run(lambda: manager.delete_folder_by_id(folder_id))
            return BoxResponse(success=True, data=response)
        except Exception as e:
            return _failure(e)

    async def folders_update_folder_by_id(self, folder_id: str, name: Optional[str] = None, parent: Optional[UpdateFolderByIdParent] = None, **kwargs) -> BoxResponse:
        """Update folder information

        API Endpoint: folders.update_folder_by_id
        Namespace: folders

        Args:
            folder_id (str, required): The ID of the folder
            name (str, optional): The new name for the folder
            parent (UpdateFolderByIdParent, optional): The parent folder

        Returns:
            BoxResponse: SDK response
        """
        try:
            client = await self._get_client()
            manager = getattr(client, 'folders', None)
            if manager is None:
                return BoxResponse(success=False, error="Manager 'folders' not found")
            # Add kwargs to parameters if provided
            if kwargs:
                # Handle additional parameters from kwargs
                pass
            response = await self._run(lambda: manager.update_folder_by_id(folder_id, name=name, parent=parent))
            return BoxResponse(success=True, data=response)
        except Exception as e:
            return _failure(e)

    async def folders_create_folder(self, name: str, parent: CreateFolderParent, **kwargs) -> BoxResponse:
        """Create a new folder

        API Endpoint: folders.create_folder
        Namespace: folders

        Args:
            name (str, required): The name of the folder
            parent (CreateFolderParent, required): The parent folder

        Returns:
            BoxResponse: SDK response
        """
        try:
            client = await self._get_client()
            manager = getattr(client, 'folders', None)
            if manager is None:
                return BoxResponse(success=False, error="Manager 'folders' not found")
            # Add kwargs to parameters if provided
            if kwargs:
                # Handle additional parameters from kwargs
                pass
            response = await self._run(lambda: manager.create_folder(name, parent))
            return BoxResponse(success=True, data=response)
        except Exception as e:
            return _failure(e)


    async def folders_get_folder_items(
        self,
        folder_id: str,
        limit: Optional[int] = None,
        offset: Optional[int] = None,
        fields: Optional[str] = None,
        *,
        usemarker: Optional[bool] = None,
        marker: Optional[str] = None,
        **kwargs,
    ) -> BoxResponse:
        """Get items in a folder, as this view's user (for_user).

        API Endpoint: folders.get_folder_items
        Namespace: folders

        Args:
            folder_id (str, required): The ID of the folder
            limit (int, optional): The maximum number of items to return
            offset (int, optional): The offset for pagination; Box refuses one above 9,999
            fields (str, optional): Comma-separated list of fields to include
            usemarker (bool, optional): Page with markers instead of offsets
            marker (str, optional): Where the next page starts (the last page's ``next_marker``)

        Returns:
            BoxResponse: SDK response
        """
        try:
            client = await self._get_client()
            manager = getattr(client, 'folders', None)
            if manager is None:
                return BoxResponse(success=False, error="Manager 'folders' not found")
            # Build parameters
            params = {}
            if limit is not None:
                params['limit'] = limit
            if offset is not None:
                params['offset'] = offset
            if fields is not None:
                params['fields'] = fields
            if usemarker is not None:
                params['usemarker'] = usemarker
            if marker is not None:
                params['marker'] = marker

            response = await self._run(
                lambda: manager.get_folder_items(folder_id, **params)
            )
            return BoxResponse(success=True, data=response)
        except Exception as e:
            return _failure(e)

    async def folders_copy_folder(self, folder_id: str, parent: CreateFolderParent, **kwargs) -> BoxResponse:
        """Copy a folder to a new location

        API Endpoint: folders.copy_folder
        Namespace: folders

        Args:
            folder_id (str, required): The ID of the folder
            parent (CreateFolderParent, required): The destination parent folder

        Returns:
            BoxResponse: SDK response
        """
        try:
            client = await self._get_client()
            manager = getattr(client, 'folders', None)
            if manager is None:
                return BoxResponse(success=False, error="Manager 'folders' not found")
            # Add kwargs to parameters if provided
            if kwargs:
                # Handle additional parameters from kwargs
                pass
            response = await self._run(lambda: manager.copy_folder(folder_id, parent))
            return BoxResponse(success=True, data=response)
        except Exception as e:
            return _failure(e)

    async def users_get_user_me(self, **kwargs) -> BoxResponse:
        """Get current user information

        API Endpoint: users.get_user_me
        Namespace: users

        Returns:
            BoxResponse: SDK response
        """
        try:
            client = await self._get_client()
            manager = getattr(client, 'users', None)
            if manager is None:
                return BoxResponse(success=False, error="Manager 'users' not found")
            # Add kwargs to parameters if provided
            if kwargs:
                # Handle additional parameters from kwargs
                pass
            response = await self._run(lambda: manager.get_user_me())
            return BoxResponse(success=True, data=response)
        except Exception as e:
            return _failure(e)

    async def users_get_user_by_id(self, user_id: str, fields: Optional[str] = None, **kwargs) -> BoxResponse:
        """Get user information by ID

        API Endpoint: users.get_user_by_id
        Namespace: users

        Args:
            user_id (str, required): The ID of the user
            fields (str, optional): The fields to answer instead of Box's standard set, comma-separated
            filter_term (str, optional): Only users whose name or login starts with this

        Returns:
            BoxResponse: SDK response
        """
        try:
            client = await self._get_client()
            manager = getattr(client, 'users', None)
            if manager is None:
                return BoxResponse(success=False, error="Manager 'users' not found")
            # Add kwargs to parameters if provided
            if kwargs:
                # Handle additional parameters from kwargs
                pass
            response = await self._run(
                lambda: manager.get_user_by_id(user_id, fields=fields.split(",") if fields else None)
            )
            return BoxResponse(success=True, data=response)
        except Exception as e:
            return _failure(e)

    async def users_create_user(self, name: str, login: str, **kwargs) -> BoxResponse:
        """Create a new user

        API Endpoint: users.create_user
        Namespace: users

        Args:
            name (str, required): The name of the user
            login (str, required): The email login for the user

        Returns:
            BoxResponse: SDK response
        """
        try:
            client = await self._get_client()
            manager = getattr(client, 'users', None)
            if manager is None:
                return BoxResponse(success=False, error="Manager 'users' not found")
            # Add kwargs to parameters if provided
            if kwargs:
                # Handle additional parameters from kwargs
                pass
            response = await self._run(lambda: manager.create_user(name, login))
            return BoxResponse(success=True, data=response)
        except Exception as e:
            return _failure(e)

    async def users_update_user_by_id(self, user_id: str, name: Optional[str] = None, **kwargs) -> BoxResponse:
        """Update user information

        API Endpoint: users.update_user_by_id
        Namespace: users

        Args:
            user_id (str, required): The ID of the user
            name (str, optional): The new name for the user

        Returns:
            BoxResponse: SDK response
        """
        try:
            client = await self._get_client()
            manager = getattr(client, 'users', None)
            if manager is None:
                return BoxResponse(success=False, error="Manager 'users' not found")
            # Add kwargs to parameters if provided
            if kwargs:
                # Handle additional parameters from kwargs
                pass
            response = await self._run(lambda: manager.update_user_by_id(user_id, name=name))
            return BoxResponse(success=True, data=response)
        except Exception as e:
            return _failure(e)

    async def users_delete_user_by_id(self, user_id: str, **kwargs) -> BoxResponse:
        """Delete a user by ID

        API Endpoint: users.delete_user_by_id
        Namespace: users

        Args:
            user_id (str, required): The ID of the user

        Returns:
            BoxResponse: SDK response
        """
        try:
            client = await self._get_client()
            manager = getattr(client, 'users', None)
            if manager is None:
                return BoxResponse(success=False, error="Manager 'users' not found")
            # Add kwargs to parameters if provided
            if kwargs:
                # Handle additional parameters from kwargs
                pass
            response = await self._run(lambda: manager.delete_user_by_id(user_id))
            return BoxResponse(success=True, data=response)
        except Exception as e:
            return _failure(e)

    async def users_get_users(
        self,
        limit: Optional[int] = None,
        offset: Optional[int] = None,
        *,
        usemarker: Optional[bool] = None,
        marker: Optional[str] = None,
        user_type: Optional[str] = None,
        fields: Optional[str] = None,
        filter_term: Optional[str] = None,
        **kwargs,
    ) -> BoxResponse:
        """Get all users in the enterprise

        API Endpoint: users.get_users
        Namespace: users

        Args:
            limit (int, optional): The maximum number of users to return
            offset (int, optional): The offset for pagination; Box refuses one above 10,000
            usemarker (bool, optional): Page with markers instead of offsets
            marker (str, optional): Where the next page starts (the last page's ``next_marker``)
            user_type (str, optional): ``all``, ``managed`` or ``external``
            fields (str, optional): The fields to answer instead of Box's standard set, comma-separated

        Returns:
            BoxResponse: SDK response
        """
        try:
            client = await self._get_client()
            manager = getattr(client, 'users', None)
            if manager is None:
                return BoxResponse(success=False, error="Manager 'users' not found")
            # Add kwargs to parameters if provided
            if kwargs:
                # Handle additional parameters from kwargs
                pass
            response = await self._run(
                lambda: manager.get_users(
                    limit=limit,
                    offset=offset,
                    usemarker=usemarker,
                    marker=marker,
                    user_type=GetUsersUserType(user_type) if user_type else None,
                    fields=fields.split(",") if fields else None,
                    filter_term=filter_term or None,
                )
            )
            return BoxResponse(success=True, data=response)
        except Exception as e:
            return _failure(e)

    async def groups_get_groups(self, limit: int | None = None, offset: int | None = None, **kwargs) -> BoxResponse:
        """Get all groups

        API Endpoint: groups.get_groups
        Namespace: groups

        Args:
            limit (int, optional): The maximum number of groups to return
            offset (int, optional): The offset for pagination

        Returns:
            BoxResponse: SDK response
        """
        try:
            client = await self._get_client()
            manager = getattr(client, 'groups', None)
            if manager is None:
                return BoxResponse(success=False, error="Manager 'groups' not found")
            # Add kwargs to parameters if provided
            if kwargs:
                # Handle additional parameters from kwargs
                pass
            response = await self._run(lambda: manager.get_groups(limit=limit, offset=offset))
            return BoxResponse(success=True, data=response)
        except Exception as e:
            return _failure(e)

    async def groups_get_group_by_id(self, group_id: str, **kwargs) -> BoxResponse:
        """Get group information by ID

        API Endpoint: groups.get_group_by_id
        Namespace: groups

        Args:
            group_id (str, required): The ID of the group

        Returns:
            BoxResponse: SDK response
        """
        try:
            client = await self._get_client()
            manager = getattr(client, 'groups', None)
            if manager is None:
                return BoxResponse(success=False, error="Manager 'groups' not found")
            # Add kwargs to parameters if provided
            if kwargs:
                # Handle additional parameters from kwargs
                pass
            response = await self._run(lambda: manager.get_group_by_id(group_id))
            return BoxResponse(success=True, data=response)
        except Exception as e:
            return _failure(e)

    async def groups_create_group(self, name: str, **kwargs) -> BoxResponse:
        """Create a new group

        API Endpoint: groups.create_group
        Namespace: groups

        Args:
            name (str, required): The name of the group

        Returns:
            BoxResponse: SDK response
        """
        try:
            client = await self._get_client()
            manager = getattr(client, 'groups', None)
            if manager is None:
                return BoxResponse(success=False, error="Manager 'groups' not found")
            # Add kwargs to parameters if provided
            if kwargs:
                # Handle additional parameters from kwargs
                pass
            response = await self._run(lambda: manager.create_group(name))
            return BoxResponse(success=True, data=response)
        except Exception as e:
            return _failure(e)

    async def groups_update_group_by_id(self, group_id: str, name: Optional[str] = None, **kwargs) -> BoxResponse:
        """Update group information

        API Endpoint: groups.update_group_by_id
        Namespace: groups

        Args:
            group_id (str, required): The ID of the group
            name (str, optional): The new name for the group

        Returns:
            BoxResponse: SDK response
        """
        try:
            client = await self._get_client()
            manager = getattr(client, 'groups', None)
            if manager is None:
                return BoxResponse(success=False, error="Manager 'groups' not found")
            # Add kwargs to parameters if provided
            if kwargs:
                # Handle additional parameters from kwargs
                pass
            response = await self._run(lambda: manager.update_group_by_id(group_id, name=name))
            return BoxResponse(success=True, data=response)
        except Exception as e:
            return _failure(e)

    async def groups_delete_group_by_id(self, group_id: str, **kwargs) -> BoxResponse:
        """Delete a group by ID

        API Endpoint: groups.delete_group_by_id
        Namespace: groups

        Args:
            group_id (str, required): The ID of the group

        Returns:
            BoxResponse: SDK response
        """
        try:
            client = await self._get_client()
            manager = getattr(client, 'groups', None)
            if manager is None:
                return BoxResponse(success=False, error="Manager 'groups' not found")
            # Add kwargs to parameters if provided
            if kwargs:
                # Handle additional parameters from kwargs
                pass
            response = await self._run(lambda: manager.delete_group_by_id(group_id))
            return BoxResponse(success=True, data=response)
        except Exception as e:
            return _failure(e)

    async def groups_get_group_memberships(self, group_id: str, limit: int | None = None, offset: int | None = None, **kwargs) -> BoxResponse:
        """Get all members of a group

        API Endpoint: groups.get_group_memberships
        Namespace: groups

        Args:
            group_id (str, required): The ID of the group
            limit (int, optional): The maximum number of memberships to return
            offset (int, optional): The offset for pagination

        Returns:
            BoxResponse: SDK response
        """
        try:
            client = await self._get_client()
            manager = getattr(client, 'memberships', None)
            if manager is None:
                return BoxResponse(success=False, error="Manager 'memberships' not found")
            # Add kwargs to parameters if provided
            if kwargs:
                # Handle additional parameters from kwargs
                pass
            response = await self._run(lambda: manager.get_group_memberships(group_id, limit=limit, offset=offset))
            return BoxResponse(success=True, data=response)
        except Exception as e:
            return _failure(e)

    async def groups_add_user_to_group(self, group_id: str, user_id: str, **kwargs) -> BoxResponse:
        """Add a user to a group

        API Endpoint: groups.add_user_to_group
        Namespace: groups

        Args:
            group_id (str, required): The ID of the group
            user_id (str, required): The ID of the user

        Returns:
            BoxResponse: SDK response
        """
        try:
            client = await self._get_client()
            manager = getattr(client, 'groups', None)
            if manager is None:
                return BoxResponse(success=False, error="Manager 'groups' not found")
            # Add kwargs to parameters if provided
            if kwargs:
                # Handle additional parameters from kwargs
                pass
            response = await self._run(lambda: manager.add_user_to_group(group_id, user_id))
            return BoxResponse(success=True, data=response)
        except Exception as e:
            return _failure(e)

    async def groups_remove_user_from_group(self, group_id: str, user_id: str, **kwargs) -> BoxResponse:
        """Remove a user from a group

        API Endpoint: groups.remove_user_from_group
        Namespace: groups

        Args:
            group_id (str, required): The ID of the group
            user_id (str, required): The ID of the user

        Returns:
            BoxResponse: SDK response
        """
        try:
            client = await self._get_client()
            manager = getattr(client, 'groups', None)
            if manager is None:
                return BoxResponse(success=False, error="Manager 'groups' not found")
            # Add kwargs to parameters if provided
            if kwargs:
                # Handle additional parameters from kwargs
                pass
            response = await self._run(lambda: manager.remove_user_from_group(group_id, user_id))
            return BoxResponse(success=True, data=response)
        except Exception as e:
            return _failure(e)

    async def collaborations_create_collaboration(self, item_id: str, item_type: str, accessible_by: str, role: str, **kwargs) -> BoxResponse:
        """Create a collaboration on a file or folder

        API Endpoint: collaborations.create_collaboration
        Namespace: collaborations

        Args:
            item_id (str, required): The ID of the file or folder
            item_type (str, required): Type: 'file' or 'folder'
            accessible_by (str, required): User or group to collaborate with
            role (str, required): Collaboration role

        Returns:
            BoxResponse: SDK response
        """
        try:
            client = await self._get_client()
            manager = getattr(client, 'user_collaborations', None)
            if manager is None:
                return BoxResponse(success=False, error="Manager 'collaborations' not found")
            # Add kwargs to parameters if provided
            if kwargs:
                # Handle additional parameters from kwargs
                pass
            response = await self._run(lambda: manager.create_collaboration(item_id, item_type, accessible_by, role))
            return BoxResponse(success=True, data=response)
        except Exception as e:
            return _failure(e)

    async def collaborations_get_collaboration_by_id(self, collaboration_id: str, **kwargs) -> BoxResponse:
        """Get collaboration information by ID

        API Endpoint: collaborations.get_collaboration_by_id
        Namespace: collaborations

        Args:
            collaboration_id (str, required): The ID of the collaboration

        Returns:
            BoxResponse: SDK response
        """
        try:
            client = await self._get_client()
            manager = getattr(client, 'user_collaborations', None)
            if manager is None:
                return BoxResponse(success=False, error="Manager 'collaborations' not found")
            # Add kwargs to parameters if provided
            if kwargs:
                # Handle additional parameters from kwargs
                pass
            response = await self._run(lambda: manager.get_collaboration_by_id(collaboration_id))
            return BoxResponse(success=True, data=response)
        except Exception as e:
            return _failure(e)

    async def collaborations_update_collaboration(self, collaboration_id: str, role: Optional[str] = None, **kwargs) -> BoxResponse:
        """Update a collaboration

        API Endpoint: collaborations.update_collaboration
        Namespace: collaborations

        Args:
            collaboration_id (str, required): The ID of the collaboration
            role (str, optional): New collaboration role

        Returns:
            BoxResponse: SDK response
        """
        try:
            client = await self._get_client()
            manager = getattr(client, 'user_collaborations', None)
            if manager is None:
                return BoxResponse(success=False, error="Manager 'collaborations' not found")
            # Add kwargs to parameters if provided
            if kwargs:
                # Handle additional parameters from kwargs
                pass
            response = await self._run(lambda: manager.update_collaboration(collaboration_id, role=role))
            return BoxResponse(success=True, data=response)
        except Exception as e:
            return _failure(e)

    async def collaborations_delete_collaboration(self, collaboration_id: str, **kwargs) -> BoxResponse:
        """Delete a collaboration

        API Endpoint: collaborations.delete_collaboration
        Namespace: collaborations

        Args:
            collaboration_id (str, required): The ID of the collaboration

        Returns:
            BoxResponse: SDK response
        """
        try:
            client = await self._get_client()
            manager = getattr(client, 'user_collaborations', None)
            if manager is None:
                return BoxResponse(success=False, error="Manager 'collaborations' not found")
            # Add kwargs to parameters if provided
            if kwargs:
                # Handle additional parameters from kwargs
                pass
            response = await self._run(lambda: manager.delete_collaboration(collaboration_id))
            return BoxResponse(success=True, data=response)
        except Exception as e:
            return _failure(e)

    async def collaborations_get_file_collaborations(self, file_id: str, limit: int | None = None, marker: str | None = None, **kwargs) -> BoxResponse:
        """Get all collaborations on a file

        API Endpoint: collaborations.get_file_collaborations
        Namespace: collaborations

        Args:
            file_id (str, required): The ID of the file
            limit (int, optional): The maximum number of collaborations to return
            marker (str, optional): The next_marker of the previous page

        Returns:
            BoxResponse: SDK response
        """
        try:
            client = await self._get_client()
            manager = getattr(client, 'list_collaborations', None)
            if manager is None:
                return BoxResponse(success=False, error="Manager 'collaborations' not found")
            # Add kwargs to parameters if provided
            if kwargs:
                # Handle additional parameters from kwargs
                pass
            response = await self._run(lambda: manager.get_file_collaborations(file_id, limit=limit, marker=marker))
            return BoxResponse(success=True, data=response)
        except Exception as e:
            return _failure(e)

    async def collaborations_get_folder_collaborations(self, folder_id: str, limit: int | None = None, marker: str | None = None, **kwargs) -> BoxResponse:
        """Get all collaborations on a folder

        API Endpoint: collaborations.get_folder_collaborations
        Namespace: collaborations

        Args:
            folder_id (str, required): The ID of the folder
            limit (int, optional): The maximum number of collaborations to return
            marker (str, optional): The next_marker of the previous page

        Returns:
            BoxResponse: SDK response
        """
        try:
            client = await self._get_client()
            manager = getattr(client, 'list_collaborations', None)
            if manager is None:
                return BoxResponse(success=False, error="Manager 'collaborations' not found")
            # Add kwargs to parameters if provided
            if kwargs:
                # Handle additional parameters from kwargs
                pass
            response = await self._run(lambda: manager.get_folder_collaborations(folder_id, limit=limit, marker=marker))
            return BoxResponse(success=True, data=response)
        except Exception as e:
            return _failure(e)

    async def collaborations_get_pending_collaborations(self, **kwargs) -> BoxResponse:
        """Get all pending collaborations for current user

        API Endpoint: collaborations.get_pending_collaborations
        Namespace: collaborations

        Returns:
            BoxResponse: SDK response
        """
        try:
            client = await self._get_client()
            manager = getattr(client, 'list_collaborations', None)
            if manager is None:
                return BoxResponse(success=False, error="Manager 'collaborations' not found")
            # Add kwargs to parameters if provided
            if kwargs:
                # Handle additional parameters from kwargs
                pass
            response = await self._run(lambda: manager.get_pending_collaborations())
            return BoxResponse(success=True, data=response)
        except Exception as e:
            return _failure(e)

    async def shared_links_find_folder(self, shared_link: str, fields: Optional[str] = None) -> BoxResponse:
        """The folder a shared link names (GET /shared_items, with the link in the BoxApi header)

        Args:
            shared_link (str, required): The shared link, e.g. ``https://app.box.com/s/<hash>``
            fields (str, optional): The fields to answer, comma-separated

        Returns:
            BoxResponse: SDK response
        """
        try:
            client = await self._get_client()
            manager = getattr(client, 'shared_links_folders', None)
            if manager is None:
                return BoxResponse(success=False, error="Manager 'shared_links_folders' not found")
            response = await self._run(lambda: manager.find_folder_for_shared_link(
                f"shared_link={shared_link}", fields=fields.split(",") if fields else None,
            ))
            return BoxResponse(success=True, data=response)
        except Exception as e:
            return _failure(e)

    async def shared_links_create_shared_link_for_file(self, file_id: str, access: Optional[str] = None, **kwargs) -> BoxResponse:
        """Create a shared link for a file

        API Endpoint: shared_links.create_shared_link_for_file
        Namespace: shared_links

        Args:
            file_id (str, required): The ID of the file
            access (str, optional): Access level for the shared link

        Returns:
            BoxResponse: SDK response
        """
        try:
            client = await self._get_client()
            manager = getattr(client, 'files', None)
            if manager is None:
                return BoxResponse(success=False, error="Manager 'files' not found")
            # Add kwargs to parameters if provided
            if kwargs:
                # Handle additional parameters from kwargs
                pass
            access_enum = UpdateFileByIdSharedLinkAccessField.OPEN
            if access == 'company':
                access_enum = UpdateFileByIdSharedLinkAccessField.COMPANY
            elif access == 'collaborators':
                access_enum = UpdateFileByIdSharedLinkAccessField.COLLABORATORS

            # 3: Create the specific update object required by Box SDK
            shared_link_payload = UpdateFileByIdSharedLink(
                access=access_enum
            )

            # 4: Call update_file_by_id instead of create_shared_link
            # Note: We do NOT pass **kwargs here because the SDK method doesn't accept arbitrary args
            response = await self._run(
                lambda: manager.update_file_by_id(
                    file_id,
                    shared_link=shared_link_payload
                )
            )
            return BoxResponse(success=True, data=response)
        except Exception as e:
            return _failure(e)

    async def shared_links_create_shared_link_for_folder(self, folder_id: str, access: Optional[str] = None, **kwargs) -> BoxResponse:
        """Create a shared link for a folder

        API Endpoint: shared_links.create_shared_link_for_folder
        Namespace: shared_links

        Args:
            folder_id (str, required): The ID of the folder
            access (str, optional): Access level for the shared link

        Returns:
            BoxResponse: SDK response
        """
        try:
            client = await self._get_client()
            manager = getattr(client, 'folders', None)
            if manager is None:
                return BoxResponse(success=False, error="Manager 'folders' not found")
            # Add kwargs to parameters if provided
            if kwargs:
                # Handle additional parameters from kwargs
                pass
            access_enum = UpdateFolderByIdSharedLinkAccessField.OPEN
            if access == 'company':
                access_enum = UpdateFolderByIdSharedLinkAccessField.COMPANY
            elif access == 'collaborators':
                access_enum = UpdateFolderByIdSharedLinkAccessField.COLLABORATORS

            # 3: Create payload
            shared_link_payload = UpdateFolderByIdSharedLink(
                access=access_enum
            )

            # 4: Call update_folder_by_id
            response = await self._run(
                lambda: manager.update_folder_by_id(
                    folder_id,
                    shared_link=shared_link_payload
                )
            )
            return BoxResponse(success=True, data=response)
        except Exception as e:
            return _failure(e)

    async def shared_links_get_shared_link(self, shared_link_url: str, **kwargs) -> BoxResponse:
        """Get information about a shared link

        API Endpoint: shared_links.get_shared_link
        Namespace: shared_links

        Args:
            shared_link_url (str, required): The shared link URL

        Returns:
            BoxResponse: SDK response
        """
        try:
            client = await self._get_client()
            manager = getattr(client, 'shared_links', None)
            if manager is None:
                return BoxResponse(success=False, error="Manager 'shared_links' not found")
            # Add kwargs to parameters if provided
            if kwargs:
                # Handle additional parameters from kwargs
                pass
            response = await self._run(lambda: manager.get_shared_link(shared_link_url))
            return BoxResponse(success=True, data=response)
        except Exception as e:
            return _failure(e)

    async def shared_links_remove_shared_link(self, item_id: str, item_type: str, **kwargs) -> BoxResponse:
        """Remove a shared link from an item

        API Endpoint: shared_links.remove_shared_link
        Namespace: shared_links

        Args:
            item_id (str, required): The ID of the item
            item_type (str, required): Type: 'file' or 'folder'

        Returns:
            BoxResponse: SDK response
        """
        try:
            client = await self._get_client()
            manager = getattr(client, 'shared_links', None)
            if manager is None:
                return BoxResponse(success=False, error="Manager 'shared_links' not found")
            # Add kwargs to parameters if provided
            if kwargs:
                # Handle additional parameters from kwargs
                pass
            response = await self._run(lambda: manager.remove_shared_link(item_id, item_type))
            return BoxResponse(success=True, data=response)
        except Exception as e:
            return _failure(e)

    async def comments_create_comment(self, item_id: str, message: str, **kwargs) -> BoxResponse:
        """Create a comment on a file

        API Endpoint: comments.create_comment
        Namespace: comments

        Args:
            item_id (str, required): The ID of the file
            message (str, required): The comment message

        Returns:
            BoxResponse: SDK response
        """
        try:
            client = await self._get_client()
            manager = getattr(client, 'comments', None)
            if manager is None:
                return BoxResponse(success=False, error="Manager 'comments' not found")
            # Add kwargs to parameters if provided
            if kwargs:
                # Handle additional parameters from kwargs
                pass
            response = await self._run(lambda: manager.create_comment(item_id, message))
            return BoxResponse(success=True, data=response)
        except Exception as e:
            return _failure(e)

    async def comments_get_comment_by_id(self, comment_id: str, **kwargs) -> BoxResponse:
        """Get comment information by ID

        API Endpoint: comments.get_comment_by_id
        Namespace: comments

        Args:
            comment_id (str, required): The ID of the comment

        Returns:
            BoxResponse: SDK response
        """
        try:
            client = await self._get_client()
            manager = getattr(client, 'comments', None)
            if manager is None:
                return BoxResponse(success=False, error="Manager 'comments' not found")
            # Add kwargs to parameters if provided
            if kwargs:
                # Handle additional parameters from kwargs
                pass
            response = await self._run(lambda: manager.get_comment_by_id(comment_id))
            return BoxResponse(success=True, data=response)
        except Exception as e:
            return _failure(e)

    async def comments_update_comment(self, comment_id: str, message: str, **kwargs) -> BoxResponse:
        """Update a comment

        API Endpoint: comments.update_comment
        Namespace: comments

        Args:
            comment_id (str, required): The ID of the comment
            message (str, required): The updated comment message

        Returns:
            BoxResponse: SDK response
        """
        try:
            client = await self._get_client()
            manager = getattr(client, 'comments', None)
            if manager is None:
                return BoxResponse(success=False, error="Manager 'comments' not found")
            # Add kwargs to parameters if provided
            if kwargs:
                # Handle additional parameters from kwargs
                pass
            response = await self._run(lambda: manager.update_comment(comment_id, message))
            return BoxResponse(success=True, data=response)
        except Exception as e:
            return _failure(e)

    async def comments_delete_comment(self, comment_id: str, **kwargs) -> BoxResponse:
        """Delete a comment

        API Endpoint: comments.delete_comment
        Namespace: comments

        Args:
            comment_id (str, required): The ID of the comment

        Returns:
            BoxResponse: SDK response
        """
        try:
            client = await self._get_client()
            manager = getattr(client, 'comments', None)
            if manager is None:
                return BoxResponse(success=False, error="Manager 'comments' not found")
            # Add kwargs to parameters if provided
            if kwargs:
                # Handle additional parameters from kwargs
                pass
            response = await self._run(lambda: manager.delete_comment(comment_id))
            return BoxResponse(success=True, data=response)
        except Exception as e:
            return _failure(e)

    async def comments_get_file_comments(self, file_id: str, **kwargs) -> BoxResponse:
        """Get all comments on a file

        API Endpoint: comments.get_file_comments
        Namespace: comments

        Args:
            file_id (str, required): The ID of the file

        Returns:
            BoxResponse: SDK response
        """
        try:
            client = await self._get_client()
            manager = getattr(client, 'comments', None)
            if manager is None:
                return BoxResponse(success=False, error="Manager 'comments' not found")
            # Add kwargs to parameters if provided
            if kwargs:
                # Handle additional parameters from kwargs
                pass
            response = await self._run(lambda: manager.get_file_comments(file_id))
            return BoxResponse(success=True, data=response)
        except Exception as e:
            return _failure(e)

    async def comments_reply_to_comment(self, comment_id: str, message: str, **kwargs) -> BoxResponse:
        """Reply to a comment

        API Endpoint: comments.reply_to_comment
        Namespace: comments

        Args:
            comment_id (str, required): The ID of the parent comment
            message (str, required): The reply message

        Returns:
            BoxResponse: SDK response
        """
        try:
            client = await self._get_client()
            manager = getattr(client, 'comments', None)
            if manager is None:
                return BoxResponse(success=False, error="Manager 'comments' not found")
            # Add kwargs to parameters if provided
            if kwargs:
                # Handle additional parameters from kwargs
                pass
            response = await self._run(lambda: manager.reply_to_comment(comment_id, message))
            return BoxResponse(success=True, data=response)
        except Exception as e:
            return _failure(e)

    async def tasks_create_task(self, item_id: str, action: str, message: Optional[str] = None, **kwargs) -> BoxResponse:
        """Create a task on a file

        API Endpoint: tasks.create_task
        Namespace: tasks

        Args:
            item_id (str, required): The ID of the file
            action (str, required): The task action
            message (str, optional): Task message

        Returns:
            BoxResponse: SDK response
        """
        try:
            client = await self._get_client()
            manager = getattr(client, 'tasks', None)
            if manager is None:
                return BoxResponse(success=False, error="Manager 'tasks' not found")
            # Add kwargs to parameters if provided
            if kwargs:
                # Handle additional parameters from kwargs
                pass
            response = await self._run(lambda: manager.create_task(item_id, action, message=message))
            return BoxResponse(success=True, data=response)
        except Exception as e:
            return _failure(e)

    async def tasks_get_task_by_id(self, task_id: str, **kwargs) -> BoxResponse:
        """Get task information by ID

        API Endpoint: tasks.get_task_by_id
        Namespace: tasks

        Args:
            task_id (str, required): The ID of the task

        Returns:
            BoxResponse: SDK response
        """
        try:
            client = await self._get_client()
            manager = getattr(client, 'tasks', None)
            if manager is None:
                return BoxResponse(success=False, error="Manager 'tasks' not found")
            # Add kwargs to parameters if provided
            if kwargs:
                # Handle additional parameters from kwargs
                pass
            response = await self._run(lambda: manager.get_task_by_id(task_id))
            return BoxResponse(success=True, data=response)
        except Exception as e:
            return _failure(e)

    async def tasks_update_task(self, task_id: str, message: Optional[str] = None, **kwargs) -> BoxResponse:
        """Update a task

        API Endpoint: tasks.update_task
        Namespace: tasks

        Args:
            task_id (str, required): The ID of the task
            message (str, optional): Updated task message

        Returns:
            BoxResponse: SDK response
        """
        try:
            client = await self._get_client()
            manager = getattr(client, 'tasks', None)
            if manager is None:
                return BoxResponse(success=False, error="Manager 'tasks' not found")
            # Add kwargs to parameters if provided
            if kwargs:
                # Handle additional parameters from kwargs
                pass
            response = await self._run(lambda: manager.update_task(task_id, message=message))
            return BoxResponse(success=True, data=response)
        except Exception as e:
            return _failure(e)

    async def tasks_delete_task(self, task_id: str, **kwargs) -> BoxResponse:
        """Delete a task

        API Endpoint: tasks.delete_task
        Namespace: tasks

        Args:
            task_id (str, required): The ID of the task

        Returns:
            BoxResponse: SDK response
        """
        try:
            client = await self._get_client()
            manager = getattr(client, 'tasks', None)
            if manager is None:
                return BoxResponse(success=False, error="Manager 'tasks' not found")
            # Add kwargs to parameters if provided
            if kwargs:
                # Handle additional parameters from kwargs
                pass
            response = await self._run(lambda: manager.delete_task(task_id))
            return BoxResponse(success=True, data=response)
        except Exception as e:
            return _failure(e)

    async def tasks_get_file_tasks(self, file_id: str, **kwargs) -> BoxResponse:
        """Get all tasks on a file

        API Endpoint: tasks.get_file_tasks
        Namespace: tasks

        Args:
            file_id (str, required): The ID of the file

        Returns:
            BoxResponse: SDK response
        """
        try:
            client = await self._get_client()
            manager = getattr(client, 'tasks', None)
            if manager is None:
                return BoxResponse(success=False, error="Manager 'tasks' not found")
            # Add kwargs to parameters if provided
            if kwargs:
                # Handle additional parameters from kwargs
                pass
            response = await self._run(lambda: manager.get_file_tasks(file_id))
            return BoxResponse(success=True, data=response)
        except Exception as e:
            return _failure(e)

    async def tasks_create_task_assignment(self, task_id: str, assign_to: str, **kwargs) -> BoxResponse:
        """Assign a task to a user

        API Endpoint: tasks.create_task_assignment
        Namespace: tasks

        Args:
            task_id (str, required): The ID of the task
            assign_to (str, required): User to assign task to

        Returns:
            BoxResponse: SDK response
        """
        try:
            client = await self._get_client()
            manager = getattr(client, 'tasks', None)
            if manager is None:
                return BoxResponse(success=False, error="Manager 'tasks' not found")
            # Add kwargs to parameters if provided
            if kwargs:
                # Handle additional parameters from kwargs
                pass
            response = await self._run(lambda: manager.create_task_assignment(task_id, assign_to))
            return BoxResponse(success=True, data=response)
        except Exception as e:
            return _failure(e)

    async def tasks_get_task_assignments(self, task_id: str, **kwargs) -> BoxResponse:
        """Get all assignments for a task

        API Endpoint: tasks.get_task_assignments
        Namespace: tasks

        Args:
            task_id (str, required): The ID of the task

        Returns:
            BoxResponse: SDK response
        """
        try:
            client = await self._get_client()
            manager = getattr(client, 'tasks', None)
            if manager is None:
                return BoxResponse(success=False, error="Manager 'tasks' not found")
            # Add kwargs to parameters if provided
            if kwargs:
                # Handle additional parameters from kwargs
                pass
            response = await self._run(lambda: manager.get_task_assignments(task_id))
            return BoxResponse(success=True, data=response)
        except Exception as e:
            return _failure(e)

    async def webhooks_create_webhook(self, target_id: str, target_type: str, address: str, triggers: List[str], **kwargs) -> BoxResponse:
        """Create a webhook

        API Endpoint: webhooks.create_webhook
        Namespace: webhooks

        Args:
            target_id (str, required): The ID of the target file or folder
            target_type (str, required): Type: 'file' or 'folder'
            address (str, required): URL for webhook notifications
            triggers (List[str], required): List of trigger events

        Returns:
            BoxResponse: SDK response
        """
        try:
            client = await self._get_client()
            manager = getattr(client, 'webhooks', None)
            if manager is None:
                return BoxResponse(success=False, error="Manager 'webhooks' not found")
            # Add kwargs to parameters if provided
            if kwargs:
                # Handle additional parameters from kwargs
                pass
            response = await self._run(lambda: manager.create_webhook(target_id, target_type, address, triggers))
            return BoxResponse(success=True, data=response)
        except Exception as e:
            return _failure(e)

    async def webhooks_get_webhook_by_id(self, webhook_id: str, **kwargs) -> BoxResponse:
        """Get webhook information by ID

        API Endpoint: webhooks.get_webhook_by_id
        Namespace: webhooks

        Args:
            webhook_id (str, required): The ID of the webhook

        Returns:
            BoxResponse: SDK response
        """
        try:
            client = await self._get_client()
            manager = getattr(client, 'webhooks', None)
            if manager is None:
                return BoxResponse(success=False, error="Manager 'webhooks' not found")
            # Add kwargs to parameters if provided
            if kwargs:
                # Handle additional parameters from kwargs
                pass
            response = await self._run(lambda: manager.get_webhook_by_id(webhook_id))
            return BoxResponse(success=True, data=response)
        except Exception as e:
            return _failure(e)

    async def webhooks_get_webhooks(self, **kwargs) -> BoxResponse:
        """Get all webhooks

        API Endpoint: webhooks.get_webhooks
        Namespace: webhooks

        Returns:
            BoxResponse: SDK response
        """
        try:
            client = await self._get_client()
            manager = getattr(client, 'webhooks', None)
            if manager is None:
                return BoxResponse(success=False, error="Manager 'webhooks' not found")
            # Add kwargs to parameters if provided
            if kwargs:
                # Handle additional parameters from kwargs
                pass
            response = await self._run(lambda: manager.get_webhooks())
            return BoxResponse(success=True, data=response)
        except Exception as e:
            return _failure(e)

    async def webhooks_update_webhook(self, webhook_id: str, address: Optional[str] = None, **kwargs) -> BoxResponse:
        """Update a webhook

        API Endpoint: webhooks.update_webhook
        Namespace: webhooks

        Args:
            webhook_id (str, required): The ID of the webhook
            address (str, optional): Updated webhook URL

        Returns:
            BoxResponse: SDK response
        """
        try:
            client = await self._get_client()
            manager = getattr(client, 'webhooks', None)
            if manager is None:
                return BoxResponse(success=False, error="Manager 'webhooks' not found")
            # Add kwargs to parameters if provided
            if kwargs:
                # Handle additional parameters from kwargs
                pass
            response = await self._run(lambda: manager.update_webhook(webhook_id, address=address))
            return BoxResponse(success=True, data=response)
        except Exception as e:
            return _failure(e)

    async def webhooks_delete_webhook(self, webhook_id: str, **kwargs) -> BoxResponse:
        """Delete a webhook

        API Endpoint: webhooks.delete_webhook
        Namespace: webhooks

        Args:
            webhook_id (str, required): The ID of the webhook

        Returns:
            BoxResponse: SDK response
        """
        try:
            client = await self._get_client()
            manager = getattr(client, 'webhooks', None)
            if manager is None:
                return BoxResponse(success=False, error="Manager 'webhooks' not found")
            # Add kwargs to parameters if provided
            if kwargs:
                # Handle additional parameters from kwargs
                pass
            response = await self._run(lambda: manager.delete_webhook(webhook_id))
            return BoxResponse(success=True, data=response)
        except Exception as e:
            return _failure(e)

    async def web_links_create_web_link(self, url: str, parent: CreateFolderParent, name: Optional[str] = None, **kwargs) -> BoxResponse:
        """Create a web link

        API Endpoint: web_links.create_web_link
        Namespace: web_links

        Args:
            url (str, required): The URL for the web link
            parent (CreateFolderParent, required): The parent folder
            name (str, optional): Name for the web link

        Returns:
            BoxResponse: SDK response
        """
        try:
            client = await self._get_client()
            manager = getattr(client, 'web_links', None)
            if manager is None:
                return BoxResponse(success=False, error="Manager 'web_links' not found")
            # Add kwargs to parameters if provided
            if kwargs:
                # Handle additional parameters from kwargs
                pass
            response = await self._run(lambda: manager.create_web_link(url, parent, name=name))
            return BoxResponse(success=True, data=response)
        except Exception as e:
            return _failure(e)

    async def web_links_get_web_link_by_id(self, web_link_id: str, **kwargs) -> BoxResponse:
        """Get web link information by ID

        API Endpoint: web_links.get_web_link_by_id
        Namespace: web_links

        Args:
            web_link_id (str, required): The ID of the web link

        Returns:
            BoxResponse: SDK response
        """
        try:
            client = await self._get_client()
            manager = getattr(client, 'web_links', None)
            if manager is None:
                return BoxResponse(success=False, error="Manager 'web_links' not found")
            # Add kwargs to parameters if provided
            if kwargs:
                # Handle additional parameters from kwargs
                pass
            response = await self._run(lambda: manager.get_web_link_by_id(web_link_id))
            return BoxResponse(success=True, data=response)
        except Exception as e:
            return _failure(e)

    async def web_links_update_web_link(self, web_link_id: str, name: Optional[str] = None, **kwargs) -> BoxResponse:
        """Update a web link

        API Endpoint: web_links.update_web_link
        Namespace: web_links

        Args:
            web_link_id (str, required): The ID of the web link
            name (str, optional): Updated name

        Returns:
            BoxResponse: SDK response
        """
        try:
            client = await self._get_client()
            manager = getattr(client, 'web_links', None)
            if manager is None:
                return BoxResponse(success=False, error="Manager 'web_links' not found")
            # Add kwargs to parameters if provided
            if kwargs:
                # Handle additional parameters from kwargs
                pass
            response = await self._run(lambda: manager.update_web_link(web_link_id, name=name))
            return BoxResponse(success=True, data=response)
        except Exception as e:
            return _failure(e)

    async def web_links_delete_web_link(self, web_link_id: str, **kwargs) -> BoxResponse:
        """Delete a web link

        API Endpoint: web_links.delete_web_link
        Namespace: web_links

        Args:
            web_link_id (str, required): The ID of the web link

        Returns:
            BoxResponse: SDK response
        """
        try:
            client = await self._get_client()
            manager = getattr(client, 'web_links', None)
            if manager is None:
                return BoxResponse(success=False, error="Manager 'web_links' not found")
            # Add kwargs to parameters if provided
            if kwargs:
                # Handle additional parameters from kwargs
                pass
            response = await self._run(lambda: manager.delete_web_link(web_link_id))
            return BoxResponse(success=True, data=response)
        except Exception as e:
            return _failure(e)

    async def retention_policies_create_retention_policy(self, policy_name: str, policy_type: str, retention_length: int, **kwargs) -> BoxResponse:
        """Create a retention policy

        API Endpoint: retention_policies.create_retention_policy
        Namespace: retention_policies

        Args:
            policy_name (str, required): Name for the retention policy
            policy_type (str, required): Type of retention policy
            retention_length (int, required): Retention length in days

        Returns:
            BoxResponse: SDK response
        """
        try:
            client = await self._get_client()
            manager = getattr(client, 'retention_policies', None)
            if manager is None:
                return BoxResponse(success=False, error="Manager 'retention_policies' not found")
            # Add kwargs to parameters if provided
            if kwargs:
                # Handle additional parameters from kwargs
                pass
            response = await self._run(lambda: manager.create_retention_policy(policy_name, policy_type, retention_length))
            return BoxResponse(success=True, data=response)
        except Exception as e:
            return _failure(e)

    async def retention_policies_get_retention_policies(self, **kwargs) -> BoxResponse:
        """Get all retention policies

        API Endpoint: retention_policies.get_retention_policies
        Namespace: retention_policies

        Returns:
            BoxResponse: SDK response
        """
        try:
            client = await self._get_client()
            manager = getattr(client, 'retention_policies', None)
            if manager is None:
                return BoxResponse(success=False, error="Manager 'retention_policies' not found")
            # Add kwargs to parameters if provided
            if kwargs:
                # Handle additional parameters from kwargs
                pass
            response = await self._run(lambda: manager.get_retention_policies())
            return BoxResponse(success=True, data=response)
        except Exception as e:
            return _failure(e)

    async def retention_policies_get_retention_policy_by_id(self, policy_id: str, **kwargs) -> BoxResponse:
        """Get retention policy information by ID

        API Endpoint: retention_policies.get_retention_policy_by_id
        Namespace: retention_policies

        Args:
            policy_id (str, required): The ID of the retention policy

        Returns:
            BoxResponse: SDK response
        """
        try:
            client = await self._get_client()
            manager = getattr(client, 'retention_policies', None)
            if manager is None:
                return BoxResponse(success=False, error="Manager 'retention_policies' not found")
            # Add kwargs to parameters if provided
            if kwargs:
                # Handle additional parameters from kwargs
                pass
            response = await self._run(lambda: manager.get_retention_policy_by_id(policy_id))
            return BoxResponse(success=True, data=response)
        except Exception as e:
            return _failure(e)

    async def retention_policies_update_retention_policy(self, policy_id: str, policy_name: Optional[str] = None, **kwargs) -> BoxResponse:
        """Update a retention policy

        API Endpoint: retention_policies.update_retention_policy
        Namespace: retention_policies

        Args:
            policy_id (str, required): The ID of the retention policy
            policy_name (str, optional): Updated policy name

        Returns:
            BoxResponse: SDK response
        """
        try:
            client = await self._get_client()
            manager = getattr(client, 'retention_policies', None)
            if manager is None:
                return BoxResponse(success=False, error="Manager 'retention_policies' not found")
            # Add kwargs to parameters if provided
            if kwargs:
                # Handle additional parameters from kwargs
                pass
            response = await self._run(lambda: manager.update_retention_policy(policy_id, policy_name=policy_name))
            return BoxResponse(success=True, data=response)
        except Exception as e:
            return _failure(e)

    async def retention_policies_delete_retention_policy(self, policy_id: str, **kwargs) -> BoxResponse:
        """Delete a retention policy

        API Endpoint: retention_policies.delete_retention_policy
        Namespace: retention_policies

        Args:
            policy_id (str, required): The ID of the retention policy

        Returns:
            BoxResponse: SDK response
        """
        try:
            client = await self._get_client()
            manager = getattr(client, 'retention_policies', None)
            if manager is None:
                return BoxResponse(success=False, error="Manager 'retention_policies' not found")
            # Add kwargs to parameters if provided
            if kwargs:
                # Handle additional parameters from kwargs
                pass
            response = await self._run(lambda: manager.delete_retention_policy(policy_id))
            return BoxResponse(success=True, data=response)
        except Exception as e:
            return _failure(e)

    async def retention_policies_create_retention_policy_assignment(self, policy_id: str, assign_to: str, **kwargs) -> BoxResponse:
        """Assign a retention policy to a folder or enterprise

        API Endpoint: retention_policies.create_retention_policy_assignment
        Namespace: retention_policies

        Args:
            policy_id (str, required): The ID of the retention policy
            assign_to (str, required): ID of folder/enterprise to assign to

        Returns:
            BoxResponse: SDK response
        """
        try:
            client = await self._get_client()
            manager = getattr(client, 'retention_policies', None)
            if manager is None:
                return BoxResponse(success=False, error="Manager 'retention_policies' not found")
            # Add kwargs to parameters if provided
            if kwargs:
                # Handle additional parameters from kwargs
                pass
            response = await self._run(lambda: manager.create_retention_policy_assignment(policy_id, assign_to))
            return BoxResponse(success=True, data=response)
        except Exception as e:
            return _failure(e)

    async def retention_policies_get_retention_policy_assignments(self, policy_id: str, **kwargs) -> BoxResponse:
        """Get all assignments for a retention policy

        API Endpoint: retention_policies.get_retention_policy_assignments
        Namespace: retention_policies

        Args:
            policy_id (str, required): The ID of the retention policy

        Returns:
            BoxResponse: SDK response
        """
        try:
            client = await self._get_client()
            manager = getattr(client, 'retention_policies', None)
            if manager is None:
                return BoxResponse(success=False, error="Manager 'retention_policies' not found")
            # Add kwargs to parameters if provided
            if kwargs:
                # Handle additional parameters from kwargs
                pass
            response = await self._run(lambda: manager.get_retention_policy_assignments(policy_id))
            return BoxResponse(success=True, data=response)
        except Exception as e:
            return _failure(e)

    async def legal_hold_policies_create_legal_hold_policy(self, policy_name: str, description: Optional[str] = None, **kwargs) -> BoxResponse:
        """Create a legal hold policy

        API Endpoint: legal_hold_policies.create_legal_hold_policy
        Namespace: legal_hold_policies

        Args:
            policy_name (str, required): Name for the legal hold policy
            description (str, optional): Description of the policy

        Returns:
            BoxResponse: SDK response
        """
        try:
            client = await self._get_client()
            manager = getattr(client, 'legal_hold_policies', None)
            if manager is None:
                return BoxResponse(success=False, error="Manager 'legal_hold_policies' not found")
            # Add kwargs to parameters if provided
            if kwargs:
                # Handle additional parameters from kwargs
                pass
            response = await self._run(lambda: manager.create_legal_hold_policy(policy_name, description=description))
            return BoxResponse(success=True, data=response)
        except Exception as e:
            return _failure(e)

    async def legal_hold_policies_get_legal_hold_policies(self, **kwargs) -> BoxResponse:
        """Get all legal hold policies

        API Endpoint: legal_hold_policies.get_legal_hold_policies
        Namespace: legal_hold_policies

        Returns:
            BoxResponse: SDK response
        """
        try:
            client = await self._get_client()
            manager = getattr(client, 'legal_hold_policies', None)
            if manager is None:
                return BoxResponse(success=False, error="Manager 'legal_hold_policies' not found")
            # Add kwargs to parameters if provided
            if kwargs:
                # Handle additional parameters from kwargs
                pass
            response = await self._run(lambda: manager.get_legal_hold_policies())
            return BoxResponse(success=True, data=response)
        except Exception as e:
            return _failure(e)

    async def legal_hold_policies_get_legal_hold_policy_by_id(self, policy_id: str, **kwargs) -> BoxResponse:
        """Get legal hold policy information by ID

        API Endpoint: legal_hold_policies.get_legal_hold_policy_by_id
        Namespace: legal_hold_policies

        Args:
            policy_id (str, required): The ID of the legal hold policy

        Returns:
            BoxResponse: SDK response
        """
        try:
            client = await self._get_client()
            manager = getattr(client, 'legal_hold_policies', None)
            if manager is None:
                return BoxResponse(success=False, error="Manager 'legal_hold_policies' not found")
            # Add kwargs to parameters if provided
            if kwargs:
                # Handle additional parameters from kwargs
                pass
            response = await self._run(lambda: manager.get_legal_hold_policy_by_id(policy_id))
            return BoxResponse(success=True, data=response)
        except Exception as e:
            return _failure(e)

    async def legal_hold_policies_update_legal_hold_policy(self, policy_id: str, policy_name: Optional[str] = None, **kwargs) -> BoxResponse:
        """Update a legal hold policy

        API Endpoint: legal_hold_policies.update_legal_hold_policy
        Namespace: legal_hold_policies

        Args:
            policy_id (str, required): The ID of the legal hold policy
            policy_name (str, optional): Updated policy name

        Returns:
            BoxResponse: SDK response
        """
        try:
            client = await self._get_client()
            manager = getattr(client, 'legal_hold_policies', None)
            if manager is None:
                return BoxResponse(success=False, error="Manager 'legal_hold_policies' not found")
            # Add kwargs to parameters if provided
            if kwargs:
                # Handle additional parameters from kwargs
                pass
            response = await self._run(lambda: manager.update_legal_hold_policy(policy_id, policy_name=policy_name))
            return BoxResponse(success=True, data=response)
        except Exception as e:
            return _failure(e)

    async def legal_hold_policies_delete_legal_hold_policy(self, policy_id: str, **kwargs) -> BoxResponse:
        """Delete a legal hold policy

        API Endpoint: legal_hold_policies.delete_legal_hold_policy
        Namespace: legal_hold_policies

        Args:
            policy_id (str, required): The ID of the legal hold policy

        Returns:
            BoxResponse: SDK response
        """
        try:
            client = await self._get_client()
            manager = getattr(client, 'legal_hold_policies', None)
            if manager is None:
                return BoxResponse(success=False, error="Manager 'legal_hold_policies' not found")
            # Add kwargs to parameters if provided
            if kwargs:
                # Handle additional parameters from kwargs
                pass
            response = await self._run(lambda: manager.delete_legal_hold_policy(policy_id))
            return BoxResponse(success=True, data=response)
        except Exception as e:
            return _failure(e)

    async def legal_hold_policies_create_legal_hold_policy_assignment(self, policy_id: str, assign_to: str, **kwargs) -> BoxResponse:
        """Assign a legal hold policy to an entity

        API Endpoint: legal_hold_policies.create_legal_hold_policy_assignment
        Namespace: legal_hold_policies

        Args:
            policy_id (str, required): The ID of the legal hold policy
            assign_to (str, required): ID of user/folder/file to assign to

        Returns:
            BoxResponse: SDK response
        """
        try:
            client = await self._get_client()
            manager = getattr(client, 'legal_hold_policies', None)
            if manager is None:
                return BoxResponse(success=False, error="Manager 'legal_hold_policies' not found")
            # Add kwargs to parameters if provided
            if kwargs:
                # Handle additional parameters from kwargs
                pass
            response = await self._run(lambda: manager.create_legal_hold_policy_assignment(policy_id, assign_to))
            return BoxResponse(success=True, data=response)
        except Exception as e:
            return _failure(e)

    async def classifications_get_classification_template(self, **kwargs) -> BoxResponse:
        """Get the classification metadata template

        API Endpoint: classifications.get_classification_template
        Namespace: classifications

        Returns:
            BoxResponse: SDK response
        """
        try:
            client = await self._get_client()
            manager = getattr(client, 'classifications', None)
            if manager is None:
                return BoxResponse(success=False, error="Manager 'classifications' not found")
            # Add kwargs to parameters if provided
            if kwargs:
                # Handle additional parameters from kwargs
                pass
            response = await self._run(lambda: manager.get_classification_template())
            return BoxResponse(success=True, data=response)
        except Exception as e:
            return _failure(e)

    async def classifications_add_classification_to_file(self, file_id: str, classification: str, **kwargs) -> BoxResponse:
        """Add classification to a file

        API Endpoint: classifications.add_classification_to_file
        Namespace: classifications

        Args:
            file_id (str, required): The ID of the file
            classification (str, required): Classification value

        Returns:
            BoxResponse: SDK response
        """
        try:
            client = await self._get_client()
            manager = getattr(client, 'classifications', None)
            if manager is None:
                return BoxResponse(success=False, error="Manager 'classifications' not found")
            # Add kwargs to parameters if provided
            if kwargs:
                # Handle additional parameters from kwargs
                pass
            response = await self._run(lambda: manager.add_classification_to_file(file_id, classification))
            return BoxResponse(success=True, data=response)
        except Exception as e:
            return _failure(e)

    async def classifications_add_classification_to_folder(self, folder_id: str, classification: str, **kwargs) -> BoxResponse:
        """Add classification to a folder

        API Endpoint: classifications.add_classification_to_folder
        Namespace: classifications

        Args:
            folder_id (str, required): The ID of the folder
            classification (str, required): Classification value

        Returns:
            BoxResponse: SDK response
        """
        try:
            client = await self._get_client()
            manager = getattr(client, 'classifications', None)
            if manager is None:
                return BoxResponse(success=False, error="Manager 'classifications' not found")
            # Add kwargs to parameters if provided
            if kwargs:
                # Handle additional parameters from kwargs
                pass
            response = await self._run(lambda: manager.add_classification_to_folder(folder_id, classification))
            return BoxResponse(success=True, data=response)
        except Exception as e:
            return _failure(e)

    async def classifications_update_classification_on_file(self, file_id: str, classification: str, **kwargs) -> BoxResponse:
        """Update classification on a file

        API Endpoint: classifications.update_classification_on_file
        Namespace: classifications

        Args:
            file_id (str, required): The ID of the file
            classification (str, required): Updated classification value

        Returns:
            BoxResponse: SDK response
        """
        try:
            client = await self._get_client()
            manager = getattr(client, 'classifications', None)
            if manager is None:
                return BoxResponse(success=False, error="Manager 'classifications' not found")
            # Add kwargs to parameters if provided
            if kwargs:
                # Handle additional parameters from kwargs
                pass
            response = await self._run(lambda: manager.update_classification_on_file(file_id, classification))
            return BoxResponse(success=True, data=response)
        except Exception as e:
            return _failure(e)

    async def classifications_remove_classification_from_file(self, file_id: str, **kwargs) -> BoxResponse:
        """Remove classification from a file

        API Endpoint: classifications.remove_classification_from_file
        Namespace: classifications

        Args:
            file_id (str, required): The ID of the file

        Returns:
            BoxResponse: SDK response
        """
        try:
            client = await self._get_client()
            manager = getattr(client, 'classifications', None)
            if manager is None:
                return BoxResponse(success=False, error="Manager 'classifications' not found")
            # Add kwargs to parameters if provided
            if kwargs:
                # Handle additional parameters from kwargs
                pass
            response = await self._run(lambda: manager.remove_classification_from_file(file_id))
            return BoxResponse(success=True, data=response)
        except Exception as e:
            return _failure(e)

    async def shield_information_barriers_get_shield_information_barriers(self, **kwargs) -> BoxResponse:
        """Get all shield information barriers

        API Endpoint: shield_information_barriers.get_shield_information_barriers
        Namespace: shield_information_barriers

        Returns:
            BoxResponse: SDK response
        """
        try:
            client = await self._get_client()
            manager = getattr(client, 'shield_information_barriers', None)
            if manager is None:
                return BoxResponse(success=False, error="Manager 'shield_information_barriers' not found")
            # Add kwargs to parameters if provided
            if kwargs:
                # Handle additional parameters from kwargs
                pass
            response = await self._run(lambda: manager.get_shield_information_barriers())
            return BoxResponse(success=True, data=response)
        except Exception as e:
            return _failure(e)

    async def shield_information_barriers_get_shield_information_barrier_by_id(self, barrier_id: str, **kwargs) -> BoxResponse:
        """Get shield information barrier by ID

        API Endpoint: shield_information_barriers.get_shield_information_barrier_by_id
        Namespace: shield_information_barriers

        Args:
            barrier_id (str, required): The ID of the shield information barrier

        Returns:
            BoxResponse: SDK response
        """
        try:
            client = await self._get_client()
            manager = getattr(client, 'shield_information_barriers', None)
            if manager is None:
                return BoxResponse(success=False, error="Manager 'shield_information_barriers' not found")
            # Add kwargs to parameters if provided
            if kwargs:
                # Handle additional parameters from kwargs
                pass
            response = await self._run(lambda: manager.get_shield_information_barrier_by_id(barrier_id))
            return BoxResponse(success=True, data=response)
        except Exception as e:
            return _failure(e)

    async def shield_information_barriers_create_shield_information_barrier(self, enterprise: str, type: str, **kwargs) -> BoxResponse:
        """Create a shield information barrier

        API Endpoint: shield_information_barriers.create_shield_information_barrier
        Namespace: shield_information_barriers

        Args:
            enterprise (str, required): Enterprise ID
            type (str, required): Barrier type

        Returns:
            BoxResponse: SDK response
        """
        try:
            client = await self._get_client()
            manager = getattr(client, 'shield_information_barriers', None)
            if manager is None:
                return BoxResponse(success=False, error="Manager 'shield_information_barriers' not found")
            # Add kwargs to parameters if provided
            if kwargs:
                # Handle additional parameters from kwargs
                pass
            response = await self._run(lambda: manager.create_shield_information_barrier(enterprise, type))
            return BoxResponse(success=True, data=response)
        except Exception as e:
            return _failure(e)

    async def shield_information_barriers_update_shield_information_barrier_status(self, barrier_id: str, status: str, **kwargs) -> BoxResponse:
        """Update shield information barrier status

        API Endpoint: shield_information_barriers.update_shield_information_barrier_status
        Namespace: shield_information_barriers

        Args:
            barrier_id (str, required): The ID of the shield information barrier
            status (str, required): New status

        Returns:
            BoxResponse: SDK response
        """
        try:
            client = await self._get_client()
            manager = getattr(client, 'shield_information_barriers', None)
            if manager is None:
                return BoxResponse(success=False, error="Manager 'shield_information_barriers' not found")
            # Add kwargs to parameters if provided
            if kwargs:
                # Handle additional parameters from kwargs
                pass
            response = await self._run(lambda: manager.update_shield_information_barrier_status(barrier_id, status))
            return BoxResponse(success=True, data=response)
        except Exception as e:
            return _failure(e)

    async def sign_requests_create_sign_request(self, source_files: List[str], signers: List[str], **kwargs) -> BoxResponse:
        """Create a sign request

        API Endpoint: sign_requests.create_sign_request
        Namespace: sign_requests

        Args:
            source_files (List[str], required): List of file IDs to sign
            signers (List[str], required): List of signer information

        Returns:
            BoxResponse: SDK response
        """
        try:
            client = await self._get_client()
            manager = getattr(client, 'sign_requests', None)
            if manager is None:
                return BoxResponse(success=False, error="Manager 'sign_requests' not found")
            # Add kwargs to parameters if provided
            if kwargs:
                # Handle additional parameters from kwargs
                pass
            response = await self._run(lambda: manager.create_sign_request(source_files, signers))
            return BoxResponse(success=True, data=response)
        except Exception as e:
            return _failure(e)

    async def sign_requests_get_sign_requests(self, **kwargs) -> BoxResponse:
        """Get all sign requests

        API Endpoint: sign_requests.get_sign_requests
        Namespace: sign_requests

        Returns:
            BoxResponse: SDK response
        """
        try:
            client = await self._get_client()
            manager = getattr(client, 'sign_requests', None)
            if manager is None:
                return BoxResponse(success=False, error="Manager 'sign_requests' not found")
            # Add kwargs to parameters if provided
            if kwargs:
                # Handle additional parameters from kwargs
                pass
            response = await self._run(lambda: manager.get_sign_requests())
            return BoxResponse(success=True, data=response)
        except Exception as e:
            return _failure(e)

    async def sign_requests_get_sign_request_by_id(self, sign_request_id: str, **kwargs) -> BoxResponse:
        """Get sign request information by ID

        API Endpoint: sign_requests.get_sign_request_by_id
        Namespace: sign_requests

        Args:
            sign_request_id (str, required): The ID of the sign request

        Returns:
            BoxResponse: SDK response
        """
        try:
            client = await self._get_client()
            manager = getattr(client, 'sign_requests', None)
            if manager is None:
                return BoxResponse(success=False, error="Manager 'sign_requests' not found")
            # Add kwargs to parameters if provided
            if kwargs:
                # Handle additional parameters from kwargs
                pass
            response = await self._run(lambda: manager.get_sign_request_by_id(sign_request_id))
            return BoxResponse(success=True, data=response)
        except Exception as e:
            return _failure(e)

    async def sign_requests_cancel_sign_request(self, sign_request_id: str, **kwargs) -> BoxResponse:
        """Cancel a sign request

        API Endpoint: sign_requests.cancel_sign_request
        Namespace: sign_requests

        Args:
            sign_request_id (str, required): The ID of the sign request

        Returns:
            BoxResponse: SDK response
        """
        try:
            client = await self._get_client()
            manager = getattr(client, 'sign_requests', None)
            if manager is None:
                return BoxResponse(success=False, error="Manager 'sign_requests' not found")
            # Add kwargs to parameters if provided
            if kwargs:
                # Handle additional parameters from kwargs
                pass
            response = await self._run(lambda: manager.cancel_sign_request(sign_request_id))
            return BoxResponse(success=True, data=response)
        except Exception as e:
            return _failure(e)

    async def sign_requests_resend_sign_request(self, sign_request_id: str, **kwargs) -> BoxResponse:
        """Resend a sign request

        API Endpoint: sign_requests.resend_sign_request
        Namespace: sign_requests

        Args:
            sign_request_id (str, required): The ID of the sign request

        Returns:
            BoxResponse: SDK response
        """
        try:
            client = await self._get_client()
            manager = getattr(client, 'sign_requests', None)
            if manager is None:
                return BoxResponse(success=False, error="Manager 'sign_requests' not found")
            # Add kwargs to parameters if provided
            if kwargs:
                # Handle additional parameters from kwargs
                pass
            response = await self._run(lambda: manager.resend_sign_request(sign_request_id))
            return BoxResponse(success=True, data=response)
        except Exception as e:
            return _failure(e)

    async def workflows_get_workflows(self, **kwargs) -> BoxResponse:
        """Get all workflows

        API Endpoint: workflows.get_workflows
        Namespace: workflows

        Returns:
            BoxResponse: SDK response
        """
        try:
            client = await self._get_client()
            manager = getattr(client, 'workflows', None)
            if manager is None:
                return BoxResponse(success=False, error="Manager 'workflows' not found")
            # Add kwargs to parameters if provided
            if kwargs:
                # Handle additional parameters from kwargs
                pass
            response = await self._run(lambda: manager.get_workflows())
            return BoxResponse(success=True, data=response)
        except Exception as e:
            return _failure(e)

    async def workflows_start_workflow(self, workflow_id: str, files: List[str], folder: str, **kwargs) -> BoxResponse:
        """Start a workflow

        API Endpoint: workflows.start_workflow
        Namespace: workflows

        Args:
            workflow_id (str, required): The ID of the workflow
            files (List[str], required): List of file IDs to process
            folder (str, required): Folder ID for the workflow

        Returns:
            BoxResponse: SDK response
        """
        try:
            client = await self._get_client()
            manager = getattr(client, 'workflows', None)
            if manager is None:
                return BoxResponse(success=False, error="Manager 'workflows' not found")
            # Add kwargs to parameters if provided
            if kwargs:
                # Handle additional parameters from kwargs
                pass
            response = await self._run(lambda: manager.start_workflow(workflow_id, files, folder))
            return BoxResponse(success=True, data=response)
        except Exception as e:
            return _failure(e)

    async def metadata_templates_get_metadata_templates(self, scope: Optional[str] = None, **kwargs) -> BoxResponse:
        """Get all metadata templates

        API Endpoint: metadata_templates.get_metadata_templates
        Namespace: metadata_templates

        Args:
            scope (str, optional): Template scope

        Returns:
            BoxResponse: SDK response
        """
        try:
            client = await self._get_client()
            manager = getattr(client, 'metadata_templates', None)
            if manager is None:
                return BoxResponse(success=False, error="Manager 'metadata_templates' not found")
            # Add kwargs to parameters if provided
            if kwargs:
                # Handle additional parameters from kwargs
                pass
            response = await self._run(lambda: manager.get_metadata_templates(scope=scope))
            return BoxResponse(success=True, data=response)
        except Exception as e:
            return _failure(e)

    async def metadata_templates_get_enterprise_templates(
        self, *, marker: str | None = None, limit: int | None = None,
    ) -> BoxResponse:
        """One page of the metadata templates of this view's enterprise (``GET /metadata_templates/enterprise``).

        Args:
            marker (str, optional): Where the page starts (the last page's ``next_marker``)
            limit (int, optional): The most templates on a page; Box takes at most 1000

        Returns:
            BoxResponse: SDK response
        """
        try:
            client = await self._get_client()
            params: dict[str, object] = {}
            if marker is not None:
                params['marker'] = marker
            if limit is not None:
                params['limit'] = limit
            response = await self._run(lambda: client.metadata_templates.get_enterprise_metadata_templates(**params))
            return BoxResponse(success=True, data=response)
        except Exception as e:
            return _failure(e)

    async def metadata_templates_get_metadata_template(self, scope: str, template_key: str, **kwargs) -> BoxResponse:
        """Get a specific metadata template

        API Endpoint: metadata_templates.get_metadata_template
        Namespace: metadata_templates

        Args:
            scope (str, required): Template scope
            template_key (str, required): Template key

        Returns:
            BoxResponse: SDK response
        """
        try:
            client = await self._get_client()
            manager = getattr(client, 'metadata_templates', None)
            if manager is None:
                return BoxResponse(success=False, error="Manager 'metadata_templates' not found")
            # Add kwargs to parameters if provided
            if kwargs:
                # Handle additional parameters from kwargs
                pass
            response = await self._run(lambda: manager.get_metadata_template(scope, template_key))
            return BoxResponse(success=True, data=response)
        except Exception as e:
            return _failure(e)

    async def metadata_templates_create_metadata_template(self, scope: str, template_key: str, display_name: str, fields: List[Dict], **kwargs) -> BoxResponse:
        """Create a metadata template

        API Endpoint: metadata_templates.create_metadata_template
        Namespace: metadata_templates

        Args:
            scope (str, required): Template scope
            template_key (str, required): Template key
            display_name (str, required): Display name
            fields (List[Dict], required): Template fields

        Returns:
            BoxResponse: SDK response
        """
        try:
            client = await self._get_client()
            manager = getattr(client, 'metadata_templates', None)
            if manager is None:
                return BoxResponse(success=False, error="Manager 'metadata_templates' not found")
            # Add kwargs to parameters if provided
            if kwargs:
                # Handle additional parameters from kwargs
                pass
            response = await self._run(lambda: manager.create_metadata_template(scope, template_key, display_name, fields))
            return BoxResponse(success=True, data=response)
        except Exception as e:
            return _failure(e)

    async def metadata_templates_update_metadata_template(self, scope: str, template_key: str, operations: List[Dict], **kwargs) -> BoxResponse:
        """Update a metadata template

        API Endpoint: metadata_templates.update_metadata_template
        Namespace: metadata_templates

        Args:
            scope (str, required): Template scope
            template_key (str, required): Template key
            operations (List[Dict], required): Update operations

        Returns:
            BoxResponse: SDK response
        """
        try:
            client = await self._get_client()
            manager = getattr(client, 'metadata_templates', None)
            if manager is None:
                return BoxResponse(success=False, error="Manager 'metadata_templates' not found")
            # Add kwargs to parameters if provided
            if kwargs:
                # Handle additional parameters from kwargs
                pass
            response = await self._run(lambda: manager.update_metadata_template(scope, template_key, operations))
            return BoxResponse(success=True, data=response)
        except Exception as e:
            return _failure(e)

    async def metadata_templates_delete_metadata_template(self, scope: str, template_key: str, **kwargs) -> BoxResponse:
        """Delete a metadata template

        API Endpoint: metadata_templates.delete_metadata_template
        Namespace: metadata_templates

        Args:
            scope (str, required): Template scope
            template_key (str, required): Template key

        Returns:
            BoxResponse: SDK response
        """
        try:
            client = await self._get_client()
            manager = getattr(client, 'metadata_templates', None)
            if manager is None:
                return BoxResponse(success=False, error="Manager 'metadata_templates' not found")
            # Add kwargs to parameters if provided
            if kwargs:
                # Handle additional parameters from kwargs
                pass
            response = await self._run(lambda: manager.delete_metadata_template(scope, template_key))
            return BoxResponse(success=True, data=response)
        except Exception as e:
            return _failure(e)

    async def metadata_create_file_metadata(self, file_id: str, scope: str, template_key: str, metadata: Dict[str, str], **kwargs) -> BoxResponse:
        """Create metadata on a file

        API Endpoint: metadata.create_file_metadata
        Namespace: metadata

        Args:
            file_id (str, required): The ID of the file
            scope (str, required): Metadata scope
            template_key (str, required): Template key
            metadata (Dict[str, str], required): Metadata values

        Returns:
            BoxResponse: SDK response
        """
        try:
            client = await self._get_client()
            manager = getattr(client, 'metadata', None)
            if manager is None:
                return BoxResponse(success=False, error="Manager 'metadata' not found")
            # Add kwargs to parameters if provided
            if kwargs:
                # Handle additional parameters from kwargs
                pass
            response = await self._run(lambda: manager.create_file_metadata(file_id, scope, template_key, metadata))
            return BoxResponse(success=True, data=response)
        except Exception as e:
            return _failure(e)

    async def metadata_get_file_metadata(self, file_id: str, scope: str, template_key: str, **kwargs) -> BoxResponse:
        """Get metadata on a file

        API Endpoint: metadata.get_file_metadata
        Namespace: metadata

        Args:
            file_id (str, required): The ID of the file
            scope (str, required): Metadata scope
            template_key (str, required): Template key

        Returns:
            BoxResponse: SDK response
        """
        try:
            client = await self._get_client()
            manager = getattr(client, 'metadata', None)
            if manager is None:
                return BoxResponse(success=False, error="Manager 'metadata' not found")
            # Add kwargs to parameters if provided
            if kwargs:
                # Handle additional parameters from kwargs
                pass
            response = await self._run(lambda: manager.get_file_metadata(file_id, scope, template_key))
            return BoxResponse(success=True, data=response)
        except Exception as e:
            return _failure(e)

    async def metadata_update_file_metadata(self, file_id: str, scope: str, template_key: str, operations: List[Dict], **kwargs) -> BoxResponse:
        """Update metadata on a file

        API Endpoint: metadata.update_file_metadata
        Namespace: metadata

        Args:
            file_id (str, required): The ID of the file
            scope (str, required): Metadata scope
            template_key (str, required): Template key
            operations (List[Dict], required): Update operations

        Returns:
            BoxResponse: SDK response
        """
        try:
            client = await self._get_client()
            manager = getattr(client, 'metadata', None)
            if manager is None:
                return BoxResponse(success=False, error="Manager 'metadata' not found")
            # Add kwargs to parameters if provided
            if kwargs:
                # Handle additional parameters from kwargs
                pass
            response = await self._run(lambda: manager.update_file_metadata(file_id, scope, template_key, operations))
            return BoxResponse(success=True, data=response)
        except Exception as e:
            return _failure(e)

    async def metadata_delete_file_metadata(self, file_id: str, scope: str, template_key: str, **kwargs) -> BoxResponse:
        """Delete metadata from a file

        API Endpoint: metadata.delete_file_metadata
        Namespace: metadata

        Args:
            file_id (str, required): The ID of the file
            scope (str, required): Metadata scope
            template_key (str, required): Template key

        Returns:
            BoxResponse: SDK response
        """
        try:
            client = await self._get_client()
            manager = getattr(client, 'metadata', None)
            if manager is None:
                return BoxResponse(success=False, error="Manager 'metadata' not found")
            # Add kwargs to parameters if provided
            if kwargs:
                # Handle additional parameters from kwargs
                pass
            response = await self._run(lambda: manager.delete_file_metadata(file_id, scope, template_key))
            return BoxResponse(success=True, data=response)
        except Exception as e:
            return _failure(e)

    async def metadata_get_all_file_metadata(self, file_id: str, **kwargs) -> BoxResponse:
        """Get all metadata on a file

        API Endpoint: metadata.get_all_file_metadata
        Namespace: metadata

        Args:
            file_id (str, required): The ID of the file

        Returns:
            BoxResponse: SDK response
        """
        try:
            client = await self._get_client()
            manager = getattr(client, 'metadata', None)
            if manager is None:
                return BoxResponse(success=False, error="Manager 'metadata' not found")
            # Add kwargs to parameters if provided
            if kwargs:
                # Handle additional parameters from kwargs
                pass
            response = await self._run(lambda: manager.get_all_file_metadata(file_id))
            return BoxResponse(success=True, data=response)
        except Exception as e:
            return _failure(e)

    async def metadata_create_folder_metadata(self, folder_id: str, scope: str, template_key: str, metadata: Dict[str, str], **kwargs) -> BoxResponse:
        """Create metadata on a folder

        API Endpoint: metadata.create_folder_metadata
        Namespace: metadata

        Args:
            folder_id (str, required): The ID of the folder
            scope (str, required): Metadata scope
            template_key (str, required): Template key
            metadata (Dict[str, str], required): Metadata values

        Returns:
            BoxResponse: SDK response
        """
        try:
            client = await self._get_client()
            manager = getattr(client, 'metadata', None)
            if manager is None:
                return BoxResponse(success=False, error="Manager 'metadata' not found")
            # Add kwargs to parameters if provided
            if kwargs:
                # Handle additional parameters from kwargs
                pass
            response = await self._run(lambda: manager.create_folder_metadata(folder_id, scope, template_key, metadata))
            return BoxResponse(success=True, data=response)
        except Exception as e:
            return _failure(e)

    async def metadata_get_folder_metadata(self, folder_id: str, scope: str, template_key: str, **kwargs) -> BoxResponse:
        """Get metadata on a folder

        API Endpoint: metadata.get_folder_metadata
        Namespace: metadata

        Args:
            folder_id (str, required): The ID of the folder
            scope (str, required): Metadata scope
            template_key (str, required): Template key

        Returns:
            BoxResponse: SDK response
        """
        try:
            client = await self._get_client()
            manager = getattr(client, 'metadata', None)
            if manager is None:
                return BoxResponse(success=False, error="Manager 'metadata' not found")
            # Add kwargs to parameters if provided
            if kwargs:
                # Handle additional parameters from kwargs
                pass
            response = await self._run(lambda: manager.get_folder_metadata(folder_id, scope, template_key))
            return BoxResponse(success=True, data=response)
        except Exception as e:
            return _failure(e)

    async def metadata_cascade_policies_create_metadata_cascade_policy(self, folder_id: str, scope: str, template_key: str, **kwargs) -> BoxResponse:
        """Create a metadata cascade policy

        API Endpoint: metadata_cascade_policies.create_metadata_cascade_policy
        Namespace: metadata_cascade_policies

        Args:
            folder_id (str, required): The ID of the folder
            scope (str, required): Metadata scope
            template_key (str, required): Template key

        Returns:
            BoxResponse: SDK response
        """
        try:
            client = await self._get_client()
            manager = getattr(client, 'metadata_cascade_policies', None)
            if manager is None:
                return BoxResponse(success=False, error="Manager 'metadata_cascade_policies' not found")
            # Add kwargs to parameters if provided
            if kwargs:
                # Handle additional parameters from kwargs
                pass
            response = await self._run(lambda: manager.create_metadata_cascade_policy(folder_id, scope, template_key))
            return BoxResponse(success=True, data=response)
        except Exception as e:
            return _failure(e)

    async def metadata_cascade_policies_get_metadata_cascade_policies(self, folder_id: str, **kwargs) -> BoxResponse:
        """Get metadata cascade policies for a folder

        API Endpoint: metadata_cascade_policies.get_metadata_cascade_policies
        Namespace: metadata_cascade_policies

        Args:
            folder_id (str, required): The ID of the folder

        Returns:
            BoxResponse: SDK response
        """
        try:
            client = await self._get_client()
            manager = getattr(client, 'metadata_cascade_policies', None)
            if manager is None:
                return BoxResponse(success=False, error="Manager 'metadata_cascade_policies' not found")
            # Add kwargs to parameters if provided
            if kwargs:
                # Handle additional parameters from kwargs
                pass
            response = await self._run(lambda: manager.get_metadata_cascade_policies(folder_id))
            return BoxResponse(success=True, data=response)
        except Exception as e:
            return _failure(e)

    async def metadata_cascade_policies_get_metadata_cascade_policy(self, policy_id: str, **kwargs) -> BoxResponse:
        """Get a metadata cascade policy by ID

        API Endpoint: metadata_cascade_policies.get_metadata_cascade_policy
        Namespace: metadata_cascade_policies

        Args:
            policy_id (str, required): The ID of the cascade policy

        Returns:
            BoxResponse: SDK response
        """
        try:
            client = await self._get_client()
            manager = getattr(client, 'metadata_cascade_policies', None)
            if manager is None:
                return BoxResponse(success=False, error="Manager 'metadata_cascade_policies' not found")
            # Add kwargs to parameters if provided
            if kwargs:
                # Handle additional parameters from kwargs
                pass
            response = await self._run(lambda: manager.get_metadata_cascade_policy(policy_id))
            return BoxResponse(success=True, data=response)
        except Exception as e:
            return _failure(e)

    async def metadata_cascade_policies_delete_metadata_cascade_policy(self, policy_id: str, **kwargs) -> BoxResponse:
        """Delete a metadata cascade policy

        API Endpoint: metadata_cascade_policies.delete_metadata_cascade_policy
        Namespace: metadata_cascade_policies

        Args:
            policy_id (str, required): The ID of the cascade policy

        Returns:
            BoxResponse: SDK response
        """
        try:
            client = await self._get_client()
            manager = getattr(client, 'metadata_cascade_policies', None)
            if manager is None:
                return BoxResponse(success=False, error="Manager 'metadata_cascade_policies' not found")
            # Add kwargs to parameters if provided
            if kwargs:
                # Handle additional parameters from kwargs
                pass
            response = await self._run(lambda: manager.delete_metadata_cascade_policy(policy_id))
            return BoxResponse(success=True, data=response)
        except Exception as e:
            return _failure(e)

    async def metadata_cascade_policies_force_apply_metadata_cascade_policy(self, policy_id: str, **kwargs) -> BoxResponse:
        """Force apply a metadata cascade policy

        API Endpoint: metadata_cascade_policies.force_apply_metadata_cascade_policy
        Namespace: metadata_cascade_policies

        Args:
            policy_id (str, required): The ID of the cascade policy

        Returns:
            BoxResponse: SDK response
        """
        try:
            client = await self._get_client()
            manager = getattr(client, 'metadata_cascade_policies', None)
            if manager is None:
                return BoxResponse(success=False, error="Manager 'metadata_cascade_policies' not found")
            # Add kwargs to parameters if provided
            if kwargs:
                # Handle additional parameters from kwargs
                pass
            response = await self._run(lambda: manager.force_apply_metadata_cascade_policy(policy_id))
            return BoxResponse(success=True, data=response)
        except Exception as e:
            return _failure(e)

    async def events_get_events(
        self,
        stream_type: Optional[str] = None,
        stream_position: Optional[str] = None,
        limit: Optional[int] = None,
        event_type: Optional[List[str]] = None,
        created_after: Optional[str] = None,
        created_before: Optional[str] = None,
        **kwargs,
    ) -> BoxResponse:
        """Get events for the current user or enterprise

        API Endpoint: events.get_events
        Namespace: events

        Args:
            stream_type (str, optional): Type of event stream (e.g. 'all', 'changes', 'admin_logs', 'admin_logs_streaming')
            stream_position (str, optional): Starting position in stream
            limit (int, optional): Max number of events to return per page
            event_type (List[str], optional): Filter by event type(s). Only used with stream_type
                'admin_logs' or 'admin_logs_streaming'.
            created_after (str, optional): Lower bound date/time (ISO 8601). Only used with stream_type 'admin_logs'.
            created_before (str, optional): Upper bound date/time (ISO 8601). Only used with stream_type 'admin_logs'.

        Returns:
            BoxResponse: SDK response
        """
        try:
            client = await self._get_client()
            manager = getattr(client, 'events', None)
            if manager is None:
                return BoxResponse(success=False, error="Manager 'events' not found")
            response = await self._run(
                lambda: manager.get_events(
                    stream_type=stream_type,
                    stream_position=stream_position,
                    limit=limit,
                    event_type=event_type,
                    created_after=created_after,
                    created_before=created_before,
                ),
            )
            return BoxResponse(success=True, data=response)
        except Exception as e:
            return _failure(e)

    async def events_get_events_with_long_polling(self, stream_type: Optional[str] = None, stream_position: Optional[str] = None, **kwargs) -> BoxResponse:
        """Get events using long polling

        API Endpoint: events.get_events_with_long_polling
        Namespace: events

        Args:
            stream_type (str, optional): Type of event stream
            stream_position (str, optional): Starting position in stream

        Returns:
            BoxResponse: SDK response
        """
        try:
            client = await self._get_client()
            manager = getattr(client, 'events', None)
            if manager is None:
                return BoxResponse(success=False, error="Manager 'events' not found")
            # Add kwargs to parameters if provided
            if kwargs:
                # Handle additional parameters from kwargs
                pass
            response = await self._run(lambda: manager.get_events_with_long_polling(stream_type=stream_type, stream_position=stream_position))
            return BoxResponse(success=True, data=response)
        except Exception as e:
            return _failure(e)

    async def enterprise_events_get_enterprise_events(self, stream_type: Optional[str] = None, created_after: Optional[str] = None, created_before: Optional[str] = None, **kwargs) -> BoxResponse:
        """Get enterprise events

        API Endpoint: enterprise_events.get_enterprise_events
        Namespace: enterprise_events

        Args:
            stream_type (str, optional): Type of event stream
            created_after (str, optional): Events created after this time
            created_before (str, optional): Events created before this time

        Returns:
            BoxResponse: SDK response
        """
        try:
            client = await self._get_client()
            manager = getattr(client, 'enterprise_events', None)
            if manager is None:
                return BoxResponse(success=False, error="Manager 'enterprise_events' not found")
            # Add kwargs to parameters if provided
            if kwargs:
                # Handle additional parameters from kwargs
                pass
            response = await self._run(lambda: manager.get_enterprise_events(stream_type=stream_type, created_after=created_after, created_before=created_before))
            return BoxResponse(success=True, data=response)
        except Exception as e:
            return _failure(e)

    async def collections_get_collections(self, **kwargs) -> BoxResponse:
        """Get all collections

        API Endpoint: collections.get_collections
        Namespace: collections

        Returns:
            BoxResponse: SDK response
        """
        try:
            client = await self._get_client()
            manager = getattr(client, 'collections', None)
            if manager is None:
                return BoxResponse(success=False, error="Manager 'collections' not found")
            # Add kwargs to parameters if provided
            if kwargs:
                # Handle additional parameters from kwargs
                pass
            response = await self._run(lambda: manager.get_collections())
            return BoxResponse(success=True, data=response)
        except Exception as e:
            return _failure(e)

    async def collections_get_collection_items(self, collection_id: str, **kwargs) -> BoxResponse:
        """Get items in a collection

        API Endpoint: collections.get_collection_items
        Namespace: collections

        Args:
            collection_id (str, required): The ID of the collection

        Returns:
            BoxResponse: SDK response
        """
        try:
            client = await self._get_client()
            manager = getattr(client, 'collections', None)
            if manager is None:
                return BoxResponse(success=False, error="Manager 'collections' not found")
            # Add kwargs to parameters if provided
            if kwargs:
                # Handle additional parameters from kwargs
                pass
            response = await self._run(lambda: manager.get_collection_items(collection_id))
            return BoxResponse(success=True, data=response)
        except Exception as e:
            return _failure(e)

    async def collections_add_to_collection(self, collection_id: str, item_id: str, item_type: str, **kwargs) -> BoxResponse:
        """Add an item to a collection

        API Endpoint: collections.add_to_collection
        Namespace: collections

        Args:
            collection_id (str, required): The ID of the collection
            item_id (str, required): The ID of the item to add
            item_type (str, required): Type: 'file' or 'folder'

        Returns:
            BoxResponse: SDK response
        """
        try:
            client = await self._get_client()
            manager = getattr(client, 'collections', None)
            if manager is None:
                return BoxResponse(success=False, error="Manager 'collections' not found")
            # Add kwargs to parameters if provided
            if kwargs:
                # Handle additional parameters from kwargs
                pass
            response = await self._run(lambda: manager.add_to_collection(collection_id, item_id, item_type))
            return BoxResponse(success=True, data=response)
        except Exception as e:
            return _failure(e)

    async def collections_remove_from_collection(self, collection_id: str, item_id: str, item_type: str, **kwargs) -> BoxResponse:
        """Remove an item from a collection

        API Endpoint: collections.remove_from_collection
        Namespace: collections

        Args:
            collection_id (str, required): The ID of the collection
            item_id (str, required): The ID of the item to remove
            item_type (str, required): Type: 'file' or 'folder'

        Returns:
            BoxResponse: SDK response
        """
        try:
            client = await self._get_client()
            manager = getattr(client, 'collections', None)
            if manager is None:
                return BoxResponse(success=False, error="Manager 'collections' not found")
            # Add kwargs to parameters if provided
            if kwargs:
                # Handle additional parameters from kwargs
                pass
            response = await self._run(lambda: manager.remove_from_collection(collection_id, item_id, item_type))
            return BoxResponse(success=True, data=response)
        except Exception as e:
            return _failure(e)

    async def terms_of_service_get_terms_of_service(self, **kwargs) -> BoxResponse:
        """Get all terms of service

        API Endpoint: terms_of_service.get_terms_of_service
        Namespace: terms_of_service

        Returns:
            BoxResponse: SDK response
        """
        try:
            client = await self._get_client()
            manager = getattr(client, 'terms_of_service', None)
            if manager is None:
                return BoxResponse(success=False, error="Manager 'terms_of_service' not found")
            # Add kwargs to parameters if provided
            if kwargs:
                # Handle additional parameters from kwargs
                pass
            response = await self._run(lambda: manager.get_terms_of_service())
            return BoxResponse(success=True, data=response)
        except Exception as e:
            return _failure(e)

    async def terms_of_service_get_terms_of_service_by_id(self, tos_id: str, **kwargs) -> BoxResponse:
        """Get terms of service by ID

        API Endpoint: terms_of_service.get_terms_of_service_by_id
        Namespace: terms_of_service

        Args:
            tos_id (str, required): The ID of the terms of service

        Returns:
            BoxResponse: SDK response
        """
        try:
            client = await self._get_client()
            manager = getattr(client, 'terms_of_service', None)
            if manager is None:
                return BoxResponse(success=False, error="Manager 'terms_of_service' not found")
            # Add kwargs to parameters if provided
            if kwargs:
                # Handle additional parameters from kwargs
                pass
            response = await self._run(lambda: manager.get_terms_of_service_by_id(tos_id))
            return BoxResponse(success=True, data=response)
        except Exception as e:
            return _failure(e)

    async def terms_of_service_create_terms_of_service_user_status(self, tos_id: str, user_id: str, is_accepted: bool, **kwargs) -> BoxResponse:
        """Create terms of service user status

        API Endpoint: terms_of_service.create_terms_of_service_user_status
        Namespace: terms_of_service

        Args:
            tos_id (str, required): The ID of the terms of service
            user_id (str, required): The ID of the user
            is_accepted (bool, required): Whether terms are accepted

        Returns:
            BoxResponse: SDK response
        """
        try:
            client = await self._get_client()
            manager = getattr(client, 'terms_of_service', None)
            if manager is None:
                return BoxResponse(success=False, error="Manager 'terms_of_service' not found")
            # Add kwargs to parameters if provided
            if kwargs:
                # Handle additional parameters from kwargs
                pass
            response = await self._run(lambda: manager.create_terms_of_service_user_status(tos_id, user_id, is_accepted))
            return BoxResponse(success=True, data=response)
        except Exception as e:
            return _failure(e)

    async def terms_of_service_get_terms_of_service_user_statuses(self, tos_id: str, **kwargs) -> BoxResponse:
        """Get all user statuses for terms of service

        API Endpoint: terms_of_service.get_terms_of_service_user_statuses
        Namespace: terms_of_service

        Args:
            tos_id (str, required): The ID of the terms of service

        Returns:
            BoxResponse: SDK response
        """
        try:
            client = await self._get_client()
            manager = getattr(client, 'terms_of_service', None)
            if manager is None:
                return BoxResponse(success=False, error="Manager 'terms_of_service' not found")
            # Add kwargs to parameters if provided
            if kwargs:
                # Handle additional parameters from kwargs
                pass
            response = await self._run(lambda: manager.get_terms_of_service_user_statuses(tos_id))
            return BoxResponse(success=True, data=response)
        except Exception as e:
            return _failure(e)

    async def terms_of_service_update_terms_of_service_user_status(self, tos_user_status_id: str, is_accepted: bool, **kwargs) -> BoxResponse:
        """Update terms of service user status

        API Endpoint: terms_of_service.update_terms_of_service_user_status
        Namespace: terms_of_service

        Args:
            tos_user_status_id (str, required): The ID of the terms of service user status
            is_accepted (bool, required): Whether terms are accepted

        Returns:
            BoxResponse: SDK response
        """
        try:
            client = await self._get_client()
            manager = getattr(client, 'terms_of_service', None)
            if manager is None:
                return BoxResponse(success=False, error="Manager 'terms_of_service' not found")
            # Add kwargs to parameters if provided
            if kwargs:
                # Handle additional parameters from kwargs
                pass
            response = await self._run(lambda: manager.update_terms_of_service_user_status(tos_user_status_id, is_accepted))
            return BoxResponse(success=True, data=response)
        except Exception as e:
            return _failure(e)

    async def collaboration_allowlist_get_collaboration_allowlist_entries(self, **kwargs) -> BoxResponse:
        """Get all collaboration allowlist entries

        API Endpoint: collaboration_allowlist.get_collaboration_allowlist_entries
        Namespace: collaboration_allowlist

        Returns:
            BoxResponse: SDK response
        """
        try:
            client = await self._get_client()
            manager = getattr(client, 'collaboration_allowlist', None)
            if manager is None:
                return BoxResponse(success=False, error="Manager 'collaboration_allowlist' not found")
            # Add kwargs to parameters if provided
            if kwargs:
                # Handle additional parameters from kwargs
                pass
            response = await self._run(lambda: manager.get_collaboration_allowlist_entries())
            return BoxResponse(success=True, data=response)
        except Exception as e:
            return _failure(e)

    async def collaboration_allowlist_create_collaboration_allowlist_entry(self, domain: str, direction: str, **kwargs) -> BoxResponse:
        """Create a collaboration allowlist entry

        API Endpoint: collaboration_allowlist.create_collaboration_allowlist_entry
        Namespace: collaboration_allowlist

        Args:
            domain (str, required): Domain to allowlist
            direction (str, required): Collaboration direction

        Returns:
            BoxResponse: SDK response
        """
        try:
            client = await self._get_client()
            manager = getattr(client, 'collaboration_allowlist', None)
            if manager is None:
                return BoxResponse(success=False, error="Manager 'collaboration_allowlist' not found")
            # Add kwargs to parameters if provided
            if kwargs:
                # Handle additional parameters from kwargs
                pass
            response = await self._run(lambda: manager.create_collaboration_allowlist_entry(domain, direction))
            return BoxResponse(success=True, data=response)
        except Exception as e:
            return _failure(e)

    async def collaboration_allowlist_get_collaboration_allowlist_entry(self, entry_id: str, **kwargs) -> BoxResponse:
        """Get collaboration allowlist entry by ID

        API Endpoint: collaboration_allowlist.get_collaboration_allowlist_entry
        Namespace: collaboration_allowlist

        Args:
            entry_id (str, required): The ID of the allowlist entry

        Returns:
            BoxResponse: SDK response
        """
        try:
            client = await self._get_client()
            manager = getattr(client, 'collaboration_allowlist', None)
            if manager is None:
                return BoxResponse(success=False, error="Manager 'collaboration_allowlist' not found")
            # Add kwargs to parameters if provided
            if kwargs:
                # Handle additional parameters from kwargs
                pass
            response = await self._run(lambda: manager.get_collaboration_allowlist_entry(entry_id))
            return BoxResponse(success=True, data=response)
        except Exception as e:
            return _failure(e)

    async def collaboration_allowlist_delete_collaboration_allowlist_entry(self, entry_id: str, **kwargs) -> BoxResponse:
        """Delete a collaboration allowlist entry

        API Endpoint: collaboration_allowlist.delete_collaboration_allowlist_entry
        Namespace: collaboration_allowlist

        Args:
            entry_id (str, required): The ID of the allowlist entry

        Returns:
            BoxResponse: SDK response
        """
        try:
            client = await self._get_client()
            manager = getattr(client, 'collaboration_allowlist', None)
            if manager is None:
                return BoxResponse(success=False, error="Manager 'collaboration_allowlist' not found")
            # Add kwargs to parameters if provided
            if kwargs:
                # Handle additional parameters from kwargs
                pass
            response = await self._run(lambda: manager.delete_collaboration_allowlist_entry(entry_id))
            return BoxResponse(success=True, data=response)
        except Exception as e:
            return _failure(e)

    async def search_search_for_content(self, query: str, limit: Optional[int] = None, offset: Optional[int] = None, scope: Optional[str] = None, file_extensions: Optional[List[str]] = None, created_at_range: Optional[str] = None, updated_at_range: Optional[str] = None, size_range: Optional[str] = None, owner_user_ids: Optional[List[str]] = None, ancestor_folder_ids: Optional[List[str]] = None, content_types: Optional[List[str]] = None, type: Optional[str] = None, trash_content: Optional[str] = None, mdfilters: Optional[List[Dict]] = None, fields: Optional[str] = None, **kwargs) -> BoxResponse:
        """Search for content with advanced filters

        API Endpoint: search.search_for_content
        Namespace: search

        Args:
            query (str, required): The search query
            limit (int, optional): The maximum number of results
            offset (int, optional): The offset for pagination
            scope (str, optional): Scope to search within
            file_extensions (List[str], optional): File extensions to filter by
            created_at_range (str, optional): Date range for creation
            updated_at_range (str, optional): Date range for updates
            size_range (str, optional): File size range
            owner_user_ids (List[str], optional): Filter by owner user IDs
            ancestor_folder_ids (List[str], optional): Filter by ancestor folder IDs
            content_types (List[str], optional): Filter by content types
            type (str, optional): Item type filter
            trash_content (str, optional): Include trash content
            mdfilters (List[Dict], optional): Metadata filters
            fields (str, optional): Comma-separated list of fields to include

        Returns:
            BoxResponse: SDK response
        """
        try:
            client = await self._get_client()
            manager = getattr(client, 'search', None)
            if manager is None:
                return BoxResponse(success=False, error="Manager 'search' not found")
            # Add kwargs to parameters if provided
            if kwargs:
                # Handle additional parameters from kwargs
                pass
            # The SDK takes every argument by keyword, and its enums for scope and type.
            response = await self._run(lambda: manager.search_for_content(
                query=query, limit=limit, offset=offset, scope=SearchForContentScope(scope) if scope else None,
                file_extensions=file_extensions, created_at_range=created_at_range, updated_at_range=updated_at_range,
                size_range=size_range, owner_user_ids=owner_user_ids, ancestor_folder_ids=ancestor_folder_ids,
                content_types=content_types, type=SearchForContentType(type) if type else None,
                trash_content=trash_content, mdfilters=mdfilters, fields=fields.split(",") if fields else None,
            ))
            return BoxResponse(success=True, data=response)
        except Exception as e:
            return _failure(e)

    async def uploads_upload_file(self, attributes: UploadFileAttributes, file: BinaryIO, **kwargs) -> BoxResponse:
        """Upload a file

        API Endpoint: uploads.upload_file
        Namespace: uploads

        Args:
            attributes (UploadFileAttributes, required): File upload attributes
            file (BinaryIO, required): The file to upload

        Returns:
            BoxResponse: SDK response
        """
        try:
            client = await self._get_client()
            manager = getattr(client, 'uploads', None)
            if manager is None:
                return BoxResponse(success=False, error="Manager 'uploads' not found")
            # Add kwargs to parameters if provided
            if kwargs:
                # Handle additional parameters from kwargs
                pass
            response = await self._run(lambda: manager.upload_file(attributes, file))
            return BoxResponse(success=True, data=response)
        except Exception as e:
            return _failure(e)

    async def uploads_upload_file_version(self, file_id: str, file: BinaryIO, **kwargs) -> BoxResponse:
        """Upload a new version of a file

        API Endpoint: uploads.upload_file_version
        Namespace: uploads

        Args:
            file_id (str, required): The ID of the file
            file (BinaryIO, required): The new file version

        Returns:
            BoxResponse: SDK response
        """
        try:
            client = await self._get_client()
            manager = getattr(client, 'uploads', None)
            if manager is None:
                return BoxResponse(success=False, error="Manager 'uploads' not found")
            # Add kwargs to parameters if provided
            if kwargs:
                # Handle additional parameters from kwargs
                pass
            response = await self._run(lambda: manager.upload_file_version(file_id, file))
            return BoxResponse(success=True, data=response)
        except Exception as e:
            return _failure(e)

    async def uploads_preflight_file_upload_check(self, name: str, size: int, parent: PreflightFileUploadCheckParent, **kwargs) -> BoxResponse:
        """Check if file can be uploaded

        API Endpoint: uploads.preflight_file_upload_check
        Namespace: uploads

        Args:
            name (str, required): The name of the file
            size (int, required): The size of the file
            parent (PreflightFileUploadCheckParent, required): The parent folder

        Returns:
            BoxResponse: SDK response
        """
        try:
            client = await self._get_client()
            manager = getattr(client, 'uploads', None)
            if manager is None:
                return BoxResponse(success=False, error="Manager 'uploads' not found")
            # Add kwargs to parameters if provided
            if kwargs:
                # Handle additional parameters from kwargs
                pass
            response = await self._run(lambda: manager.preflight_file_upload_check(name, size, parent))
            return BoxResponse(success=True, data=response)
        except Exception as e:
            return _failure(e)

    async def uploads_create_upload_session(self, folder_id: str, file_size: int, file_name: str, **kwargs) -> BoxResponse:
        """Create an upload session for large files

        API Endpoint: uploads.create_upload_session
        Namespace: uploads

        Args:
            folder_id (str, required): The ID of the folder
            file_size (int, required): The size of the file
            file_name (str, required): The name of the file

        Returns:
            BoxResponse: SDK response
        """
        try:
            client = await self._get_client()
            manager = getattr(client, 'uploads', None)
            if manager is None:
                return BoxResponse(success=False, error="Manager 'uploads' not found")
            # Add kwargs to parameters if provided
            if kwargs:
                # Handle additional parameters from kwargs
                pass
            response = await self._run(lambda: manager.create_upload_session(folder_id, file_size, file_name))
            return BoxResponse(success=True, data=response)
        except Exception as e:
            return _failure(e)

    async def uploads_upload_part(self, upload_session_id: str, part_data: bytes, **kwargs) -> BoxResponse:
        """Upload a part for chunked upload

        API Endpoint: uploads.upload_part
        Namespace: uploads

        Args:
            upload_session_id (str, required): The ID of the upload session
            part_data (bytes, required): Part data to upload

        Returns:
            BoxResponse: SDK response
        """
        try:
            client = await self._get_client()
            manager = getattr(client, 'uploads', None)
            if manager is None:
                return BoxResponse(success=False, error="Manager 'uploads' not found")
            # Add kwargs to parameters if provided
            if kwargs:
                # Handle additional parameters from kwargs
                pass
            response = await self._run(lambda: manager.upload_part(upload_session_id, part_data))
            return BoxResponse(success=True, data=response)
        except Exception as e:
            return _failure(e)

    async def uploads_commit_upload_session(self, upload_session_id: str, parts: List[Dict], **kwargs) -> BoxResponse:
        """Commit an upload session

        API Endpoint: uploads.commit_upload_session
        Namespace: uploads

        Args:
            upload_session_id (str, required): The ID of the upload session
            parts (List[Dict], required): List of uploaded parts

        Returns:
            BoxResponse: SDK response
        """
        try:
            client = await self._get_client()
            manager = getattr(client, 'uploads', None)
            if manager is None:
                return BoxResponse(success=False, error="Manager 'uploads' not found")
            # Add kwargs to parameters if provided
            if kwargs:
                # Handle additional parameters from kwargs
                pass
            response = await self._run(lambda: manager.commit_upload_session(upload_session_id, parts))
            return BoxResponse(success=True, data=response)
        except Exception as e:
            return _failure(e)

    async def uploads_abort_upload_session(self, upload_session_id: str, **kwargs) -> BoxResponse:
        """Abort an upload session

        API Endpoint: uploads.abort_upload_session
        Namespace: uploads

        Args:
            upload_session_id (str, required): The ID of the upload session

        Returns:
            BoxResponse: SDK response
        """
        try:
            client = await self._get_client()
            manager = getattr(client, 'uploads', None)
            if manager is None:
                return BoxResponse(success=False, error="Manager 'uploads' not found")
            # Add kwargs to parameters if provided
            if kwargs:
                # Handle additional parameters from kwargs
                pass
            response = await self._run(lambda: manager.abort_upload_session(upload_session_id))
            return BoxResponse(success=True, data=response)
        except Exception as e:
            return _failure(e)

    async def get_client(self) -> BoxClient:
        """Get the underlying Box client."""
        return await self._get_client()

    def get_sdk_info(self) -> Dict[str, Union[int, bool, List[str], Dict[str, int]]]:
        """Get information about the wrapped SDK methods."""
        manager_methods = [m for m in self.generated_methods if m.get('namespace')]

        namespaces: Dict[str, int] = {}
        for method in self.generated_methods:
            namespace = method.get('namespace') or 'root'
            if namespace not in namespaces:
                namespaces[namespace] = 0
            namespaces[namespace] += 1

        endpoints = [m.get('endpoint') for m in self.generated_methods if m.get('endpoint')]

        return {
            "total_methods": len(self.generated_methods),
            "manager_methods": len(manager_methods),
            "namespaces": namespaces,
            "endpoints": [e for e in endpoints if e is not None],
            "coverage_summary": {
                "core_apis": ["files", "folders", "users", "groups"],
                "collaboration_apis": ["collaborations", "shared_links"],
                "content_apis": ["comments", "tasks", "webhooks", "web_links"],
                "enterprise_apis": ["retention_policies", "legal_hold_policies", "classifications"],
                "advanced_apis": ["shield_information_barriers", "sign_requests", "workflows"],
                "metadata_apis": ["metadata_templates", "metadata", "metadata_cascade_policies"],
                "events_apis": ["events", "enterprise_events"],
                "integration_apis": ["collections", "terms_of_service", "collaboration_allowlist"],
                "search_apis": ["search"],
                "upload_apis": ["uploads"]
            }
        }

    # Helper methods for common Box operations
    async def get_root_folder(self) -> BoxResponse:
        """Get the root folder."""
        try:
            client = await self._get_client()
            response = await self._run(lambda: client.folders.get_folder_by_id("0"))
            return BoxResponse(success=True, data=response)
        except Exception as e:
            return _failure(e)

    async def get_folder_by_id(self, folder_id: str) -> BoxResponse:
        """Get folder by ID."""
        try:
            client = await self._get_client()
            response = await self._run(lambda: client.folders.get_folder_by_id(folder_id))
            return BoxResponse(success=True, data=response)
        except Exception as e:
            return _failure(e)

    async def get_file_by_id(self, file_id: str) -> BoxResponse:
        """Get file by ID."""
        try:
            client = await self._get_client()
            response = await self._run(lambda: client.files.get_file_by_id(file_id))
            return BoxResponse(success=True, data=response)
        except Exception as e:
            return _failure(e)

    async def get_current_user(self) -> BoxResponse:
        """Get current authenticated user."""
        try:
            client = await self._get_client()
            response = await self._run(lambda: client.users.get_user_me())
            return BoxResponse(success=True, data=response)
        except Exception as e:
            return _failure(e)

    # Enterprise Administration Methods
    async def get_enterprise_info(self) -> BoxResponse:
        """Get enterprise information."""
        try:
            client = await self._get_client()
            user = await self._run(lambda: client.users.get_user_me())
            return BoxResponse(success=True, data={"enterprise": getattr(user, 'enterprise', None)})
        except Exception as e:
            return _failure(e)
