import contextlib
import logging
from collections.abc import AsyncIterator, Callable
from enum import Enum
from typing import Any, Dict, List, Optional

from app.connectors.core.base.data_processor.data_source_entities_processor import (
    current_reindex_stamp,
)
from app.connectors.core.base.data_processor.source_accounts import settle_listings
from app.connectors.core.base.data_store.data_store import (
    DataStoreProvider,
    TransactionStore,
)
from app.connectors.core.base.data_store.graph_data_store import retry_on_deadlock
from app.connectors.core.interfaces.sync_point.isync_point import ISyncPoint
from app.connectors.core.sync.sync_progress import current_sync_progress
from app.utils.encryption.encryption_service import (
    EncryptionService,
    SecretUnavailable,
)
from app.utils.encryption.secret_key_ring import (
    deployment_cipher_key,
    secret_key_configured,
)


class SyncDataPointType(Enum):
    USERS = "users"
    GROUPS = "groups"
    RECORDS = "records"
    RECORD_GROUPS = "recordGroups"


def generate_record_sync_point_key(record_type: str, entity_name: str, entity_id: str) -> str:
    return f"{record_type}/{entity_name}/{entity_id}"


class FailedItems:
    """Items a listing failed to process, so its checkpoint stays before them.

    An incremental sync lists only items modified after the saved time. Saving
    the newest time seen would skip a failed item forever; saving just before
    the earliest failure retries it next run without re-listing everything.
    """

    def __init__(self) -> None:
        self.count = 0
        self._earliest_ms: Optional[int] = None

    def add(self, cutoff_ms: Optional[int]) -> None:
        """Count a failure. Pass its modified time only if the date cutoff can skip it.

        Folders and items without a time pass the cutoff every run, so they are
        retried anyway; holding the checkpoint for them would only re-list newer items.
        """
        self.count += 1
        if cutoff_ms is not None and (self._earliest_ms is None or cutoff_ms < self._earliest_ms):
            self._earliest_ms = cutoff_ms

    def checkpoint(self, max_timestamp: int) -> int:
        """The time to save as the next run's cutoff."""
        if self._earliest_ms is None:
            return max_timestamp
        return min(max_timestamp, self._earliest_ms - 1)


# S3, MinIO, GCS and Azure refuse requests from a clock more than 15 minutes off, so store times trail ours by less.
LISTING_CLOCK_SKEW_MS = 15 * 60 * 1000


def listing_checkpoint(checkpoint: int, listing_started_at: Optional[int]) -> Optional[int]:
    """The time to save after a listing by name reached its end; None keeps the saved one.

    A key changed during the listing, behind the point it had reached, is dated
    after the listing started but can be older than the newest time it saw.
    ``listing_started_at`` is None for a run resumed from a token saved before
    the start was recorded.
    """
    if listing_started_at is None:
        return None
    return min(checkpoint, listing_started_at - LISTING_CLOCK_SKEW_MS)

def sync_point_cipher() -> EncryptionService:
    """The cipher of a sync point's sealed fields (delta links): writes under ``SECRET_KEY``, reads under the ring
    (ADR-KEY-01). The rotation's sync-point step (``sync_point.rekey``) opens them with the same one."""
    if not secret_key_configured():
        raise ValueError("SECRET_KEY environment variable is required for encrypting sensitive sync point data")
    return EncryptionService.get_instance("aes-256-gcm", deployment_cipher_key(), logging.getLogger("sync_point"))


class SyncPoint(ISyncPoint):
    connector_id: str
    org_id: str
    data_store_provider: DataStoreProvider
    sync_data_point_type: SyncDataPointType
    encryption_service: Optional[EncryptionService]

    def _get_full_sync_point_key(self, sync_point_key: str) -> str:
        return f"{self.org_id}/{self.connector_id}/{self.sync_data_point_type.value}/{sync_point_key}"

    def __init__(self, connector_id: str, org_id: str, sync_data_point_type: SyncDataPointType, data_store_provider: DataStoreProvider) -> None:
        self.org_id = org_id
        self.data_store_provider = data_store_provider
        self.sync_data_point_type = sync_data_point_type
        self.connector_id = connector_id

        self.encryption_service = sync_point_cipher()

    def _encrypt_sensitive_fields(self, data: Dict[str, Any], fields_to_encrypt: List[str]) -> Dict[str, Any]:
        """Encrypt specified fields before storage."""
        if not fields_to_encrypt:
            return data

        encrypted_data = data.copy()

        for field in fields_to_encrypt:
            if field in encrypted_data and encrypted_data[field]:
                try:
                    encrypted_value = self.encryption_service.encrypt(encrypted_data[field])
                    encrypted_data[field] = encrypted_value
                    encrypted_data[f'{field}_encrypted'] = True
                except Exception as e:
                    logging.error(f"Failed to encrypt {field}: {e}", exc_info=True)

        return encrypted_data

    def _decrypt_sensitive_fields(self, data: Dict[str, Any]) -> Dict[str, Any]:
        """Decrypt fields marked as encrypted when reading from storage."""
        if not data:
            return data

        decrypted_data = data.copy()

        # Find all fields marked as encrypted
        encrypted_markers = [k for k in data if k.endswith('_encrypted') and data[k] is True]

        for marker in encrypted_markers:
            field = marker.replace('_encrypted', '')
            if field in decrypted_data:
                try:
                    decrypted_value = self.encryption_service.decrypt(decrypted_data[field])
                    decrypted_data[field] = decrypted_value
                    del decrypted_data[marker]
                except SecretUnavailable:
                    # Handing back the ciphertext as if it were the value lets the next write store it as one.
                    raise
                except Exception as e:
                    logging.warning(f"Failed to decrypt {field}: {e}")

        return decrypted_data

    @contextlib.asynccontextmanager
    async def _writing(self, *, unless_synced: bool, explicit: bool = False) -> AsyncIterator[TransactionStore]:
        """The transaction of one write. With ``unless_synced`` a re-index's write is refused like its other writes once a
        sync has run (``unless_synced_since``): for what a later run acts on, which the re-index read before that sync did.
        The check comes first and locks the app until the block ends, so no sync starts before what is written has landed."""
        stamp = current_reindex_stamp() if unless_synced else None
        async with self.data_store_provider.transaction(**({"explicit": True} if stamp or explicit else {})) as tx_store:
            if stamp:
                await stamp.check(tx_store)
            yield tx_store

    async def create_sync_point(self, sync_point_key: str, sync_point_data: Dict[str, Any], encrypt_fields: Optional[List[str]] = None, *, unless_synced: bool = False) -> Dict[str, Any]:
        # A user listing left open is saved before the sync point moves past it, so a restart resumes judging it. Not
        # judged here: a sync point may be saved between pages, and an account on a later page keeps its address.
        await settle_listings(connector_id=self.connector_id, org_id=self.org_id, hold=True)
        full_sync_point_key = self._get_full_sync_point_key(sync_point_key)

        # Encrypt specified fields before storage
        encrypted_data = self._encrypt_sensitive_fields(sync_point_data, encrypt_fields or [])

        document_data = {
            "orgId": self.org_id,
            "connectorId": self.connector_id,
            "syncPointKey": full_sync_point_key,
            "syncDataPointType": self.sync_data_point_type.value,
            **encrypted_data
        }

        await self._store_point(full_sync_point_key, document_data, unless_synced=unless_synced)
        return document_data

    @retry_on_deadlock()
    async def _store_point(self, key: str, document: dict[str, Any], *, unless_synced: bool) -> None:
        """One transaction, run again when it lost to another writer of the point: two first writes at once conflict on
        ArangoDB. The write merges into what is stored, so the later one leaves alone what the other put there."""
        async with self._writing(unless_synced=unless_synced) as tx_store:
            await tx_store.update_sync_point(key, document)

    async def read_sync_point(self, sync_point_key: str) -> Dict[str, Any]:
        async with self.data_store_provider.transaction() as tx_store:
            full_sync_point_key = self._get_full_sync_point_key(sync_point_key)
            # Raising: every connector reads an empty result here as "this has
            # never synced" and falls back to a first-sync window -- 30 days for
            # Slack. A checkpoint older than that window would then be skipped
            # over, and the sync that follows writes a fresh checkpoint on top,
            # so the gap is sealed and never fetched again.
            sync_point = await tx_store.get_sync_point(
                full_sync_point_key, raise_on_error=True
            )

            if not sync_point:
                return {}

            # Return all fields except metadata fields
            metadata_fields = {'orgId', 'connectorId', 'syncPointKey', 'syncDataPointType', '_key', '_id', '_rev'}
            filtered_data = {k: v for k, v in sync_point.items() if k not in metadata_fields}

            # Decrypt sensitive fields before returning
            decrypted_data = self._decrypt_sensitive_fields(filtered_data)

            return decrypted_data

    async def update_sync_point(self, sync_point_key: str, sync_point_data: Dict[str, Any], encrypt_fields: Optional[List[str]] = None, *, unless_synced: bool = False) -> Dict[str, Any]:
        result = await self.create_sync_point(sync_point_key, sync_point_data, encrypt_fields, unless_synced=unless_synced)
        # A saved checkpoint is headway even when no record changed, which is
        # what tells a long quiet stretch from a stalled sync.
        progress = current_sync_progress(self.connector_id)
        if progress is not None:
            progress.touch()
        return result

    async def rewrite_sync_point(
        self, sync_point_key: str, change: Callable[[dict[str, Any]], dict[str, Any]], *, unless_synced: bool = False,
    ) -> dict[str, Any]:
        """Write what ``change`` makes of the stored point (``{}``: there is none), and return it. One transaction, whose
        first write locks the point, so two writers, of two processes too, each see what the other wrote. The caller
        retries a write conflict (``retry_on_deadlock``). Like ``update_sync_point_if``, not for a point that holds a
        listing judgement; nothing is encrypted."""
        key = self._get_full_sync_point_key(sync_point_key)
        point = {"orgId": self.org_id, "connectorId": self.connector_id, "syncPointKey": key,
                 "syncDataPointType": self.sync_data_point_type.value}
        async with self._writing(unless_synced=unless_synced, explicit=True) as tx_store:
            await tx_store.update_sync_point(key, dict(point))
            data = change(await tx_store.get_sync_point(key, raise_on_error=True) or {})
            await tx_store.update_sync_point(key, {**point, **data})
        return data

    async def update_sync_point_if(self, sync_point_key: str, expected: dict[str, Any], sync_point_data: dict[str, Any]) -> bool:
        """Compare-and-set: write ``sync_point_data`` only if every ``expected`` field of the stored point still holds
        its value (``None`` matches a missing field). False when it does not, or the point does not exist yet (create it
        with ``create_sync_point_if_absent`` first). A ``None`` in the data removes that field."""
        # This path does not go through ``create_sync_point``, so it skips that method's ``settle_listings(hold=True)``.
        # That is harmless for the point it exists for (the GitLab deleted-item check's state), which holds no listing
        # judgement: nothing here is a listing to settle. Do not use it for a point that does.
        full_sync_point_key = self._get_full_sync_point_key(sync_point_key)
        async with self.data_store_provider.transaction() as tx_store:
            return await tx_store.update_sync_point_if(full_sync_point_key, expected, sync_point_data)

    async def create_sync_point_if_absent(self, sync_point_key: str, sync_point_data: dict[str, Any]) -> bool:
        """Create the point only when there is none; True for the one caller that created it. Like
        ``update_sync_point_if``, not for a point that holds a listing judgement."""
        full_sync_point_key = self._get_full_sync_point_key(sync_point_key)
        async with self.data_store_provider.transaction() as tx_store:
            return await tx_store.create_sync_point_if_absent(full_sync_point_key, {
                "orgId": self.org_id, "connectorId": self.connector_id, "syncPointKey": full_sync_point_key,
                "syncDataPointType": self.sync_data_point_type.value, **sync_point_data})

    async def delete_sync_point(self, sync_point_key: str) -> Dict[str, Any]:
        full_sync_point_key = self._get_full_sync_point_key(sync_point_key)

        async with self.data_store_provider.transaction() as tx_store:
            await tx_store.delete_sync_point(full_sync_point_key)

        return {"status": "deleted", "key": full_sync_point_key}
