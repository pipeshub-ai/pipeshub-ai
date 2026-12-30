"""What a model is told about a record that exists but whose content is not indexed.

``is_not_indexed`` decides whether a status means the content cannot be read,
``not_indexed_note`` tells the model why, and ``record_metadata_lines`` names the
record when its typed form cannot be loaded. The fetch tests lock AUTO_INDEX_OFF and
QUEUED through the tools and call ``not_indexed_note`` for the password-protected
sentence; these lock the other statuses and the connector fallback.
"""

from __future__ import annotations

import pytest

from app.config.constants.arangodb import ProgressStatus
from app.utils.not_indexed import (
    is_not_indexed,
    not_indexed_note,
    record_metadata_lines,
)

SEARCH_LINE = (
    "Search cannot find its text and its content cannot be read, so a search that "
    "misses it does not mean it does not exist. Use its name, link and dates, and "
    "say its content could not be read."
)
PENDING_SENTENCE = "asking again shortly may work"


def _note_lines(status: str | None) -> list[str]:
    return not_indexed_note(status).split("\n")


class TestIsNotIndexed:
    @pytest.mark.parametrize("status", [None, ""], ids=["none", "empty"])
    def test_a_missing_status_says_nothing(self, status: str | None) -> None:
        assert is_not_indexed(status) is False

    def test_a_completed_record_is_indexed(self) -> None:
        assert is_not_indexed(ProgressStatus.COMPLETED.value) is False

    @pytest.mark.parametrize(
        "status",
        [
            ProgressStatus.FAILED.value,
            ProgressStatus.QUEUED.value,
            ProgressStatus.SKIPPED.value,
            ProgressStatus.PASSWORD_PROTECTED.value,
        ],
    )
    def test_any_other_known_status_is_not_indexed(self, status: str) -> None:
        assert is_not_indexed(status) is True


class TestNotIndexedNote:
    def test_an_unknown_status_is_named_and_not_called_pending(self) -> None:
        assert _note_lines(None) == [
            "Not indexed: this record exists, but its content is not indexed yet "
            "(status: unknown).",
            SEARCH_LINE,
        ]

    @pytest.mark.parametrize(
        ("status", "reason"),
        [
            (ProgressStatus.FAILED.value, "indexing it failed"),
            (ProgressStatus.PAUSED.value, "indexing of its source is paused"),
            (ProgressStatus.EMPTY.value, "it had no text to index"),
            (
                ProgressStatus.FILE_TYPE_NOT_SUPPORTED.value,
                "its file type cannot be indexed",
            ),
            (
                ProgressStatus.ENABLE_MULTIMODAL_MODELS.value,
                "indexing it needs a multimodal model, and none is enabled",
            ),
        ],
    )
    def test_a_status_that_will_not_clear_by_itself_gives_its_reason(
        self, status: str, reason: str
    ) -> None:
        first, second = _note_lines(status)
        assert first.endswith(f"(status: {status}); {reason}.")
        assert second == SEARCH_LINE

    def test_auto_index_off_says_someone_must_index_it(self) -> None:
        note = not_indexed_note(ProgressStatus.AUTO_INDEX_OFF.value)
        assert "automatic indexing is off for it" in note
        assert "asking again shortly" not in note

    @pytest.mark.parametrize(
        "status",
        [
            ProgressStatus.QUEUED.value,
            ProgressStatus.NOT_STARTED.value,
            ProgressStatus.IN_PROGRESS.value,
        ],
    )
    def test_a_pending_status_says_asking_again_may_work(self, status: str) -> None:
        assert PENDING_SENTENCE in not_indexed_note(status)

    def test_skipped_has_no_reason_clause(self) -> None:
        assert _note_lines(ProgressStatus.SKIPPED.value) == [
            "Not indexed: this record exists, but its content is not indexed yet "
            f"(status: {ProgressStatus.SKIPPED.value}).",
            SEARCH_LINE,
        ]


class TestRecordMetadataLines:
    def test_an_empty_document_still_has_a_record_id_line(self) -> None:
        assert record_metadata_lines({}) == ["Record ID: "]

    def test_an_empty_key_falls_back_to_the_id(self) -> None:
        lines = record_metadata_lines({"_key": "", "id": "from-id"})
        assert lines[0] == "Record ID: from-id"

    def test_the_key_wins_and_an_empty_name_is_left_out(self) -> None:
        doc = {"_key": "abc", "id": "other", "recordName": ""}
        assert record_metadata_lines(doc) == ["Record ID: abc"]

    def test_the_source_creation_time_wins_over_the_stored_one(self) -> None:
        doc = {
            "_key": "abc",
            "sourceCreatedAtTimestamp": 1_700_000_000_000,
            "createdAtTimestamp": 1,
        }
        lines = record_metadata_lines(doc)
        assert "Created At: 2023-11-14 22:13 UTC" in lines
        assert not any("1970-01-01" in line for line in lines)

    @pytest.mark.parametrize("value", [True, 0], ids=["bool", "zero"])
    def test_a_bool_or_non_positive_epoch_is_not_a_timestamp(self, value: int) -> None:
        lines = record_metadata_lines({"_key": "abc", "createdAtTimestamp": value})
        assert not any(line.startswith("Created At") for line in lines)

    def test_a_hidden_web_url_is_left_out(self) -> None:
        doc = {"_key": "abc", "hideWeburl": True, "webUrl": "https://secret.example/a"}
        lines = record_metadata_lines(doc)
        assert not any(line.startswith("Web URL") for line in lines)

    @pytest.fixture(autouse=True)
    def _confluence_app(self) -> None:
        from app.models.entities import remember_app_types

        remember_app_types({"conf-1": "Confluence"})        # the record's app, as the store holds it

    def test_a_relative_web_url_is_joined_to_the_frontend_url(self) -> None:
        lines = record_metadata_lines(
            {"_key": "abc", "connectorName": "CONFLUENCE", "connectorId": "conf-1", "webUrl": "/records/abc"},
            frontend_url="https://app.example",
        )
        assert "Web URL: https://app.example/records/abc" in lines

    def test_an_absolute_web_url_is_kept_as_it_is(self) -> None:
        lines = record_metadata_lines(
            {"_key": "abc", "connectorName": "CONFLUENCE", "connectorId": "conf-1", "webUrl": "https://files.example/a"},
            frontend_url="https://app.example",
        )
        assert "Web URL: https://files.example/a" in lines

    def test_a_relative_web_url_without_a_frontend_url_is_left_out(self) -> None:
        lines = record_metadata_lines({"_key": "abc", "connectorName": "CONFLUENCE", "connectorId": "conf-1", "webUrl": "/records/abc"})
        assert not any(line.startswith("Web URL") for line in lines)

    @pytest.mark.parametrize("connector", ["ONEDRIVE", "SHAREPOINT ONLINE", "DROPBOX", None])
    def test_a_source_link_that_spells_folders_is_the_records_own_page(self, connector: str | None) -> None:
        """A stored OneDrive, SharePoint or Dropbox link names the folders above the file, which the reader may not
        open; the header gives the record's own page instead, as the typed record's context does."""
        doc = {"_key": "abc", "connectorName": connector, "webUrl": "https://x.example/Secret%20Folder/a.docx"}
        assert "Web URL: https://app.example/record/abc" in record_metadata_lines(doc, "https://app.example")
        assert "Web URL: /record/abc" in record_metadata_lines(doc)
        assert not any("Secret" in line for line in record_metadata_lines(doc, "https://app.example"))
