"""The security gate's own logic, without a scanner or the network (the scanners are proved by `gate.py selftest`).

    python3 -I -m unittest discover -s scripts/security -p 'test_gate.py'

Covered: a pinned download with a wrong sha256, a failed download or a missing tool fails the gate, never passes it.
and the gate reads only repository-local rules and a profile set that cannot be empty.
"""

from __future__ import annotations

import argparse
import ast
import hashlib
import io
import json
import os
import re
import subprocess
import sys
import tarfile
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

import chart_scan  # noqa: E402
import gate  # noqa: E402

HERE = Path(__file__).resolve().parent


def make_archive(directory: Path, member: str = "faketool", body: bytes = b"#!/bin/sh\necho ok\n") -> Path:
    archive = directory / "tool.tar.gz"
    with tarfile.open(archive, "w:gz") as tar:
        info = tarfile.TarInfo(member)
        info.size = len(body)
        tar.addfile(info, io.BytesIO(body))
    return archive


class PinnedToolTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)

    def ctx(self, url: str, sha: str, member: str = "faketool") -> gate.Ctx:
        pins = self.tmp / "tools.json"
        pins.write_text(json.dumps({"faketool": {"url": url, "sha256": sha, "member": member}}))
        return gate.Ctx(repo=self.tmp, base=None, tools_dir=self.tmp / "tools", from_path=False, pins=pins)

    def test_a_download_with_the_pinned_hash_is_installed(self) -> None:
        archive = make_archive(self.tmp)
        ctx = self.ctx(archive.as_uri(), hashlib.sha256(archive.read_bytes()).hexdigest())
        path = Path(gate.ensure_pinned_binary(ctx, "faketool"))
        self.assertTrue(path.is_file())
        self.assertTrue(path.stat().st_mode & 0o100)

    def test_a_cached_binary_from_an_older_pin_is_replaced(self) -> None:
        # A tools directory kept between runs must not serve the binary of a pin that has since changed.
        (self.tmp / "old").mkdir()
        old = make_archive(self.tmp / "old", body=b"#!/bin/sh\necho old\n")
        path = Path(gate.ensure_pinned_binary(self.ctx(old.as_uri(), hashlib.sha256(old.read_bytes()).hexdigest()), "faketool"))
        (self.tmp / "new").mkdir()
        new = make_archive(self.tmp / "new", body=b"#!/bin/sh\necho new\n")
        again = Path(gate.ensure_pinned_binary(self.ctx(new.as_uri(), hashlib.sha256(new.read_bytes()).hexdigest()), "faketool"))
        self.assertEqual(again, path)
        self.assertIn(b"echo new", again.read_bytes())
        # The same pin is served from the cache without a download.
        with mock.patch.object(gate, "fetch", side_effect=AssertionError("downloaded again")):
            gate.ensure_pinned_binary(self.ctx(new.as_uri(), hashlib.sha256(new.read_bytes()).hexdigest()), "faketool")

    def test_hash_mismatch_fails_and_installs_nothing(self) -> None:
        archive = make_archive(self.tmp)
        ctx = self.ctx(archive.as_uri(), "0" * 64)
        with self.assertRaisesRegex(gate.GateError, "sha256 mismatch"):
            gate.ensure_pinned_binary(ctx, "faketool")
        self.assertFalse((ctx.tools_dir / "bin" / "faketool").exists())
        self.assertEqual(list(ctx.tools_dir.glob("*.download")), [])

    def test_a_failed_download_fails_with_its_cause(self) -> None:
        ctx = self.ctx((self.tmp / "absent.tar.gz").as_uri(), "0" * 64)
        with self.assertRaisesRegex(gate.GateError, "download of .* failed"):
            gate.ensure_pinned_binary(ctx, "faketool")

    def test_a_tool_without_a_pin_fails(self) -> None:
        ctx = self.ctx("file:///x", "0" * 64)
        with self.assertRaisesRegex(gate.GateError, "missing tool: other has no pin"):
            gate.ensure_pinned_binary(ctx, "other")

    def test_a_missing_member_fails(self) -> None:
        archive = make_archive(self.tmp, member="different")
        ctx = self.ctx(archive.as_uri(), hashlib.sha256(archive.read_bytes()).hexdigest())
        with self.assertRaisesRegex(gate.GateError, "cannot unpack"):
            gate.ensure_pinned_binary(ctx, "faketool")

    def test_a_tool_missing_from_path_fails_instead_of_skipping(self) -> None:
        ctx = gate.Ctx(repo=self.tmp, base=None, from_path=True)
        with mock.patch("shutil.which", return_value=None), self.assertRaisesRegex(gate.GateError, "missing tool"):
            gate.ensure_pinned_binary(ctx, "gitleaks")

    def test_a_part_that_raises_unexpectedly_is_a_failure(self) -> None:
        ctx = gate.Ctx(repo=self.tmp, base="x")
        with mock.patch.dict(gate.PARTS, {"gitleaks": mock.Mock(side_effect=RuntimeError("boom"))}), \
                redirect_stdout(io.StringIO()):
            (res,) = gate.execute(ctx, ["gitleaks"])
        self.assertEqual(res.status, "fail")
        self.assertIn("boom", res.detail)

    def test_the_committed_pins_are_complete(self) -> None:
        pins = json.loads((HERE / "tools.json").read_text())
        for name, pin in pins.items():
            self.assertRegex(pin["sha256"], r"^[0-9a-f]{64}$", name)
            self.assertTrue(pin["url"].startswith("https://github.com/"), name)
            self.assertIn(pin["version"], pin["url"], name)


class CtxTest(unittest.TestCase):
    def test_a_context_keeps_every_field_in_its_own_slot(self) -> None:
        # Regression guard for passing a flag where a path belongs (the self-test builds contexts by keyword).
        ctx = gate.Ctx(repo=Path("r"), base="b", full=False)
        self.assertIs(ctx.full, False)
        for name in ("repo", "tools_dir", "pins", "config_dir"):
            self.assertIsInstance(getattr(ctx, name), Path, name)
        self.assertIsInstance(ctx.from_path, bool)
        self.assertEqual(ctx.base, "b")
        self.assertEqual(ctx.config_dir, HERE)

    def test_gate_tools_dir_is_the_tools_directory_itself(self) -> None:
        # The workflows run the unit tests with "$GATE_TOOLS_DIR/py/bin/python", so the venv must sit right under it.
        with mock.patch.dict(os.environ, {"GATE_TOOLS_DIR": "/x/security-gate-tools"}):
            self.assertEqual(gate.Ctx(repo=Path("r"), base=None).tools_dir, Path("/x/security-gate-tools"))
        env = {k: v for k, v in os.environ.items() if k != "GATE_TOOLS_DIR"}
        with mock.patch.dict(os.environ, env, clear=True):
            self.assertEqual(gate.Ctx(repo=Path("r"), base=None).tools_dir,
                             Path(tempfile.gettempdir()) / "security-gate-tools")

    def test_the_gate_source_does_not_trip_its_own_cypher_rule(self) -> None:
        # The self-test plants an f-string Cypher statement; its text is assembled so gate.py itself stays clean
        # under the regex rule in semgrep/injection.yml (the gate scans its own changes).
        self.assertIsNone(re.search(cypher_fstring_regex(), (HERE / "gate.py").read_text()))


def cypher_fstring_regex() -> str:
    """The pattern-regex of pipeshub-cypher-fstring, unquoted from its YAML single-quoted scalar."""
    lines = (HERE / "semgrep" / "injection.yml").read_text().splitlines()
    start = lines.index("  - id: pipeshub-cypher-fstring")
    line = next(x for x in lines[start:] if x.strip().startswith("- pattern-regex: '"))
    return line.split("pattern-regex: ", 1)[1].strip()[1:-1].replace("''", "'")


class CypherRuleTest(unittest.TestCase):
    # Positive and negative cases for the regex rule (Python re and Semgrep's PCRE2 agree on this syntax).
    FLAGGED = (
        'q = f"MATCH (n {{id: \'{x}\'}}) RETURN n"',
        "q = f'MERGE (n:Doc {{id: {x}}})'",
        "q = f\'\'\'MATCH (n {x}) RETURN n\'\'\'",
        'q = f"""\n    MATCH (d:{label})\n    WHERE d.orgId = $org_id\n"""',
        'q = f"""MATCH (n)\nWHERE n.id = $id\nAND n.kind = {kind}\n"""',
        'q = f"OPTIONAL MATCH (n) WHERE n.id = {x}"',
        'q = f"MATCH (n {{active: true}}) WHERE n.id = {x}"',
        'q = f"MATCH (n {{{key}: $value}}) RETURN n"',
        'q = rf"MATCH (n:{label}) WHERE n.id = $id RETURN n"',
        'q = F"MATCH (n {{id: {x}}}) RETURN n"',
        'q = Rf"MATCH (n:{label}) RETURN n"',
        'q = fR"MATCH (n:{label}) RETURN n"',
        'q = FR\'\'\'\nMATCH (n:{label})\n\'\'\'',
        'q = f"match (n {x}) RETURN n"',
        'q = f"{prefix} MATCH (n {x})"',
        'q = f"WITH 1 AS a MATCH (n {x})"',
        'q = f"CREATE (n {{id: {x}}})"',
        'q = f"\\nMATCH (n {x})"',
        'q = f"RETURN 1\\nMATCH (n {x})"',
        'q = f"MATCH (n {{name: \\"{x}\\"}}) RETURN n"',
        "q = f'MATCH (n {{name: \\'{x}\\'}}) RETURN n'",
        'q = f"""\n    WITH $ids AS ids\n    unwind ids AS i merge (n:Doc {{id: i}}) SET n.k = {k}\n"""',
        'q = f"EXISTS {{ MATCH (:Org)-[:R]->({app}) }}"',
    )
    CLEAN = (
        'q = "MATCH (n {name: $name}) RETURN n"',
        'q = f"MATCH (n {{name: $name}}) RETURN n"',
        'q = f"""\nMATCH (n {{id: $id}})\nRETURN n\n"""\nd = {"a": 1}',
        'q = f"MATCH (n) RETURN n"\nd = {"a": 1}',
        'q = rf"{x}"',
        'm = f"no cypher here {x}"',
        'm = f"{n} other partial match(es) also returned"',
        'm = f"failed to create {x}"',
        'q = f"CREATE TABLE {leaf} (LIKE {root} INCLUDING ALL)"',
        'q = f"FOR d IN @@c UPDATE d WITH MERGE({patch}, @f) IN @@c"',
        'q = f"MATCH (n) RETURN n" + f" LIMIT {limit}"',
    )

    def test_each_flagged_form_matches_and_each_clean_form_does_not(self) -> None:
        regex = re.compile(cypher_fstring_regex())
        for text in self.FLAGGED:
            self.assertIsNotNone(regex.search(text), text)
        for text in self.CLEAN:
            self.assertIsNone(regex.search(text), text)


class SummaryAndBaseTest(unittest.TestCase):
    def summary(self, content: str | None) -> int:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "result.json"
            if content is not None:
                path.write_text(content)
            with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                return gate.cmd_summary(argparse.Namespace(result=str(path)))

    def test_a_missing_result_file_fails(self) -> None:
        self.assertEqual(self.summary(None), 1)

    def test_an_unreadable_or_empty_result_fails(self) -> None:
        self.assertEqual(self.summary("{not json"), 1)
        self.assertEqual(self.summary("[]"), 1)

    def test_a_failed_part_fails_and_pass_or_skip_passes(self) -> None:
        bad = json.dumps([{"part": "a", "status": "pass"}, {"part": "b", "status": "fail"}])
        good = json.dumps([{"part": "a", "status": "pass"}, {"part": "b", "status": "skip"}])
        self.assertEqual(self.summary(bad), 1)
        self.assertEqual(self.summary(good), 0)

    def test_an_unknown_status_is_not_a_pass(self) -> None:
        self.assertEqual(self.summary(json.dumps([{"part": "a", "status": "weird"}])), 1)

    def test_run_without_a_base_fails_instead_of_passing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "r.json"
            with mock.patch.object(gate, "resolve_base", return_value=None), \
                    redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                rc = gate.cmd_run(argparse.Namespace(base=None, full=False, result=str(out), parts=None))
            self.assertEqual(rc, 1)
            self.assertEqual(json.loads(out.read_text())[0]["status"], "fail")

    def test_the_base_falls_back_to_the_first_parent_and_never_trusts_an_all_zero_sha(self) -> None:
        import subprocess

        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)

            def git(*a: str) -> str:
                return subprocess.run(["git", "-C", tmp, "-c", "user.name=t", "-c", "user.email=t@example.invalid",
                                       "-c", "commit.gpgsign=false", *a], check=True, capture_output=True, text=True).stdout.strip()

            git("init", "-q", "-b", "main")
            (repo / "a").write_text("1")
            git("add", "-A")
            git("commit", "-q", "-m", "one")
            self.assertIsNone(gate.resolve_base(repo, "0" * 40))
            first = git("rev-parse", "HEAD")
            (repo / "a").write_text("2")
            git("commit", "-q", "-am", "two")
            # A linear commit: an unknown base is not replaced by HEAD's parent (a push of several commits would then
            # be measured from its last one only), so the run fails for want of a base.
            self.assertIsNone(gate.resolve_base(repo, "0" * 40))
            self.assertEqual(gate.resolve_base(repo, first), first)
            self.assertIsNone(gate.resolve_base(repo, "deadbeef" * 5))
            # A merge commit (the pull request checkout): its first parent is the base branch.
            git("checkout", "-q", "-b", "topic", first)
            (repo / "b").write_text("1")
            git("add", "-A")
            git("commit", "-q", "-m", "topic")
            git("checkout", "-q", "main")
            main_tip = git("rev-parse", "HEAD")
            git("merge", "-q", "--no-ff", "-m", "merge", "topic")
            self.assertEqual(gate.resolve_base(repo, "0" * 40, pull_request=True), main_tip)
            self.assertEqual(gate.resolve_base(repo, "", pull_request=True), main_tip)
            # A push that ends in a merge commit is not a pull request checkout: no fallback there either.
            self.assertIsNone(gate.resolve_base(repo, "0" * 40))
            self.assertIsNone(gate.resolve_base(repo, "deadbeef" * 5, pull_request=False))

    def test_a_pull_request_is_measured_from_the_base_branch_not_from_its_previous_head(self) -> None:
        # On a `synchronize` the event's `before` is the previous head of the pull request. A finding its first commit
        # added is already there, so measuring from it would let a later, unrelated commit pass the gate.
        import subprocess

        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)

            def git(*a: str) -> str:
                return subprocess.run(["git", "-C", tmp, "-c", "user.name=t", "-c", "user.email=t@example.invalid",
                                       "-c", "commit.gpgsign=false", *a], check=True, capture_output=True, text=True).stdout.strip()

            git("init", "-q", "-b", "main")
            (repo / "a").write_text("1")
            git("add", "-A")
            git("commit", "-q", "-m", "one")
            main_tip = git("rev-parse", "HEAD")
            git("checkout", "-q", "-b", "topic")
            (repo / "planted").write_text("finding")
            git("add", "-A")
            git("commit", "-q", "-m", "plants a finding")
            previous_head = git("rev-parse", "HEAD")
            (repo / "other").write_text("unrelated")
            git("add", "-A")
            git("commit", "-q", "-m", "unrelated")
            git("checkout", "-q", "main")
            git("merge", "-q", "--no-ff", "-m", "merge", "topic")
            base = gate.resolve_base(repo, previous_head, pull_request=True)
            self.assertEqual(base, main_tip)
            ctx = gate.Ctx(repo=repo, base=base)
            self.assertIn("planted", ctx.changed())
            # A pull request checkout that is not a merge commit has no base branch to measure from: the run fails.
            git("checkout", "-q", "topic")
            self.assertIsNone(gate.resolve_base(repo, main_tip, pull_request=True))

    def test_the_workflow_hands_the_before_commit_to_pushes_only(self) -> None:
        workflow = (Path(__file__).resolve().parents[2] / ".github/workflows/security-gate.yml").read_text(encoding="utf-8")
        line = next(x.strip() for x in workflow.splitlines() if x.strip().startswith("BEFORE_SHA:"))
        self.assertEqual(line, "BEFORE_SHA: ${{ github.event_name == 'push' && github.event.before || '' }}")


class RelevanceTest(unittest.TestCase):
    def ctx(self, changed: list[str]) -> gate.Ctx:
        ctx = gate.Ctx(repo=Path("."), base="b")
        ctx.changes = lambda: dict.fromkeys(changed, ("100644", "100644"))  # type: ignore[method-assign]
        return ctx

    def test_a_docs_only_change_skips_every_scanner_part(self) -> None:
        # ... and installs nothing: an offline run with an empty tools cache must still skip.
        ctx = self.ctx(["docs/readme.md"])
        with mock.patch.object(gate, "python_tools", side_effect=AssertionError("installed tools")), \
                mock.patch.object(gate, "ensure_pinned_binary", side_effect=AssertionError("installed a binary")):
            for part in (gate.part_semgrep, gate.part_zizmor, gate.part_hardening, gate.part_charts):
                self.assertEqual(part(ctx).status, "skip", part.__name__)

    def test_changed_paths_are_read_literally(self) -> None:
        # git quotes a path with non-ASCII bytes in --name-only output unless -z is given.
        with tempfile.TemporaryDirectory() as tmp:
            git = lambda *a: subprocess.run(["git", "-C", tmp, "-c", "user.name=t", "-c", "user.email=t@example.invalid",  # noqa: E731
                                             "-c", "commit.gpgsign=false", *a], check=True, capture_output=True, text=True).stdout
            git("init", "-q")
            Path(tmp, "a").write_text("1")
            git("add", "-A")
            git("commit", "-q", "-m", "one")
            Path(tmp, "caf\u00e9.py").write_text("x = 1\n")
            git("add", "-A")
            git("commit", "-q", "-m", "two")
            ctx = gate.Ctx(repo=Path(tmp), base=git("rev-parse", "HEAD~1").strip())
            self.assertEqual(ctx.changed(), ["caf\u00e9.py"])

    def test_chart_regex_covers_every_helm_tree_and_the_gate_files(self) -> None:
        for path in ("deployment/helm/pipeshub-ai/values.yaml", "deployment/x/helm/values.yaml", "scripts/security/chart_scan.py",
                     "scripts/security/tools.lock", "scripts/security/overlay/chart-exceptions/eks.txt",
                     "scripts/security/overlay/chart-profiles/x.json"):
            self.assertTrue(gate.CHART_RE.match(path), path)
        self.assertFalse(gate.CHART_RE.match("docs/deployment/helm/x.md"))

    def test_a_change_to_a_hardening_input_alone_runs_the_hardening_part(self) -> None:
        # The checker, the ownership file and the exception list it enforces decide the verdict as much as a workflow.
        for path in ("scripts/workflow_lint.py", "scripts/supply_chain.py", "scripts/ci/check_workflow_hardening.py",
                     ".github/CODEOWNERS", "contracts/supply-chain/workflow-exceptions.json",
                     "contracts/supply-chain/extra/workflow-exceptions.json", "scripts/security/gate.py"):
            with mock.patch.object(gate, "hardening_script", return_value=None):
                with self.assertRaisesRegex(gate.GateError, "no workflow hardening check", msg=path):
                    gate.part_hardening(self.ctx([path]))
        for path in ("scripts/other.py", "docs/CODEOWNERS", ".github/dependabot.yml"):
            self.assertEqual(gate.part_hardening(self.ctx([path])).status, "skip", path)

    def test_every_script_the_hardening_check_imports_is_a_hardening_input(self) -> None:
        # Read from the checker this tree runs, so an import added there cannot be left out of the list.
        repo = HERE.parents[1]
        todo, seen = [gate.hardening_script(repo)], set()
        while todo:
            script = todo.pop()
            if script in seen:
                continue
            seen.add(script)
            for node in ast.walk(ast.parse(script.read_text(encoding="utf-8"))):
                names = [a.name for a in node.names] if isinstance(node, ast.Import) else \
                    [node.module or ""] if isinstance(node, ast.ImportFrom) else []
                todo += [f for n in names for d in {script.parent, repo / "scripts"} if (f := d / f"{n.split('.')[0]}.py").is_file()]
        for script in seen:
            self.assertRegex(script.relative_to(repo).as_posix(), gate.HARDENING_RE)

    def test_a_rule_only_change_runs_semgrep(self) -> None:
        for path in ("scripts/security/semgrep/injection.yml", "scripts/security/gate.py", "scripts/security/tools.lock"):
            with mock.patch.object(gate, "python_tools", side_effect=gate.GateError("semgrep ran")):
                with self.assertRaisesRegex(gate.GateError, "semgrep ran", msg=path):
                    gate.part_semgrep(self.ctx([path]))

    def test_every_rule_is_planted_and_a_missing_one_fails_semgrep(self) -> None:
        self.assertEqual(gate.rule_ids(HERE / "semgrep"), set(gate.PLANTED_RULES))
        text = (HERE / "semgrep" / "injection.yml").read_text(encoding="utf-8")
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "semgrep").mkdir()
            (Path(tmp) / "semgrep" / "injection.yml").write_text(text.replace("- id: pipeshub-tls-verify-disabled", "- id: other"), encoding="utf-8")
            ctx = self.ctx(["scripts/security/semgrep/injection.yml"])
            ctx.config_dir = Path(tmp)
            with mock.patch.object(gate, "python_tools", side_effect=AssertionError("scanned")), \
                    self.assertRaisesRegex(gate.GateError, "missing .*: pipeshub-tls-verify-disabled$"):
                gate.part_semgrep(ctx)

    def test_workflow_regex_covers_workflows_and_local_actions_only(self) -> None:
        for path in (".github/workflows/a.yml", ".github/workflows/b.yaml", ".github/actions/x/action.yml"):
            self.assertTrue(gate.WORKFLOW_RE.match(path), path)
        for path in (".github/CODEOWNERS", ".github/workflows/sub/dir/x.txt", "docs/.github/workflows/a.yml"):
            self.assertFalse(gate.WORKFLOW_RE.match(path), path)


class PartEdgeTest(unittest.TestCase):
    def test_gitleaks_that_writes_no_report_fails_instead_of_passing(self) -> None:
        # gitleaks exits 1 with no report on a config error; exit 1 is also its "leaks found" code.
        ctx = gate.Ctx(repo=Path("."), base="b" * 40)
        with mock.patch.object(gate, "ensure_pinned_binary", return_value="gitleaks"), \
                mock.patch.object(gate, "run", return_value=subprocess.CompletedProcess([], 1, "", "bad config")):
            with self.assertRaisesRegex(gate.GateError, "no report"):
                gate.part_gitleaks(ctx)

    def test_gitleaks_reads_its_ignore_file_from_the_code_owned_directory(self) -> None:
        # Not the default ./.gitleaksignore at the repository root, which any change could add.
        ctx = gate.Ctx(repo=Path("."), base="b" * 40)
        given: list[str] = []

        def fake_run(cmd: list[str], *_a: object, **_k: object) -> subprocess.CompletedProcess:
            given.extend(Path(cmd[cmd.index("--gitleaks-ignore-path") + 1]).read_text(encoding="utf-8").splitlines())
            Path(cmd[cmd.index("--report-path") + 1]).write_text("[]")
            return subprocess.CompletedProcess(cmd, 0, "", "")

        with mock.patch.object(gate, "ensure_pinned_binary", return_value="gitleaks"), \
                mock.patch.object(gate, "run", side_effect=fake_run):
            self.assertEqual(gate.part_gitleaks(ctx).status, "pass")
        # What gitleaks is given is the code-owned list, plus the fingerprints of the overlay when there is one.
        shared = (HERE / "gitleaksignore").read_text(encoding="utf-8").splitlines()
        self.assertTrue(shared)
        overlay = HERE / "overlay" / "gitleaksignore"
        extra = [] if not overlay.exists() else [
            line.strip(" \t") for line in overlay.read_bytes().decode("utf-8").split("\n")
            if line.strip(" \t") and not line.lstrip(" \t").startswith("#")]
        self.assertEqual(given, [*shared, *extra])

    def _gitleaks_with(self, config_dir: Path, fingerprint: str) -> tuple[gate.Result, list[str]]:
        """Run the part against a fake gitleaks that reports one finding unless its ignore file lists ``fingerprint``."""
        ctx = gate.Ctx(repo=Path("."), base="b" * 40, config_dir=config_dir)
        read: list[str] = []

        def fake_run(cmd: list[str], *_a: object, **_k: object) -> subprocess.CompletedProcess:
            ignores = Path(cmd[cmd.index("--gitleaks-ignore-path") + 1]).read_text(encoding="utf-8").splitlines()
            read.extend(ignores)
            finding = {"File": "a.json", "StartLine": 7, "RuleID": "generic-api-key", "Fingerprint": fingerprint}
            Path(cmd[cmd.index("--report-path") + 1]).write_text(json.dumps([] if fingerprint in ignores else [finding]))
            return subprocess.CompletedProcess(cmd, 0, "", "")

        with mock.patch.object(gate, "ensure_pinned_binary", return_value="gitleaks"), \
                mock.patch.object(gate, "run", side_effect=fake_run):
            return gate.part_gitleaks(ctx), read

    def _config_dir(self, root: Path, overlay: str | None) -> Path:
        (root / "gitleaks.toml").write_text("[extend]\nuseDefault = true\n")
        (root / "gitleaksignore").write_text("# shared\n" + "a" * 40 + ":x.py:generic-api-key:1\n")
        if overlay is not None:
            (root / "overlay").mkdir()
            (root / "overlay" / "gitleaksignore").write_text(overlay)
        return root

    def test_a_fingerprint_in_the_optional_ignore_overlay_silences_its_finding(self) -> None:
        fp = "c" * 40 + ":a.json:generic-api-key:7"
        with tempfile.TemporaryDirectory() as tmp:
            res, read = self._gitleaks_with(self._config_dir(Path(tmp), f"# reviewed\n{fp}\n"), fp)
        self.assertEqual(res.status, "pass")
        # The shared list still applies: the overlay adds to it, never replaces it.
        self.assertIn("a" * 40 + ":x.py:generic-api-key:1", read)
        self.assertIn(fp, read)

    def test_without_the_overlay_the_shared_list_alone_applies(self) -> None:
        fp = "c" * 40 + ":a.json:generic-api-key:7"
        with tempfile.TemporaryDirectory() as tmp, self.assertRaisesRegex(gate.GateError, "a.json:7 generic-api-key"):
            self._gitleaks_with(self._config_dir(Path(tmp), None), fp)

    def test_the_overlay_holds_only_fingerprints(self) -> None:
        # Anything else (a path, a rule, a regex) would widen what the scan skips beyond one reviewed finding.
        fp = "c" * 40 + ":a.json:generic-api-key:7"
        refused = ("backend/config/x.json", "[allowlist]", "paths = ['.*']", "generic-api-key", "a.json:generic-api-key",
                   # No commit: it would silence every later secret at that file, rule and line.
                   "a.json:generic-api-key:7",
                   f"{fp} # note", f"{fp}:9", "C" * 40 + ":a.json:generic-api-key:7", f"x{fp}")
        for line in refused:
            with self.subTest(line), tempfile.TemporaryDirectory() as tmp, \
                    self.assertRaisesRegex(gate.GateError, "only fingerprints"):
                self._gitleaks_with(self._config_dir(Path(tmp), line + "\n"), "c" * 40 + ":a.json:generic-api-key:7")

    def test_gitleaks_is_given_the_shared_list_and_the_overlay_fingerprints_only(self) -> None:
        fp = "c" * 40 + ":a.json:generic-api-key:7"
        hidden = "d" * 40 + ":b.json:generic-api-key:3"
        # Only "\n" ends a line: a form feed, CR, U+2028 or U+0085 inside a comment does not start a fingerprint.
        overlay = "".join(f"# reviewed{sep}{hidden}\n" for sep in ("\f", "\r", "\u2028", "\u0085")) + f"  {fp}\t\n"
        with tempfile.TemporaryDirectory() as tmp:
            root = self._config_dir(Path(tmp), overlay)
            shared = (root / "gitleaksignore").read_text(encoding="utf-8").splitlines()
            res, read = self._gitleaks_with(root, fp)
        self.assertEqual(res.status, "pass")
        self.assertEqual(read, [*shared, fp])

    def _given_to_gitleaks(self, shared: bytes, overlay: bytes) -> list[str]:
        """The lines gitleaks reads from its ignore file: it ends one at "\\n" and drops a "\\r" just before it."""
        with tempfile.TemporaryDirectory() as tmp:
            root = self._config_dir(Path(tmp), "")
            (root / "gitleaksignore").write_bytes(shared)
            (root / "overlay" / "gitleaksignore").write_bytes(overlay)
            work = root / "work"
            work.mkdir()
            merged = gate.gitleaks_ignores(root, work).read_bytes()
        return [line.removesuffix(b"\r").decode("utf-8") for line in merged.split(b"\n")]

    def test_an_overlay_with_windows_line_ends_is_read(self) -> None:
        fp = "c" * 40 + ":a.json:generic-api-key:7"
        hidden = "d" * 40 + ":b.json:generic-api-key:3"
        given = self._given_to_gitleaks(b"# shared\n", f"# reviewed\r{hidden}\r\n\r\n{fp}\r\n".encode())
        self.assertEqual([line for line in given if line], ["# shared", fp])
        # A CR that ends no line is not a line end.
        for odd in (f"\r{fp}\n", f"{fp}\r\r\n", f"{fp}\r"):
            with self.subTest(odd), self.assertRaisesRegex(gate.GateError, "only fingerprints"):
                self._given_to_gitleaks(b"# shared\n", odd.encode())

    def test_a_lone_cr_in_a_shared_comment_starts_no_entry_when_there_is_an_overlay(self) -> None:
        fp = "c" * 40 + ":a.json:generic-api-key:7"
        hidden = "d" * 40 + ":b.json:generic-api-key:3"
        for overlay in ("", f"{fp}\n"):
            for end in ("\n", ""):
                with self.subTest(overlay=overlay, end=end):
                    given = self._given_to_gitleaks(f"# reviewed\r{hidden}{end}".encode(), overlay.encode())
                    self.assertEqual([line for line in given if line], [f"# reviewed\r{hidden}", *overlay.split()])

    def test_an_overlay_with_no_chart_profile_needs_only_an_empty_list_of_them(self) -> None:
        # The charts part reads the same directory, so an overlay added for gitleaks alone must have a way to pass it.
        with tempfile.TemporaryDirectory() as tmp:
            overlay = Path(tmp) / "overlay"
            overlay.mkdir()
            (overlay / "gitleaksignore").write_text("")
            with self.assertRaisesRegex(chart_scan.ScanError, "empty when it has none"):
                chart_scan.overlay_required(overlay, Path(tmp) / "overlay-required")
            (overlay / "required-profiles.txt").write_text("")
            required = chart_scan.overlay_required(overlay, Path(tmp) / "overlay-required")
            self.assertEqual(set(chart_scan.load_profiles(overlay=overlay, overlay_required=required)),
                             set(chart_scan.load_profiles()))

    def test_an_overlay_directory_that_is_a_symlink_is_refused(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = self._config_dir(Path(tmp), None)
            elsewhere = root / "elsewhere"
            elsewhere.mkdir()
            (elsewhere / "gitleaksignore").write_text("c" * 40 + ":a.json:generic-api-key:7\n")
            (root / "overlay").symlink_to(elsewhere)
            with self.assertRaisesRegex(gate.GateError, "symlink"):
                self._gitleaks_with(root, "c" * 40 + ":a.json:generic-api-key:7")

    def test_an_overlay_that_is_a_symlink_is_refused(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = self._config_dir(Path(tmp), None)
            (root / "overlay").mkdir()
            target = root / "elsewhere"
            target.write_text("c" * 40 + ":a.json:generic-api-key:7\n")
            (root / "overlay" / "gitleaksignore").symlink_to(target)
            with self.assertRaisesRegex(gate.GateError, "not a regular file"):
                self._gitleaks_with(root, "c" * 40 + ":a.json:generic-api-key:7")

    def test_a_gitleaksignore_in_the_scanned_tree_fails_the_part(self) -> None:
        # gitleaks reads ./.gitleaksignore even with --gitleaks-ignore-path, so a change could hide a secret with one.
        with tempfile.TemporaryDirectory() as tmp:
            subprocess.run(["git", "-C", tmp, "init", "-q"], check=True)
            ctx = gate.Ctx(repo=Path(tmp), base="b" * 40)
            for rel in (".gitleaksignore", "sub/.gitleaksignore"):
                path = Path(tmp, rel)
                path.parent.mkdir(exist_ok=True)
                path.write_text("abc:planted.txt:generic-api-key:1\n")
                if rel.startswith("sub/"):
                    subprocess.run(["git", "-C", tmp, "add", rel], check=True)
                with mock.patch.object(gate, "ensure_pinned_binary", return_value="gitleaks"), \
                        mock.patch.object(gate, "run", side_effect=AssertionError("gitleaks ran")):
                    with self.assertRaisesRegex(gate.GateError, "gitleaksignore in the tree"):
                        gate.part_gitleaks(ctx)
                path.unlink()
                subprocess.run(["git", "-C", tmp, "rm", "-q", "--cached", "--ignore-unmatch", rel], check=True)

    def test_a_deletion_only_change_still_runs_the_chart_and_hardening_parts(self) -> None:
        # Deleting an exception file un-accepts nothing by itself, but it changes what the gate accepts: scan it.
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            git = lambda *a: subprocess.run(["git", "-C", tmp, *a], check=True, capture_output=True)  # noqa: E731
            git("init", "-q")
            git("config", "user.email", "t@example.com")
            git("config", "user.name", "t")
            (repo / "scripts/security/chart-exceptions").mkdir(parents=True)
            (repo / "scripts/security/chart-exceptions/eks.txt").write_text("x\n")
            git("add", "-A")
            git("commit", "-q", "-m", "base")
            git("rm", "-q", "scripts/security/chart-exceptions/eks.txt")
            git("commit", "-q", "-m", "delete")
            ctx = gate.Ctx(repo=repo, base=git("rev-parse", "HEAD~1").stdout.decode().strip())
            with mock.patch.object(gate, "ensure_pinned_binary", side_effect=gate.GateError("charts ran")):
                with self.assertRaisesRegex(gate.GateError, "charts ran"):
                    gate.part_charts(ctx)
            with mock.patch.object(gate, "hardening_script", return_value=None):
                with self.assertRaisesRegex(gate.GateError, "no workflow hardening check"):
                    gate.part_hardening(ctx)
            # A move out of the gate's paths (git reports a rename) counts under its old path too.
            git("revert", "--no-edit", "HEAD")
            (repo / "docs").mkdir()
            git("mv", "scripts/security/chart-exceptions/eks.txt", "docs/eks.txt")
            git("commit", "-q", "-m", "move")
            ctx = gate.Ctx(repo=repo, base=git("rev-parse", "HEAD~1").stdout.decode().strip())
            self.assertIn("scripts/security/chart-exceptions/eks.txt", ctx.changed())
            self.assertIn("docs/eks.txt", ctx.changed())
            with mock.patch.object(gate, "ensure_pinned_binary", side_effect=gate.GateError("charts ran")):
                with self.assertRaisesRegex(gate.GateError, "charts ran"):
                    gate.part_charts(ctx)

    def test_a_file_turned_into_a_symlink_runs_the_chart_and_hardening_parts(self) -> None:
        # git reports the change as T (type change), a status a filter listing A, M, D or R leaves out. The chart part
        # runs, and its scan fails on the link (chart_scan.regular_file).
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            git = lambda *a: subprocess.run(["git", "-C", tmp, "-c", "user.name=t", "-c", "user.email=t@example.invalid",  # noqa: E731
                                             "-c", "commit.gpgsign=false", *a], check=True, capture_output=True, text=True).stdout
            git("init", "-q")
            exceptions = repo / "scripts/security/chart-exceptions"
            exceptions.mkdir(parents=True)
            (exceptions / "eks.txt").write_text("x\n")
            (repo / "elsewhere.txt").write_text("y\n")
            git("add", "-A")
            git("commit", "-q", "-m", "base")
            (exceptions / "eks.txt").unlink()
            (exceptions / "eks.txt").symlink_to("../../../elsewhere.txt")
            git("add", "-A")
            git("commit", "-q", "-m", "type change")
            self.assertIn("T\tscripts/security/chart-exceptions/eks.txt", git("diff", "--name-status", "HEAD~1", "HEAD"))
            ctx = gate.Ctx(repo=repo, base=git("rev-parse", "HEAD~1").strip())
            self.assertIn("scripts/security/chart-exceptions/eks.txt", ctx.changed())
            with mock.patch.object(gate, "ensure_pinned_binary", side_effect=gate.GateError("charts ran")):
                with self.assertRaisesRegex(gate.GateError, "charts ran"):
                    gate.part_charts(ctx)
            with self.assertRaisesRegex(chart_scan.ScanError, "not a regular file: .*eks.txt$"):
                chart_scan.exceptions_for("eks", exceptions)
            def tools(cmd: list[str], **_: object) -> subprocess.CompletedProcess:
                if "--output" in cmd:  # trivy's report: the scan reaches the exception file only once there is one
                    Path(cmd[cmd.index("--output") + 1]).write_text("{}")
                return subprocess.CompletedProcess(cmd, 0, "", "")

            with mock.patch.object(chart_scan, "run", side_effect=tools):
                problems = chart_scan.scan_profile("eks", {}, repo / "out", repo, exceptions)
            self.assertEqual(len(problems), 1)
            self.assertRegex(problems[0], "not a regular file")
            with mock.patch.object(gate, "hardening_script", return_value=None):
                with self.assertRaisesRegex(gate.GateError, "no workflow hardening check"):
                    gate.part_hardening(ctx)

    def test_a_symlinked_profile_or_exception_file_is_refused(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "real.json").write_text("{}")
            (root / "real.txt").write_text("")
            profiles = root / "profiles"
            profiles.mkdir()
            (profiles / "a.json").symlink_to(root / "real.json")
            with self.assertRaisesRegex(chart_scan.ScanError, "not a regular file: .*a.json$"):
                chart_scan.load_profiles(profiles)
            (profiles / "a.json").unlink()
            (profiles / "a.json").write_text("{}")
            self.assertEqual(sorted(chart_scan.load_profiles(profiles)), ["a"])
            committed, overlay = root / "committed", root / "overlay"
            committed.mkdir()
            overlay.mkdir()
            (overlay / "a.txt").symlink_to(root / "real.txt")
            with self.assertRaisesRegex(chart_scan.ScanError, "not a regular file: .*overlay/a.txt$"):
                chart_scan.exceptions_for("a", committed, overlay)
            (overlay / "a.txt").unlink()
            (committed / "a.txt").symlink_to(root / "missing.txt")  # a dangling link is refused, not read as absent
            with self.assertRaisesRegex(chart_scan.ScanError, "not a regular file: .*committed/a.txt$"):
                chart_scan.exceptions_for("a", committed, overlay)
            (committed / "a.txt").unlink()
            self.assertIsNone(chart_scan.exceptions_for("a", committed, overlay))

    def test_a_symlinked_config_gate_is_refused_before_anything_runs(self) -> None:
        # Its exit code decides every profile, so a link to a script that exits 0 would pass every finding.
        with tempfile.TemporaryDirectory() as tmp:
            here = Path(tmp)
            (here / "real_gate.py").write_bytes((HERE / "chart_config_gate.py").read_bytes())
            (here / "chart_config_gate.py").symlink_to(here / "real_gate.py")
            with mock.patch.object(chart_scan, "HERE", here), \
                    mock.patch.object(chart_scan, "run", side_effect=AssertionError("a tool ran")):
                problems = chart_scan.scan_profile("eks", {}, here / "out", here, here)
            self.assertEqual(len(problems), 1)
            self.assertRegex(problems[0], r"^eks: chart scan input is not a regular file: .*chart_config_gate.py$")

    def test_a_symlinked_profile_or_exception_directory_is_refused(self) -> None:
        # Path.glob and read_text follow a linked directory, and the files under it are not links themselves.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = root / "target"
            (target / "chart-profiles").mkdir(parents=True)
            (target / "chart-exceptions").mkdir()
            (target / "chart-profiles" / "default.json").write_text('{"set": ["evil=1"]}')
            (target / "chart-exceptions" / "default.txt").write_text("AVD-KSV-0001 x/y widened\n")
            (target / "required-profiles.txt").write_text("default\n")
            here = root / "security"
            here.mkdir()
            (here / "chart-profiles").symlink_to(target / "chart-profiles")
            (here / "chart-exceptions").symlink_to(target / "chart-exceptions")
            with self.assertRaisesRegex(chart_scan.ScanError, "is a symlink: .*security/chart-profiles$"):
                chart_scan.load_profiles(here / "chart-profiles")
            with self.assertRaisesRegex(chart_scan.ScanError, "is a symlink: .*security/chart-exceptions$"):
                chart_scan.exceptions_for("default", here / "chart-exceptions")

            for linked in ("chart-profiles", "chart-exceptions"):
                (here / linked).unlink()
                (here / linked).mkdir()
            (here / "chart-profiles" / "default.json").write_text("{}")
            overlay = here / "overlay"
            overlay.symlink_to(target)  # the overlay root itself is the link; its subdirectories are not
            with self.assertRaisesRegex(chart_scan.ScanError, "is a symlink: .*security/overlay$"):
                chart_scan.load_profiles(here / "chart-profiles", overlay / "chart-profiles")
            with self.assertRaisesRegex(chart_scan.ScanError, "is a symlink: .*security/overlay$"):
                chart_scan.exceptions_for("default", here / "chart-exceptions", overlay / "chart-exceptions")
            with self.assertRaisesRegex(chart_scan.ScanError, "is a symlink: .*security/overlay$"):
                chart_scan.overlay_required(overlay, here / "overlay-required")
            overlay.unlink()
            overlay.symlink_to(root / "missing")  # a dangling link is refused, not read as no overlay
            with self.assertRaisesRegex(chart_scan.ScanError, "is a symlink: .*security/overlay$"):
                chart_scan.overlay_required(overlay, here / "overlay-required")
            overlay.unlink()

            (here / "overlay-required").symlink_to(target / "required-profiles.txt")
            with self.assertRaisesRegex(chart_scan.ScanError, "not a regular file: .*security/overlay-required$"):
                chart_scan.overlay_required(overlay, here / "overlay-required")
            (here / "overlay-required").unlink()
            self.assertEqual(chart_scan.overlay_required(overlay, here / "overlay-required"), ())
            overlay.mkdir()
            (overlay / "required-profiles.txt").symlink_to(target / "required-profiles.txt")
            with self.assertRaisesRegex(chart_scan.ScanError, "not a regular file: .*overlay/required-profiles.txt$"):
                chart_scan.overlay_required(overlay, here / "overlay-required")
            (overlay / "required-profiles.txt").unlink()
            (overlay / "required-profiles.txt").write_text("default\n")
            self.assertEqual(chart_scan.overlay_required(overlay, here / "overlay-required"), ("default",))
            self.assertEqual(sorted(chart_scan.load_profiles(here / "chart-profiles", overlay / "chart-profiles")),
                             ["default"])
            self.assertIsNone(chart_scan.exceptions_for("default", here / "chart-exceptions",
                                                        overlay / "chart-exceptions"))


    def test_a_gate_input_turned_into_a_symlink_fails_its_part_before_a_tool_reads_it(self) -> None:
        # Each tool follows the link, so a later edit of its target, outside scripts/security/, would change the gate
        # without running the part that reads it.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            subprocess.run(["git", "-C", tmp, "init", "-q"], check=True)
            real = root / "real"
            real.mkdir()
            for name in ("gitleaks.toml", "gitleaksignore", "tools.json", "tools.lock", "chart_scan.py"):
                (real / name).write_bytes((HERE / name).read_bytes())
            (real / "semgrep").mkdir()
            (real / "semgrep" / "injection.yml").write_bytes((HERE / "semgrep" / "injection.yml").read_bytes())

            def config_dir(linked: str) -> Path:
                """A copy of the gate's config directory with `linked` replaced by a symlink to an identical copy."""
                conf = Path(tempfile.mkdtemp(dir=tmp))
                for rel in ("gitleaks.toml", "gitleaksignore", "semgrep/injection.yml"):
                    (conf / rel).parent.mkdir(exist_ok=True)
                    (conf / rel).write_bytes((real / rel).read_bytes())
                if linked == "semgrep":
                    (conf / "semgrep" / "injection.yml").unlink()
                    (conf / "semgrep").rmdir()
                else:
                    (conf / linked).unlink()
                (conf / linked).symlink_to(real / linked)
                return conf

            scanned = AssertionError("a tool read the input")
            for linked in ("gitleaks.toml", "gitleaksignore"):
                ctx = gate.Ctx(repo=root, base="b" * 40, config_dir=config_dir(linked))
                with self.subTest(linked), mock.patch.object(gate, "ensure_pinned_binary", return_value="gitleaks"), \
                        mock.patch.object(gate, "run", side_effect=scanned):
                    with self.assertRaisesRegex(gate.GateError, f"not a regular file: .*{linked}$"):
                        gate.part_gitleaks(ctx)
            for linked, form in (("semgrep/injection.yml", "regular file"), ("semgrep", "directory")):
                ctx = gate.Ctx(repo=root, base=None, full=True, config_dir=config_dir(linked))
                with self.subTest(linked), mock.patch.object(gate, "python_tools", side_effect=scanned):
                    with self.assertRaisesRegex(gate.GateError, f"not a {form}: .*{linked}$"):
                        gate.part_semgrep(ctx)

            links = root / "links"
            links.mkdir()
            for name in ("tools.json", "tools.lock", "chart_scan.py", "workflow_lint.py"):
                (links / name).symlink_to(real / ("chart_scan.py" if name == "workflow_lint.py" else name))
            ctx = gate.Ctx(repo=root, base=None, full=True, tools_dir=root / "tools", from_path=False,
                           pins=links / "tools.json")
            with self.subTest("tools.json"), mock.patch.object(gate, "fetch", side_effect=scanned):
                with self.assertRaisesRegex(gate.GateError, "not a regular file: .*tools.json$"):
                    gate.ensure_pinned_binary(ctx, "gitleaks")
            with self.subTest("tools.lock"), mock.patch.object(gate, "HERE", links), \
                    mock.patch.object(gate.subprocess, "run", side_effect=scanned):
                with self.assertRaisesRegex(gate.GateError, "not a regular file: .*tools.lock$"):
                    gate.python_tools(ctx)
            with self.subTest("chart_scan.py"), mock.patch.object(gate, "HERE", links), \
                    mock.patch.object(gate, "ensure_pinned_binary"), \
                    mock.patch.object(gate.shutil, "which", return_value="helm"), \
                    mock.patch.object(gate, "python_tools", return_value=Path("bin")), \
                    mock.patch.object(gate, "run", side_effect=scanned):
                with self.assertRaisesRegex(gate.GateError, "not a regular file: .*chart_scan.py$"):
                    gate.part_charts(ctx)
            with self.subTest("workflow_lint.py"), \
                    mock.patch.object(gate, "hardening_script", return_value=links / "workflow_lint.py"), \
                    mock.patch.object(gate, "python_tools", side_effect=scanned):
                with self.assertRaisesRegex(gate.GateError, "not a regular file: .*workflow_lint.py$"):
                    gate.part_hardening(ctx)

    def test_the_committed_gate_inputs_are_regular_files(self) -> None:
        for name in ("gitleaks.toml", "gitleaksignore", "tools.json", "tools.lock", "chart_scan.py"):
            self.assertEqual(gate.gate_file(HERE / name), HERE / name)
        self.assertEqual(chart_scan.regular_file(HERE / "chart_config_gate.py"), HERE / "chart_config_gate.py")
        self.assertEqual(gate.gate_tree(HERE / "semgrep"), HERE / "semgrep")
        script = gate.hardening_script(HERE.parents[1])
        self.assertIsNotNone(script)
        gate.gate_file(script)


    def test_a_source_or_workflow_turned_into_a_symlink_fails_its_scanner(self) -> None:
        # Neither scanner reads through the link, so a skip or an empty scan would pass what it points to.
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            git = lambda *a: subprocess.run(["git", "-C", tmp, "-c", "user.name=t", "-c", "user.email=t@example.invalid",  # noqa: E731
                                             "-c", "commit.gpgsign=false", *a], check=True, capture_output=True, text=True).stdout
            git("init", "-q")
            source, workflow = repo / "a.py", repo / ".github/workflows/ok.yml"
            workflow.parent.mkdir(parents=True)
            for path in (source, workflow, repo / "other.txt"):
                path.write_text("x\n")
            git("add", "-A")
            git("commit", "-q", "-m", "base")
            source.unlink()
            source.symlink_to("other.txt")
            workflow.unlink()
            workflow.symlink_to("../../other.txt")
            git("add", "-A")
            git("commit", "-q", "-m", "type change")
            ctx = gate.Ctx(repo=repo, base=git("rev-parse", "HEAD~1").strip())
            with mock.patch.object(gate, "python_tools", side_effect=AssertionError("scanned")):
                with self.assertRaisesRegex(gate.GateError, "not a regular file.*a.py"):
                    gate.part_semgrep(ctx)
                with self.assertRaisesRegex(gate.GateError, "not a regular file.*ok.yml"):
                    gate.part_zizmor(ctx)
            # Turned back into a file: the whole file is new to zizmor, as the link had no workflow text of its own.
            workflow.unlink()
            workflow.write_text("y\n")
            git("add", "-A")
            git("commit", "-q", "-m", "back")
            ctx = gate.Ctx(repo=repo, base=git("rev-parse", "HEAD~1").strip())
            with mock.patch.object(gate, "python_tools", return_value=Path("bin")), \
                    mock.patch.object(gate, "_zizmor_findings", return_value=set()) as found:
                self.assertEqual(gate.part_zizmor(ctx).status, "pass")
            found.assert_called_once_with("bin/zizmor", ctx, repo, [".github/workflows/ok.yml"])
            workflow.unlink()
            git("add", "-A")
            git("commit", "-q", "-m", "delete")
            self.assertEqual(gate.part_zizmor(gate.Ctx(repo=repo, base=git("rev-parse", "HEAD~1").strip())).status, "skip")


class OfflineAndProfilesTest(unittest.TestCase):
    def test_semgrep_reads_only_the_repository_pack(self) -> None:
        source = (HERE / "gate.py").read_text()
        configs = re.findall(r'"--config",\s*([^\n,]+)', source)
        self.assertTrue(configs)
        for expr in configs:
            self.assertIn("config_dir", expr)
        for rule_file in (HERE / "semgrep").glob("*.y*ml"):
            text = rule_file.read_text()
            self.assertIn("rules:", text)
            self.assertNotRegex(text, r"(?m)^\s*(include|extends)\s*:", rule_file.name)

    def test_the_scanner_installs_are_hash_pinned(self) -> None:
        lock = (HERE / "tools.lock").read_text()
        for name in ("semgrep", "zizmor", "pyyaml"):
            self.assertRegex(lock, rf"(?m)^{name}==[0-9.]+ \\\n\s+--hash=sha256:[0-9a-f]{{64}}", name)

    def test_every_committed_profile_loads_and_is_named_by_its_file(self) -> None:
        profiles = chart_scan.load_profiles()
        self.assertTrue({"default", "hardened", "eks", "dind"} <= set(profiles))

    def test_a_required_profile_missing_from_the_committed_set_is_an_error(self) -> None:
        # Deleting chart-profiles/eks.json must not shrink the scan; an overlay of the same name cannot stand in for it.
        with tempfile.TemporaryDirectory() as tmp:
            base, over = Path(tmp, "base"), Path(tmp, "over")
            base.mkdir()
            over.mkdir()
            (base / "a.json").write_text("{}")
            (over / "b.json").write_text("{}")
            with self.assertRaisesRegex(chart_scan.ScanError, "b"):
                chart_scan.load_profiles(base, over, required=("a", "b"))
            (base / "b.json").write_text("{}")
            (over / "b.json").unlink()
            self.assertEqual(sorted(chart_scan.load_profiles(base, over, required=("a", "b"))), ["a", "b"])

    def test_an_overlay_names_its_required_profiles_and_each_must_exist(self) -> None:
        # The overlay's own profiles (say airgap) must not vanish from the scan by deleting their file.
        with tempfile.TemporaryDirectory() as tmp:
            overlay = Path(tmp, "overlay")
            (overlay / "chart-profiles").mkdir(parents=True)
            with self.assertRaisesRegex(chart_scan.ScanError, "required-profiles.txt"):
                chart_scan.overlay_required(overlay)
            (overlay / "required-profiles.txt").write_text("# the overlay's own profiles\nairgap\n")
            self.assertEqual(chart_scan.overlay_required(overlay), ("airgap",))
            self.assertEqual(chart_scan.overlay_required(Path(tmp, "absent"), Path(tmp, "no-marker")), ())
            base = Path(tmp, "base")
            base.mkdir()
            (base / "a.json").write_text("{}")
            with self.assertRaisesRegex(chart_scan.ScanError, "airgap"):
                chart_scan.load_profiles(base, overlay / "chart-profiles", overlay_required=("airgap",))
            (overlay / "chart-profiles" / "airgap.json").write_text("{}")
            self.assertEqual(sorted(chart_scan.load_profiles(base, overlay / "chart-profiles", overlay_required=("airgap",))),
                             ["a", "airgap"])

    def test_a_missing_overlay_fails_when_the_marker_says_the_tree_ships_one(self) -> None:
        # Deleting overlay/ takes its required-profiles.txt with it; the marker outside it still asks for it.
        with tempfile.TemporaryDirectory() as tmp:
            marker = Path(tmp, "overlay-required")
            self.assertEqual(chart_scan.overlay_required(Path(tmp, "overlay"), marker), ())
            marker.write_text("overlay/ ships with this tree\n")
            with self.assertRaisesRegex(chart_scan.ScanError, "overlay/ is missing"):
                chart_scan.overlay_required(Path(tmp, "overlay"), marker)

    def test_deleting_the_marker_or_the_overlay_runs_the_chart_part(self) -> None:
        for path in ("scripts/security/overlay-required", "scripts/security/overlay/required-profiles.txt"):
            self.assertTrue(gate.CHART_RE.match(path), path)
        self.assertFalse(gate.CHART_RE.match("scripts/security/overlay-required.bak"))

    def test_this_tree_overlay_requires_every_profile_it_ships(self) -> None:
        if chart_scan.OVERLAY_MARKER.is_file():
            self.assertTrue(chart_scan.OVERLAY.is_dir(), "overlay-required is here but overlay/ is gone")
        if not chart_scan.OVERLAY.is_dir():
            self.skipTest("no overlay in this tree")
        self.assertEqual(sorted(chart_scan.overlay_required(chart_scan.OVERLAY)),
                         sorted(p.stem for p in (chart_scan.OVERLAY / "chart-profiles").glob("*.json")))

    def test_the_required_profiles_are_the_committed_ones(self) -> None:
        self.assertEqual(sorted(chart_scan.REQUIRED_PROFILES), sorted(p.stem for p in chart_scan.PROFILES.glob("*.json")))

    def test_an_empty_profile_set_is_an_error_not_a_pass(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, self.assertRaisesRegex(chart_scan.ScanError, "no chart profile"):
            chart_scan.load_profiles(Path(tmp))

    def test_an_overlay_profile_adds_a_profile_and_cannot_replace_a_committed_one(self) -> None:
        # A reviewed profile (say dind) must not be swapped for a weaker render by a file in another directory.
        with tempfile.TemporaryDirectory() as tmp:
            base, over = Path(tmp, "base"), Path(tmp, "over")
            base.mkdir()
            over.mkdir()
            (base / "a.json").write_text('{"set": ["x=1"]}')
            (base / "b.json").write_text('{"set": ["b=1"]}')
            (over / "c.json").write_text('{"set": ["c=1"]}')
            profiles = chart_scan.load_profiles(base, over)
            self.assertEqual(sorted(profiles), ["a", "b", "c"])
            self.assertEqual(sorted(chart_scan.load_profiles(base, Path(tmp, "absent"))), ["a", "b"])
            (over / "a.json").write_text('{"set": ["x=2"]}')
            with self.assertRaisesRegex(chart_scan.ScanError, "a.json.*replace"):
                chart_scan.load_profiles(base, over)

    def test_an_overlay_exception_file_may_only_narrow_a_committed_list(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp, "chart-exceptions")
            over = Path(tmp, "overlay")
            base.mkdir()
            over.mkdir()
            (base / "dind.txt").write_text("KSV-0017 Deployment/x/dind privileged\nKSV-0014 Deployment/x/dind root\n")
            self.assertEqual(chart_scan.exceptions_for("dind", base, over), base / "dind.txt")
            (over / "dind.txt").write_text("# narrower\nKSV-0017 Deployment/x/dind privileged, edition render\n")
            self.assertEqual(chart_scan.exceptions_for("dind", base, over), over / "dind.txt")
            (over / "dind.txt").write_text("KSV-0017 Deployment/x/dind ok\nKSV-0017 Deployment/y/new accept me\n")
            with self.assertRaisesRegex(chart_scan.ScanError, "KSV-0017 Deployment/y/new"):
                chart_scan.exceptions_for("dind", base, over)
            # A committed profile with no committed list (say default with no findings) gets no overlay list either.
            Path(tmp, "chart-profiles").mkdir()
            Path(tmp, "chart-profiles", "default.json").write_text("{}")
            (over / "default.txt").write_text("KSV-0017 Deployment/z/c accept everything\n")
            with self.assertRaisesRegex(chart_scan.ScanError, "default.txt"):
                chart_scan.exceptions_for("default", base, over)
            # An overlay-only profile's list is its own.
            (over / "airgap.txt").write_text("KSV-0014 Job/j/c reason\n")
            self.assertEqual(chart_scan.exceptions_for("airgap", base, over), over / "airgap.txt")

    def test_the_committed_overlay_lists_narrow_their_committed_lists(self) -> None:
        overlay = chart_scan.OVERLAY / "chart-exceptions"
        for path in sorted(overlay.glob("*.txt")) if overlay.is_dir() else []:
            self.assertIsNotNone(chart_scan.exceptions_for(path.stem, chart_scan.EXCEPTIONS, overlay), path.name)

    def test_an_unknown_profile_key_is_an_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "x.json").write_text('{"setz": []}')
            with self.assertRaisesRegex(chart_scan.ScanError, "unknown key"):
                chart_scan.load_profiles(Path(tmp))

    def test_a_values_tail_with_an_unreplaced_placeholder_is_an_error(self) -> None:
        try:
            import yaml  # noqa: F401
        except ImportError:
            # PyYAML comes from tools.lock. Locally a bare Python may lack it; in CI its absence is a failure.
            if os.environ.get("CI"):
                self.fail("PyYAML is not installed")
            self.skipTest("PyYAML is not installed")

        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            (repo / "deployment/helm").mkdir(parents=True)
            (repo / "deployment/helm/v.yaml").write_text("keep: 1\nnet:\n  cidr: REPLACE_X\n")
            profile = {"values_tail": {"file": "deployment/helm/v.yaml", "from": "^net:", "replace": {}}}
            with self.assertRaisesRegex(chart_scan.ScanError, "REPLACE_"):
                chart_scan.helm_args(profile, repo, repo)
            profile["values_tail"]["replace"] = {"REPLACE_X": "10.0.0.0/16"}
            args = chart_scan.helm_args(profile, repo, repo)
            self.assertEqual((repo / "values-tail.yaml").read_text(), "net:\n  cidr: 10.0.0.0/16\n")
            self.assertIn("-f", args)

    def test_a_profile_reads_files_only_from_a_helm_tree_the_gate_watches(self) -> None:
        # An edit to a profile's values file must run the chart part, so the file must sit where CHART_RE looks.
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as outside:
            repo = Path(tmp)
            (repo / "deployment/helm/chart").mkdir(parents=True)
            (repo / "deployment/helm/chart/values-x.yaml").write_text("a: 1\n")
            (repo / "site").mkdir()
            (repo / "site/values.yaml").write_text("a: 1\n")
            Path(outside, "values.yaml").write_text("a: 1\n")
            (repo / "deployment/helm/chart/escape.yaml").symlink_to(repo / "site/values.yaml")
            (repo / "deployment/helm/chart/away.yaml").symlink_to(Path(outside, "values.yaml"))
            accepted = chart_scan.profile_input("deployment/helm/chart/values-x.yaml", repo)
            self.assertEqual(accepted, (repo / "deployment/helm/chart/values-x.yaml").resolve())
            self.assertTrue(gate.CHART_RE.match("deployment/helm/chart/values-x.yaml"))
            for rel in ("site/values.yaml", "deployment/helm/../../site/values.yaml", "deployment/helm/chart/escape.yaml",
                        "deployment/helm/chart/away.yaml", str(Path(outside, "values.yaml"))):
                with self.assertRaisesRegex(chart_scan.ScanError, "only under a deployment/.../helm/ tree"):
                    chart_scan.profile_input(rel, repo)
            for key, profile in (("values", {"values": ["site/values.yaml"]}),
                                 ("values_tail", {"values_tail": {"file": "site/values.yaml", "from": "^a:"}})):
                with self.assertRaisesRegex(chart_scan.ScanError, "helm/ tree", msg=key):
                    chart_scan.helm_args(profile, repo, repo)

    def test_every_committed_profile_input_is_a_watched_path(self) -> None:
        for name, profile in chart_scan.load_profiles().items():
            files = [*profile.get("values", []), *([profile["values_tail"]["file"]] if "values_tail" in profile else [])]
            for rel in files:
                chart_scan.profile_input(rel)
                self.assertTrue(gate.CHART_RE.match(rel), f"{name}: {rel}")

    def test_every_profile_is_rendered_by_the_scan(self) -> None:
        # main() scans every profile unless told otherwise; a profile cannot be left out by accident.
        rendered: list[str] = []
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(chart_scan, "scan_profile", side_effect=lambda n, *a, **k: rendered.append(n) or []), \
                mock.patch("shutil.which", return_value="/bin/true"), \
                mock.patch("subprocess.run"), redirect_stdout(io.StringIO()):
            rc = chart_scan.main(["--out", tmp])
        self.assertEqual(rc, 0)
        # main() adds the profiles of an overlay/ layer when one is present, so the expectation does too.
        self.assertEqual(sorted(rendered),
                         sorted(chart_scan.load_profiles(overlay=chart_scan.OVERLAY / "chart-profiles")))

    def test_a_missing_helm_or_trivy_fails_the_scan(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, mock.patch("shutil.which", return_value=None), \
                redirect_stderr(io.StringIO()):
            self.assertEqual(chart_scan.main(["--out", tmp]), 1)


if __name__ == "__main__":
    unittest.main()
