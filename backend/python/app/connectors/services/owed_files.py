"""Stored files that still have to be removed, kept until they are gone.

A delete hands its files to the indexing service in ``deleteStoredDocuments`` messages. A message can be lost, or refused for
its age after an outage, and after the graph delete nothing else holds the ids. So the sender saves each message here first
(``save_owed_files``), under the ``owedId`` the message then carries. The handler takes out the files it removed, or that turn
out to be in use (``settle_owed_files``). The storage-release loop sends a new message for what is left
(``send_owed_files``), however long that takes, and tells the organisation's admins when files wait for more than a day.

An entry never says that a file may go: the handler asks the graph again each time. Ids are only ever taken out of one.
"""

from __future__ import annotations

import logging
from collections import Counter
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from app.config.configuration_service import NO_CHANGE, delete_config_confirmed
from app.config.constants.arangodb import EventTypes
from app.connectors.services.connector_intents import owner_of
from app.core.org_context import for_org
from app.services.notification.notification_service import NotificationService
from app.services.notification.types import (
    NotificationOrigin,
    NotificationRecipientRole,
    NotificationSeverity,
    NotificationType,
)
from app.utils.encryption.encryption_service import SecretUnavailable
from app.utils.error_class import log_failure
from app.utils.time_conversion import get_epoch_timestamp_in_ms

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable
    from logging import Logger

    from app.config.configuration_service import ConfigurationService
    from app.connectors.services.kafka_service import KafkaService
    from app.modules.indexing.vector_membership_backfill import LeaderLock

OWED_DIRECTORY = "/services/storageRelease/files/"
# One key per organisation whose admins were told that files wait: ``since`` names the episode.
NOTICE_DIRECTORY = "/services/storageRelease/filesNotice/"

_MINUTE_MS = 60 * 1000
FIRST_WAIT_MS = 15 * _MINUTE_MS
WAIT_CAP_MS = 6 * 60 * _MINUTE_MS
# One message goes out just after the handler's day for files a record still lists, so a delete that never happened is
# settled before anybody is told that its files wait.
LAST_CHECK_MS = (24 * 60 + 5) * _MINUTE_MS
WAITING_MS = 25 * 60 * _MINUTE_MS
MAX_SENDS_PER_TICK = 500


class OwedFilesError(Exception):
    """The files could not be saved as owed; their records must not be deleted."""


def _key(org_id: object, owed_id: str) -> str:
    return f"{OWED_DIRECTORY}{org_id}/{owed_id}"


async def save_owed_files(config_service: ConfigurationService, events: list[dict[str, Any]]) -> None:
    """Save each ``deleteStoredDocuments`` event before it is sent, and name its entry in it. Raises when one is not saved."""
    for event in events:
        payload = event["payload"]
        payload["owedId"] = uuid4().hex
        entry = {"payload": payload, "attempts": 0, "nextAttemptAt": payload["scheduledAt"] + FIRST_WAIT_MS}
        if not await config_service.create_config_if_absent(
            _key(owner_of(payload), payload["owedId"]), entry, keep_in_cache=False,
        ):
            raise OwedFilesError("the files to remove could not be saved")


async def withdraw_owed_files(
    config_service: ConfigurationService, events: list[dict[str, Any]], logger: logging.Logger | logging.LoggerAdapter,
) -> None:
    """For a sender that gives up, with nothing deleted or the ids kept elsewhere. Never raises: an entry left behind is
    settled by the handler, which keeps files that are in use."""
    for event in events:
        payload = event["payload"]
        if not payload.get("owedId"):
            continue
        try:
            await delete_config_confirmed(config_service, _key(owner_of(payload), payload["owedId"]))
        except Exception as e:
            log_failure(logger, "owed_files.not_withdrawn", e, level=logging.WARNING, include_error_text=False, org_id=owner_of(payload))


async def save_then_send(
    config_service: ConfigurationService, events: list[dict[str, Any]], send: Callable[[dict[str, Any]], Awaitable[None]],
    logger: logging.Logger | logging.LoggerAdapter,
) -> None:
    """Before a delete: save every event, then send them. Raises when one was not saved or sent; nothing may be deleted then."""
    try:
        await save_owed_files(config_service, events)
        for event in events:
            await send(event)
    except Exception:
        await withdraw_owed_files(config_service, events, logger)
        raise


async def settle_owed_files(config_service: ConfigurationService, payload: dict[str, Any], settled: set[str]) -> bool:
    """Take the ``settled`` files of a message out of its entry. Whether the entry still holds others: they are then sent
    again. False for a message that has no entry. Raises when the store does not answer."""
    org_id, owed_id = str(owner_of(payload) or ""), str(payload.get("owedId") or "")
    if not org_id or not owed_id.isalnum():
        return False
    left: list[str] | None = None

    def take_out(current: Any) -> Any:  # noqa: ANN401
        nonlocal left
        left = None  # a lost race reads again
        if not isinstance(current, dict):
            return NO_CHANGE
        ids = current["payload"]["documentIds"]
        left = [d for d in ids if d not in settled]
        if not left or len(left) == len(ids):
            return NO_CHANGE
        return {**current, "payload": {**current["payload"], "documentIds": left}}

    key = _key(org_id, owed_id)
    await config_service.update_config(key, take_out, keep_in_cache=False)
    if left == []:  # nothing ever adds ids to an entry, so this cannot drop one
        await delete_config_confirmed(config_service, key)
    return bool(left)


async def send_owed_files(
    config_service: ConfigurationService, kafka_service: KafkaService, logger: Logger, lock: LeaderLock,
    now_ms: Callable[[], int] = get_epoch_timestamp_in_ms,
) -> None:
    """One check by the leader: send what is overdue, then tell admins about files that wait for more than a day. Never
    raises; the next check looks again."""
    try:
        if not await lock.try_acquire():
            return
        now = now_ms()
        entries, unread_orgs = await _entries(config_service, logger)
        due = sorted((e for e in entries.items() if e[1]["nextAttemptAt"] <= now), key=lambda e: e[1]["nextAttemptAt"])
        for key, entry in due[:MAX_SENDS_PER_TICK]:
            if not await _send_again(config_service, kafka_service, logger, key, entry, now):
                break  # the broker, most likely; this entry now waits, so the next check starts with others
        waiting: Counter[str] = Counter()
        for entry in entries.values():
            if entry["payload"]["scheduledAt"] <= now - WAITING_MS:
                waiting[str(owner_of(entry["payload"]))] += len(entry["payload"]["documentIds"])
        await _tell_admins(config_service, NotificationService(kafka_service, logger), logger, waiting, unread_orgs, now)
    except Exception as e:
        log_failure(logger, "owed_files.check_failed", e, level=logging.WARNING, include_error_text=False)


async def _entries(config_service: ConfigurationService, logger: Logger) -> tuple[dict[str, dict[str, Any]], set[str]]:
    """Every entry by its key, and the organisations that have one which cannot be read."""
    entries: dict[str, dict[str, Any]] = {}
    unread: set[str] = set()
    for key in await config_service.list_keys_in_directory(OWED_DIRECTORY):
        try:
            entry = await config_service.get_config(key, use_cache=False, keep_in_cache=False, raise_on_error=True)
        except SecretUnavailable as e:
            org_id = key.removeprefix(OWED_DIRECTORY).split("/", 1)[0]
            unread.add(org_id)
            log_failure(logger, "owed_files.entry_unreadable", e, level=logging.WARNING, include_error_text=False, org_id=org_id)
            continue
        if isinstance(entry, dict) and isinstance(entry.get("payload"), dict):  # None: settled since the listing
            entries[key] = entry
    return entries, unread


def next_attempt_at(entry: dict[str, Any], now: int) -> int:
    at = now + min(FIRST_WAIT_MS * 2 ** (min(entry["attempts"], 10) + 1), WAIT_CAP_MS)
    last_check = entry["payload"]["scheduledAt"] + LAST_CHECK_MS
    return last_check if now < last_check < at else at


async def _send_again(
    config_service: ConfigurationService, kafka_service: KafkaService, logger: Logger, key: str, seen: dict[str, Any], now: int,
) -> bool:
    """Claim one try of the entry, then send its files as they are now. False when the message was not sent."""
    claimed: dict[str, Any] | None = None

    def claim(current: Any) -> Any:  # noqa: ANN401
        nonlocal claimed
        claimed = None
        # Settled, or taken by another process that also believes it leads.
        if not isinstance(current, dict) or current["nextAttemptAt"] != seen["nextAttemptAt"]:
            return NO_CHANGE
        claimed = current
        return {**current, "attempts": current["attempts"] + 1, "nextAttemptAt": next_attempt_at(current, now)}

    org_id = str(owner_of(seen["payload"]))
    try:
        await config_service.update_config(key, claim, keep_in_cache=False)
        if claimed is None:
            return True
        with for_org(org_id, job="owed_files"):
            sent = await kafka_service.publish_event("record-events", {
                "eventType": EventTypes.DELETE_STORED_DOCUMENTS.value, "timestamp": now, "payload": claimed["payload"],
            })
        if sent is False:
            raise RuntimeError("the message broker did not accept the event")
    except Exception as e:
        log_failure(logger, "owed_files.not_sent", e, level=logging.WARNING, include_error_text=False, org_id=org_id)
        return False
    logger.info("owed_files.sent_again", extra={
        "org_id": org_id, "files": len(claimed["payload"]["documentIds"]), "attempts": claimed["attempts"] + 1,
    })
    return True


async def _tell_admins(
    config_service: ConfigurationService, notifications: NotificationService, logger: Logger,
    waiting: Counter[str], unread_orgs: set[str], now: int,
) -> None:
    """Once when an organisation's files start to wait for more than a day, and once when none does any more."""
    async def tell(org_id: str, since: int, *, cleared: bool) -> bool:
        files = waiting[org_id]
        with for_org(org_id, job="owed_files"):
            return await notifications.publish_notification(
                org_id=org_id,
                origin=NotificationOrigin.CONNECTOR,
                type=NotificationType.CONNECTOR_SUCCESS if cleared else NotificationType.CONNECTOR_WARNING,
                severity=NotificationSeverity.SUCCESS if cleared else NotificationSeverity.WARNING,
                title="No deleted files are waiting any more" if cleared else "Some deleted files are still in storage",
                message=(
                    "The deleted files that could not be removed from storage earlier have been dealt with. "
                    "Nothing needs to be done."
                ) if cleared else (
                    f"{files} deleted {'file' if files == 1 else 'files'} could not be removed from storage yet. "
                    "PipesHub keeps trying. Please check the storage settings."
                ),
                redirect_link="workspace/storage",
                recipient_roles=[NotificationRecipientRole.ADMIN],
                # Sent again only when it is not certain that it was sent; the bell then shows it once.
                dedupe_key=f"owed_files:{org_id}:{since}:{'cleared' if cleared else 'waiting'}",
            )

    for org_id in waiting:
        key = f"{NOTICE_DIRECTORY}{org_id}"
        if await config_service.create_config_if_absent(key, {"since": now, "told": False}, keep_in_cache=False):
            logger.warning("owed_files.waiting", extra={"org_id": org_id, "files": waiting[org_id]})
        notice = await config_service.get_config(key, use_cache=False, keep_in_cache=False, raise_on_error=True)
        if notice and not notice["told"] and await tell(org_id, notice["since"], cleared=False):
            await config_service.compare_and_set_config(key, notice, {**notice, "told": True})
    for key in await config_service.list_keys_in_directory(NOTICE_DIRECTORY):
        org_id = key.removeprefix(NOTICE_DIRECTORY)
        if org_id in waiting or org_id in unread_orgs:
            continue
        notice = await config_service.get_config(key, use_cache=False, keep_in_cache=False, raise_on_error=True)
        if notice and (not notice["told"] or await tell(org_id, notice["since"], cleared=True)):
            await delete_config_confirmed(config_service, key)
