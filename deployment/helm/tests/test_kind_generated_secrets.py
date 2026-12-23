"""The kind setup script never hands Helm a credential that is shorter than it asked for.

Without OpenSSL the script reads /dev/urandom through `tr | head` with pipefail off, so a `tr` that fails part-way
looks like success. Helm would store the fragment, and every later run would reuse it.

Run: python3 -m unittest discover -s deployment/helm/tests -p 'test_*.py'
"""

import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent.parent / "local-setup-kind-cluster.sh"
BASH = shutil.which("bash") or "/bin/bash"
FUNCTION = re.search(r"^generate_hex\(\) \{\n.*?^\}\n", SCRIPT.read_text(), re.S | re.M).group(0)


def generate(length: int, **stubs: str) -> subprocess.CompletedProcess[str]:
    """Runs the script's own function under its own options, with only the stubs and `head` and `tr` on PATH."""
    with tempfile.TemporaryDirectory() as d:
        for name in ("head", "tr"):
            Path(d, name).symlink_to(shutil.which(name))
        for name, body in stubs.items():
            Path(d, name).unlink(missing_ok=True)
            Path(d, name).write_text(f"#!{BASH}\n{body}\n")
            Path(d, name).chmod(0o755)
        script = f'set -euo pipefail\n{FUNCTION}\nX="$(generate_hex {length})"\nprintf "helm gets %s" "$X"\n'
        return subprocess.run([BASH, "-c", script], env={"PATH": d}, capture_output=True, text=True, check=False)


class GeneratedSecrets(unittest.TestCase):
    def test_a_credential_has_the_length_asked_for(self) -> None:
        for stubs in ({}, {"openssl": 'n=$(( $3 * 2 )); while (( n-- )); do printf a; done; echo'}):
            for length in (24, 64):
                with self.subTest(length=length, openssl=bool(stubs)):
                    done = generate(length, **stubs)
                    self.assertEqual(done.returncode, 0, done.stderr)
                    self.assertRegex(done.stdout, rf"\Ahelm gets [0-9a-f]{{{length}}}\Z")

    def test_a_source_that_stops_part_way_stops_the_script(self) -> None:
        for stubs in ({"tr": "printf abc123; exit 1"}, {"tr": "exit 1"}, {"openssl": "echo abc123"},
                      {"openssl": "echo abc123; exit 1"}):
            with self.subTest(**stubs):
                done = generate(64, **stubs)
                self.assertNotEqual(done.returncode, 0)
                self.assertNotIn("helm gets", done.stdout)
                self.assertIn("could not generate a 64-character random credential", done.stderr)


if __name__ == "__main__":
    unittest.main()
