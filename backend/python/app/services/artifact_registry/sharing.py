"""Owner-driven sharing of one artifact with users of the same org.

A direct share is a READER ``permission`` edge tagged ``grantedVia:
ARTIFACT_SHARE_GRANT`` (see ``access.py`` for how it coexists with a
conversation grant on the same edge). Every read path (gallery, record stream,
``AccessPolicy.authorize_read``) already accepts a READER edge, so sharing
writes edges and nothing else. Graph access goes through
``IGraphDBProvider`` so this works unchanged on Neo4j and ArangoDB.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

from app.config.constants.arangodb import CollectionNames
from app.models.entities import ArtifactType
from app.services.cache.invalidation_hooks import notify_principals_changed
from app.services.notification.notification_service import event_is_live
from app.services.notification.types import (
    NotificationOrigin,
    NotificationSeverity,
    NotificationType,
)
from app.utils.error_class import log_failure
from app.utils.time_conversion import get_epoch_timestamp_in_ms

from .access import (
    SHARED_VERSION,
    AccessPolicy,
    ArtifactNotFoundError,
    is_direct_share,
    reader_edge,
)
from .gallery import ArtifactDisplayPolicy
from .lineage import parse_provenance
from .models import Actor
from .source_access import neutral_name, shown_names, withheld_versions

if TYPE_CHECKING:
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider
    from app.services.notification.notification_service import NotificationService

_SHARE_EMAIL = "artifact.sharedEmail"

logger = logging.getLogger(__name__)

__all__ = ["MAX_SHARE_TARGETS", "ArtifactSharingService", "InvalidShareTargetError"]

MAX_SHARE_TARGETS = 100
# Recipients of one notice whose name for the file is checked at once.
_NAME_CHECKS = 8


class InvalidShareTargetError(ValueError):
    """A target user does not exist in the actor's org, or there are too many."""


def _user_key_from_edge(edge: dict) -> str | None:
    """Arango returns ``_from: "users/<key>"``; Neo4j returns ``from_id`` plus
    ``from_collection``. Permission edges also come from groups and teams."""
    if edge.get("from_id"):
        return edge["from_id"] if edge.get("from_collection") == CollectionNames.USERS.value else None
    collection, _, key = (edge.get("_from") or "").partition("/")
    return key if collection == CollectionNames.USERS.value and key else None


@dataclass(frozen=True)
class Standing:
    """How somebody has an artifact: as its owner or, for one that was given to them, from whom and since when."""

    own: bool
    shared_by: str | None = None
    shared_at: int | None = None


class ArtifactSharingService:
    def __init__(
        self, graph: IGraphDBProvider, notification_service: NotificationService | None = None
    ) -> None:
        self._graph = graph
        self._access = AccessPolicy(graph)
        self._notifications = notification_service

    async def list_members(self, actor: Actor, artifact_id: str) -> list[dict[str, str]]:
        """The owner and the users the artifact was shared with directly. Users
        who read it through a shared conversation are managed from that chat."""
        await self._authorize(actor, artifact_id)
        await self._refuse_withheld(actor, artifact_id)
        return await self._members(artifact_id)

    async def standing(self, actor: Actor, artifact_id: str) -> Standing | None:
        """For somebody who holds a grant on the artifact, whether they may open it now or not: it tells them nothing that the
        notice of the share did not. None for everybody else."""
        edges = await self._graph.get_edges_to_node(
            f"{CollectionNames.RECORDS.value}/{artifact_id}", CollectionNames.PERMISSION.value, raise_on_error=True,
        )
        by_user = {key: edge for edge in edges or [] if (key := _user_key_from_edge(edge))}
        user = await self._graph.get_user_by_user_id(actor.user_id, raise_on_error=True, org_id=actor.org_id) or {}
        mine = by_user.get(str(user.get("_key") or user.get("id") or ""))
        if mine is None:
            return None
        if mine.get("role") == "OWNER":
            return Standing(own=True)
        owner = next((key for key, edge in by_user.items() if edge.get("role") == "OWNER"), None)
        found = await self._graph.get_document(owner, CollectionNames.USERS.value, raise_on_error=True) if owner else None
        return Standing(own=False, shared_by=(found or {}).get("fullName") or None, shared_at=mine.get("createdAtTimestamp"))

    async def _members(self, artifact_id: str) -> list[dict[str, str]]:
        edges = await self._graph.get_edges_to_node(
            f"{CollectionNames.RECORDS.value}/{artifact_id}",
            CollectionNames.PERMISSION.value,
            raise_on_error=True,
        )
        members: list[dict[str, str]] = []
        for edge in edges or []:
            if edge.get("role") != "OWNER" and not is_direct_share(edge):
                continue
            user_key = _user_key_from_edge(edge)
            if not user_key:
                continue
            user = await self._graph.get_document(
                user_key, CollectionNames.USERS.value, raise_on_error=True
            )
            if user and user.get("userId"):
                members.append({"userId": user["userId"], "role": edge["role"]})
        return members

    async def share(self, actor: Actor, artifact_id: str, user_ids: list[str]) -> int:
        """Grant READER to each target that cannot already read the artifact
        directly, and notify them. A READER edge from a shared conversation is
        tagged and keeps a note of that grant, so each outlives the other."""
        artifact_name, current = await self._authorize(actor, artifact_id)
        await self._refuse_withheld(actor, artifact_id)
        targets = await self._resolve_targets(actor, user_ids)
        is_report = await self._refuse_a_report_not_all_can_open(actor, artifact_id, list(targets))
        now = get_epoch_timestamp_in_ms()
        edges: list[dict[str, Any]] = []
        refreshed: list[dict[str, Any]] = []
        recipients: list[str] = []
        reshared: list[str] = []
        for user_id, user_key in targets.items():
            edge = await self._get_permission_edge(user_key, artifact_id)
            if edge and edge.get("role") != "READER":
                continue
            if is_direct_share(edge):
                # Shared again: the share now records the file's current version. One made before the version was
                # recorded counts as made on the first.
                if (edge.get(SHARED_VERSION) or 1) != current:
                    refreshed.append(
                        reader_edge(
                            user_key,
                            artifact_id,
                            direct=True,
                            chat=bool(edge.get("chatGranted")),
                            now=now,
                            created_at=edge.get("createdAtTimestamp"),
                            shared_version=current,
                        )
                    )
                    reshared.append(user_id)
                continue
            # Any edge left here is an untagged READER edge: a shared conversation's grant.
            edges.append(
                reader_edge(
                    user_key,
                    artifact_id,
                    direct=True,
                    chat=edge is not None,
                    now=now,
                    created_at=(edge or {}).get("createdAtTimestamp"),
                    shared_version=current,
                )
            )
            recipients.append(user_id)
        if edges or refreshed:
            await self._graph.batch_create_edges(edges + refreshed, CollectionNames.PERMISSION.value)
            await notify_principals_changed(actor.org_id, user_ids=recipients + reshared)  # a new READER grant
        if edges:
            for name, told in (await self._names_shown(actor.org_id, artifact_id, artifact_name, recipients)).items():
                await self._notify(actor, artifact_id, name, told, is_report=is_report)
        return len(edges)

    async def unshare(self, actor: Actor, artifact_id: str, user_ids: list[str]) -> int:
        """Take back direct shares only. The owner's edge is never touched, and a
        reader a shared conversation also covers keeps that conversation's grant."""
        artifact_name, _ = await self._authorize(actor, artifact_id)
        if len(user_ids) > MAX_SHARE_TARGETS:
            raise InvalidShareTargetError(f"At most {MAX_SHARE_TARGETS} users per request")
        now = get_epoch_timestamp_in_ms()
        to_delete: list[dict[str, str]] = []
        lost_access: list[str] = []
        to_keep_for_chat: list[dict[str, Any]] = []
        for user_id in dict.fromkeys(user_ids):
            user = await self._graph.get_user_by_user_id(user_id, raise_on_error=True, org_id=actor.org_id)
            user_key = user and (user.get("_key") or user.get("id"))
            if not user_key:
                continue
            edge = await self._get_permission_edge(user_key, artifact_id)
            if not is_direct_share(edge):
                continue
            if edge.get("chatGranted"):
                to_keep_for_chat.append(
                    reader_edge(
                        user_key,
                        artifact_id,
                        direct=False,
                        chat=True,
                        now=now,
                        created_at=edge.get("createdAtTimestamp"),
                    )
                )
            else:
                lost_access.append(user_id)
                to_delete.append(
                    {
                        "from_id": user_key,
                        "from_collection": CollectionNames.USERS.value,
                        "to_id": artifact_id,
                        "to_collection": CollectionNames.RECORDS.value,
                    }
                )
        if to_keep_for_chat:
            await self._graph.batch_create_edges(to_keep_for_chat, CollectionNames.PERMISSION.value)
        if to_delete:
            await self._graph.batch_delete_edges(to_delete, CollectionNames.PERMISSION.value)
        if to_keep_for_chat or to_delete:
            await notify_principals_changed(actor.org_id, user_ids=user_ids)  # a narrowing PERMISSION write
        if lost_access and self._notifications:
            # A reader a shared chat still covers can still open it, so only those who lost it are told.
            for name, told in (await self._names_shown(actor.org_id, artifact_id, artifact_name, lost_access)).items():
                await self._notifications.publish_notification(
                    org_id=actor.org_id,
                    origin=NotificationOrigin.AI,
                    type=NotificationType.ARTIFACT_UNSHARED,
                    severity=NotificationSeverity.INFO,
                    title="An artifact is no longer shared with you",
                    message=name or "An artifact",
                    recipient_user_ids=told,
                )
        return len(to_keep_for_chat) + len(to_delete)

    async def _names_shown(
        self, org_id: str, artifact_id: str, name: str, user_ids: list[str],
    ) -> dict[str, list[str]]:
        """`user_ids` by the name each of them is told: the artifact's, or the neutral one where its first version, the
        one it was named with, is not theirs to open now, or that can't be checked."""
        gate = asyncio.Semaphore(_NAME_CHECKS)

        async def shown_to(user_id: str) -> str:
            async with gate:
                try:
                    names = await shown_names(
                        self._graph, Actor(org_id=org_id, user_id=user_id), {artifact_id: name},
                    )
                except Exception as exc:
                    log_failure(logger, "artifact.notice_name_unchecked", exc, include_error_text=False, artifact_id=artifact_id)
                    return neutral_name()
                return names[artifact_id]

        told: dict[str, list[str]] = {}
        for user_id, shown in zip(user_ids, await asyncio.gather(*map(shown_to, user_ids)), strict=True):
            told.setdefault(shown, []).append(user_id)
        return told

    async def audience_before_delete(self, actor: Actor, artifact_id: str) -> dict[str, list[str]]:
        """Who the artifact was shared with, by the name each is told of it (`_names_shown`), read while it still
        exists. Never raises, and reads nothing while the notice is off."""
        if not self._notifications or not event_is_live(NotificationType.ARTIFACT_DELETED.value, shadow=False):
            return {}
        try:
            name, _ = await self._authorize(actor, artifact_id)
            members = await self._members(artifact_id)
            readers = [m["userId"] for m in members if m["userId"] != actor.user_id]
            return await self._names_shown(actor.org_id, artifact_id, name, readers)
        except Exception as exc:  # the delete decides for itself what to refuse
            log_failure(logger, "artifact.delete_audience_failed", exc, include_error_text=False, artifact_id=artifact_id)
            return {}

    async def notify_deleted(self, actor: Actor, artifact_name: str, recipients: list[str]) -> None:
        if not self._notifications or not recipients:
            return
        await self._notifications.publish_notification(
            org_id=actor.org_id,
            origin=NotificationOrigin.AI,
            type=NotificationType.ARTIFACT_DELETED,
            severity=NotificationSeverity.INFO,
            title="A shared artifact was deleted",
            message=f"{artifact_name or 'An artifact'} was deleted by its owner.",
            recipient_user_ids=recipients,
        )

    async def _authorize(self, actor: Actor, artifact_id: str) -> tuple[str, int]:
        """Only the owner manages sharing, and only of an artifact the gallery
        shows. Returns the artifact's display name and its current version."""
        record = await self._access.authorize_write(actor, artifact_id)
        artifact_doc = await self._graph.get_document(
            artifact_id, CollectionNames.ARTIFACTS.value, raise_on_error=True
        )
        if not artifact_doc or not ArtifactDisplayPolicy.is_user_visible_doc(artifact_doc):
            raise ArtifactNotFoundError(f"Artifact not found: {artifact_id}")
        version = record.get("version")
        current = version if isinstance(version, int) and not isinstance(version, bool) and version >= 1 else 1
        return artifact_doc.get("name") or record.get("recordName") or "", current

    async def _refuse_withheld(self, actor: Actor, artifact_id: str) -> None:
        """An owner who may open no version of the file, for what it was made from, is told it is not there; taking a
        share back and deleting it stay theirs."""
        _ = await self._access.authorize_version(actor, artifact_id)

    async def _refuse_a_report_not_all_can_open(self, actor: Actor, artifact_id: str, user_ids: list[str]) -> bool:
        """A report of a dashboard is shared only with people who can open it now; otherwise with none of them, and
        only its owner is told. One sent to somebody who can't would tell them that there are such records. Returns
        whether it is a report."""
        artifact_doc: dict[str, Any] = await self._graph.get_document(
            artifact_id, CollectionNames.ARTIFACTS.value, raise_on_error=True,
        ) or {}
        if artifact_doc.get("artifactType") != ArtifactType.DASHBOARD_SNAPSHOT.value:
            return False
        if any(entry.source_record_ids is None for entry in parse_provenance(artifact_id, artifact_doc.get("provenance"))):
            raise InvalidShareTargetError("This report is for you only: a part of it is empty, incomplete, too large or about records that are not in it")
        for user_id in user_ids:
            reader = Actor(org_id=actor.org_id, user_id=user_id)
            closed = await withheld_versions(self._graph, reader, [{**artifact_doc, "id": artifact_id}])
            if 1 in closed.get(artifact_id, ()):
                raise InvalidShareTargetError(
                    "Not everyone you chose can open all records in this report, so it was shared with nobody"
                )
        return True

    async def _resolve_targets(self, actor: Actor, user_ids: list[str]) -> dict[str, str]:
        """Auth ``userId`` -> graph user key for each target other than the actor, in the actor's org (a person in
        two orgs has a node in each); the org is checked again here."""
        unique = [user_id for user_id in dict.fromkeys(user_ids) if user_id and user_id != actor.user_id]
        if len(unique) > MAX_SHARE_TARGETS:
            raise InvalidShareTargetError(f"At most {MAX_SHARE_TARGETS} users per request")
        targets: dict[str, str] = {}
        for user_id in unique:
            user = await self._graph.get_user_by_user_id(user_id, raise_on_error=True, org_id=actor.org_id)
            user_key = user and (user.get("_key") or user.get("id"))
            if not user_key or user.get("orgId") != actor.org_id:
                raise InvalidShareTargetError(f"User not found: {user_id}")
            targets[user_id] = user_key
        return targets

    async def _get_permission_edge(self, user_key: str, artifact_id: str) -> dict | None:
        return await self._graph.get_edge(
            from_id=user_key,
            from_collection=CollectionNames.USERS.value,
            to_id=artifact_id,
            to_collection=CollectionNames.RECORDS.value,
            collection=CollectionNames.PERMISSION.value,
            raise_on_error=True,
        )

    async def _notify(
        self, actor: Actor, artifact_id: str, artifact_name: str, recipients: list[str], *, is_report: bool,
    ) -> None:
        """Best-effort: the share is already written, so a failure here is logged
        by the notification service and never undoes it."""
        if not self._notifications:
            return
        sharer = await self._graph.get_user_by_user_id(actor.user_id, org_id=actor.org_id) or {}
        sharer_name = sharer.get("fullName") or sharer.get("email") or "A teammate"
        await self._notifications.publish_notification(
            org_id=actor.org_id,
            origin=NotificationOrigin.AI,
            type=NotificationType.ARTIFACT_SHARED,
            severity=NotificationSeverity.INFO,
            title=f"{sharer_name} shared an artifact with you",
            message=artifact_name,
            payload={"artifactId": artifact_id},
            # A report has a page of its own, which also says that one is closed. The list knows only those that open.
            redirect_link=("/artifacts/report/?" if is_report else "/artifacts/?tab=shared&") + f"artifactId={quote(artifact_id, safe='')}",
            recipient_user_ids=recipients,
            # The inbox notice is long live; its email is new and has its own switch.
            email_template=_SHARE_EMAIL if event_is_live(_SHARE_EMAIL, shadow=False) else None,
        )
