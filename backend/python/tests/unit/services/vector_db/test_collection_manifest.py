"""Unit tests for CollectionManifestStore.

The manifest's consumers are the embedding-model-change guard and the rebuild
flow — the two most destructive paths in the system — so the properties under
test here are the ones whose absence loses data: a concurrent writer's entry
must not be silently dropped, and a stale in-process copy must not be served
forever to a caller about to drop collections.
"""

import asyncio
import copy
from dataclasses import asdict
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.services.vector_db.collection_manifest import (
    MANIFEST_CONFIG_KEY,
    MANIFEST_ENTRY_PREFIX,
    CollectionManifestStore,
    ManagedCollection,
    ManifestConflictError,
)
from tests.support.config_double import bridge_cas


class FakeKV:
    """A shared config store, so two manifest stores (two processes) can race over it."""

    def __init__(self) -> None:
        self.data: dict = {}
        self.writes = 0
        self.reads = 0
        self.down = False

    def as_config_service(self):
        async def get_config(key, default=None, raise_on_error=False, use_cache=True, **_):
            self.reads += 1
            if self.down:
                # What ConfigurationService.get_config does with a store
                # failure: answer `default`, unless asked to raise.
                if raise_on_error:
                    raise RuntimeError("KV store unreachable")
                return default
            return self.data.get(key, default)

        async def set_config(key, value):
            self.writes += 1
            # Deep-copy through the boundary the way a real KV round trip would,
            # so a store cannot accidentally share a mutable dict with another.
            self.data[key] = copy.deepcopy(value)

        async def create_config_if_absent(key, value) -> bool:
            if self.down:
                raise RuntimeError("KV store unreachable")
            if key in self.data:
                return False
            self.writes += 1
            self.data[key] = copy.deepcopy(value)
            return True

        async def delete_config(key) -> bool:
            self.writes += 1
            return self.data.pop(key, None) is not None

        async def list_keys_in_directory(directory) -> list[str]:
            if self.down:
                raise RuntimeError("KV store unreachable")
            return [key for key in self.data if key.startswith(directory)]

        svc = MagicMock()
        svc.get_config = AsyncMock(side_effect=get_config)
        svc.set_config = AsyncMock(side_effect=set_config)
        bridge_cas(svc)
        svc.create_config_if_absent = AsyncMock(side_effect=create_config_if_absent)
        svc.delete_config = AsyncMock(side_effect=delete_config)
        svc.list_keys_in_directory = AsyncMock(side_effect=list_keys_in_directory)
        return svc

    def names(self) -> set[str]:
        """The collections stored, as a fresh process reads them."""
        legacy = self.data.get(MANIFEST_CONFIG_KEY)
        names = set(legacy) if isinstance(legacy, dict) else set()
        for key, value in self.data.items():
            if key.startswith(MANIFEST_ENTRY_PREFIX):
                name = key[len(MANIFEST_ENTRY_PREFIX):]
                if value == {"forgotten": True}:
                    names.discard(name)
                else:
                    names.add(name)
        return names


def _entry(name: str, dimension: int = 1024, ctype: str = "records") -> ManagedCollection:
    return ManagedCollection(
        name=name,
        collection_type=ctype,
        embedding_dimension=dimension,
        strategy_name="single",
    )


def _store(kv: FakeKV) -> CollectionManifestStore:
    return CollectionManifestStore(kv.as_config_service(), MagicMock())


class TestRoundTrip:
    @pytest.mark.asyncio
    async def test_record_then_list(self):
        store = _store(FakeKV())
        await store.record(_entry("records"))
        assert [e.name for e in await store.list()] == ["records"]

    @pytest.mark.asyncio
    async def test_empty_manifest_lists_nothing(self):
        assert await _store(FakeKV()).list() == []

    @pytest.mark.asyncio
    async def test_forget_removes_only_the_named_entry(self):
        store = _store(FakeKV())
        await store.record(_entry("records"))
        await store.record(_entry("entities", ctype="entities"))

        await store.forget("records")

        assert [e.name for e in await store.list()] == ["entities"]

    @pytest.mark.asyncio
    async def test_forget_unknown_name_is_a_noop(self):
        kv = FakeKV()
        store = _store(kv)
        await store.record(_entry("records"))
        writes_before = kv.writes

        await store.forget("never_existed")

        assert kv.writes == writes_before

    @pytest.mark.asyncio
    async def test_recording_an_identical_entry_does_not_write(self):
        """ensure_collection re-records on every existence-cache miss; that
        must not turn into a KV write per record."""
        kv = FakeKV()
        store = _store(kv)
        await store.record(_entry("records"))
        writes_before = kv.writes

        await store.record(_entry("records"))

        assert kv.writes == writes_before

    @pytest.mark.asyncio
    async def test_updating_a_changed_entry_does_write(self):
        kv = FakeKV()
        store = _store(kv)
        await store.record(_entry("records", dimension=768))
        writes_before = kv.writes

        await store.record(_entry("records", dimension=1024))

        assert kv.writes > writes_before
        assert (await store.get("records")).embedding_dimension == 1024


class TestConcurrentWriters:
    @pytest.mark.asyncio
    async def test_two_stores_over_one_kv_both_survive(self):
        """The lost-update case: each process holds its own view and writes the
        whole map. Without a merge, whichever wrote last erases the other's
        collection from the manifest — and the model-change guard then waves
        through a change while that collection still holds vectors."""
        kv = FakeKV()
        indexing = _store(kv)
        query = _store(kv)

        await indexing.record(_entry("drive_records"))
        await query.record(_entry("slack_records"))

        names = {e.name for e in await _store(kv).list()}
        assert names == {"drive_records", "slack_records"}

    @pytest.mark.asyncio
    async def test_interleaved_records_all_survive(self):
        kv = FakeKV()
        stores = [_store(kv) for _ in range(4)]

        await asyncio.gather(
            *(s.record(_entry(f"c{i}_records")) for i, s in enumerate(stores))
        )

        names = {e.name for e in await _store(kv).list()}
        assert names == {"c0_records", "c1_records", "c2_records", "c3_records"}

    @pytest.mark.asyncio
    async def test_forget_preserves_another_writers_entry(self):
        kv = FakeKV()
        a, b = _store(kv), _store(kv)
        await a.record(_entry("a_records"))
        await b.record(_entry("b_records"))

        await a.forget("a_records")

        assert [e.name for e in await _store(kv).list()] == ["b_records"]


class TestProcessesInterleaved:
    """Two processes each read, then write. With the whole manifest as one value, the second write was built from a
    read taken before the first landed, and erased it: the guard then saw no model on a collection holding vectors."""

    @staticmethod
    def _between_read_and_write(kv: FakeKV, other) -> MagicMock:
        """Run ``other`` (the second process's whole update) right after the first process's next manifest read."""
        svc = kv.as_config_service()
        real = svc.get_config.side_effect
        pending = [other]

        async def get_config(key, default=None, raise_on_error=False, use_cache=True):  # noqa: ANN202
            value = await real(key, default, raise_on_error, use_cache)
            if pending and key == MANIFEST_CONFIG_KEY:
                await pending.pop()()
            return value

        svc.get_config = AsyncMock(side_effect=get_config)
        return svc

    @pytest.mark.asyncio
    async def test_records_of_two_collections_that_interleave_both_survive(self) -> None:
        kv = FakeKV()
        second = _store(kv)
        svc = self._between_read_and_write(kv, lambda: second.record(_entry("slack_records")))
        await CollectionManifestStore(svc, MagicMock()).record(_entry("drive_records"))
        assert kv.names() == {"drive_records", "slack_records"}

    @pytest.mark.asyncio
    async def test_a_forget_that_interleaves_with_a_record_of_another_collection_stays_forgotten(self) -> None:
        kv = FakeKV()
        await _store(kv).record(_entry("old_records"))
        second = _store(kv)
        svc = self._between_read_and_write(kv, lambda: second.forget("old_records"))
        await CollectionManifestStore(svc, MagicMock()).record(_entry("new_records"))
        assert kv.names() == {"new_records"}

    @pytest.mark.asyncio
    async def test_a_relabel_that_interleaves_with_a_record_of_another_collection_is_kept(self) -> None:
        kv = FakeKV()
        await _store(kv).record(_entry("records"))
        second = _store(kv)
        relabelled = ManagedCollection("records", "records", 1024, "single", embedding_model="BAAI/bge-m3")
        svc = self._between_read_and_write(kv, lambda: second.record(relabelled))
        await CollectionManifestStore(svc, MagicMock()).record(_entry("entities", ctype="entities"))
        assert (await _store(kv).get("records", fresh=True)).embedding_model == "BAAI/bge-m3"

    @pytest.mark.asyncio
    async def test_two_processes_that_name_one_new_collection_for_two_types_cannot_both_win(self) -> None:
        kv = FakeKV()
        second = _store(kv)
        svc = self._between_read_and_write(kv, lambda: second.record(_entry("shared", ctype="entities")))
        with pytest.raises(ManifestConflictError):
            await CollectionManifestStore(svc, MagicMock()).record(_entry("shared", ctype="records"))
        assert (await _store(kv).get("shared", fresh=True)).collection_type == "entities"

    @pytest.mark.asyncio
    async def test_an_entry_that_keeps_being_created_elsewhere_fails_the_write(self) -> None:
        kv = FakeKV()
        svc = kv.as_config_service()
        svc.create_config_if_absent = AsyncMock(return_value=False)  # another process always gets there first, then it vanishes
        with pytest.raises(RuntimeError, match="kept changing"):
            await CollectionManifestStore(svc, MagicMock()).record(_entry("c"))
        assert svc.create_config_if_absent.await_count == 3


class TestAfterTheWholeRead:
    """The second process's update runs once the first has read every key, before the first writes."""

    @staticmethod
    def _after_listing(kv: FakeKV, other) -> MagicMock:
        svc = kv.as_config_service()
        real = svc.list_keys_in_directory.side_effect
        pending = [other]

        async def list_keys(directory: str) -> list[str]:
            keys = await real(directory)
            if pending:
                await pending.pop()()
            return keys

        svc.list_keys_in_directory = AsyncMock(side_effect=list_keys)
        return svc

    @pytest.mark.asyncio
    async def test_an_entry_another_process_creates_after_the_read_is_not_written_over(self) -> None:
        kv = FakeKV()
        second = _store(kv)
        svc = self._after_listing(kv, lambda: second.record(_entry("shared", ctype="entities")))
        with pytest.raises(ManifestConflictError):
            await CollectionManifestStore(svc, MagicMock()).record(_entry("shared", ctype="records"))
        assert (await _store(kv).get("shared", fresh=True)).collection_type == "entities"

    @pytest.mark.asyncio
    async def test_a_malformed_entry_another_process_rewrote_after_the_read_is_kept(self) -> None:
        kv = FakeKV()
        kv.data[MANIFEST_ENTRY_PREFIX + "bad"] = {"unexpected_field": True}
        second = _store(kv)
        svc = kv.as_config_service()
        real, pending = svc.get_config.side_effect, [lambda: second.record(_entry("bad"))]

        async def get_config(key, default=None, raise_on_error=False, use_cache=True):  # noqa: ANN202
            value = await real(key, default, raise_on_error, use_cache)
            if pending and key == MANIFEST_ENTRY_PREFIX + "bad":  # the first process has read it malformed
                await pending.pop()()
            return value

        svc.get_config = AsyncMock(side_effect=get_config)
        await CollectionManifestStore(svc, MagicMock()).record(_entry("c"))
        assert kv.names() == {"bad", "c"}
        assert (await _store(kv).get("bad", fresh=True)) == _entry("bad")


class TestOneStoreReadByOthersMeanwhile:
    @pytest.mark.asyncio
    async def test_a_fresh_read_on_the_same_store_does_not_change_how_a_record_writes(self) -> None:
        """record() reads 'shared' as absent and waits on a repair; meanwhile another process creates it as entities
        and a reader of the same store reads it fresh. The record must still create, fail, and be refused."""
        kv = FakeKV()
        kv.data[MANIFEST_ENTRY_PREFIX + "bad"] = {"unexpected_field": True}
        other = _store(kv)
        svc = kv.as_config_service()
        real = svc.get_config.side_effect
        store = CollectionManifestStore(svc, MagicMock())
        state = {"reads": 0}

        async def get_config(key, default=None, raise_on_error=False, use_cache=True, **_):  # noqa: ANN202
            value = await real(key, default, raise_on_error, use_cache)
            if key == MANIFEST_ENTRY_PREFIX + "bad":
                state["reads"] += 1
                if state["reads"] == 2:  # the repair's second look at it: the record is past its type check
                    await other.record(_entry("shared", ctype="entities"))
                    await store.get("shared", fresh=True)
            return value

        svc.get_config = AsyncMock(side_effect=get_config)
        with pytest.raises(ManifestConflictError):
            await store.record(_entry("shared", ctype="records"))
        assert (await _store(kv).get("shared", fresh=True)).collection_type == "entities"


class TestRepairOfMalformedContent:
    @pytest.mark.asyncio
    async def test_dropping_a_malformed_own_entry_does_not_uncover_a_malformed_whole_map_one(self) -> None:
        kv = FakeKV()
        kv.data[MANIFEST_CONFIG_KEY] = {"x": {"unexpected_field": True}}
        kv.data[MANIFEST_ENTRY_PREFIX + "x"] = {"also": "bad"}
        await _store(kv).record(_entry("c"))
        assert [e.name for e in await _store(kv).list(fresh=True, strict=True)] == ["c"]

    @pytest.mark.asyncio
    async def test_a_forget_repairs_malformed_content_too(self) -> None:
        kv = FakeKV()
        await _store(kv).record(_entry("a"))
        kv.data[MANIFEST_ENTRY_PREFIX + "bad"] = {"unexpected_field": True}
        await _store(kv).forget("a")
        assert await _store(kv).list(fresh=True, strict=True) == []


class TestEarlierWholeMapValue:
    """What an earlier release stored is read, and never written again."""

    @pytest.mark.asyncio
    async def test_its_entries_are_listed_updated_and_forgotten_without_rewriting_it(self) -> None:
        kv = FakeKV()
        kv.data[MANIFEST_CONFIG_KEY] = {
            "a": {"name": "a", "collection_type": "records", "embedding_dimension": 1024, "strategy_name": "single"},
            "b": {"name": "b", "collection_type": "records", "embedding_dimension": 1024, "strategy_name": "single"},
        }
        before = copy.deepcopy(kv.data[MANIFEST_CONFIG_KEY])
        store = _store(kv)
        assert {e.name for e in await store.list()} == {"a", "b"}
        await store.record(_entry("a", dimension=768))
        await store.forget("b")
        assert kv.data[MANIFEST_CONFIG_KEY] == before
        assert [(e.name, e.embedding_dimension) for e in await _store(kv).list(fresh=True, strict=True)] == [("a", 768)]
        await store.record(_entry("b"))  # recorded again after it was forgotten
        assert kv.names() == {"a", "b"}


def _held_listing(kv: FakeKV) -> tuple[MagicMock, asyncio.Event, asyncio.Event]:
    """A config service whose key listing says it started, then waits to be released."""
    svc, entered, release = kv.as_config_service(), asyncio.Event(), asyncio.Event()
    listing = svc.list_keys_in_directory.side_effect

    async def held(directory: str) -> list[str]:
        entered.set()
        await release.wait()
        return await listing(directory)

    svc.list_keys_in_directory.side_effect = held
    return svc, entered, release


class TestFreshness:
    @pytest.mark.asyncio
    async def test_cached_read_does_not_hit_the_store_again(self):
        kv = FakeKV()
        store = _store(kv)
        await store.list()
        reads_after_first = kv.reads

        await store.list()

        assert kv.reads == reads_after_first

    @pytest.mark.asyncio
    async def test_readers_that_miss_together_share_one_listing(self) -> None:
        """A listing scans the whole keyspace; when the cache expires under load each request must not run its own."""
        kv = FakeKV()
        await _store(kv).record(_entry("records"))
        svc, entered, release = _held_listing(kv)
        store = CollectionManifestStore(svc, MagicMock())

        readers = [asyncio.create_task(store.list()) for _ in range(20)]
        await entered.wait()
        release.set()
        lists = await asyncio.gather(*readers)

        assert svc.list_keys_in_directory.await_count == 1
        assert all([e.name for e in found] == ["records"] for found in lists)

    @pytest.mark.asyncio
    async def test_a_fresh_reader_never_joins_a_listing_already_running(self) -> None:
        svc, entered, release = _held_listing(FakeKV())
        store = CollectionManifestStore(svc, MagicMock())

        running = asyncio.create_task(store.list())
        await entered.wait()
        fresh = asyncio.create_task(store.list(fresh=True))
        release.set()
        await asyncio.gather(running, fresh)

        assert svc.list_keys_in_directory.await_count == 2

    @pytest.mark.asyncio
    async def test_a_cancelled_reader_leaves_the_shared_listing_to_the_others(self) -> None:
        kv = FakeKV()
        await _store(kv).record(_entry("records"))
        svc, entered, release = _held_listing(kv)
        store = CollectionManifestStore(svc, MagicMock())
        first = asyncio.create_task(store.list())
        await entered.wait()
        second = asyncio.create_task(store.list())

        assert first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        release.set()

        assert [e.name for e in await second] == ["records"]
        assert svc.list_keys_in_directory.await_count == 1

    @pytest.mark.asyncio
    async def test_fresh_read_bypasses_the_cache(self):
        """The rebuild and model-change paths pass fresh=True; acting on a
        stale view there drops the wrong collections."""
        kv = FakeKV()
        observer = _store(kv)
        await observer.list()

        await _store(kv).record(_entry("late_records"))

        assert [e.name for e in await observer.list(fresh=True)] == ["late_records"]

    @pytest.mark.asyncio
    async def test_mutation_reflects_immediately_in_the_same_store(self):
        store = _store(FakeKV())
        await store.record(_entry("records"))
        assert [e.name for e in await store.list()] == ["records"]

    @pytest.mark.asyncio
    async def test_listing_returns_a_copy(self):
        """A caller mutating the returned list must not corrupt the cache."""
        store = _store(FakeKV())
        await store.record(_entry("records"))

        (await store.list()).clear()

        assert [e.name for e in await store.list()] == ["records"]


class TestMalformedAndConflicting:
    @pytest.mark.asyncio
    async def test_malformed_entry_is_dropped_not_raised(self):
        kv = FakeKV()
        kv.data[MANIFEST_CONFIG_KEY] = {
            "good": {
                "name": "good",
                "collection_type": "records",
                "embedding_dimension": 1024,
                "strategy_name": "single",
            },
            "bad": {"unexpected_field": True},
        }

        assert [e.name for e in await _store(kv).list()] == ["good"]

    @pytest.mark.asyncio
    async def test_malformed_entry_raises_for_a_strict_reader(self):
        """Dropping it is fine for enumeration, not for a delete: the
        collection still exists, and a delete that never saw it would leave
        its points behind while dropping the mapping that finds them."""
        kv = FakeKV()
        kv.data[MANIFEST_CONFIG_KEY] = {
            "good": {
                "name": "good",
                "collection_type": "records",
                "embedding_dimension": 1024,
                "strategy_name": "single",
            },
            "bad": {"unexpected_field": True},
        }

        with pytest.raises(ValueError, match="bad"):
            await _store(kv).list(fresh=True, strict=True)

    @pytest.mark.asyncio
    async def test_non_mapping_manifest_raises_for_a_strict_reader(self):
        kv = FakeKV()
        kv.data[MANIFEST_CONFIG_KEY] = ["not", "a", "mapping"]

        with pytest.raises(ValueError, match="not a mapping"):
            await _store(kv).list(fresh=True, strict=True)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("stored", [[], "", 0, False], ids=["empty-list", "empty-string", "zero", "false"])
    async def test_a_falsy_non_mapping_raises_for_a_strict_reader(self, stored):
        """A falsy value that is not a mapping is still malformed. It must reach
        the check rather than be coerced to {} first, which a strict reader
        would take for an empty manifest."""
        kv = FakeKV()
        kv.data[MANIFEST_CONFIG_KEY] = stored

        with pytest.raises(ValueError, match="not a mapping"):
            await _store(kv).list(fresh=True, strict=True)

    @pytest.mark.asyncio
    async def test_non_mapping_manifest_reads_as_empty_otherwise(self):
        kv = FakeKV()
        kv.data[MANIFEST_CONFIG_KEY] = ["not", "a", "mapping"]

        assert await _store(kv).list(fresh=True) == []

    @pytest.mark.asyncio
    async def test_second_collection_type_claiming_one_name_is_rejected(self):
        """Two datasets in one physical collection would make the rebuild flow
        recreate it at the wrong dimension for one of them."""
        store = _store(FakeKV())
        await store.record(_entry("shared", ctype="records"))

        with pytest.raises(ManifestConflictError):
            await store.record(_entry("shared", ctype="entities"))

    @pytest.mark.asyncio
    async def test_missing_key_reads_as_empty(self):
        kv = FakeKV()
        kv.data[MANIFEST_CONFIG_KEY] = None
        assert await _store(kv).list() == []


class TestUnreadableStore:
    """A KV store that cannot be read must not look like an empty manifest to
    a caller that acts on emptiness. Without strict, the delete path reads []
    as "no collections", deletes from none of them, and drops the mapping the
    orphan sweeper needs to find the points again."""

    @pytest.mark.asyncio
    async def test_an_unreadable_store_raises_when_strict(self):
        kv = FakeKV()
        kv.data[MANIFEST_CONFIG_KEY] = {
            "records": {"name": "records", "collection_type": "records"}
        }
        kv.down = True
        store = CollectionManifestStore(kv.as_config_service(), MagicMock())

        with pytest.raises(RuntimeError):
            await store.list(fresh=True, strict=True)

    @pytest.mark.asyncio
    async def test_an_unreadable_store_still_reads_as_empty_by_default(self):
        """Every caller that is not deleting keeps today's behaviour."""
        kv = FakeKV()
        kv.down = True
        store = CollectionManifestStore(kv.as_config_service(), MagicMock())

        assert await store.list(fresh=True) == []



class TestReadModifyWriteNeverClobbers:
    """record() and forget() read the whole manifest, change one entry, and
    write the whole manifest back. A read that failed answered {}, so a store
    that failed the read but took the write erased every other collection:
    one ensure_collection wiped the manifest down to itself. FakeKV answers a
    failed read the way the real get_config does -- default, unless asked to
    raise -- and takes writes while down, which is the flapping case.
    """

    @staticmethod
    def _seeded():
        kv = FakeKV()
        kv.data[MANIFEST_CONFIG_KEY] = {
            "a": {"name": "a", "collection_type": "records", "embedding_dimension": 1024, "strategy_name": "single"},
            "b": {"name": "b", "collection_type": "records", "embedding_dimension": 1024, "strategy_name": "single"},
        }
        return kv

    @pytest.mark.asyncio
    async def test_record_over_an_unreadable_store_does_not_erase_the_others(self):
        kv = self._seeded()
        kv.down = True
        writes_before = kv.writes

        with pytest.raises(RuntimeError):
            await _store(kv).record(_entry("c"))

        assert kv.writes == writes_before, "record wrote after a read it could not make"
        assert kv.names() == {"a", "b"}

    @pytest.mark.asyncio
    async def test_forget_over_an_unreadable_store_raises_instead_of_reporting_success(self):
        kv = self._seeded()
        kv.down = True

        with pytest.raises(RuntimeError):
            await _store(kv).forget("a")

        assert kv.names() == {"a", "b"}

    @pytest.mark.asyncio
    async def test_a_rejected_write_raises_and_does_not_claim_the_new_state(self):
        """set_config answers False on a store failure. Ignoring it made record()
        succeed with nothing stored, and cached the entry as if it were."""
        kv = self._seeded()
        svc = kv.as_config_service()
        svc.set_config = AsyncMock(return_value=False)
        bridge_cas(svc)
        store = CollectionManifestStore(svc, MagicMock())

        await store.record(_entry("c"))  # the first entry is created, not written over
        with pytest.raises(RuntimeError, match="Could not save the collection manifest"):
            await store.record(_entry("c", dimension=768))

        assert (await store.get("c")).embedding_dimension == 1024, "cache claims a write that failed"

    @pytest.mark.asyncio
    async def test_record_still_repairs_malformed_content(self):
        """Rewriting a malformed manifest is how it repairs itself, so the
        read-modify-write stays permissive about content -- only an unreadable
        store stops it. A strict content check here would leave a bad manifest
        unable to heal and block every ensure_collection."""
        kv = FakeKV()
        kv.data[MANIFEST_CONFIG_KEY] = ["not", "a", "mapping"]

        await _store(kv).record(_entry("c"))

        assert kv.names() == {"c"}
        assert [e.name for e in await _store(kv).list(fresh=True, strict=True)] == ["c"]


class TestAddingOnlyIfAbsent:
    """Adoption adds an entry only where the manifest has none, and never replaces one recorded meanwhile."""

    @pytest.mark.asyncio
    async def test_it_answers_whether_it_wrote(self) -> None:
        kv = FakeKV()
        store = _store(kv)
        assert await store.record(_entry("a")) is True
        assert await store.record(_entry("a")) is False  # identical: nothing written
        assert await store.record(_entry("a", dimension=768), only_if_absent=True) is False
        assert (await _store(kv).get("a", fresh=True)).embedding_dimension == 1024

    @pytest.mark.asyncio
    async def test_over_a_forgotten_entry_a_writer_that_recorded_it_meanwhile_is_kept(self) -> None:
        kv = FakeKV()
        kv.data[MANIFEST_CONFIG_KEY] = {"a": asdict(_entry("a"))}  # an earlier release's whole-map value names it
        await _store(kv).forget("a")  # so its own key now holds a tombstone
        assert kv.data[MANIFEST_ENTRY_PREFIX + "a"] == {"forgotten": True}
        writer = asdict(ManagedCollection("a", "records", 1024, "single", "BAAI/bge-m3"))
        adopter = kv.as_config_service()
        put = adopter.update_config

        async def writer_first(key, *args, **kwargs):  # noqa: ANN202
            # Another process records the collection, with its model, after the adopter read the tombstone.
            if key == MANIFEST_ENTRY_PREFIX + "a" and kv.data[key] == {"forgotten": True}:
                kv.data[key] = writer
            return await put(key, *args, **kwargs)

        adopter.update_config = writer_first
        added = await CollectionManifestStore(adopter, MagicMock()).record(_entry("a"), only_if_absent=True)

        assert added is False
        assert kv.data[MANIFEST_ENTRY_PREFIX + "a"] == writer


class TestRepairNeverDropsAWriterMeanwhile:
    """Any write repairs what the last read could not use, other collections' entries included. A writer that recorded
    one of those collections, with its model, after the repair read the malformed value must keep its entry: deleting
    or tombstoning it lost the model, and adoption then added the collection again without one."""

    MODEL = "BAAI/bge-m3"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("legacy", [False, True], ids=["own-key-only", "also-in-whole-map-value"])
    async def test_a_model_recorded_after_the_repair_read_is_kept(self, legacy) -> None:
        kv = FakeKV()
        key = MANIFEST_ENTRY_PREFIX + "a"
        if legacy:
            kv.data[MANIFEST_CONFIG_KEY] = {"a": asdict(_entry("a"))}
        kv.data[key] = {"unexpected_field": True}
        writer = asdict(ManagedCollection("a", "records", 1024, "single", self.MODEL))
        adopter = kv.as_config_service()
        read_for_update = adopter.read_config_for_update

        async def writer_lands_after_the_read(k, *args, **kwargs):  # noqa: ANN202
            snapshot = await read_for_update(k, *args, **kwargs)
            if k == key and kv.data.get(k) == {"unexpected_field": True}:
                kv.data[k] = writer  # another process records the collection with its model
            return snapshot

        adopter.read_config_for_update = writer_lands_after_the_read
        await CollectionManifestStore(adopter, MagicMock()).record(_entry("c"))  # another collection's write repairs

        assert kv.data[key] == writer

    @pytest.mark.asyncio
    async def test_a_model_recorded_after_the_repair_read_of_a_whole_map_entry_is_kept(self) -> None:
        kv = FakeKV()
        key = MANIFEST_ENTRY_PREFIX + "a"
        kv.data[MANIFEST_CONFIG_KEY] = {"a": {"unexpected_field": True}}  # malformed, and only in the whole-map value
        writer = asdict(ManagedCollection("a", "records", 1024, "single", self.MODEL))
        adopter = kv.as_config_service()
        read_for_update = adopter.read_config_for_update

        async def writer_lands_after_the_read(k, *args, **kwargs):  # noqa: ANN202
            snapshot = await read_for_update(k, *args, **kwargs)
            if k == key and k not in kv.data:
                kv.data[k] = writer  # another process records the collection, under its own key, with its model
            return snapshot

        adopter.read_config_for_update = writer_lands_after_the_read
        await CollectionManifestStore(adopter, MagicMock()).record(_entry("c"))  # another collection's write repairs

        assert kv.data[key] == writer


class TestAdoptionLeavesAnUnreadableEntry:
    """A stored value this release cannot read may still name the collection's model (a newer release's shape, read
    after a rollback): adoption leaves it for the write that knows the model, rather than replacing it with none."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("legacy", [False, True], ids=["own-key-only", "whole-map-value-names-the-model"])
    async def test_adoption_does_not_replace_it(self, legacy) -> None:
        kv = FakeKV()
        key = MANIFEST_ENTRY_PREFIX + "a"
        newer = {**asdict(ManagedCollection("a", "records", 1024, "single", "BAAI/bge-m3")), "a_newer_field": 1}
        if legacy:
            kv.data[MANIFEST_CONFIG_KEY] = {"a": asdict(ManagedCollection("a", "records", 1024, "single", "BAAI/bge-m3"))}
        kv.data[key] = newer

        added = await _store(kv).record(_entry("a"), only_if_absent=True)

        assert added is False
        assert kv.data[key] == newer


class TestAnEntryThatNamesItsModelIsNeverLost:
    """Which model built a collection is stated only in its manifest entry. A write that does not know the model (any
    other collection's write repairs what the last read could not use) must never remove that statement, and a reader
    that acts on what is missing (a model change, a delete) must keep refusing while it cannot be read."""

    MODEL = "BAAI/bge-m3"

    @pytest.mark.asyncio
    async def test_a_newer_release_entry_is_read_with_its_model(self) -> None:
        kv = FakeKV()
        kv.data[MANIFEST_ENTRY_PREFIX + "records"] = {
            **asdict(ManagedCollection("records", "records", 1024, "single", self.MODEL)),
            "a_field_from_a_newer_release": 1,
        }
        entries = await _store(kv).list(fresh=True, strict=True)
        assert [(e.name, e.embedding_model) for e in entries] == [("records", self.MODEL)]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("legacy", [False, True], ids=["own-key", "whole-map-value-only"])
    async def test_an_unreadable_entry_naming_a_model_survives_another_collections_write(self, legacy) -> None:
        kv = FakeKV()
        unreadable = {"name": "records", "embedding_model": self.MODEL}  # no dimension: this release cannot read it
        if legacy:
            kv.data[MANIFEST_CONFIG_KEY] = {"records": unreadable}
        else:
            kv.data[MANIFEST_ENTRY_PREFIX + "records"] = unreadable

        await _store(kv).record(_entry("memory"))

        if legacy:
            assert kv.data[MANIFEST_CONFIG_KEY] == {"records": unreadable}
            assert MANIFEST_ENTRY_PREFIX + "records" not in kv.data  # no tombstone hides it
        else:
            assert kv.data[MANIFEST_ENTRY_PREFIX + "records"] == unreadable
        with pytest.raises(ValueError):
            await _store(kv).list(fresh=True, strict=True)  # a model change or a delete keeps refusing
        assert await _store(kv).record(_entry("records"), only_if_absent=True) is False  # adoption leaves it too

    @pytest.mark.asyncio
    async def test_the_write_that_knows_the_model_replaces_it(self) -> None:
        kv = FakeKV()
        kv.data[MANIFEST_ENTRY_PREFIX + "records"] = {"name": "records", "embedding_model": self.MODEL}
        right = ManagedCollection("records", "records", 1024, "single", self.MODEL)

        assert await _store(kv).record(right) is True
        assert await _store(kv).list(fresh=True, strict=True) == [right]


class TestAKeptEntryIsClearedAndRebuiltOnlyOnPurpose:
    """A kept entry (unreadable, names a model) goes with its collection, is replaced only by a rebuild of exactly the
    value read, and is warned about once, not on every read."""

    MODEL = "BAAI/bge-m3"
    DAMAGED = {"name": "a", "embedding_model": "BAAI/bge-m3"}

    @pytest.mark.asyncio
    @pytest.mark.parametrize("legacy", [False, True], ids=["own-key", "whole-map-value-only"])
    async def test_forget_removes_it(self, legacy) -> None:
        kv = FakeKV()
        if legacy:
            kv.data[MANIFEST_CONFIG_KEY] = {"a": dict(self.DAMAGED)}
        else:
            kv.data[MANIFEST_ENTRY_PREFIX + "a"] = dict(self.DAMAGED)

        await _store(kv).forget("a")

        assert kv.names() == set()
        assert await _store(kv).list(fresh=True, strict=True) == []

    @pytest.mark.asyncio
    async def test_a_rebuild_writes_only_over_a_kept_entry(self) -> None:
        kv = FakeKV()
        rebuilt = ManagedCollection("a", "records", 1024, "single", self.MODEL)
        assert await _store(kv).record(rebuilt, restore_unreadable=True) is False  # nothing kept: nothing written
        assert kv.data == {}
        kv.data[MANIFEST_ENTRY_PREFIX + "a"] = dict(self.DAMAGED)
        assert await _store(kv).record(rebuilt, restore_unreadable=True) is True
        assert await _store(kv).list(fresh=True, strict=True) == [rebuilt]

    @pytest.mark.asyncio
    async def test_a_rebuild_never_replaces_a_writer_meanwhile(self) -> None:
        kv = FakeKV()
        key = MANIFEST_ENTRY_PREFIX + "a"
        kv.data[key] = dict(self.DAMAGED)
        writer = asdict(ManagedCollection("a", "records", 768, "single", self.MODEL))
        rebuilder = kv.as_config_service()
        put = rebuilder.update_config

        async def writer_first(k, *args, **kwargs):  # noqa: ANN202
            if k == key and kv.data[k] == self.DAMAGED:
                kv.data[k] = writer  # the collection's own writer records it after the rebuild read the damaged value
            return await put(k, *args, **kwargs)

        rebuilder.update_config = writer_first
        restored = await CollectionManifestStore(rebuilder, MagicMock()).record(
            ManagedCollection("a", "records", 1024, "single", self.MODEL), restore_unreadable=True
        )

        assert restored is False
        assert kv.data[key] == writer

    @pytest.mark.asyncio
    async def test_it_is_warned_about_once(self) -> None:
        kv = FakeKV()
        kv.data[MANIFEST_ENTRY_PREFIX + "a"] = dict(self.DAMAGED)
        logger = MagicMock()
        logger.isEnabledFor.return_value = True
        store = CollectionManifestStore(kv.as_config_service(), logger)
        for _ in range(3):
            await store.list(fresh=True)
        kept_lines = [c for c in logger.log.call_args_list if c.args[1:2] == ("vector.manifest.entry_kept",)]
        assert len(kept_lines) == 1


class TestTheConditionalRepairsLeaveWhatChanged:
    @pytest.mark.asyncio
    async def test_adoption_leaves_an_unreadable_value_that_names_no_model(self) -> None:
        kv = FakeKV()
        key = MANIFEST_ENTRY_PREFIX + "a"
        kv.data[key] = {"unexpected_field": True}

        assert await _store(kv).record(_entry("a"), only_if_absent=True) is False
        assert kv.data[key] == {"unexpected_field": True}  # repaired by the next write that is not an adoption

    @pytest.mark.asyncio
    async def test_an_unusable_whole_map_value_replaced_since_the_read_is_kept(self) -> None:
        kv = FakeKV()
        kv.data[MANIFEST_CONFIG_KEY] = ["not", "a", "mapping"]
        replacement = {"b": asdict(_entry("b"))}
        writer = kv.as_config_service()
        read_for_update = writer.read_config_for_update

        async def replaced_after_the_read(k, *args, **kwargs):  # noqa: ANN202
            snapshot = await read_for_update(k, *args, **kwargs)
            if k == MANIFEST_CONFIG_KEY and isinstance(kv.data.get(k), list):
                kv.data[k] = replacement  # another process wrote a usable value after the repair read
            return snapshot

        writer.read_config_for_update = replaced_after_the_read
        await CollectionManifestStore(writer, MagicMock()).record(_entry("c"))

        assert kv.data[MANIFEST_CONFIG_KEY] == replacement
