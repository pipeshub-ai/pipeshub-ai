"""Run: python3 -m unittest discover -s deployment/helm/tests -p 'test_*.py'

The chart's Localhost seccomp profiles for Qdrant are Compose's profile resolved into the OCI format containerd reads
(seccomp_oci.py): regenerated, they are unchanged, and no Docker-only field is left for a runtime to drop.
"""

import json
import unittest

from seccomp_oci import ARCHES, SOURCE, resolve, target, render

IO_URING = {"io_uring_setup", "io_uring_enter", "io_uring_register"}


def _names(profile: dict) -> set[str]:
    return {name for rule in profile["syscalls"] for name in rule["names"]}


class OciProfileTest(unittest.TestCase):
    def test_each_profile_is_the_compose_profile_resolved_for_its_architecture(self) -> None:
        for arch in ARCHES:
            with self.subTest(arch=arch):
                self.assertEqual(target(arch).read_text(), render(arch),
                                 "regenerate with: python3 deployment/helm/tests/seccomp_oci.py")

    def test_no_docker_only_field_is_left(self) -> None:
        for arch in ARCHES:
            profile = json.loads(target(arch).read_text())
            with self.subTest(arch=arch):
                self.assertNotIn("archMap", profile)
                for rule in profile["syscalls"]:
                    self.assertFalse({"includes", "excludes", "comment"} & set(rule), rule["names"])

    def test_io_uring_is_allowed_and_what_capabilities_gate_is_not(self) -> None:
        for arch in ARCHES:
            names = _names(json.loads(target(arch).read_text()))
            with self.subTest(arch=arch):
                self.assertLessEqual(IO_URING, names)
                # CAP_SYS_ADMIN, CAP_BPF and CAP_SYS_MODULE are not in the runtime's default set.
                self.assertFalse({"mount", "bpf", "init_module"} & names)

    def test_an_architecture_gated_call_stays_on_its_architecture(self) -> None:
        docker = json.loads(SOURCE.read_text())
        self.assertIn("arch_prctl", _names(resolve(docker, "amd64")))
        self.assertNotIn("arch_prctl", _names(resolve(docker, "arm64")))

    def test_a_capability_excluded_rule_applies_without_the_capability(self) -> None:
        rule = {"names": ["clone"], "action": "SCMP_ACT_ALLOW", "excludes": {"caps": ["CAP_SYS_ADMIN"]}}
        profile = {"defaultAction": "SCMP_ACT_ERRNO", "archMap": [{"architecture": "SCMP_ARCH_X86_64"}],
                   "syscalls": [rule]}
        self.assertEqual(resolve(profile, "amd64")["syscalls"], [{"names": ["clone"], "action": "SCMP_ACT_ALLOW"}])
        self.assertEqual(resolve(profile, "amd64", frozenset({"CAP_SYS_ADMIN"}))["syscalls"], [])


class ChartDocsTest(unittest.TestCase):
    def test_the_chart_tells_operators_to_copy_its_oci_profiles_not_composes(self) -> None:
        chart = target("amd64").parents[1]
        for doc in (chart / "values.yaml", chart / "README.md"):
            text = doc.read_text(encoding="utf-8")
            with self.subTest(doc=doc.name):
                self.assertIn("seccomp/qdrant-io-uring-amd64.json", text)
                self.assertIn("seccomp/qdrant-io-uring-arm64.json", text)
        self.assertNotIn("deployment/docker-compose/seccomp/qdrant-io-uring.json", (chart / "values.yaml").read_text())


if __name__ == "__main__":
    unittest.main()
