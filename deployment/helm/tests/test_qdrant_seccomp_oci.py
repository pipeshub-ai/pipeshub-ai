"""Run: python3 -m unittest discover -s deployment/helm/tests -p 'test_*.py'

The chart's Localhost seccomp profiles for Qdrant are Compose's profile resolved into the OCI format containerd reads
(seccomp_oci.py): regenerated, they are unchanged, and no Docker-only field is left for a runtime to drop.
"""

import json
import unittest

from seccomp_oci import ARCHES, SOURCE, kernel, kernel_floor, render, resolve, target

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


    def test_no_rule_gated_above_the_kernel_floor_becomes_an_unconditional_allow(self) -> None:
        """The OCI format has no kernel condition: a rule Docker applies only on a newer kernel than every supported
        node runs would otherwise be allowed on nodes where Docker refuses it."""
        docker = json.loads(SOURCE.read_text())
        floor = kernel_floor(docker)
        above = {name for rule in docker["syscalls"]
                 if kernel((rule.get("includes") or {}).get("minKernel", "0")) > floor for name in rule["names"]}
        within = {name for rule in docker["syscalls"]
                  if "minKernel" in (rule.get("includes") or {}) and kernel(rule["includes"]["minKernel"]) <= floor
                  for name in rule["names"]}
        self.assertEqual(floor, (5, 1))  # io_uring arrived in Linux 5.1
        self.assertLessEqual({"ptrace", "process_vm_readv", "process_vm_writev"} | IO_URING, within)
        for arch in ARCHES:
            with self.subTest(arch=arch):
                self.assertFalse(above & _names(json.loads(target(arch).read_text())))

    def test_a_rule_gated_above_the_floor_is_dropped_and_one_at_it_is_kept(self) -> None:
        profile = {"defaultAction": "SCMP_ACT_ERRNO", "archMap": [{"architecture": "SCMP_ARCH_X86_64"}], "syscalls": [
            {"names": ["io_uring_setup"], "action": "SCMP_ACT_ALLOW", "includes": {"minKernel": "5.1"}},
            {"names": ["ptrace"], "action": "SCMP_ACT_ALLOW", "includes": {"minKernel": "4.8"}},
            {"names": ["newcall"], "action": "SCMP_ACT_ALLOW", "includes": {"minKernel": "6.9"}},
        ]}
        self.assertEqual(_names(resolve(profile, "amd64")), {"io_uring_setup", "ptrace"})


class ChartDocsTest(unittest.TestCase):
    def test_the_chart_states_the_kernel_the_io_uring_profile_is_for(self) -> None:
        readme = (target("amd64").parents[1] / "README.md").read_text(encoding="utf-8")
        section = readme[readme.index("### Qdrant and io_uring"):]
        self.assertIn("Linux 5.1 or later", section[:section.index("\n## ")])

    def test_the_chart_warns_that_it_does_not_enforce_the_kernel_floor(self) -> None:
        """The profiles allow ptrace and process_vm_* unconditionally, which Docker gates on the kernel: an operator must
        be told, next to the setting and in the README, that the chart leaves pinning Qdrant to 5.1+ nodes to them."""
        chart = target("amd64").parents[1]
        readme = (chart / "README.md").read_text(encoding="utf-8")
        section = readme[readme.index("### Qdrant and io_uring"):]
        section = section[:section.index("\n## ")]
        warning = section[section.index("> [!WARNING]"):section.index("\n1. ")]
        for phrase in ("Linux 5.1 or later", "ptrace", "process_vm_readv", "does not check the node's kernel",
                       "qdrant.nodeSelector", "runtime's default profile"):
            with self.subTest(doc="README", phrase=phrase):
                self.assertIn(phrase, warning)
        values = (chart / "values.yaml").read_text(encoding="utf-8")
        comment = values[:values.index("  ioUring:\n    localhostProfile:")].rsplit("readinessProbe:", 1)[1]
        for phrase in ("WARNING", "Linux 5.1 or later", "ptrace", "does not check the node's kernel", "qdrant.nodeSelector"):
            with self.subTest(doc="values.yaml", phrase=phrase):
                self.assertIn(phrase, comment)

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
