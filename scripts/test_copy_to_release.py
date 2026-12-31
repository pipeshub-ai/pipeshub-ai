"""scripts/copy_to_release.sh against a real git repository, with a `gh` that answers from a file and notes what it was asked to do."""

import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent / "copy_to_release.sh"
GH = """#!/usr/bin/env bash
case "$1 $2" in
  "pr view") cat "$STATE/pr.json" ;;
  "pr list") while [ "$1" != --jq ]; do shift; done; jq -r "$2" "$STATE/copies.json" ;;
  "api "*) echo "$2" >> "$STATE/asked"; while [ "$1" != --jq ]; do shift; done; jq -r "$2" "$STATE/parent.json" ;;
  *) printf '%s\\n' "$*" >> "$STATE/did" ;;
esac
"""


@unittest.skipUnless(shutil.which("jq"), "needs jq")
class CopyToRelease(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.work = self.dir / "work"
        (self.dir / "gh").write_text(GH)
        (self.dir / "gh").chmod(0o755)
        self.copies([])
        self.parent_of(6)
        self.env = {**os.environ, "GH_REPO": "o/r", "PATH": f"{self.dir}:{os.environ['PATH']}", "STATE": str(self.dir), "GIT_CONFIG_GLOBAL": os.devnull,
                    **{f"GIT_{who}_{what}": "t@example.com" for who in ("AUTHOR", "COMMITTER") for what in ("NAME", "EMAIL")}}
        self.git("init", "-q", "--bare", str(self.dir / "origin"), cwd=self.dir)
        self.git("clone", "-q", str(self.dir / "origin"), str(self.work), cwd=self.dir)
        self.git("switch", "-q", "-c", "main")
        self.commit("base")
        self.git("push", "-q", "origin", "main", "main:release/2.1")

    def git(self, *args: str, cwd: Path | None = None) -> str:
        return subprocess.run(["git", *args], cwd=cwd or self.work, env=self.env, check=True, capture_output=True, text=True).stdout.strip()

    def commit(self, text: str) -> str:
        (self.work / "file").write_text(text)
        self.git("add", "file")
        self.git("commit", "-q", "-m", text)
        return self.git("rev-parse", "HEAD")

    def copy(self, sha: str, *labels: str, state: str = "MERGED") -> int:
        (self.dir / "pr.json").write_text(json.dumps(
            {"state": state, "title": "fix: a `thing` $(now)", "mergeCommit": {"oid": sha}, "labels": [{"name": n} for n in labels]}))
        return subprocess.run(["bash", str(SCRIPT), "7"], cwd=self.work, env=self.env, capture_output=True, check=False).returncode

    def copies(self, found: list[dict]) -> None:
        """What GitHub answers for the pull requests whose branch has the copy's name."""
        (self.dir / "copies.json").write_text(json.dumps(found))

    def parent_of(self, pr: int) -> None:
        """What GitHub answers for the pull request that put the commit before the merge on main."""
        (self.dir / "parent.json").write_text(json.dumps([{"number": pr}]))

    def did(self) -> str:
        path = self.dir / "did"
        return path.read_text() if path.exists() else ""

    def pushed(self) -> list[str]:
        return self.git("ls-remote", "--heads", "--refs", "origin", "backport-*").splitlines()

    def test_a_labelled_fix_is_pushed_and_a_pull_request_opened_for_it(self) -> None:
        sha = self.commit("fixed")
        self.assertEqual(self.copy(sha, "bug", "backport release/2.1"), 0)
        self.assertIn("pr create --base release/2.1 --head backport-7-to-release-2.1 --title fix: a `thing` $(now) (release/2.1)", self.did())
        copied = self.pushed()[0].split()[0]
        self.assertEqual(self.git("show", f"{copied}:file"), "fixed")
        self.assertIn(f"(cherry picked from commit {sha})", self.git("log", "-1", "--format=%B", copied))
        self.assertEqual(self.git("rev-parse", f"{copied}^"), self.git("rev-parse", "origin/release/2.1"))

    def test_a_conflict_is_reported_on_the_pull_request_and_fails(self) -> None:
        self.commit("only on main")
        sha = self.commit("fixed on top of it")
        self.assertEqual(self.copy(sha, "backport release/2.1"), 1)
        self.assertIn(f"git cherry-pick -x -s {sha}", self.did())
        self.assertNotIn("pr create", self.did())
        self.assertEqual(self.pushed(), [])

    def test_one_missing_branch_does_not_stop_the_other_copy(self) -> None:
        self.assertEqual(self.copy(self.commit("fixed"), "backport release/9.9", "backport release/2.1"), 1)
        self.assertEqual(self.did().count("pr create"), 1)

    def test_a_fork_whose_branch_has_the_copys_name_does_not_stop_the_copy(self) -> None:
        self.copies([{"number": 9, "state": "CLOSED", "isCrossRepository": True}])
        self.assertEqual(self.copy(self.commit("fixed"), "backport release/2.1"), 0)
        self.assertIn("pr create --base release/2.1", self.did())

    def test_a_label_that_names_no_release_branch_fails(self) -> None:
        sha = self.commit("fixed")
        self.git("push", "-q", "origin", "main~1:refs/heads/release/2.1.1", "main~1:refs/heads/release/v2.1")
        for label in ("backport release/2.1.1", "backport release/v2.1", "backport release/2.1; id"):
            with self.subTest(label):
                self.assertEqual(self.copy(sha, label), 1)
        self.assertEqual((self.did(), self.pushed()), ("", []))

    def test_a_branch_that_is_already_there_is_kept_and_gets_its_pull_request(self) -> None:
        sha = self.commit("fixed")
        self.git("commit", "-q", "--allow-empty", "-m", "a person's own copy")
        theirs = self.git("rev-parse", "HEAD")
        self.git("push", "-q", "origin", "HEAD:refs/heads/backport-7-to-release-2.1")
        self.assertEqual(self.copy(sha, "backport release/2.1"), 0)
        self.assertIn("pr create --base release/2.1 --head backport-7-to-release-2.1", self.did())
        self.assertEqual(self.pushed()[0].split()[0], theirs)

    def test_a_merge_of_several_commits_is_not_copied_in_part(self) -> None:
        first, sha = self.commit("half fixed"), self.commit("fixed")
        self.parent_of(7)
        self.assertEqual(self.copy(sha, "backport release/2.1"), 1)
        self.assertEqual(self.copy(sha, "bug"), 0)
        self.assertEqual((self.did(), self.pushed()), ("", []))
        self.assertEqual((self.dir / "asked").read_text(), f"repos/o/r/commits/{first}/pulls\n")
        (self.dir / "parent.json").unlink()  # no answer from GitHub is not "one commit"
        self.assertNotEqual(self.copy(sha, "backport release/2.1"), 0)
        self.assertEqual((self.did(), self.pushed()), ("", []))

    def test_nothing_happens_without_a_label_before_the_merge_or_a_second_time(self) -> None:
        sha = self.commit("fixed")
        self.assertEqual(self.copy(sha, "bug", "backport main"), 0)
        self.assertEqual(self.copy(sha, "backport release/2.1", state="OPEN"), 0)
        self.copies([{"number": 8, "state": "MERGED", "isCrossRepository": False}])
        self.assertEqual(self.copy(sha, "backport release/2.1"), 0)
        self.copies([])
        self.git("push", "-q", "origin", f"{sha}:refs/heads/release/2.1")
        self.assertEqual(self.copy(sha, "backport release/2.1"), 0, "the branch already has the change")
        self.assertEqual((self.did(), self.pushed()), ("", []))


if __name__ == "__main__":
    unittest.main()
