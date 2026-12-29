"""Which bearer-token classes the Python services accept, and how routes tell them apart.

Two secrets sign the tokens that reach these services:

* ``jwtSecret`` — user sessions and OAuth/PAT access tokens ("regular" tokens).
* ``scopedJwtSecret`` — service-to-service tokens ("scoped" tokens). The same secret
  also signs single-purpose tokens that belong to Node (password reset, refresh, mail,
  storage, user lookup, ...), so a valid signature alone proves nothing about intent:
  a scoped token is only accepted when it carries one of ``ACCEPTED_SERVICE_SCOPES``,
  and a route only admits it when the route opts in for that scope.
"""

from collections.abc import Mapping
from enum import Enum
from typing import Any, Final, cast

from app.config.constants.service import TokenScopes


class AuthTokenType(str, Enum):
    REGULAR = "regular"
    SCOPED = "scoped"


ScopeLike = TokenScopes | str

ACCEPTED_SERVICE_SCOPES: Final[frozenset[str]] = frozenset(
    {
        TokenScopes.CONNECTOR_SIGNED_URL.value,  # indexing -> connectors record stream
        TokenScopes.RECORD_CONTENT.value,  # query -> connectors ACL-checked record content
        TokenScopes.CONVERSATION_CREATE.value,  # Node Slack service account -> query chat
        TokenScopes.CONVERSATION_PERMISSIONS.value,  # Node share/unshare/view -> query record permissions
        TokenScopes.CONVERSATION_ERASE.value,  # Node erasure job -> query artifact records and blobs (E7)
        TokenScopes.CONVERSATION_FORK.value,  # Node "continue privately" -> query artifact copies (SS3)
        TokenScopes.AGENT_ERASE.value,  # Node agent-erasure sweeper -> query agent tombstone (H5)
        TokenScopes.AGENT_NAMES.value,  # Node usage report and budget notices -> query agent names (WP-51)
        TokenScopes.CAPABILITIES_READ.value,  # Node control plane -> query legacy capability facts (CPD-7)
        TokenScopes.DIRECTORY_READ.value,  # Node control plane -> query team membership (CPD-11)
        TokenScopes.CITATION_VERIFY.value,  # Node citation checks -> query verifier (MEM-V2-CIT-3b)
        TokenScopes.FETCH_CONFIG.value,  # Node scheduled-jobs backfill -> connectors
        TokenScopes.DOCUMENT_PARSE.value,  # indexing -> parsing
        TokenScopes.DOCUMENT_CLASSIFY.value,  # indexing -> extraction
        TokenScopes.ENTITY_USER_WRITE.value,  # Node verified-email change -> connectors graph
        TokenScopes.PUSH_DOOR_CLOSE.value,  # Node account return -> connectors graph
        TokenScopes.PRINCIPAL_ERASE.value,  # Node user and org deletion -> connectors personal instances (C-14), project access; Node project files check, removals only
        TokenScopes.PROJECT_FILES_LEVEL.value,  # Node opening a project -> connectors team levels on its files
        TokenScopes.PROJECT_FILES_GRANT.value,  # Node projects -> connectors: grants on a project's files
        TokenScopes.USER_NODE_ENSURE.value,  # query -> connectors: a new caller's graph user
        TokenScopes.MEMORY_GRAPH.value,  # Node memory reconciliation -> connectors chat-record nodes (memory v2 CHAT-3)
    }
)


# A loaded plug-in provides the scopes (a frozenset) of the routes it adds under this capability.
# shortcut: one plug-in per process can provide it; collect a list when a second one needs to.
PLUGIN_SERVICE_SCOPES: Final = "service_token_scopes"


def accepted_service_scopes() -> frozenset[str]:
    """``ACCEPTED_SERVICE_SCOPES`` plus the scopes the edition's and the loaded plug-ins' routes accept."""
    from app.modules.agents.chat_extension import get_chat_extension
    from app.plugins import get_capability

    of_plugins = cast("frozenset[str]", get_capability(PLUGIN_SERVICE_SCOPES) or frozenset())
    return ACCEPTED_SERVICE_SCOPES | get_chat_extension().extra_service_scopes() | of_plugins


def scope_value(scope: ScopeLike) -> str:
    return scope.value if isinstance(scope, TokenScopes) else scope


def token_scopes(claims: Mapping[str, Any]) -> frozenset[str]:
    """Scopes from the service-token ``scopes`` claim.

    OAuth ``scope``/``oauthScopes`` are deliberately ignored: they grant API access to a
    user's OAuth client and must never be read as service privileges.
    """
    raw: object = claims.get("scopes")
    if not isinstance(raw, list):
        return frozenset()
    return frozenset(scope for scope in cast("list[object]", raw) if isinstance(scope, str))


def is_service_token(user: Mapping[str, Any] | None) -> bool:
    return user is not None and user.get("token_type") == AuthTokenType.SCOPED.value


def token_lacks_scope(user: Mapping[str, Any] | None, scope: ScopeLike) -> bool:
    """Whether the caller is an OAuth access token or PAT that was not granted ``scope``. Sessions and service
    tokens are not restricted here."""
    if user is None or is_service_token(user) or user.get("isOAuth") is not True:
        return False
    return scope_value(scope) not in user.get("oauthScopes", [])


def has_service_scope(user: Mapping[str, Any] | None, *scopes: ScopeLike) -> bool:
    if user is None or not is_service_token(user):
        return False
    wanted = {scope_value(scope) for scope in scopes}
    return bool(token_scopes(user) & wanted)
