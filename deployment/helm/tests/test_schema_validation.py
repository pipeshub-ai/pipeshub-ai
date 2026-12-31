"""Run: python3 -m unittest discover -s deployment/helm/tests -p 'test_schema_validation.py'  (needs only bash)

validate_schemas.sh runs kubeconform, which fetches the API schemas while the check runs. A download that fails is tried
again; anything kubeconform says about a manifest is not, and a schema that never arrives still fails the check.
"""

import os
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent / "validate_schemas.sh"

# Answers the N-th call with the N-th file of $ANSWERS (the last one repeats); its first line is the exit status.
KUBECONFORM = """#!/bin/sh
echo "$*" >>"$ANSWERS/calls"
n=$(grep -c . "$ANSWERS/calls")
while [ ! -f "$ANSWERS/$n" ]; do n=$((n - 1)); done
sed 1d "$ANSWERS/$n"
exit "$(sed -n 1p "$ANSWERS/$n")"
"""

VALID = "0\nSummary: 2 resources found in 1 file - Valid: 2, Invalid: 0, Errors: 0, Skipped: 0"
# As kubeconform 0.6.7 words them.
UNREACHABLE = (
    "1\n/o/a.yaml - Secret s failed validation: failed downloading schema at https://h/secret-v1.json: "
    'Get "https://h/secret-v1.json": GET https://h/secret-v1.json giving up after 3 attempt(s)\n'
    "Summary: 2 resources found in 1 file - Valid: 1, Invalid: 0, Errors: 1, Skipped: 0"
)
REFUSED_BY_HOST = (
    "1\n/o/a.yaml - Secret s failed validation: error while downloading schema at https://h/secret-v1.json - "
    "received HTTP status 429\nSummary: 1 resource found in 1 file - Valid: 0, Invalid: 0, Errors: 1, Skipped: 0"
)
# kubeconform's words for a response body that broke off, not for a schema it could not parse
CUT_SHORT = (
    "1\n/o/a.yaml - Secret s failed validation: failed parsing schema from https://h/secret-v1.json: unexpected EOF\n"
    "Summary: 1 resource found in 1 file - Valid: 0, Invalid: 0, Errors: 1, Skipped: 0"
)
INVALID = (
    "1\n/o/a.yaml - Service s is invalid: problem validating schema\n"
    "Summary: 2 resources found in 1 file - Valid: 1, Invalid: 1, Errors: 0, Skipped: 0"
)
NO_SCHEMA = (
    "1\n/o/a.yaml - Widget w failed validation: could not find schema for Widget\n"
    "Summary: 1 resource found in 1 file - Valid: 0, Invalid: 0, Errors: 1, Skipped: 0"
)


class SchemaValidation(unittest.TestCase):
    def run_it(self, *answers: str, files: int = 1) -> tuple[int, str, list[str]]:
        with tempfile.TemporaryDirectory() as scratch:
            folder = Path(scratch)
            (folder / "kubeconform").write_text(KUBECONFORM, encoding="utf-8")
            (folder / "kubeconform").chmod(0o755)
            for number, answer in enumerate(answers, 1):
                (folder / str(number)).write_text(answer + "\n", encoding="utf-8")
            # as check_chart.sh uses it: sourced under its options, a failure noted and the rest still checked
            body = f'set -euo pipefail; . "{SCRIPT}"; failed=0\n'
            body += f'for i in $(seq {files}); do validate_schemas "{scratch}/cache" 1.24.0 m.yaml || failed=1; done\n'
            body += "exit $failed"
            env = {**os.environ, "PATH": f"{scratch}:{os.environ['PATH']}", "ANSWERS": scratch, "SCHEMA_RETRY_DELAY": "0"}
            done = subprocess.run(["bash", "-c", body], env=env, capture_output=True, text=True, timeout=60)
            calls = (folder / "calls").read_text(encoding="utf-8").splitlines()
            return done.returncode, done.stdout + done.stderr, calls

    def test_a_valid_manifest_is_checked_once_with_the_shared_cache(self) -> None:
        status, _, calls = self.run_it(VALID, files=2)
        self.assertEqual((status, len(calls)), (0, 2))
        self.assertTrue(all("-cache " in call and "-strict" in call for call in calls), calls)
        self.assertEqual(len({call.split("-cache ")[1].split()[0] for call in calls}), 1)

    def test_a_download_that_fails_is_tried_again(self) -> None:
        for failure in (UNREACHABLE, REFUSED_BY_HOST, CUT_SHORT):
            status, _, calls = self.run_it(failure, VALID)
            self.assertEqual((status, len(calls)), (0, 2))

    def test_an_invalid_manifest_fails_at_once(self) -> None:
        status, _, calls = self.run_it(INVALID, VALID)
        self.assertEqual((status, len(calls)), (1, 1))

    def test_an_invalid_manifest_among_download_errors_fails_at_once(self) -> None:
        both = UNREACHABLE.rsplit("\n", 1)[0] + "\n" + INVALID.split("\n", 1)[1]
        status, _, calls = self.run_it(both, VALID)
        self.assertEqual((status, len(calls)), (1, 1))

    def test_a_schema_that_does_not_exist_fails_at_once(self) -> None:
        status, _, calls = self.run_it(NO_SCHEMA, VALID)
        self.assertEqual((status, len(calls)), (1, 1))

    def test_kubeconform_stopping_without_a_summary_is_not_retried(self) -> None:
        status, _, calls = self.run_it("2\nflag provided but not defined", VALID)
        self.assertEqual((status, len(calls)), (1, 1))

    def test_a_schema_that_stays_missing_fails_and_says_it_was_a_download(self) -> None:
        status, output, calls = self.run_it(UNREACHABLE)
        self.assertEqual((status, len(calls)), (1, 4))
        self.assertIn("could not be downloaded", output)

    def test_an_unreachable_host_is_not_waited_for_again_on_every_file(self) -> None:
        status, _, calls = self.run_it(UNREACHABLE, files=3)
        self.assertEqual((status, len(calls)), (1, 6))


if __name__ == "__main__":
    unittest.main()
