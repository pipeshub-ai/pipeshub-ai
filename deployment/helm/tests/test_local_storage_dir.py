"""Run: python3 -m unittest discover -s deployment/helm/tests -p 'test_*.py'

Local storage, the default storage type, kept its files under $HOME, which on these pods is an emptyDir: every file went
with the pod, even with persistence on and one replica. With persistence on, the chart now points
PIPESHUB_LOCAL_STORAGE_DIR at a folder on the data volume; with it off nothing can keep the files, so the install notes
say so. Renders the chart with helm (skipped when helm is not on PATH).
"""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import unittest
from typing import Any

import yaml

from test_netpol import DIND, EKS, notes
from test_node_logging import APP, CHART, SECRETS

NAME = "PIPESHUB_LOCAL_STORAGE_DIR"
NOTE = "files kept with Local storage"


def app_pod(*args: str) -> dict[str, Any]:
    out = subprocess.run(
        ["helm", "template", "ci", str(CHART), *SECRETS, *args], check=True, capture_output=True, text=True
    ).stdout
    docs = [d for d in yaml.safe_load_all(out) if d]
    deployment = next(d for d in docs if d["kind"] == "Deployment" and d["metadata"]["name"] == APP)
    return deployment["spec"]["template"]["spec"]


def container(pod: dict[str, Any]) -> dict[str, Any]:
    return next(c for c in pod["containers"] if c["name"] == "pipeshub-ai")


def storage_dir(pod: dict[str, Any]) -> str | None:
    return next((e.get("value") for e in container(pod)["env"] if e["name"] == NAME), None)


def persistent_mounts(pod: dict[str, Any]) -> list[str]:
    """Mount paths of the container's volumes that are backed by a PersistentVolumeClaim."""
    claimed = {v["name"] for v in pod.get("volumes", []) if "persistentVolumeClaim" in v}
    return [m["mountPath"] for m in container(pod)["volumeMounts"] if m["name"] in claimed]


@unittest.skipUnless(shutil.which("helm"), "helm is not on PATH")
class LocalStorageDir(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        subprocess.run(["helm", "dependency", "build", str(CHART)], check=True, capture_output=True)

    def assert_on_the_volume(self, pod: dict[str, Any]) -> None:
        value = storage_dir(pod)
        self.assertIsNotNone(value, f"{NAME} is not set")
        mounts = persistent_mounts(pod)
        self.assertTrue(
            any(value == m or value.startswith(m.rstrip("/") + "/") for m in mounts),
            f"{NAME}={value} is on none of the persistent mounts {mounts}",
        )
        self.assertFalse(value.startswith("/home/user"), "HOME is an emptyDir")

    def test_persistence_on_puts_it_on_the_volume(self) -> None:
        pod = app_pod("--set", "persistence.enabled=true")
        self.assert_on_the_volume(pod)
        self.assertEqual(storage_dir(pod), "/data/pipeshub/local-storage")

    def test_persistence_off_leaves_it_unset(self) -> None:
        self.assertIsNone(storage_dir(app_pod("--set", "persistence.enabled=false")))

    def test_presets(self) -> None:
        self.assert_on_the_volume(app_pod("-f", str(CHART / "values-local.yaml")))
        self.assert_on_the_volume(app_pod("-f", str(CHART / "values-cloud.yaml"), "--set", "config.sandboxMode=e2b"))
        self.assertIsNone(storage_dir(app_pod(*EKS)))  # values-eks.yaml runs without persistence

    def test_extra_env_dir_is_the_only_one_rendered(self) -> None:
        # A duplicate env name keeps the last value; the chart's came after extraEnv and discarded the operator's.
        pod = app_pod("--set", "persistence.enabled=true", "--set", f"extraEnv[0].name={NAME}",
                      "--set", "extraEnv[0].value=/mnt/custom")
        names = [e["name"] for e in container(pod)["env"]]
        self.assertEqual(names.count(NAME), 1)
        self.assertEqual(storage_dir(pod), "/mnt/custom")

    def test_a_templated_extra_env_name_is_read_as_rendered(self) -> None:
        # extraEnv goes through tpl, so a templated name is the same variable as a plain one.
        with tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False) as values:
            yaml.safe_dump({"extraEnv": [
                {"name": '{{ printf "PIPESHUB_LOCAL_STORAGE_DIR" }}', "value": "/mnt/custom"},
                {"name": '{{ printf "PIPESHUB_LOCAL_STORAGE_SHARED" }}', "value": "false"},
            ]}, values)
        try:
            args = ["--set", "persistence.enabled=true", "--set", "persistence.accessModes={ReadWriteMany}", "-f", values.name]
            pod = app_pod(*args)
            names = [e["name"] for e in container(pod)["env"]]
            self.assertEqual(names.count(NAME), 1)
            self.assertEqual(storage_dir(pod), "/mnt/custom")
            self.assertEqual(names.count("PIPESHUB_LOCAL_STORAGE_SHARED"), 1)
            own = notes(*DIND, *args, "--set", "replicaCount=2", "--set", "autoscaling.enabled=false")
            self.assertNotIn("are now kept in /data/pipeshub/local-storage", own)
        finally:
            os.unlink(values.name)

    def test_extra_env_dir_off_the_volume_does_not_set_shared(self) -> None:
        # The data volume's access mode says nothing about the folder the operator chose.
        args = ["--set", "persistence.enabled=true", "--set", f"extraEnv[0].name={NAME}",
                "--set", "extraEnv[0].value=/mnt/custom"]
        pod = app_pod(*args)  # SECRETS carries ReadWriteMany
        self.assertNotIn("PIPESHUB_LOCAL_STORAGE_SHARED", [e["name"] for e in container(pod)["env"]])

    def test_without_extra_env_the_shared_flag_follows_the_volume(self) -> None:
        pod = app_pod("--set", "persistence.enabled=true")
        env = {e["name"]: e.get("value") for e in container(pod)["env"]}
        self.assertEqual(env["PIPESHUB_LOCAL_STORAGE_SHARED"], "true")
        self.assertEqual(env[NAME], "/data/pipeshub/local-storage")

    def test_the_notes_warn_only_without_persistence(self) -> None:
        self.assertIn(NOTE, notes(*DIND, "--set", "persistence.enabled=false"))
        self.assertIn(NOTE, notes(*EKS))
        self.assertNotIn(NOTE, notes(*DIND, "--set", "persistence.enabled=true"))


SHARED = "PIPESHUB_LOCAL_STORAGE_SHARED"


def shared_flag(pod: dict[str, Any]) -> str | None:
    return next((e.get("value") for e in container(pod)["env"] if e["name"] == SHARED), None)


@unittest.skipUnless(shutil.which("helm"), "helm is not on PATH")
class LocalStorageShared(unittest.TestCase):
    """The app refuses Local storage with several replicas unless the chart says they share one volume: only a
    ReadWriteMany data volume, which every app pod mounts, makes that true."""

    @classmethod
    def setUpClass(cls) -> None:
        subprocess.run(["helm", "dependency", "build", str(CHART)], check=True, capture_output=True)

    def test_read_write_many_volume_is_shared(self) -> None:
        for modes in ("{ReadWriteMany}", "{ReadWriteOnce,ReadWriteMany}"):
            pod = app_pod("--set", "persistence.enabled=true", "--set", f"persistence.accessModes={modes}")
            self.assertEqual(shared_flag(pod), "true", modes)
            # the files are on that volume, or sharing it would not share them
            self.assertEqual(storage_dir(pod), "/data/pipeshub/local-storage")

    def test_read_write_once_volume_is_not(self) -> None:
        pod = app_pod("--set", "persistence.enabled=true", "--set", "replicaCount=1", "--set", "autoscaling.enabled=false",
                      "--set", "persistence.accessModes={ReadWriteOnce}")
        self.assertIsNone(shared_flag(pod))

    def test_no_volume_is_not_even_with_read_write_many(self) -> None:
        pod = app_pod("--set", "persistence.enabled=false", "--set", "persistence.accessModes={ReadWriteMany}")
        self.assertIsNone(shared_flag(pod))

    def test_the_notes_say_moves_are_not_coordinated_across_pods(self) -> None:
        """Several replicas on one volume: the app warns (its text is pinned in replicas.shared-volume.test.ts), and so
        do the install notes. One replica or no volume: nothing to say."""
        shared = notes(*DIND, "--set", "persistence.enabled=true", "--set", "persistence.accessModes={ReadWriteMany}",
                       "--set", "replicaCount=2", "--set", "autoscaling.enabled=false")
        self.assertIn("not coordinated across replicas", shared)
        single = notes(*DIND, "--set", "persistence.enabled=true", "--set", "persistence.accessModes={ReadWriteMany}",
                       "--set", "replicaCount=1", "--set", "autoscaling.enabled=false")
        self.assertNotIn("not coordinated across replicas", single)
        self.assertNotIn("not coordinated across replicas", notes(*DIND, "--set", "persistence.enabled=false"))

    def test_the_notes_tell_an_upgrade_with_its_own_volume_to_keep_its_folder(self) -> None:
        # Each document records its file's full path: a copy in the new folder is not found under the old record.
        with_volume = notes(*DIND, "--set", "persistence.enabled=true")
        self.assertIn("/data/pipeshub/local-storage", with_volume)
        self.assertIn("PIPESHUB_LOCAL_STORAGE_DIR=/home/user/.local", with_volume)
        self.assertNotIn("copy its", with_volume)
        self.assertNotIn("/home/user/.local", notes(*DIND, "--set", "persistence.enabled=false"))

    def test_the_notes_name_no_chart_folder_when_extra_env_sets_one(self) -> None:
        own = notes(*DIND, "--set", "persistence.enabled=true", "--set", f"extraEnv[0].name={NAME}",
                    "--set", "extraEnv[0].value=/mnt/custom", "--set", "persistence.accessModes={ReadWriteMany}",
                    "--set", "replicaCount=2", "--set", "autoscaling.enabled=false")
        self.assertIn("the folder PIPESHUB_LOCAL_STORAGE_DIR names in", own)
        self.assertNotIn("are now kept in /data/pipeshub/local-storage", own)
        # the chart does not say the replicas share it: it set no shared flag
        self.assertNotIn("not coordinated across replicas", own)

    def test_presets(self) -> None:
        self.assertEqual(shared_flag(app_pod("-f", str(CHART / "values-cloud.yaml"), "--set", "config.sandboxMode=e2b")), "true")
        self.assertIsNone(shared_flag(app_pod(*EKS)))  # values-eks.yaml runs without persistence


if __name__ == "__main__":
    unittest.main()
