"""The rules of listing a GitLab repository with git: keys, links, the stamp, failures, moves and names (no network, no git)."""
from __future__ import annotations

import pytest

from app.connectors.sources.github_teams.git_source import DiffEntry
from app.connectors.sources.gitlab import git_sync as gs
from harness_core.repos import git_cli

EMPTY = "e69de29bb2d1d6434b8b29ae775ad8c2e48c5391"  # git's id of the empty blob, written out so a wrong constant is seen
A, B, C = "a" * 40, "b" * 40, "c" * 40


def _entry(path: bytes, status: bytes, old_mode: int, new_mode: int, old_sha: str, new_sha: str) -> DiffEntry:
    return DiffEntry(status, old_mode, new_mode, old_sha, new_sha, path)


class TestWebUrl:
    def test_weburl_encoding(self) -> None:
        """Links carry GitLab's safe set; the record id keeps the raw path."""
        url = gs.blob_web_url("https://gl.example/", "g/p", "abc", "dir/a b#c%d?é.py")
        assert url == "https://gl.example/g/p/-/blob/abc/dir/a%20b%23c%25d%3F%C3%A9.py"
        assert gs.escape_path("x(1)+[2]!$&'=,;:@~_-.") == "x(1)+%5B2%5D!$&'=,;:@~_-."


class TestStamp:
    scheme = {"stampV": 2, "stampNonce": "n1", "stampSha": A, "stampPath": "g/p"}

    def test_valid_when_no_checkpoint(self) -> None:
        assert gs.stamp_valid(None, self.scheme)
        assert gs.stamp_valid({}, self.scheme)

    def test_valid_when_nonce_and_sha_match(self) -> None:
        assert gs.stamp_valid({"last_commit_sha": A, "nonce": "n1", "project_path": "g/p"}, self.scheme)

    @pytest.mark.parametrize("checkpoint", [
        {"last_commit_sha": A, "project_path": "g/p"},  # an older build wrote it
        {"last_commit_sha": A, "nonce": "other", "project_path": "g/p"},
        {"last_commit_sha": B, "nonce": "n1", "project_path": "g/p"},
        # An older build rewalked the renamed project at the same sha (encoded ids) and merged its new path in, keeping the nonce.
        {"last_commit_sha": A, "nonce": "n1", "project_path": "g/renamed"},
        {"last_commit_sha": A, "nonce": "n1"},
    ])
    def test_invalid_when_checkpoint_is_not_the_stamped_one(self, checkpoint: dict) -> None:
        assert not gs.stamp_valid(checkpoint, self.scheme)

    @pytest.mark.parametrize("scheme", [
        {}, {"stampV": 1, "stampNonce": "n", "stampSha": A}, {"stampV": True, "stampNonce": "n", "stampSha": A},
        {"stampV": 2, "stampNonce": "", "stampSha": A}, {"stampV": 2, "stampNonce": "n"}, {"stampV": 2, "stampNonce": 5, "stampSha": A},
        {"stampV": 2, "stampNonce": "n", "stampSha": A}, {"stampV": 2, "stampNonce": "n", "stampSha": A, "stampPath": ""},
    ])
    def test_invalid_stamp(self, scheme: dict) -> None:
        assert not gs.stamp_valid(None, scheme)


class TestExactScan:
    P = "/g/p/-/blob/HEAD/"

    def test_raw_ids_pass(self) -> None:
        assert not gs.encoded_ids([(f"{self.P}a b.py", "a b.py"), (f"{self.P}100%.py", "100%.py")])

    def test_encoded_id_found(self) -> None:
        assert gs.encoded_ids([(f"{self.P}a%20b.py", "a b.py")])

    def test_renamed_project_is_not_flagged(self) -> None:
        assert not gs.encoded_ids([("/other/name/-/blob/HEAD/a.py", "a.py")])

    @pytest.mark.parametrize("row", [("/g/p/-/blob/HEAD/a.py", None), ("/g/p/-/tree/HEAD/d", "d"), ("/g/p/-/blob/HEAD/a.py", "")])
    def test_unreadable_row_means_walk(self, row: tuple) -> None:
        assert gs.encoded_ids([row])


class TestEmptyListing:
    async def test_empty_listing_rule(self) -> None:
        """Only the empty tree id proves a repository empty; a listing of no files that is not proved empty prunes nothing."""
        from types import SimpleNamespace

        def session(head_tree: str | None) -> gs.GitSession:
            repo = SimpleNamespace(head_tree=lambda _dir, _sha, timeout=None: head_tree)
            return gs.GitSession(None, None, repo, SimpleNamespace(version_dir="d"), "h")  # type: ignore[arg-type]

        assert await session(gs.EMPTY_TREE).proved_empty()
        assert not await session("f" * 40).proved_empty()
        assert not await session(None).proved_empty(), "a read that failed or timed out"
        assert gs.GitListing([], project_path="g/p", base_url="https://x", head_sha="h", link_ref="h", proved_empty=True).proved_empty
        assert not gs.GitListing([], project_path="g/p", base_url="https://x", head_sha="h", link_ref="h").proved_empty


class TestGitOffSpacing:
    def test_git_off_spacing(self) -> None:
        assert [gs.spacing_after_failure(n).skips for n in range(7)] == [1, 3, 7, 15, 31, 31, 31]
        assert [gs.spacing_after_failure(n).fails for n in range(3)] == [1, 2, 3]


class TestVerdicts:
    @pytest.mark.parametrize(("failure", "action", "cause"), [
        (git_cli.GitFailure("http_status", "429"), gs.Action.DEFER, "rate_limit"),
        (git_cli.GitFailure("auth", gs.AUTH_FORBIDDEN), gs.Action.API, "forbidden"),
        (git_cli.GitFailure("auth", "401"), gs.Action.API, "unauthorized"),
        (git_cli.GitFailure("not_found"), gs.Action.API, "not_found"),
        (git_cli.GitFailure("object_format"), gs.Action.API, "object_format"),
        (git_cli.GitFailure("filter_ignored"), gs.Action.API, "filter_ignored"),
        (git_cli.GitFailure("disk", "budget"), gs.Action.API, "disk_budget"),
        (git_cli.GitFailure("memory", "alone"), gs.Action.API, "memory_budget"),
        (git_cli.GitFailure("not_our_ref"), gs.Action.API_ONCE, "not_our_ref"),
        (git_cli.GitFailure("timeout"), gs.Action.DEFER, "timeout"),
    ])
    def test_table(self, failure: git_cli.GitFailure, action: gs.Action, cause: str) -> None:
        v = gs.verdict_for(failure)
        assert (v.action, v.cause) == (action, cause)

    def test_429_never_lists_through_the_api_and_transient_counts(self) -> None:
        assert gs.verdict_for(git_cli.GitFailure("http_status", "429")).rate_limited
        assert gs.verdict_for(git_cli.GitFailure("timeout")).transient
        assert not gs.verdict_for(git_cli.GitFailure("auth", "401")).transient


class TestPairing:
    def test_pairing_rules(self) -> None:
        # one delete and one add of a blob pair whatever their names
        assert gs.pair_moves({"a.py": A}, {"x/b.py": A}) == [("a.py", "x/b.py")]
        # the empty blob is never paired
        assert gs.pair_moves({"a": EMPTY}, {"b": EMPTY}) == []
        # several sharing a blob: the same basename wins, in path order; the odd one stays delete+add
        assert gs.pair_moves({"a/f.py": A, "b/g.py": A}, {"c/f.py": A, "d/h.py": A}) == [("a/f.py", "c/f.py")]
        assert gs.pair_moves({"b/f.py": A, "a/f.py": A}, {"c/f.py": A, "d/f.py": A}) == [("a/f.py", "c/f.py"), ("b/f.py", "d/f.py")]
        # different blobs never pair
        assert gs.pair_moves({"a": A}, {"b": B}) == []

    def test_many_files_sharing_a_blob_pair_without_comparing_every_two_names(self) -> None:
        """Ten thousand deletes and adds of one blob with no name in common would be a hundred million comparisons on the event loop."""
        splits = [0]

        class Path(str):
            def rsplit(self, *args: object, **kwargs: object) -> list[str]:
                splits[0] += 1
                return super().rsplit(*args, **kwargs)

        n = 300
        deletes = {Path(f"old/a{i:04d}.py"): A for i in range(n)} | {Path("old/same.py"): A}
        adds = {Path(f"new/b{i:04d}.py"): A for i in range(n)} | {Path("new/same.py"): A}
        assert gs.pair_moves(deletes, adds) == [("old/same.py", "new/same.py")]
        assert splits[0] <= 4 * (n + 1), splits[0]


class TestRawDiff:
    def test_map_raw_diff(self) -> None:
        reg, link, exe, git = 0o100644, 0o120000, 0o100755, 0o160000
        d, a, m = gs.map_raw_diff([
            _entry(b"del", b"D", reg, 0, A, "0" * 40),
            _entry(b"add", b"A", 0, reg, "0" * 40, B),
            _entry(b"mod", b"M", reg, reg, A, B),
            _entry(b"chmod", b"M", reg, exe, A, A),
            _entry(b"tolink", b"T", reg, link, A, A),
            _entry(b"sub-in", b"A", 0, git, "0" * 40, C),
            _entry(b"sub-out", b"D", git, 0, C, "0" * 40),
            _entry(b"link-to-sub", b"T", reg, git, A, C),
            _entry(b"sub-to-file", b"T", git, reg, C, A),
        ])
        assert d == {b"del": A, b"link-to-sub": A}
        assert a == {b"add": B, b"sub-to-file": A}
        assert m == {b"mod": B, b"tolink": A}, "an executable-bit change alone is no change; file to symlink is one"


class TestFetchRefresh:
    async def test_git_401_refreshes_once(self) -> None:
        tokens = ["old"]
        renewals: list[int] = []

        async def renew() -> bool:
            renewals.append(1)
            tokens[0] = "new"
            return True

        host = gs.GitLabHost(lambda: "https://gl.example", lambda: tokens[0], renew)
        assert await host.refresh_token("old") == "new"
        assert await host.refresh_token("old") == "new", "a caller that finds the token changed does not renew again"
        assert len(renewals) == 1

    async def test_token_that_cannot_be_renewed(self) -> None:
        host = gs.GitLabHost(lambda: "https://gl.example", lambda: "pat", None)
        assert await host.refresh_token("pat") is None


def _te(path: bytes, kind: bytes, sha: str) -> git_cli.TreeEntry:
    return git_cli.TreeEntry(b"040000" if kind == b"tree" else b"100644", kind, sha.encode(), path)


class TestNames:
    async def test_valid_names_need_no_lister(self) -> None:
        async def lister(_: str, __: bool = False) -> list[gs.GlEntry] | None:
            raise AssertionError("no call for valid names")

        out = await gs.resolve_names([_te(b"d", b"tree", C), _te(b"d/a.py", b"blob", A)], lister)
        assert [i.path for i in out.items] == ["d", "d/a.py"] and not out.unresolved

    async def test_non_utf8_file_matched_by_sha(self) -> None:
        raw = b"caf\xe9.py"

        async def lister(path: str, _recursive: bool = False) -> list[gs.GlEntry] | None:
            return [gs.GlEntry("cafÃ©.py".encode("latin-1").decode("latin-1"), "blob", A)]

        out = await gs.resolve_names([_te(raw, b"blob", A)], lister)
        assert [i.path for i in out.items] == ["cafÃ©.py"] and out.items[0].raw == raw

    async def test_unlisted_folder_is_unresolved_not_guessed(self) -> None:
        async def lister(_: str, __: bool = False) -> list[gs.GlEntry] | None:
            return None

        out = await gs.resolve_names([_te(b"\xff.py", b"blob", A), _te(b"ok.py", b"blob", B)], lister)
        assert out.unresolved == [b"\xff.py"] and [i.path for i in out.items] == ["ok.py"]

    async def test_collision_keeps_the_valid_path(self) -> None:
        raw = b"caf\xe9.py"
        spelled = raw.decode("latin-1")

        async def lister(_: str, __: bool = False) -> list[gs.GlEntry] | None:
            return [gs.GlEntry(spelled, "blob", A)]

        out = await gs.resolve_names([_te(raw, b"blob", A), _te(spelled.encode(), b"blob", B)], lister)
        assert [(i.path, i.raw) for i in out.items] == [(spelled, spelled.encode())]
        assert out.collisions == [(spelled, raw)]

    async def test_gitlinks_are_not_files(self) -> None:
        async def lister(_: str, __: bool = False) -> list[gs.GlEntry] | None:
            return []

        out = await gs.resolve_names([git_cli.TreeEntry(b"160000", b"commit", C.encode(), b"sub")], lister)
        assert out.items == [] and out.gitlinks == 1


class TestNamesRound2:
    async def test_nested_non_utf8_resolved_through_the_addressable_ancestor(self) -> None:
        """``bad\\351/sub\\350/n.py``: GitLab cannot be asked for ``bad`` (the byte is dropped from its spelling), so the folders below
        are matched in the listing of the nearest folder it can be asked for."""
        calls: list[tuple[str, bool]] = []
        top, sub, leaf = "1" * 40, "2" * 40, "3" * 40

        async def lister(path: str, recursive: bool) -> list[gs.GlEntry] | None:
            calls.append((path, recursive))
            if not recursive:
                return [gs.GlEntry("bad", "tree", top)] if path == "" else None
            return [gs.GlEntry("bad", "tree", top), gs.GlEntry("bad/sub\u00e8", "tree", sub), gs.GlEntry("bad/sub\u00e8/n.py", "blob", leaf)]

        out = await gs.resolve_names(
            [_te(b"bad\xe9", b"tree", top), _te(b"bad\xe9/sub\xe8", b"tree", sub), _te(b"bad\xe9/sub\xe8/n.py", b"blob", leaf)], lister,
        )
        assert sorted(i.path for i in out.items) == ["bad", "bad/sub\u00e8", "bad/sub\u00e8/n.py"] and not out.unresolved
        assert calls.count(("", True)) == 1, "the ancestor is listed whole once"

    async def test_twin_spelled_alike_is_a_collision_not_unresolved(self) -> None:
        raw = b"caf\xe9.py"
        spelled = raw.decode("latin-1")

        async def lister(_: str, __: bool = False) -> list[gs.GlEntry] | None:
            return [gs.GlEntry(spelled, "blob", A), gs.GlEntry(spelled, "blob", A)]

        out = await gs.resolve_names([_te(raw, b"blob", A), _te(spelled.encode(), b"blob", A)], lister)
        assert not out.unresolved
        assert [(i.path, i.raw) for i in out.items] == [(spelled, spelled.encode())] and len(out.collisions) == 1

    async def test_ambiguous_names_are_never_guessed(self) -> None:
        """Two GitLab names fit one blob and nothing tells them apart: the name stays unresolved."""

        async def lister(_: str, __: bool = False) -> list[gs.GlEntry] | None:
            return [gs.GlEntry("one.py", "blob", A), gs.GlEntry("two.py", "blob", A)]

        out = await gs.resolve_names([_te(b"\xff\xfe.py", b"blob", A)], lister)
        assert out.unresolved == [b"\xff\xfe.py"] and out.items == []

    def test_keep_ids_cover_every_spelling_and_every_folder_above(self) -> None:
        ids = gs.unresolved_keep_ids("g/p", [b"bad\xe9/sub\xe8/n.py"])
        assert ids is not None
        assert "/g/p/-/blob/HEAD/bad/sub\u00e8/n.py" in ids and "/g/p/-/blob/HEAD/bad\u00e9/sub\u00e8/n.py" in ids
        assert "/g/p/-/tree/HEAD/bad" in ids and "/g/p/-/tree/HEAD/bad/sub" in ids
        assert "/g/p/-/blob/HEAD/plain/gone.py" not in ids
        assert gs.unresolved_keep_ids("g/p", [b"\xff/" * 12 + b"x"]) is None, "too many spellings to list: the caller keeps everything"


class TestManyOddNames:
    async def test_a_folder_of_many_odd_names_is_matched_without_scanning_its_listing_per_name(self) -> None:
        """Twenty thousand odd names in one folder would be hundreds of millions of comparisons on the event loop."""
        reads = [0]

        class Listed(gs.GlEntry):
            __slots__ = ()

            @property
            def type(self) -> str:
                reads[0] += 1
                return tuple.__getitem__(self, 1)

        n = 200
        shared = "e" * 40  # odd names may share a blob (empty files do): each is told apart by its spelling
        entries = [_te(b"\xff%04d.py" % i, b"blob", f"{i:040d}") for i in range(n)]
        entries += [_te(b"\xfe%04d.py" % i, b"blob", shared) for i in range(n)]
        entries += [_te(b"ok%04d.py" % i, b"blob", f"{n + i:040d}") for i in range(n)]
        listing = [Listed(f"\u00ff{i:04d}.py", "blob", f"{i:040d}") for i in range(n)]
        listing += [Listed(f"\u00fe{i:04d}.py", "blob", shared) for i in range(n)]
        listing += [Listed(f"ok{i:04d}.py", "blob", f"{n + i:040d}") for i in range(n)]

        async def lister(_: str, __: bool = False) -> list[gs.GlEntry] | None:
            return listing

        out = await gs.resolve_names(entries, lister)
        assert not out.unresolved and len(out.items) == 3 * n
        assert reads[0] <= 4 * len(listing), reads[0]


class TestRecordedSpelling:
    async def test_children_are_matched_by_id_when_the_folder_part_of_their_paths_differs_from_the_folder_entry(self) -> None:
        """Recorded on gitlab.com: the folder ``wn\\351`` is listed as ``wné``, but the paths of what is inside it say ``wn/s`` and
        ``wn/s/h.py``. The children are matched by (type, id), and the key is the path GitLab gives the child."""
        top, sub, leaf = "b355192d8b" + "0" * 30, "02b6af265e" + "0" * 30, "eb891d4095" + "0" * 30
        asked: list[tuple[str, bool]] = []

        async def lister(path: str, recursive: bool) -> list[gs.GlEntry] | None:
            asked.append((path, recursive))
            if not recursive:
                return [gs.GlEntry("wné", "tree", top)] if path == "" else None
            return [gs.GlEntry("wné", "tree", top), gs.GlEntry("wn/s", "tree", sub), gs.GlEntry("wn/s/h.py", "blob", leaf)]

        out = await gs.resolve_names(
            [_te(b"wn\xe9", b"tree", top), _te(b"wn\xe9/s\xe8", b"tree", sub), _te(b"wn\xe9/s\xe8/h.py", b"blob", leaf)], lister,
        )
        assert not out.unresolved
        assert sorted(i.path for i in out.items) == ["wn/s", "wn/s/h.py", "wné"]
        assert asked.count(("", True)) == 1, "the ancestor is listed whole once"

    async def test_a_valid_child_of_an_odd_folder_takes_the_path_gitlab_gives_it(self) -> None:
        top, leaf = "1" * 40, "2" * 40

        async def lister(path: str, recursive: bool) -> list[gs.GlEntry] | None:
            if not recursive:
                return [gs.GlEntry("wdé", "tree", top)]
            return [gs.GlEntry("wdé", "tree", top), gs.GlEntry("wd/g.py", "blob", leaf)]

        out = await gs.resolve_names([_te(b"wd\xe9", b"tree", top), _te(b"wd\xe9/g.py", b"blob", leaf)], lister)
        assert sorted(i.path for i in out.items) == ["wd/g.py", "wdé"]


class TestLeaseAfterARace:
    async def test_a_state_another_check_left_unsettled_grants_no_lease(self, tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
        """Between this account's clean check and its claim, another account settles the cache, claims the repository and fills
        it, and a second check of this account finds that repository busy (so its state stays unsettled). The claim must not be
        granted next to the other account's copy: only a settled state is this account's."""
        from types import SimpleNamespace
        from unittest.mock import AsyncMock

        from app.connectors.core.base.content_cache.access import (
            CacheAccess,
            access_stamp,
        )
        from app.connectors.core.base.content_cache.types import RepoKey

        from .conftest import make_mock_connector

        c = make_mock_connector()
        c._gitlab_base_url, c._token_account_id = "https://gitlab.com", "42"
        c.data_entities_processor.org_id, c.connector_id = "org-1", "conn"
        git = gs.GitLabGit(SimpleNamespace(c=c), cache_root=tmp_path)  # type: ignore[arg-type]
        git._auth_type_recent = AsyncMock(return_value="API_TOKEN")  # type: ignore[method-assign]
        key = RepoKey("org-1", "conn", "7")
        other = access_stamp("another-account", "API_TOKEN")
        real = CacheAccess.check
        held = []

        def check(self: CacheAccess, org: str, connector: str, stamp: str):  # noqa: ANN202
            result = real(self, org, connector, stamp)
            if not held:
                assert real(self, org, connector, other).settled
                held.append(self.claim(key))
                (self.cache / "filled-by-the-other-account").touch()
                assert not real(self, org, connector, stamp).settled, "this account's second check finds the repository busy"
            return result

        monkeypatch.setattr(CacheAccess, "check", check)
        try:
            granted = await git.lease(key)
            if granted is not None:
                granted.release()
            assert granted is None
        finally:
            for lease in held:
                lease.release()


class TestARefusedCopyThatCannotBeRemoved:
    async def test_the_api_still_lists_and_the_copy_is_not_leased_until_it_is_gone(self, tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
        """Git answered 403 and the clean-up of the local copy failed (its lock file cannot be opened): the project still falls back to
        the API this run, and the refused copy is never leased while it is still on disk."""
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, MagicMock

        from app.connectors.core.base.content_cache.access import CacheAccess
        from app.connectors.core.base.content_cache.git_host import AUTH_FORBIDDEN
        from app.connectors.core.base.content_cache.types import RepoKey
        from app.connectors.sources.github_teams.git_source import ListingError

        from .conftest import make_mock_connector

        c = make_mock_connector()
        c._gitlab_base_url = "https://gitlab.com"
        git = gs.GitLabGit(SimpleNamespace(c=c), cache_root=tmp_path)  # type: ignore[arg-type]
        key = RepoKey("org-1", "conn", "7")
        git._scheme = AsyncMock(return_value={})  # type: ignore[method-assign]
        git._walk_commits = AsyncMock(return_value=[])  # type: ignore[method-assign]
        git._refresh = AsyncMock(side_effect=ListingError(git_cli.GitFailure("auth", AUTH_FORBIDDEN)))  # type: ignore[method-assign]
        removable = False

        def drop_repo(self: CacheAccess, k: RepoKey) -> bool:
            if not removable:
                raise PermissionError("the claim lock cannot be opened")
            return True

        monkeypatch.setattr(CacheAccess, "drop_repo", drop_repo)

        opened = await git._open(7, "g/p", "a" * 40, key)

        assert isinstance(opened, gs.GitApi)
        granted = MagicMock()
        git._lease = AsyncMock(return_value=granted)  # type: ignore[method-assign]
        assert await git.lease(key) is None, "the refused copy is still on disk"
        git._lease.assert_not_awaited()
        removable = True
        assert await git.lease(key) is granted

    async def test_a_restarted_service_does_not_lease_a_refused_copy_that_could_not_be_removed(
        self, tmp_path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The pending removal outlives the instance that saw the refusal: a new one (a restart) finds it on disk."""
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, MagicMock

        from app.connectors.core.base.content_cache.access import CacheAccess
        from app.connectors.core.base.content_cache.types import RepoKey

        from .conftest import make_mock_connector

        removable = False

        def drop_repo(self: CacheAccess, k: RepoKey) -> bool:
            if not removable:
                raise PermissionError("the claim lock cannot be opened")
            return True

        monkeypatch.setattr(CacheAccess, "drop_repo", drop_repo)
        key = RepoKey("org-1", "conn", "7")

        def instance() -> gs.GitLabGit:
            c = make_mock_connector()
            c._gitlab_base_url = "https://gitlab.com"
            return gs.GitLabGit(SimpleNamespace(c=c), cache_root=tmp_path)  # type: ignore[arg-type]

        await instance().drop_if_refused(key, git_cli.GitFailure("auth", "403"))

        restarted = instance()
        granted = MagicMock()
        restarted._lease = AsyncMock(return_value=granted)  # type: ignore[method-assign]
        assert await restarted.lease(key) is None, "a restart leased a refused copy that is still on disk"
        restarted._lease.assert_not_awaited()
        removable = True
        assert await restarted.lease(key) is granted
        assert not any(p.name.startswith(".refused.") for p in tmp_path.rglob(".refused.*"))


class TestARefusedCopyWithNoMarker:
    async def test_a_copy_that_could_be_neither_marked_nor_removed_leaves_its_key(
        self, tmp_path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Writing the marker and removing the copy both failed: the copy is moved off its key, so no later instance leases it."""
        from types import SimpleNamespace

        from app.connectors.core.base.content_cache import layout
        from app.connectors.core.base.content_cache.access import CacheAccess
        from app.connectors.core.base.content_cache.types import RepoKey

        from .conftest import make_mock_connector

        def refuse(*_: object, **__: object) -> None:
            raise OSError(28, "No space left on device")

        def drop_repo(self: CacheAccess, k: RepoKey) -> bool:
            raise PermissionError("the claim lock cannot be opened")

        monkeypatch.setattr(gs, "_touch", refuse)
        monkeypatch.setattr(CacheAccess, "drop_repo", drop_repo)
        c = make_mock_connector()
        c._gitlab_base_url = "https://gitlab.com"
        git = gs.GitLabGit(SimpleNamespace(c=c), cache_root=tmp_path)  # type: ignore[arg-type]
        key = RepoKey("org-1", "conn", "7")
        repo = layout.repo_dir(tmp_path, key)
        (repo / "content.git").mkdir(parents=True)
        (repo / "content.git" / "blob").write_text("refused source")

        await git.drop_if_refused(key, git_cli.GitFailure("auth", "403"))

        assert not repo.exists(), "a refused copy stayed under its key with no marker to keep a later instance off it"
        assert not any(p.name == "blob" for p in tmp_path.rglob("blob")), "the copy moved aside is removed when it can be"


class TestARefusedCopyWithNothingWritable:
    async def test_another_instance_in_the_process_does_not_lease_it_when_nothing_could_be_written(
        self, tmp_path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Marker, rename and removal all failed: claims are counted per process, so the refusal is shared by every instance in it."""
        from pathlib import Path
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, MagicMock

        from app.connectors.core.base.content_cache import layout
        from app.connectors.core.base.content_cache.access import CacheAccess
        from app.connectors.core.base.content_cache.types import RepoKey

        from .conftest import make_mock_connector

        def refuse(*_: object, **__: object) -> None:
            raise OSError(30, "Read-only file system")

        monkeypatch.setattr(gs, "_touch", refuse)
        monkeypatch.setattr(Path, "rename", refuse)
        monkeypatch.setattr(CacheAccess, "drop_repo", refuse)

        def instance() -> gs.GitLabGit:
            c = make_mock_connector()
            c._gitlab_base_url = "https://gitlab.com"
            return gs.GitLabGit(SimpleNamespace(c=c), cache_root=tmp_path)  # type: ignore[arg-type]

        key = RepoKey("org-1", "conn", "7")
        (layout.repo_dir(tmp_path, key) / "content.git").mkdir(parents=True)
        await instance().drop_if_refused(key, git_cli.GitFailure("auth", "403"))

        other = instance()
        other._lease = AsyncMock(return_value=MagicMock())  # type: ignore[method-assign]
        assert await other.lease(key) is None, "another instance of the process leased a refused copy"
        other._lease.assert_not_awaited()

    async def test_a_copy_in_use_is_not_set_aside(self, tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
        """The removal could not take the lock and no marker could be written: a copy an operation holds is not moved under it."""
        from types import SimpleNamespace

        from app.connectors.core.base.content_cache import layout
        from app.connectors.core.base.content_cache.access import CacheAccess, Lease
        from app.connectors.core.base.content_cache.types import RepoKey

        from .conftest import make_mock_connector

        def refuse(*_: object, **__: object) -> None:
            raise OSError(28, "No space left on device")

        monkeypatch.setattr(gs, "_touch", refuse)
        monkeypatch.setattr(CacheAccess, "drop_repo", refuse)
        c = make_mock_connector()
        c._gitlab_base_url = "https://gitlab.com"
        git = gs.GitLabGit(SimpleNamespace(c=c), cache_root=tmp_path)  # type: ignore[arg-type]
        key = RepoKey("org-1", "conn", "7")
        repo = layout.repo_dir(tmp_path, key)
        (repo / "content.git").mkdir(parents=True)
        held = Lease.claim(repo)  # another operation of this process reads the copy
        try:
            await git.drop_if_refused(key, git_cli.GitFailure("auth", "403"))
            assert (repo / "content.git").exists(), "a copy in use was moved out from under its reader"
            assert git._refused(key), "the refusal still keeps new leases off it"
        finally:
            held.release()


class TestSettingARefusedCopyAside:
    """The fallback that moves a refused copy off its key when no marker could be written and the removal failed."""

    def _world(self, tmp_path, monkeypatch: pytest.MonkeyPatch):  # noqa: ANN202
        from types import SimpleNamespace

        from app.connectors.core.base.content_cache import layout
        from app.connectors.core.base.content_cache.access import CacheAccess
        from app.connectors.core.base.content_cache.types import RepoKey

        from .conftest import make_mock_connector

        def refuse(*_: object, **__: object) -> None:
            raise OSError(28, "No space left on device")

        monkeypatch.setattr(gs, "_touch", refuse)
        removals = iter([PermissionError("the trash cannot be made")])

        def drop_repo(self: CacheAccess, k: RepoKey) -> bool:
            failure = next(removals, None)
            if failure is not None:
                raise failure
            return not layout.repo_dir(self.cache, k).exists()

        monkeypatch.setattr(CacheAccess, "drop_repo", drop_repo)
        c = make_mock_connector()
        c._gitlab_base_url = "https://gitlab.com"
        git = gs.GitLabGit(SimpleNamespace(c=c), cache_root=tmp_path)  # type: ignore[arg-type]
        key = RepoKey("org-1", "conn", "7")
        repo = layout.repo_dir(tmp_path, key)
        (repo / "content.git").mkdir(parents=True)
        return git, key, repo

    async def test_a_claim_that_comes_while_it_is_checked_waits_for_the_move(self, tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
        """The check and the rename hold the claim lock: a claim from elsewhere waits, then lands in a fresh directory."""
        import threading

        from app.connectors.core.base.content_cache.access import CacheAccess, Lease

        git, key, repo = self._world(tmp_path, monkeypatch)
        claimed: list[Lease] = []
        claimer: list[threading.Thread] = []
        real_in_use = CacheAccess._in_use

        def in_use(self: CacheAccess, r):  # noqa: ANN202
            thread = threading.Thread(target=lambda: claimed.append(Lease.claim(r)))
            thread.start()
            claimer.append(thread)
            thread.join(timeout=0.3)
            assert thread.is_alive(), "a claim landed between the check and the rename"
            return real_in_use(self, r)

        monkeypatch.setattr(CacheAccess, "_in_use", in_use)
        await git.drop_if_refused(key, git_cli.GitFailure("auth", "403"))
        claimer[0].join(timeout=5)
        try:
            assert claimed, "the waiting claim never landed"
            assert not (repo / "content.git").exists(), "the claim found the refused copy instead of a fresh directory"
        finally:
            for lease in claimed:
                lease.release()

    async def test_without_the_lock_the_copy_stays_and_stays_refused(self, tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
        import contextlib

        git, key, repo = self._world(tmp_path, monkeypatch)

        @contextlib.contextmanager
        def no_lock(_repo):  # noqa: ANN202
            raise OSError(28, "No space left on device")
            yield  # pragma: no cover

        monkeypatch.setattr(gs, "repo_lock", no_lock)
        await git.drop_if_refused(key, git_cli.GitFailure("auth", "403"))
        assert (repo / "content.git").exists(), "a copy was moved without the claim lock"
        assert git._refused(key)


class TestEmptyProofOffTheLoop:
    async def test_a_stalled_proof_neither_blocks_the_loop_nor_proves_emptiness(self, tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
        """The empty-tree check runs git: a stalled one must not hold the event loop, and its timeout is no proof of an empty branch."""
        import asyncio
        import subprocess
        import threading
        from types import SimpleNamespace

        from app.connectors.sources.github_teams.git_source import ListingRepo

        release = threading.Event()
        loop_thread = threading.get_ident()
        on_loop: list[bool] = []

        def run(argv, **kwargs):  # noqa: ANN202
            on_loop.append(threading.get_ident() == loop_thread)
            release.wait(5)
            raise subprocess.TimeoutExpired(argv, kwargs.get("timeout"))

        monkeypatch.setattr(subprocess, "run", run)
        repo = ListingRepo(tmp_path, runner=None, home=tmp_path)  # type: ignore[arg-type]
        session = gs.GitSession(None, None, repo, SimpleNamespace(version_dir=tmp_path), "a" * 40)  # type: ignore[arg-type]

        proof = asyncio.ensure_future(session.proved_empty())
        ticks = 0
        while not proof.done() and ticks < 3:
            await asyncio.sleep(0)
            ticks += 1
        assert not proof.done() and ticks == 3, "the loop kept running while git stalled"
        release.set()
        assert await proof is False
        assert on_loop == [False]


class TestSweepOfADeletedConnector:
    """The sweeper removes a connector's cache directory only when ``live`` answers None (gone) or DELETING. A deleted connector's
    document is gone, so its directory must be answered None, or its cache stays on disk for ever."""

    @staticmethod
    async def _status(tmp_path, monkeypatch: pytest.MonkeyPatch, doc: object, exists: bool) -> object:
        from types import SimpleNamespace
        from unittest.mock import AsyncMock

        from app.connectors.core.base.content_cache import sweeper
        from app.connectors.services import connector_intents

        from .conftest import make_mock_connector

        c = make_mock_connector()
        c.data_entities_processor.org_id, c.connector_id = "org-1", "conn"
        graph = SimpleNamespace(get_document=AsyncMock(return_value=doc))
        c.data_entities_processor.data_store_provider = SimpleNamespace(graph_provider=graph)
        monkeypatch.setattr(connector_intents, "exists_in_any_org", AsyncMock(return_value=exists))
        seen: dict[str, object] = {}

        async def run_once(self, now: float, live) -> None:
            seen["status"] = await live("org-1", "deleted-conn")

        monkeypatch.setattr(sweeper.Sweeper, "run_once", run_once)
        git = gs.GitLabGit(SimpleNamespace(c=c), cache_root=tmp_path)  # type: ignore[arg-type]
        await git.sweep()
        return seen["status"]

    async def test_a_connector_no_org_holds_is_gone(self, tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
        assert await self._status(tmp_path, monkeypatch, None, exists=False) is None

    async def test_a_connector_another_org_holds_stays_live(self, tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
        assert await self._status(tmp_path, monkeypatch, None, exists=True) == "ACTIVE"

    async def test_a_present_connector_answers_its_status(self, tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
        assert await self._status(tmp_path, monkeypatch, {"status": "DELETING"}, exists=True) == "DELETING"
        assert await self._status(tmp_path, monkeypatch, {}, exists=True) == "ACTIVE"


async def test_an_evicted_project_gives_back_the_leases_its_open_listings_hold(tmp_path) -> None:
    """A project taken out of the connector: its copy can go only once no lease of this run keeps it."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, MagicMock

    from .conftest import make_mock_connector

    c = make_mock_connector()
    c.data_entities_processor.org_id, c.connector_id = "org-1", "conn"
    git = gs.GitLabGit(SimpleNamespace(c=c), cache_root=tmp_path)  # type: ignore[arg-type]
    git._drop = AsyncMock(return_value=True)  # type: ignore[method-assign]
    key, lease = git.key_of(7), MagicMock()
    git._held[key] = [lease]
    await git.evict(7)
    lease.release.assert_called_once()
    assert key not in git._held
    git._drop.assert_awaited_once_with(key)


async def test_an_evicted_copy_that_could_not_go_is_removed_by_a_later_sweep(tmp_path) -> None:
    """A copy in use at eviction is not left until the connector goes: GitLab's sweep removes nothing by age."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from .conftest import make_mock_connector

    c = make_mock_connector()
    c.data_entities_processor.org_id, c.connector_id = "org-1", "conn"
    git = gs.GitLabGit(SimpleNamespace(c=c), cache_root=tmp_path)  # type: ignore[arg-type]
    git._drop = AsyncMock(return_value=False)  # type: ignore[method-assign]
    key = git.key_of(7)
    await git.evict(7)
    assert git._refused(key), "not leased while its removal is pending"

    git._drop = AsyncMock(return_value=True)  # type: ignore[method-assign]
    await git.sweep()
    git._drop.assert_awaited_once_with(key)
