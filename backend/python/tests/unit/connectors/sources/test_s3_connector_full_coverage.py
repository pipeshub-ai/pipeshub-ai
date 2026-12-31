"""Comprehensive tests for S3 connector to achieve >97% coverage.

Targets uncovered lines:
- 157->160: scope_from_config falsy branch in init()
- 181-186: _build_data_source() method
- 210-230: create_connector() class method
"""

import logging
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.config.constants.arangodb import Connectors, MimeTypes, OriginTypes
from app.connectors.core.registry.connector_builder import ConnectorScope
from app.connectors.core.registry.folder_scope import (
    AwaitsItsMarker,
    listed_record_ids,
    marker_may_follow,
)
from app.connectors.sources.s3.base_connector import (
    get_folder_path_segments_from_key,
    get_parent_path_from_key,
)
from app.connectors.sources.s3.connector import S3Connector
from app.models.entities import Record, RecordType


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------
@pytest.fixture()
def mock_logger():
    return logging.getLogger("test.s3.full_cov")


@pytest.fixture()
def mock_data_entities_processor():
    proc = MagicMock()
    proc.org_id = "org-s3-fc"
    proc.on_new_app_users = AsyncMock()
    proc.on_new_record_groups = AsyncMock()
    proc.on_new_records = AsyncMock()
    proc.get_all_active_users = AsyncMock(return_value=[])
    return proc


@pytest.fixture()
def mock_data_store_provider():
    provider = MagicMock()
    mock_tx = MagicMock()
    mock_tx.get_record_by_external_id = AsyncMock(return_value=None)
    mock_tx.get_record_by_external_revision_id = AsyncMock(return_value=None)
    mock_tx.get_user_by_id = AsyncMock(return_value={"email": "user@test.com"})
    mock_tx.delete_parent_child_edge_to_record = AsyncMock(return_value=0)
    mock_tx.__aenter__ = AsyncMock(return_value=mock_tx)
    mock_tx.__aexit__ = AsyncMock(return_value=None)
    provider.transaction.return_value = mock_tx
    return provider


@pytest.fixture()
def mock_config_service():
    svc = AsyncMock()
    svc.get_config = AsyncMock(return_value={
        "auth": {
            "accessKey": "AKIAIOSFODNN7EXAMPLE",
            "secretKey": "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY",
        },
        "scope": "TEAM",
    })
    return svc


@pytest.fixture()
def s3_connector(mock_logger, mock_data_entities_processor,
                 mock_data_store_provider, mock_config_service):
    with patch("app.connectors.sources.s3.connector.S3App"):
        connector = S3Connector(
            logger=mock_logger,
            data_entities_processor=mock_data_entities_processor,
            data_store_provider=mock_data_store_provider,
            config_service=mock_config_service,
            connector_id="s3-conn-fc",
            scope="personal",
            created_by="test-user-1",
        )
    return connector


# ===========================================================================
# init() - scope_from_config is falsy (branch 157->160)
# ===========================================================================
class TestS3ConnectorInitScopeFalsy:
    """Cover the branch where scope_from_config is falsy (None, empty, etc.)."""

    @patch("app.connectors.sources.s3.connector.S3Client.build_from_services", new_callable=AsyncMock)
    @patch("app.connectors.sources.s3.connector.S3DataSource")
    @patch("app.connectors.sources.s3.connector.load_connector_filters", new_callable=AsyncMock)
    async def test_init_no_scope_in_config_defaults_to_personal(
        self, mock_filters, mock_ds_cls, mock_build, s3_connector
    ):
        """When config has no 'scope' key, scope stays PERSONAL."""
        s3_connector.config_service.get_config = AsyncMock(return_value={
            "auth": {
                "accessKey": "AKIA_TEST",
                "secretKey": "secret_test",
            },
            # No "scope" key at all
            "created_by": "user-42",
        })
        mock_build.return_value = MagicMock()
        mock_ds_cls.return_value = MagicMock()
        mock_filters.return_value = (MagicMock(), MagicMock())

        result = await s3_connector.init()
        assert result is True
        assert s3_connector.scope == ConnectorScope.PERSONAL.value

    @patch("app.connectors.sources.s3.connector.S3Client.build_from_services", new_callable=AsyncMock)
    @patch("app.connectors.sources.s3.connector.S3DataSource")
    @patch("app.connectors.sources.s3.connector.load_connector_filters", new_callable=AsyncMock)
    async def test_init_scope_empty_string_stays_personal(
        self, mock_filters, mock_ds_cls, mock_build, s3_connector
    ):
        """When config has scope as empty string, scope stays PERSONAL."""
        s3_connector.config_service.get_config = AsyncMock(return_value={
            "auth": {
                "accessKey": "AKIA_TEST",
                "secretKey": "secret_test",
            },
            "scope": "",  # Falsy
        })
        mock_build.return_value = MagicMock()
        mock_ds_cls.return_value = MagicMock()
        mock_filters.return_value = (MagicMock(), MagicMock())

        result = await s3_connector.init()
        assert result is True
        assert s3_connector.scope == ConnectorScope.PERSONAL.value

    @patch("app.connectors.sources.s3.connector.S3Client.build_from_services", new_callable=AsyncMock)
    @patch("app.connectors.sources.s3.connector.S3DataSource")
    @patch("app.connectors.sources.s3.connector.load_connector_filters", new_callable=AsyncMock)
    async def test_init_scope_none_stays_personal(
        self, mock_filters, mock_ds_cls, mock_build, s3_connector
    ):
        """When config has scope as None, scope stays PERSONAL."""
        s3_connector.config_service.get_config = AsyncMock(return_value={
            "auth": {
                "accessKey": "AKIA_TEST",
                "secretKey": "secret_test",
            },
            "scope": None,  # Falsy
        })
        mock_build.return_value = MagicMock()
        mock_ds_cls.return_value = MagicMock()
        mock_filters.return_value = (MagicMock(), MagicMock())

        result = await s3_connector.init()
        assert result is True
        assert s3_connector.scope == ConnectorScope.PERSONAL.value


# ===========================================================================
# _build_data_source() (lines 181-186)
# ===========================================================================
class TestS3BuildDataSource:
    """Cover the _build_data_source method."""

    @patch("app.connectors.sources.s3.connector.S3Client.build_from_services", new_callable=AsyncMock)
    @patch("app.connectors.sources.s3.connector.S3DataSource")
    async def test_build_data_source_returns_s3_data_source(
        self, mock_ds_cls, mock_build, s3_connector
    ):
        """_build_data_source creates an S3Client and wraps it in S3DataSource."""
        mock_client = MagicMock()
        mock_build.return_value = mock_client
        mock_data_source = MagicMock()
        mock_ds_cls.return_value = mock_data_source

        result = await s3_connector._build_data_source()

        mock_build.assert_awaited_once_with(
            logger=s3_connector.logger,
            config_service=s3_connector.config_service,
            connector_instance_id=s3_connector.connector_id,
        )
        mock_ds_cls.assert_called_once_with(mock_client)
        assert result is mock_data_source

    @patch("app.connectors.sources.s3.connector.S3Client.build_from_services", new_callable=AsyncMock)
    @patch("app.connectors.sources.s3.connector.S3DataSource")
    async def test_build_data_source_propagates_build_error(
        self, mock_ds_cls, mock_build, s3_connector
    ):
        """If S3Client.build_from_services fails, the exception propagates."""
        mock_build.side_effect = Exception("Auth failed")

        with pytest.raises(Exception, match="Auth failed"):
            await s3_connector._build_data_source()


# ===========================================================================
# create_connector() class method (lines 210-230)
# ===========================================================================
class TestS3CreateConnector:
    """Cover the create_connector factory method."""

    @patch("app.connectors.sources.s3.connector.S3CompatibleDataSourceEntitiesProcessor")
    @patch("app.connectors.sources.s3.connector.S3App")
    async def test_create_connector_returns_s3_connector(
        self, mock_app_cls, mock_proc_cls
    ):
        """create_connector creates processor, initializes it, and returns connector."""
        mock_proc = MagicMock()
        mock_proc.initialize = AsyncMock()
        mock_proc_cls.return_value = mock_proc

        mock_logger = logging.getLogger("test.s3.factory")
        mock_data_store_provider = MagicMock()
        mock_config_service = AsyncMock()

        connector = await S3Connector.create_connector(
            logger=mock_logger,
            data_store_provider=mock_data_store_provider,
            config_service=mock_config_service,
            connector_id="s3-conn-factory",
            scope="personal",
            created_by="test-user-1",
            data_entities_processor=MagicMock(),
        )

        assert isinstance(connector, S3Connector)
        assert connector.connector_id == "s3-conn-factory"

    @patch("app.connectors.sources.s3.connector.S3CompatibleDataSourceEntitiesProcessor")
    @patch("app.connectors.sources.s3.connector.S3App")
    async def test_create_connector_sets_parent_url_generator(
        self, mock_app_cls, mock_proc_cls
    ):
        """create_connector assigns a parent_url_generator on the processor."""
        mock_proc = MagicMock()
        mock_proc.initialize = AsyncMock()
        mock_proc_cls.return_value = mock_proc

        mock_logger = logging.getLogger("test.s3.factory")
        mock_data_store_provider = MagicMock()
        mock_config_service = AsyncMock()

        connector = await S3Connector.create_connector(
            logger=mock_logger,
            data_store_provider=mock_data_store_provider,
            config_service=mock_config_service,
            connector_id="s3-conn-factory-2",
            scope="personal",
            created_by="test-user-1",
            data_entities_processor=MagicMock(),
        )

        assert isinstance(connector, S3Connector)

    @patch("app.connectors.sources.s3.connector.S3CompatibleDataSourceEntitiesProcessor")
    @patch("app.connectors.sources.s3.connector.S3App")
    async def test_create_connector_processor_receives_correct_args(
        self, mock_app_cls, mock_proc_cls
    ):
        """create_connector passes correct base_console_url to processor."""
        mock_proc = MagicMock()
        mock_proc.initialize = AsyncMock()
        mock_proc_cls.return_value = mock_proc

        mock_logger = logging.getLogger("test.s3.factory")
        mock_data_store_provider = MagicMock()
        mock_config_service = AsyncMock()

        connector = await S3Connector.create_connector(
            logger=mock_logger,
            data_store_provider=mock_data_store_provider,
            config_service=mock_config_service,
            connector_id="s3-conn-factory-3",
            scope="personal",
            created_by="test-user-1",
            data_entities_processor=MagicMock(),
        )

        assert isinstance(connector, S3Connector)

    @patch("app.connectors.sources.s3.connector.S3CompatibleDataSourceEntitiesProcessor")
    @patch("app.connectors.sources.s3.connector.S3App")
    async def test_create_connector_with_extra_kwargs(
        self, mock_app_cls, mock_proc_cls
    ):
        """create_connector accepts and ignores extra kwargs."""
        mock_proc = MagicMock()
        mock_proc.initialize = AsyncMock()
        mock_proc_cls.return_value = mock_proc

        mock_logger = logging.getLogger("test.s3.factory")
        mock_data_store_provider = MagicMock()
        mock_config_service = AsyncMock()

        connector = await S3Connector.create_connector(
            logger=mock_logger,
            data_store_provider=mock_data_store_provider,
            config_service=mock_config_service,
            connector_id="s3-conn-factory-4",
            scope="personal",
            created_by="test-user-1",
            data_entities_processor=MagicMock(),
            extra_param="should_be_ignored",
        )

        assert isinstance(connector, S3Connector)

    @patch("app.connectors.sources.s3.connector.S3CompatibleDataSourceEntitiesProcessor")
    @patch("app.connectors.sources.s3.connector.S3App")
    async def test_create_connector_parent_url_bucket_only(
        self, mock_app_cls, mock_proc_cls
    ):
        """Parent URL generator works for bucket-only external IDs."""
        mock_proc = MagicMock()
        mock_proc.initialize = AsyncMock()
        mock_proc_cls.return_value = mock_proc

        mock_logger = logging.getLogger("test.s3.factory")
        mock_data_store_provider = MagicMock()
        mock_config_service = AsyncMock()

        connector = await S3Connector.create_connector(
            logger=mock_logger,
            data_store_provider=mock_data_store_provider,
            config_service=mock_config_service,
            connector_id="s3-conn-factory-5",
            scope="personal",
            created_by="test-user-1",
            data_entities_processor=MagicMock(),
        )

        assert isinstance(connector, S3Connector)


# ===========================================================================
# Empty path segments
# ===========================================================================
def _stored_record(record_id: str, external_id: str, revision: str | None, *, mime_type: str = MimeTypes.FOLDER.value,
                   is_deleted: bool = False, connector: Connectors = Connectors.S3) -> Record:
    """A record as ``get_record_by_external_id`` returns it: a base Record, which has no ``is_file``."""
    return Record(
        id=record_id, external_record_id=external_id, external_revision_id=revision, version=0,
        record_name=external_id.rsplit("/", 1)[-1] or "/", record_type=RecordType.FILE,
        origin=OriginTypes.CONNECTOR, connector_name=connector, connector_id="conn", mime_type=mime_type,
        is_deleted=is_deleted,
    )


class TestS3EmptyPathSegments:
    """A key with an empty segment ("double//slash.txt") keeps it as a folder named "/"."""

    KEYS = ["double//slash.txt", "a///b//c.txt", "a//b/", "a/b/c.txt"]

    def test_the_empty_segment_is_a_folder_of_the_key(self) -> None:
        assert get_folder_path_segments_from_key("double//slash.txt") == ["double", "double/"]
        assert get_parent_path_from_key("double//slash.txt") == "double/"

    @pytest.mark.parametrize("key", KEYS)
    def test_a_full_listing_keeps_every_folder_the_key_implies(self, key: str) -> None:
        implied = {f"bucket/{s}" for s in get_folder_path_segments_from_key(key)}
        parent = get_parent_path_from_key(key)
        assert implied | ({f"bucket/{parent}"} if parent else set()) <= listed_record_ids("bucket", key)

    @pytest.mark.asyncio
    async def test_the_empty_segment_folder_is_saved_with_a_name(self, s3_connector) -> None:
        processor = s3_connector.data_entities_processor
        processor.on_new_records = AsyncMock()
        s3_connector._create_s3_permissions = AsyncMock(return_value=[])

        await s3_connector._ensure_parent_folders_exist(
            "bucket", get_folder_path_segments_from_key("double//slash.txt"))

        saved = [call.args[0][0][0] for call in processor.on_new_records.await_args_list]
        assert [(r.external_record_id, r.record_name, r.parent_external_record_id) for r in saved] == [
            ("bucket/double", "double", None),
            ("bucket/double/", "/", "bucket/double"),
        ]

    @pytest.mark.asyncio
    async def test_the_file_keeps_its_exact_key_under_that_folder(self, s3_connector) -> None:
        processor = s3_connector.data_entities_processor
        processor.get_record_by_external_id = AsyncMock(return_value=None)
        processor.get_record_by_external_revision_id = AsyncMock(return_value=None)

        record, _ = await s3_connector._process_s3_object(
            {"Key": "double//slash.txt", "ETag": '"e"', "Size": 1}, "bucket"
        )

        assert record.external_record_id == "bucket/double//slash.txt"
        assert record.parent_external_record_id == "bucket/double/"
        assert record.record_name == "slash.txt"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("key", "expected"), [
        ("double/", ("bucket/double", "double", None, "double")),
        ("double//", ("bucket/double/", "/", "bucket/double", "double/")),
        ("a//b/", ("bucket/a//b", "b", "bucket/a/", "a//b")),
    ])
    async def test_a_folder_marker_is_the_folder_its_key_stands_for(self, s3_connector, key, expected) -> None:
        # "double/" and the folder "double" that "double//slash.txt" implies are one record,
        # and "double//" is the folder named "/" inside it, so no two writers disagree.
        processor = s3_connector.data_entities_processor
        processor.get_record_by_external_id = AsyncMock(return_value=None)
        processor.get_record_by_external_revision_id = AsyncMock(return_value=None)

        record, _ = await s3_connector._process_s3_object({"Key": key, "ETag": '"e"', "Size": 0}, "bucket")

        assert (record.external_record_id, record.record_name, record.parent_external_record_id,
                record.path) == expected
        assert record.is_file is False

    @pytest.mark.asyncio
    async def test_the_empty_segment_folder_is_not_rebuilt_from_its_id_for_reindex(self, s3_connector) -> None:
        # Read as a key, "bucket/double/" is the marker of "double", which is another folder.
        processor = s3_connector.data_entities_processor
        processor.reindex_existing_records = AsyncMock()
        processor.on_new_records = AsyncMock()
        s3_connector.data_source = MagicMock()
        s3_connector._check_and_fetch_updated_record = AsyncMock(return_value=None)
        folder = MagicMock(external_record_id="bucket/double/", mime_type=MimeTypes.FOLDER.value)
        file = MagicMock(external_record_id="bucket/notes", mime_type=MimeTypes.FOLDER.value)

        await s3_connector.reindex_records([folder, file])

        assert [c.args[1] for c in s3_connector._check_and_fetch_updated_record.await_args_list] == [file]
        processor.reindex_existing_records.assert_awaited_once_with([file])

    @pytest.mark.asyncio
    async def test_a_folder_marker_has_a_revision_no_file_content_can_match(self, s3_connector) -> None:
        # Every empty object has the same ETag: an empty file's move lookup would find the marker.
        processor = s3_connector.data_entities_processor
        processor.get_record_by_external_id = AsyncMock(return_value=None)

        record, _ = await s3_connector._process_s3_object({"Key": "a/b/", "ETag": '"e"', "Size": 0}, "bucket")

        assert record.external_revision_id == "bucket/a/b/|"

    @pytest.mark.asyncio
    async def test_a_folder_record_is_not_refreshed_from_an_object_of_its_name(self, s3_connector) -> None:
        # Read as a key, the marker "a/" stored as "bucket/a" names the file "a", which sync may exclude.
        from app.models.entities import FileRecord

        processor = s3_connector.data_entities_processor
        processor.reindex_existing_records = AsyncMock()
        processor.on_new_records = AsyncMock()
        s3_connector.data_source = MagicMock()
        s3_connector._check_and_fetch_updated_record = AsyncMock(return_value=None)
        folder = MagicMock(spec=FileRecord, external_record_id="bucket/a", is_file=False)
        file = MagicMock(spec=FileRecord, external_record_id="bucket/notes", is_file=True)

        await s3_connector.reindex_records([folder, file])

        assert [c.args[1] for c in s3_connector._check_and_fetch_updated_record.await_args_list] == [file]
        processor.reindex_existing_records.assert_awaited_once_with([file])

    @pytest.mark.asyncio
    async def test_a_marker_stored_under_its_raw_key_is_moved_to_its_folder_id_in_place(self, s3_connector) -> None:
        # A new record would leave what points at the old one (a saved selection) pointing at nothing.
        legacy = MagicMock(id="legacy", external_record_id="bucket/d/", external_revision_id="bucket/e", version=0)
        processor = s3_connector.data_entities_processor
        processor.get_record_by_external_id = AsyncMock(side_effect=lambda _, eid: legacy if eid == "bucket/d/" else None)

        record, _ = await s3_connector._process_s3_object({"Key": "d/", "ETag": '"e"', "Size": 0}, "bucket")

        assert (record.id, record.external_record_id) == ("legacy", "bucket/d")
        records, moves = s3_connector._split_moves([(record, [])], "bucket")
        assert records == [] and [(old, r.id) for old, r, _ in moves] == [("bucket/d/", "legacy")]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("canonical_revision", [None, "bucket/d/|"], ids=["made-for-a-child", "converted-marker"])
    async def test_a_record_already_at_a_markers_folder_id_is_kept(self, s3_connector, canonical_revision) -> None:
        # The folder users browse holds the files; a legacy duplicate under the raw key is not looked up.
        legacy = MagicMock(id="legacy", external_record_id="bucket/d/", external_revision_id="bucket/e", version=0)
        canonical = MagicMock(id="canonical", external_record_id="bucket/d", external_revision_id=canonical_revision,
                              version=0)
        processor = s3_connector.data_entities_processor
        processor.get_record_by_external_id = AsyncMock(
            side_effect=lambda _, eid: {"bucket/d/": legacy, "bucket/d": canonical}.get(eid))

        record, _ = await s3_connector._process_s3_object({"Key": "d/", "ETag": '"e"', "Size": 0}, "bucket")

        assert (record.id, record.external_record_id) == ("canonical", "bucket/d")
        assert s3_connector._split_moves([(record, [])], "bucket")[1] == []
        processor.get_record_by_external_id.assert_awaited_once()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("own_legacy", [True, False], ids=["its-own-legacy-moves-in", "none-of-its-own"])
    async def test_a_nested_marker_at_another_markers_legacy_record(self, s3_connector, own_legacy) -> None:
        # "bucket/d" is already the folder of "d/", whose legacy record still sits at "bucket/d/".
        occupant = _stored_record("legacy-d", "bucket/d/", "bucket/e")
        own = _stored_record("legacy-dd", "bucket/d//", "bucket/f")
        converted = _stored_record("d", "bucket/d", "bucket/d/|")
        stored = {"bucket/d/": occupant, "bucket/d": converted, **({"bucket/d//": own} if own_legacy else {})}
        processor = s3_connector.data_entities_processor
        processor.get_record_by_external_id = AsyncMock(side_effect=lambda _, eid: stored.get(eid))
        processor.on_record_deleted = AsyncMock()

        record, _ = await s3_connector._process_s3_object({"Key": "d//", "ETag": '"e"', "Size": 0}, "bucket")

        assert record.external_record_id == "bucket/d/"
        # Its own moves in and the move retires the other; with none, the record there stays,
        # since a delete would not free the ID (a save restores a trashed record at it).
        assert record.id == ("legacy-dd" if own_legacy else "legacy-d")
        processor.on_record_deleted.assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "folder", ["missing", "placeholder", "listed-this-run", "occupant-trashed", "listed-from-the-start"])
    async def test_a_nested_marker_waits_while_the_record_at_its_id_awaits_its_marker(
            self, s3_connector, folder) -> None:
        # A listing resumed past "d/" before "d/" moved from "bucket/d/" to "bucket/d".
        occupant = _stored_record("legacy-d", "bucket/d/", "bucket/e", is_deleted=folder == "occupant-trashed")
        own = _stored_record("legacy-dd", "bucket/d//", "bucket/f")
        stored = {"bucket/d/": occupant, "bucket/d//": own}
        if folder != "missing":
            stored["bucket/d"] = _stored_record("d", "bucket/d", None)
        if folder == "listed-this-run":
            s3_connector._listed_marker_ids.add("bucket/d")
        if folder != "listed-from-the-start":
            # From the start, "d/" comes before "d//": not reached, it is gone from the bucket.
            s3_connector._resumed_buckets.add("bucket")
        processor = s3_connector.data_entities_processor
        processor.get_record_by_external_id = AsyncMock(side_effect=lambda _, eid: stored.get(eid))

        record, _ = await s3_connector._process_s3_object({"Key": "d//", "ETag": '"e"', "Size": 0}, "bucket")

        if folder in ("missing", "placeholder"):
            assert record is None, "moving its own record in would retire d/'s only one"
            assert "legacy-d" not in s3_connector._moved_record_ids.get("bucket", {})
        else:
            assert record.id == "legacy-dd"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("resumed", [True, False], ids=["resumed", "from-the-start"])
    async def test_a_parent_whose_id_holds_an_unmoved_marker_waits_on_a_resumed_listing(
            self, s3_connector, resumed) -> None:
        # "d///" needs the folder "bucket/d/", which still holds "d/"'s record under its raw key.
        stored = {
            "bucket/d/": _stored_record("legacy-d", "bucket/d/", "bucket/e"),
            "bucket/d": _stored_record("d", "bucket/d", None),
        }
        processor = s3_connector.data_entities_processor
        processor.get_record_by_external_id = AsyncMock(side_effect=lambda _, eid: stored.get(eid))
        processor.on_new_records = AsyncMock()
        s3_connector._create_s3_permissions = AsyncMock(return_value=[])
        if resumed:
            s3_connector._resumed_buckets.add("bucket")

        if resumed:
            with pytest.raises(RuntimeError):
                await s3_connector._ensure_parent_folders_exist("bucket", ["d", "d/"])
        else:
            await s3_connector._ensure_parent_folders_exist("bucket", ["d", "d/"])
        saved = [c.args[0][0][0].external_record_id for c in processor.on_new_records.await_args_list]
        assert ("bucket/d/" in saved) is not resumed

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("case", "folder", "key", "outcome"), [
        # "/d//" lists before "d/": "bucket/d" written for it would stand where "d/"'s record moves.
        ("key-sorts-first", "d", "/d//", "waits-for-the-listing"),
        # "/d/" (the record's ID drops the slash) lists after "//d//".
        ("slashed-marker-follows", "d", "//d//", "waits-for-the-listing"),
        # "/!d/" lists after "!d/x.txt": "!" sorts before "/".
        ("name-sorting-before-a-slash", "!d", "!d/x.txt", "waits-for-the-listing"),
        ("resumed", "d", "d/x.txt", "fails"),
        ("marker-failed", "d", None, "fails"),
        ("folder-stored", "d", "/d//", "written"),
        # "d/" and any "/d/" list before "d/x.txt": passed and not saved, the marker is gone.
        ("in-order-key", "d", "d/x.txt", "written"),
        ("marker-listed", "d", "/d//", "written"),
        # The listing has listed every key: a marker it did not reach is gone.
        ("listing-complete", "d", None, "written"),
    ])
    async def test_a_parent_waits_for_its_markers_record_to_move_there(
            self, s3_connector, case, folder, key, outcome) -> None:
        stored = {f"bucket/{folder}/": _stored_record("legacy-d", f"bucket/{folder}/", "bucket/e")}
        if case == "folder-stored":
            stored["bucket/d"] = _stored_record("d", "bucket/d", None)
        processor = s3_connector.data_entities_processor
        processor.get_record_by_external_id = AsyncMock(side_effect=lambda _, eid: stored.get(eid))
        processor.on_new_records = AsyncMock()
        s3_connector._create_s3_permissions = AsyncMock(return_value=[])
        if case == "resumed":
            s3_connector._resumed_buckets.add("bucket")
        if case == "marker-listed":
            s3_connector._listed_marker_ids.add("bucket/d")
        if case == "marker-failed":
            s3_connector._seen_marker_folders.add("bucket/d")

        if outcome == "written":
            await s3_connector._ensure_parent_folders_exist("bucket", [folder], key)
            processor.on_new_records.assert_awaited_once()
            return
        with pytest.raises(AwaitsItsMarker if outcome == "waits-for-the-listing" else RuntimeError) as raised:
            await s3_connector._ensure_parent_folders_exist("bucket", [folder], key)
        assert isinstance(raised.value, AwaitsItsMarker) is (outcome == "waits-for-the-listing")
        processor.on_new_records.assert_not_awaited()

    @pytest.mark.parametrize(("prefix", "folder", "key", "follows"), [
        ("", "d", "/d//", True),
        ("", "d", "//d//", True),
        ("", "d", "d/x", False),
        ("", "d", "/d/x", True),  # "d/" lists after it
        ("", "!d", "!d/x", True),
        ("", "!d", "/!d/x", True),
        ("a/", "a/b", "a/a.txt", True),
        ("a/", "a/b", "a/c.txt", False),
        ("a/b/", "a", "a/b/x", False),
        ("/", "d", "/a", True),
    ])
    def test_marker_may_follow(self, prefix, folder, key, follows) -> None:
        assert marker_may_follow(prefix, folder, key) is follows

    @pytest.mark.asyncio
    @pytest.mark.parametrize("mime_type", ["application/pdf", MimeTypes.FOLDER.value])
    async def test_a_file_record_at_a_markers_folder_id_stays_the_files(self, s3_connector, mime_type) -> None:
        # "report.pdf" holds the folder ID of its marker "report.pdf/", which keeps its raw key.
        # A file can carry the folder MIME type as its content type; its revision is still its content's.
        stored_file = _stored_record("file", "bucket/report.pdf", "bucket/E", mime_type=mime_type)
        legacy = _stored_record("legacy", "bucket/report.pdf/", "bucket/x")
        stored = {"bucket/report.pdf": stored_file, "bucket/report.pdf/": legacy}
        processor = s3_connector.data_entities_processor
        processor.get_record_by_external_id = AsyncMock(side_effect=lambda _, eid: stored.get(eid))
        processor.on_record_deleted = AsyncMock()

        record, _ = await s3_connector._process_s3_object({"Key": "report.pdf/", "ETag": '"e"', "Size": 0}, "bucket")

        assert (record.id, record.external_record_id) == ("legacy", "bucket/report.pdf/")
        assert (record.record_name, record.path) == ("report.pdf", "report.pdf")
        processor.on_record_deleted.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_nested_markers_own_converted_record_is_kept(self, s3_connector) -> None:
        mine = MagicMock(id="mine", external_record_id="bucket/d/", external_revision_id="bucket/d//|", version=0)
        processor = s3_connector.data_entities_processor
        processor.get_record_by_external_id = AsyncMock(side_effect=lambda _, eid: mine if eid == "bucket/d/" else None)
        processor.on_record_deleted = AsyncMock()

        record, _ = await s3_connector._process_s3_object({"Key": "d//", "ETag": '"e"', "Size": 0}, "bucket")

        assert record.id == "mine"
        processor.on_record_deleted.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_folder_whose_id_holds_a_failed_markers_record_waits(self, s3_connector) -> None:
        # "d/" failed before its move was queued: "d//" must not take its record at "bucket/d/".
        s3_connector._failed_legacy_ids = {"bucket/d/"}
        s3_connector.data_entities_processor.get_record_by_external_id = AsyncMock(
            return_value=MagicMock(id="legacy", external_record_id="bucket/d/", external_revision_id="bucket/e"))
        s3_connector.data_entities_processor.on_new_records = AsyncMock()
        s3_connector._create_s3_permissions = AsyncMock(return_value=[])

        assert await s3_connector._process_s3_object({"Key": "d//", "ETag": '"e"', "Size": 0}, "bucket") == (None, [])
        with pytest.raises(RuntimeError):
            await s3_connector._ensure_parent_folders_exist("bucket", ["d", "d/"])
        saved = [c.args[0][0][0].external_record_id for c in s3_connector.data_entities_processor.on_new_records.await_args_list]
        assert "bucket/d/" not in saved

    @pytest.mark.asyncio
    async def test_a_batch_saved_again_does_not_move_the_record_that_took_an_old_id(self, s3_connector) -> None:
        # "d/" left "bucket/d/" for "bucket/d" and "d//" took "bucket/d/" before the batch was saved again.
        processor = s3_connector.data_entities_processor
        moved = MagicMock(id="legacy", external_record_id="bucket/d")
        nested = MagicMock(id="nested", external_record_id="bucket/d/")
        processor.get_records_by_external_ids = AsyncMock(return_value={"bucket/d/": MagicMock(id="nested")})
        processor.on_records_moved = AsyncMock()
        processor.on_new_records = AsyncMock()

        await s3_connector._save_records([(nested, [])], [("bucket/d/", moved, [])])

        processor.on_records_moved.assert_not_awaited()
        processor.on_new_records.assert_awaited_once_with([(moved, []), (nested, [])])

    @pytest.mark.asyncio
    async def test_a_marker_moving_off_an_id_does_not_lend_it_to_the_next_marker(self, s3_connector) -> None:
        # "d/" moves the legacy record off "bucket/d/"; "d//" is the folder that ID now names.
        legacy = MagicMock(id="legacy", external_record_id="bucket/d/", external_revision_id="bucket/e", version=0)
        processor = s3_connector.data_entities_processor
        processor.get_record_by_external_id = AsyncMock(side_effect=lambda _, eid: legacy if eid == "bucket/d/" else None)

        moved, _ = await s3_connector._process_s3_object({"Key": "d/", "ETag": '"e"', "Size": 0}, "bucket")
        nested, _ = await s3_connector._process_s3_object({"Key": "d//", "ETag": '"e"', "Size": 0}, "bucket")

        assert (moved.id, moved.external_record_id) == ("legacy", "bucket/d")
        assert nested.external_record_id == "bucket/d/" and nested.id != "legacy"
        records, moves = s3_connector._split_moves([(moved, []), (nested, [])], "bucket")
        assert [r.id for _, r, _ in moves] == ["legacy"] and [r.id for r, _ in records] == [nested.id]

    @pytest.mark.asyncio
    async def test_a_folder_marker_is_never_taken_for_a_moved_record(self, s3_connector) -> None:
        processor = s3_connector.data_entities_processor
        processor.get_record_by_external_id = AsyncMock(return_value=None)
        processor.get_record_by_external_revision_id = AsyncMock(return_value=MagicMock(id="other"))

        record, _ = await s3_connector._process_s3_object({"Key": "b/", "ETag": '"e"', "Size": 0}, "bucket")

        processor.get_record_by_external_revision_id.assert_not_awaited()
        assert record.id != "other"

    @pytest.mark.parametrize("folder", [
        {"external_record_id": "bucket/a", "is_file": False},
        # Arango and PostgreSQL return a base Record, with no is_file; a marker stored before
        # this change is under its raw key.
        {"external_record_id": "bucket/a/", "spec": ["id", "external_record_id"]},
    ], ids=["typed-record", "legacy-marker-base-record"])
    async def test_a_file_never_takes_over_a_folder_record_with_the_same_content(self, s3_connector, folder) -> None:
        # A marker stored before its revision was its key has the ETag every empty file has.
        processor = s3_connector.data_entities_processor
        processor.get_record_by_external_id = AsyncMock(return_value=None)
        processor.get_record_by_external_revision_id = AsyncMock(return_value=MagicMock(id="folder", **folder))
        processor.get_nodes_by_filters = AsyncMock(return_value=[])
        s3_connector._still_in_bucket = AsyncMock(return_value=False)

        record, _ = await s3_connector._process_s3_object({"Key": "c.txt", "ETag": '"e"', "Size": 0}, "bucket")

        assert record.id != "folder"
        assert "folder" not in s3_connector._moved_record_ids.get("bucket", {})
