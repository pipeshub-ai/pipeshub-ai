"""SEC-D-12: each workflow-privilege rule fails on a seeded bad workflow and passes on this repository.

Run: python3 -m unittest discover -s scripts -p 'test_workflow_lint.py'  (needs PyYAML)
backend/python/tests/unit/harness/security/test_sec_d_12_workflows.py collects these cases into the security gate.
"""

from __future__ import annotations

import hashlib
import json
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import workflow_lint as wl  # noqa: E402

REAL_REPO = Path(__file__).resolve().parent.parent
SHA = "11d5960a326750d5838078e36cf38b85af677262"
OWNERS = "".join(f"{p} @org/maintainers\n" for p in wl.OWNED_PATHS)

GOOD = textwrap.dedent(f"""\
    name: CI
    on: [pull_request]
    permissions:
      contents: read
    jobs:
      test:
        runs-on: ubuntu-latest
        steps:
          - uses: actions/checkout@{SHA} # v4
            with:
              persist-credentials: false
          - name: Uses an input through env
            env:
              TITLE: ${{{{ github.event.pull_request.title }}}}
              N: ${{{{ github.event.pull_request.number }}}}
            run: |
              echo "$TITLE" "${{{{ github.event.pull_request.number }}}}" "${{{{ github.sha }}}}"
    """)


class LintCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="pxh-wl-")
        self.root = Path(self._tmp.name)
        self.write(".github/CODEOWNERS", OWNERS)
        self.write(".github/workflows/ci.yml", GOOD)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def write(self, rel: str, text: str) -> None:
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def workflow(self, text: str, name: str = "x.yml") -> None:
        self.write(f".github/workflows/{name}", textwrap.dedent(text))

    def findings(self) -> list[wl.Finding]:
        return wl.run_checks(self.root)

    def assertOnly(self, rule: str) -> list[wl.Finding]:  # noqa: N802 - unittest naming
        found = self.findings()
        self.assertTrue(found, f"expected a {rule} finding")
        self.assertEqual({f.rule for f in found}, {rule}, "\n".join(map(str, found)))
        return found


class TestFixture(LintCase):
    def test_sec_d_12_the_fixture_passes(self) -> None:
        self.assertEqual(self.findings(), [])


class TestPermissions(LintCase):
    def test_sec_d_12_a_workflow_without_permissions_fails(self) -> None:
        self.workflow("on: push\njobs:\n  a:\n    runs-on: x\n    steps: [{run: echo}]\n")
        self.assertIn("set top-level `permissions:`", self.assertOnly("WF-PERMS")[0].message)

    def test_sec_d_12_a_write_or_everything_at_the_top_fails(self) -> None:
        for perms in ("permissions: write-all", "permissions: read-all", "permissions:\n  contents: write",
                      "permissions:\n  contents: read\n  issues: write"):
            with self.subTest(perms=perms):
                self.workflow(f"on: push\n{perms}\njobs:\n  a:\n    runs-on: x\n    steps: [{{run: echo}}]\n")
                self.assertOnly("WF-PERMS")

    def test_sec_d_12_a_write_on_the_job_that_needs_it_passes(self) -> None:
        self.workflow("on: push\npermissions: {}\njobs:\n  a:\n    runs-on: x\n    permissions:\n      issues: write\n"
                      "    steps: [{run: echo}]\n")
        self.assertEqual(self.findings(), [])


class TestPersistedCredentials(LintCase):
    def test_sec_d_12_a_checkout_that_keeps_the_token_fails(self) -> None:
        for with_ in ("", "\n        with:\n          ref: main", "\n        with:\n          persist-credentials: true"):
            with self.subTest(with_=with_):
                self.workflow(f"on: push\npermissions: {{}}\njobs:\n  a:\n    runs-on: x\n    steps:\n"
                              f"      - uses: actions/checkout@{SHA}{with_}\n")
                self.assertOnly("WF-PERSIST")

    def test_sec_d_12_an_excused_job_passes_and_an_unused_excuse_fails(self) -> None:
        self.workflow(f"on: push\npermissions: {{}}\njobs:\n  push:\n    runs-on: x\n    steps:\n"
                      f"      - uses: actions/checkout@{SHA}\n")
        self.write(str(wl.EXCEPTIONS), json.dumps({"exceptions": [
            {"rule": "WF-PERSIST", "workflow": "x.yml", "job": "push", "reason": "pushes"}]}))
        self.assertEqual(self.findings(), [])
        self.workflow(f"on: push\npermissions: {{}}\njobs:\n  push:\n    runs-on: x\n    steps:\n"
                      f"      - uses: actions/checkout@{SHA}\n        with:\n          persist-credentials: false\n")
        self.assertIn("needs no excuse", self.assertOnly("WF-PERSIST")[0].message)


class TestExpressions(LintCase):
    def run_line(self, line: str) -> list[wl.Finding]:
        self.workflow("on: workflow_dispatch\npermissions: {}\njobs:\n  a:\n    runs-on: x\n    steps:\n"
                      f"      - run: |\n          {line}\n")
        return self.findings()

    def test_sec_d_12_an_attacker_writable_expression_in_a_script_fails(self) -> None:
        for expr in ("inputs.version", "github.event.inputs.stacks", "github.head_ref",
                     "github.event.pull_request.title", "github.event.pull_request.body",
                     "github.event.pull_request.head.ref", "github.event.issue.title", "github.event.comment.body",
                     "github.event.release.body", "github.event.release.tag_name", "github.event.head_commit.message",
                     "github.event.commits[0].message", "github.event.review.body",
                     "inputs.python-coverage-threshold || 89.8", "format('{0}', inputs.x)",
                     "toJSON(github.event.pull_request)", "github.event.pull_request.labels.*.name"):
            with self.subTest(expr=expr):
                found = self.run_line(f'echo "${{{{ {expr} }}}}"')
                self.assertEqual({f.rule for f in found}, {"WF-EXPR"}, "\n".join(map(str, found)))

    def test_sec_d_12_the_expression_is_caught_however_it_is_spaced_or_placed(self) -> None:
        for line in ('v="${{inputs.version}}"', 'v=${{   inputs.version   }}', "if [ x = '${{ inputs.v }}' ]; then :; fi",
                     'X=$(echo ${{ github.event.inputs.x }} | tr a b)'):
            with self.subTest(line=line):
                self.assertEqual({f.rule for f in self.run_line(line)}, {"WF-EXPR"})

    def test_sec_d_12_numbers_shas_and_env_are_not_text(self) -> None:
        for expr in ("github.event.pull_request.number", "github.event.pull_request.head.sha", "github.sha",
                     "github.run_id", "matrix.variant", "env.IMAGE", "steps.v.outputs.version",
                     "needs.resolve.outputs.candidate", "secrets.X != ''", "github.event_name"):
            with self.subTest(expr=expr):
                self.assertEqual(self.run_line(f'echo "${{{{ {expr} }}}}"'), [])

    def test_sec_d_12_a_github_script_body_is_a_script_too(self) -> None:
        self.workflow("on: workflow_dispatch\npermissions: {}\njobs:\n  a:\n    runs-on: x\n    steps:\n"
                      f"      - uses: actions/github-script@{SHA}\n        with:\n"
                      "          script: core.info('${{ github.event.issue.body }}')\n")
        self.assertOnly("WF-EXPR")

    def test_sec_d_12_an_input_in_env_or_with_passes(self) -> None:
        self.workflow("on: workflow_dispatch\npermissions: {}\njobs:\n  a:\n    runs-on: x\n    steps:\n"
                      "      - env:\n          V: ${{ inputs.version }}\n        run: echo \"$V\"\n"
                      f"      - uses: actions/checkout@{SHA}\n        with:\n          ref: ${{{{ inputs.ref }}}}\n"
                      "          persist-credentials: false\n")
        self.assertEqual(self.findings(), [])


class TestAgent(LintCase):
    def agent(self, tools: str, extra_env: str = "", perms: str = "contents: read") -> None:
        self.write(".github/workflows/x.yml",
                   "on: workflow_dispatch\npermissions: {}\njobs:\n  gen:\n    runs-on: x\n"
                   f"    permissions:\n      {perms}\n    steps:\n"
                   f"      - uses: anthropics/claude-code-action@{SHA}\n{extra_env}"
                   f"        with:\n          claude_args: '--model m --allowedTools \"{tools}\"'\n")

    def test_sec_d_12_an_agent_with_a_shell_or_web_tool_fails(self) -> None:
        for tools in ("Read,Bash(python3:*)", "Read,Bash", "Read,Bash(ls:*)", "Read,WebFetch", "Read,WebSearch",
                      "Read,mcp__github__create_issue", "Read,Task", "*", "Read,NotebookEdit"):
            with self.subTest(tools=tools):
                self.agent(tools)
                self.assertOnly("WF-AGENT")

    def test_sec_d_12_an_agent_with_a_token_in_its_environment_fails(self) -> None:
        for var in ("GH_TOKEN", "GITHUB_TOKEN", "DOCS_REPO_TOKEN", "MY_PAT"):
            with self.subTest(var=var):
                self.agent("Read,Write", extra_env=f"        env:\n          {var}: x\n")
                self.assertOnly("WF-AGENT")

    def test_sec_d_12_an_agent_in_a_job_that_can_write_fails(self) -> None:
        self.agent("Read,Write", perms="contents: write")
        self.assertIn("write permissions", self.assertOnly("WF-AGENT")[0].message)

    def test_sec_d_12_an_agent_with_no_tool_list_fails(self) -> None:
        self.workflow(f"on: push\npermissions: {{}}\njobs:\n  a:\n    runs-on: x\n    steps:\n"
                      f"      - uses: anthropics/claude-code-action@{SHA}\n        with:\n          prompt: hi\n")
        self.assertIn("name the agent's tools", self.assertOnly("WF-AGENT")[0].message)

    def test_sec_d_12_an_agent_with_file_tools_only_passes(self) -> None:
        self.agent("Read,Write,Edit,Glob,Grep,Skill")
        self.assertEqual(self.findings(), [])


class TestTestPaths(LintCase):
    """WF-TESTPATH asks only whether a named test file is still in the tree under the repo root or a directory the
    step could be in (literal working-directory or cd target); it reads no shell."""

    def run_step(self, script: str, wd: str = "", env: str = "") -> None:
        self.workflow(GOOD + "      - run: |\n" + textwrap.indent(textwrap.dedent(script), " " * 10)
                      + (f"        working-directory: {wd}\n" if wd else "") + env)

    def matrix_job(self, script: str, tests: str, wd: str = "") -> None:
        wd_line = f"        working-directory: {wd}\n" if wd else ""
        self.workflow(textwrap.dedent("""\
            name: CI
            on: [pull_request]
            permissions:
              contents: read
            jobs:
              t:
                runs-on: ubuntu-latest
                strategy:
                  matrix:
                    include:
                      - name: a
                        tests: "%s"
                steps:
                  - env:
                      TESTS: ${{ matrix.tests }}
                    run: |
""" % tests) + textwrap.indent(textwrap.dedent(script), " " * 10) + wd_line)

    def test_sec_d_12_a_workflow_naming_a_missing_test_file_fails(self) -> None:
        self.write("backend/python/tests/unit/test_a.py", "")
        self.run_step("cd backend/python\npytest tests/unit/test_a.py tests/unit/test_gone.py\n")
        found = self.assertOnly("WF-TESTPATH")
        self.assertEqual(len(found), 1)
        self.assertIn("test_gone.py", str(found[0]))

    def test_sec_d_12_test_files_that_exist_pass(self) -> None:
        self.write("backend/python/tests/unit/test_a.py", "")
        self.run_step("cd backend/python\npytest tests/unit/test_a.py\n")
        self.assertEqual(self.findings(), [])

    def test_sec_d_12_cd_chains_and_working_directory_compose(self) -> None:
        self.write("backend/python/tests/unit/test_a.py", "")
        self.run_step("cd python\npytest tests/unit/test_a.py\n", wd="backend")
        self.assertEqual(self.findings(), [])
        self.run_step("cd backend && cd python && pytest tests/unit/test_a.py\n")
        self.assertEqual(self.findings(), [])

    def test_sec_d_12_job_and_workflow_default_working_directories_count(self) -> None:
        self.write("backend/python/tests/unit/test_a.py", "")
        self.workflow(GOOD.replace("jobs:", "defaults:\n  run:\n    working-directory: backend/python\njobs:")
                      + "      - run: pytest tests/unit/test_a.py tests/unit/test_gone.py\n")
        self.assertIn("test_gone.py", str(self.assertOnly("WF-TESTPATH")[0]))

    def test_sec_d_12_a_leading_dot_directory_is_kept(self) -> None:
        self.write(".ci/tests/test_a.py", "")
        self.run_step("cd .ci\npytest tests/test_a.py\n")
        self.assertEqual(self.findings(), [])

    def test_sec_d_12_a_directory_it_cannot_resolve_does_not_hide_the_root(self) -> None:
        self.write("tests/unit/test_a.py", "")
        self.run_step("cd \"$GITHUB_WORKSPACE/x\"\npytest tests/unit/test_a.py\n", wd="${{ github.workspace }}/y")
        self.assertEqual(self.findings(), [])

    def test_sec_d_12_matrix_paths_reached_through_env_are_checked(self) -> None:
        self.write("backend/python/tests/unit/test_a.py", "")
        self.matrix_job("cd backend/python\npytest $TESTS\n", "tests/unit/test_a.py tests/unit/test_gone.py")
        found = self.assertOnly("WF-TESTPATH")
        self.assertEqual(len(found), 1)
        self.assertIn("test_gone.py", str(found[0]))
        self.write("backend/python/tests/unit/test_gone.py", "")
        self.assertEqual(self.findings(), [])

    def test_sec_d_12_matrix_paths_are_checked_from_the_working_directory(self) -> None:
        self.matrix_job("pytest $TESTS\n", "tests/unit/test_gone.py", wd="backend/python")
        self.assertOnly("WF-TESTPATH")

    def test_sec_d_12_a_matrix_list_and_a_literal_env_value_are_checked(self) -> None:
        self.write("tests/unit/test_a.py", "")
        self.workflow(textwrap.dedent("""\
            name: CI
            on: [pull_request]
            permissions:
              contents: read
            env:
              ONE: tests/unit/test_gone.py
            jobs:
              t:
                runs-on: ubuntu-latest
                strategy:
                  matrix:
                    include:
                      - tests: [tests/unit/test_a.py, tests/unit/test_also_gone.py]
                steps:
                  - run: pytest $ONE ${{ matrix.tests }}
            """))
        found = self.assertOnly("WF-TESTPATH")
        self.assertEqual(sorted(str(f).split("tests/unit/")[1].split(" ")[0] for f in found),
                         ["test_also_gone.py", "test_gone.py"])
        self.assertTrue(all(":step 1" in str(f) for f in found), "steps are numbered from 1")

    def test_sec_d_12_a_suite_directory_ending_in_tests_is_covered(self) -> None:
        # The shape of integration-suite-guards.yml: a folded GUARDS list under `integration-tests/`.
        self.workflow(GOOD + "      - env:\n          GUARDS: >-\n            integration-tests/unit/test_a.py\n"
                      "            integration-tests/unit/test_gone.py\n        run: pytest $GUARDS\n")
        self.write("integration-tests/unit/test_a.py", "")
        found = self.assertOnly("WF-TESTPATH")
        self.assertEqual(len(found), 1)
        self.assertIn("integration-tests/unit/test_gone.py", str(found[0]))

    def test_sec_d_12_a_cd_out_of_the_checkout_does_not_count(self) -> None:
        # `cd ../..` from backend/python lands outside this repository root; a file there is not the repository's.
        outer = self.root
        self.write("backend/python/tests/unit/test_a.py", "")
        repo = outer / "repo"
        (repo / ".github/workflows").mkdir(parents=True)
        (repo / ".github/CODEOWNERS").write_text(OWNERS, encoding="utf-8")
        (repo / ".github/workflows/x.yml").write_text(
            GOOD + "      - run: |\n          cd ../backend/python\n          pytest tests/unit/test_a.py\n", encoding="utf-8")
        found = wl.run_checks(repo)
        self.assertEqual({f.rule for f in found}, {"WF-TESTPATH"}, "\n".join(map(str, found)))
        # The same holds for a named path that climbs out of the checkout itself.
        (repo / ".github/workflows/x.yml").write_text(
            GOOD + "      - run: pytest ../backend/python/tests/unit/test_a.py tests/../../backend/python/tests/unit/test_a.py\n",
            encoding="utf-8")
        found = wl.run_checks(repo)
        self.assertEqual({f.rule for f in found}, {"WF-TESTPATH"}, "\n".join(map(str, found)))

    def test_sec_d_12_a_shell_default_expansion_is_not_read_as_a_dash_path(self) -> None:
        self.write("tests/unit/test_a.py", "")
        self.run_step('pytest "${T:-tests/unit/test_a.py}"\n')
        self.assertEqual(self.findings(), [])

    def test_sec_d_12_an_absolute_working_directory_is_ignored(self) -> None:
        self.write("abs/tests/test_a.py", "")
        self.run_step("pytest tests/test_a.py\n", wd=str(self.root / "abs"))  # an absolute path that exists
        self.assertOnly("WF-TESTPATH")

    def test_sec_d_12_job_level_env_and_working_directory_count(self) -> None:
        self.write("backend/python/tests/unit/test_a.py", "")
        self.workflow(GOOD.replace("    runs-on: ubuntu-latest", "    runs-on: ubuntu-latest\n    env:\n      T: tests/unit/test_a.py"
                                   "\n      U: tests/unit/test_gone.py\n    defaults:\n      run:\n"
                                   "        working-directory: backend/python")
                      + "      - run: pytest $T $U\n")
        found = self.assertOnly("WF-TESTPATH")
        self.assertEqual(len(found), 1)
        self.assertIn("test_gone.py", str(found[0]))

    def test_sec_d_12_a_path_named_twice_in_a_step_is_reported_once(self) -> None:
        self.run_step("pytest tests/unit/test_gone.py\npytest tests/unit/test_gone.py\n")
        self.assertEqual(len(self.assertOnly("WF-TESTPATH")), 1)


class TestTriggersAndOwners(LintCase):
    def test_sec_d_12_a_trigger_that_runs_secrets_on_outsider_input_fails(self) -> None:
        for trigger in wl.UNSAFE_TRIGGERS:
            with self.subTest(trigger=trigger):
                self.workflow(f"on: [{trigger}]\npermissions: {{}}\njobs: {{}}\n")
                self.assertOnly("WF-TRIGGER")

    PRT = "name: Sign-off\non: [pull_request_target]\npermissions: {}\njobs: {}\n"
    EXCUSE = '{"exceptions": [{"rule": "WF-TRIGGER", "workflow": "prt.yml", "job": "*", "reason": "reads commit metadata only"}]}'
    PRT_SHA256 = hashlib.sha256(PRT.encode("utf-8")).hexdigest()

    def pins(self, digest: str) -> None:
        self.write(".github/workflow-trust-pins.json", json.dumps({"privileged": {"prt.yml": digest}}))

    def test_sec_d_12_pull_request_target_is_excused_per_workflow_while_pinned(self) -> None:
        self.workflow(self.PRT, "prt.yml")
        self.assertOnly("WF-TRIGGER")
        self.write("contracts/supply-chain/workflow-exceptions.json", self.EXCUSE)
        self.assertIn("not signed off", self.assertOnly("WF-TRIGGER")[0].message)
        self.pins(self.PRT_SHA256)
        self.assertEqual(self.findings(), [])

    def test_sec_d_12_a_pin_whose_digest_is_not_the_files_does_not_excuse(self) -> None:
        self.workflow(self.PRT, "prt.yml")
        self.write("contracts/supply-chain/workflow-exceptions.json", self.EXCUSE)
        for digest in ("0" * 64, hashlib.sha256(b"an earlier version").hexdigest(), "not-a-digest"):
            with self.subTest(digest=digest):
                self.pins(digest)
                self.assertIn("not signed off", self.assertOnly("WF-TRIGGER")[0].message)
        self.pins(self.PRT_SHA256.upper())
        self.assertEqual(self.findings(), [])

    def test_sec_d_12_a_trigger_exception_without_a_reason_does_not_excuse(self) -> None:
        self.workflow(self.PRT, "prt.yml")
        self.pins(self.PRT_SHA256)
        for reason in ("", "   ", None):
            with self.subTest(reason=reason):
                self.write("contracts/supply-chain/workflow-exceptions.json", json.dumps({"exceptions": [
                    {"rule": "WF-TRIGGER", "workflow": "prt.yml", "job": "*", "reason": reason}]}))
                self.assertIn("no reason", self.assertOnly("WF-TRIGGER")[0].message)

    def test_sec_d_12_a_copys_own_exceptions_file_is_read(self) -> None:
        self.workflow(self.PRT, "prt.yml")
        self.write("contracts/supply-chain/extra/workflow-exceptions.json", self.EXCUSE)
        self.pins(self.PRT_SHA256)
        self.assertEqual(self.findings(), [])

    def test_sec_d_12_a_trigger_exception_that_excuses_nothing_fails(self) -> None:
        self.write("contracts/supply-chain/workflow-exceptions.json", self.EXCUSE)
        self.pins(self.PRT_SHA256)
        self.workflow("on: [pull_request]\npermissions: {}\njobs: {}\n", "prt.yml")
        self.assertIn("needs no excuse", self.assertOnly("WF-TRIGGER")[0].message)

    def test_sec_d_12_a_comment_trigger_cannot_be_excused(self) -> None:
        comment = "on: [issue_comment]\npermissions: {}\njobs: {}\n"
        self.workflow(comment, "prt.yml")
        self.write("contracts/supply-chain/workflow-exceptions.json", self.EXCUSE)
        self.pins(hashlib.sha256(comment.encode("utf-8")).hexdigest())  # reason and pin both hold: the trigger alone is refused
        self.assertIn("runs with secrets", self.assertOnly("WF-TRIGGER")[0].message)

    def test_sec_d_12_workflow_run_may_follow_only_a_workflow_a_pr_cannot_start(self) -> None:
        self.workflow("name: Release\non:\n  push:\n    tags: ['v*']\npermissions: {}\njobs: {}\n", "rel.yml")
        self.workflow("on:\n  workflow_run:\n    workflows: [Release, CI]\n    types: [completed]\npermissions: {}\n"
                      "jobs: {}\n")
        self.assertIn("'CI'", self.assertOnly("WF-TRIGGER")[0].message)
        self.workflow("on:\n  workflow_run:\n    workflows: [Release]\npermissions: {}\njobs: {}\n")
        self.assertEqual(self.findings(), [])

    def test_sec_d_12_codeowners_must_cover_what_ci_and_installs_trust(self) -> None:
        (self.root / ".github/CODEOWNERS").unlink()
        self.assertIn("missing", self.assertOnly("WF-OWNERS")[0].message)
        self.write(".github/CODEOWNERS", OWNERS.replace("/contracts/supply-chain/ @org/maintainers\n", "")
                   + "# /contracts/supply-chain/ @org/maintainers\n/deployment/\n")
        found = self.assertOnly("WF-OWNERS")
        self.assertEqual(sorted(f.message for f in found),
                         ["/contracts/supply-chain/ has no owner", "/deployment/ has no owner"])

    def test_sec_d_12_the_security_gate_rules_pins_and_exceptions_need_an_owner(self) -> None:
        # scripts/security/ decides the security-gate check (rules, tool pins, accepted chart findings).
        self.assertIn("/scripts/security/", wl.OWNED_PATHS)


class TestThisRepository(unittest.TestCase):
    def test_sec_d_12_this_repository_passes_every_rule(self) -> None:
        found = wl.run_checks(REAL_REPO)
        self.assertEqual(found, [], "\n".join(map(str, found)))


if __name__ == "__main__":
    unittest.main()
