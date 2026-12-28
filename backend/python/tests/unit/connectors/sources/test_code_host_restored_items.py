"""GitHub and GitLab: what the connector removed and the source has again leaves our trash.

A folder is stored only while a file is in it: emptied, it goes to the trash. The next file written into it brought back
the file alone, under a folder still in the trash. The repository sync and the entities processor are real, and our
store keeps what a sync deletes in the trash (``tests/support/trash_store.py``).
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.connectors.sources.github_teams.repos import ReposSync as GitHubRepos
from app.connectors.sources.gitlab.attachments import AttachmentsHelper
from app.connectors.sources.gitlab.repos import ReposSync as GitLabRepos
from app.models.entities import RecordType
from tests.support.trash_store import LIVE, TRASH, TrashWorld
from tests.unit.connectors.sources.test_github_teams import conftest as github
from tests.unit.connectors.sources.test_gitlab import conftest as gitlab

FILE = "src/lib/a.py"


class _GitHub:
    folders = ("/1/tree/src", "/1/tree/src/lib")
    file = f"/1/blob/{FILE}"

    def __init__(self) -> None:
        self.c = github.make_mock_connector()
        self.trash = TrashWorld(self.c.connector_id)
        self.c.data_entities_processor = self.trash.processor
        self.c.data_store_provider = self.trash.provider
        self.repos = GitHubRepos(self.c)
        self.repos.timestamps.fetch_commit_dates = AsyncMock(return_value={})
        self.repo = github.make_repo(repo_id=1)

    async def _commit(self, status: str) -> None:
        change = github.make_comparison([github.make_compare_file(filename=FILE, status=status, sha="blob-1")])
        self.c.runtime.ds_call.return_value = github.ok_response(change)
        assert await self.repos._incremental_sync(self.repo, "before", "after") is True

    async def add(self) -> None:
        await self._commit("added")

    async def remove(self) -> None:
        await self._commit("removed")


class _GitLab:
    folders = ("/acme/app/-/tree/HEAD/src", "/acme/app/-/tree/HEAD/src/lib")
    file = f"/acme/app/-/blob/HEAD/{FILE}"

    def __init__(self) -> None:
        self.c = gitlab.make_mock_connector()
        self.trash = TrashWorld(self.c.connector_id)
        self.c.data_entities_processor = self.trash.processor
        self.c.data_store_provider = self.trash.provider
        self.repos = GitLabRepos(self.c)

    async def add(self) -> None:
        assert await self.repos._upsert_code_files_by_paths(42, "acme/app", [FILE], known={FILE: "blob-1"}) is True

    async def remove(self) -> None:
        await self.repos._delete_code_files_by_paths(42, "acme/app", [FILE])
        await self.repos._cleanup_emptied_folders(42, "acme/app", [FILE])


@pytest.mark.parametrize("host", [_GitHub, _GitLab], ids=["github", "gitlab"])
async def test_a_folder_emptied_and_filled_again_comes_back_with_its_file(host: type[_GitHub | _GitLab]) -> None:
    source = host()
    stored = (*source.folders, source.file)
    await source.add()
    assert [source.trash.where(x) for x in stored] == [LIVE] * 3, sorted(source.trash.written)
    ids = [source.trash.row(x)["_key"] for x in stored]
    await source.remove()
    assert [source.trash.where(x) for x in stored] == [TRASH] * 3

    await source.add()

    assert [source.trash.where(x) for x in stored] == [LIVE] * 3
    assert [source.trash.row(x)["_key"] for x in stored] == ids


@pytest.mark.parametrize("host", [_GitHub, _GitLab], ids=["github", "gitlab"])
async def test_a_folder_a_person_deleted_stays(host: type[_GitHub | _GitLab]) -> None:
    source = host()
    await source.add()
    await source.remove()
    for item in (*source.folders, source.file):
        source.trash.row(item)["deleteSource"] = "USER"

    await source.add()

    assert [source.trash.where(x) for x in (*source.folders, source.file)] == [TRASH] * 3


@pytest.mark.parametrize("read", ["make_child_records_of_attachments", "make_block_comment_of_attachments"])
async def test_a_file_linked_from_a_gitlab_comment_is_written_again_with_its_parent(read: str) -> None:
    """A merge request's comments are read when it is indexed: a file they link to is written then, or never."""
    source = _GitLab()
    parent = SimpleNamespace(
        external_record_group_id="42-merge-requests", external_record_id="mr-1", record_type=RecordType.PULL_REQUEST,
    )
    attachments = AttachmentsHelper(source.c)

    async def index_the_parent() -> str:
        linked, files = await getattr(attachments, read)(f"[plan.pdf](/uploads/{'a' * 32}/plan.pdf)", parent)
        if files:
            await source.trash.processor.on_new_records([(update.record, []) for update in files])
        [link] = linked
        return getattr(link, "child_id", None) or link.id

    first = await index_the_parent()
    [plan] = source.trash.children("mr-1")
    source.trash.settle()
    assert await index_the_parent() == first
    assert source.trash.written == []      # one that is stored is only linked to

    await source.trash.processor.on_record_deleted(first)
    assert source.trash.where(plan) == TRASH
    assert await index_the_parent() == first

    assert source.trash.where(plan) == LIVE
    assert source.trash.row(plan)["_key"] == first
