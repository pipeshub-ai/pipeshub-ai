"""Run: python3 -m unittest discover -s deployment/helm/tests -p 'test_connector_cache.py'

The GitHub connector's git mode keeps a cache of fetched repositories (private source code) and scratch indexes. Both
shipped configurations declare where it lives (a directory of the persistent data volume), the kill switch and the optional
size cap, so a pod or container never falls back to a writable layer by omission.
"""

import re
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
COMPOSE = (ROOT / "docker-compose" / "docker-compose.yml").read_text(encoding="utf-8")
HELPERS = (ROOT / "helm" / "pipeshub-ai" / "templates" / "_helpers.tpl").read_text(encoding="utf-8")
VALUES = yaml.safe_load((ROOT / "helm" / "pipeshub-ai" / "values.yaml").read_text(encoding="utf-8"))
SETTINGS = {
    "GITHUB_FULL_SYNC_CONTENT_SOURCE": "githubFullSyncContentSource",
    "PIPESHUB_CONNECTOR_CACHE_DIR": "connectorCacheDir",
    "PIPESHUB_CONNECTOR_SCRATCH_DIR": "connectorScratchDir",
    "PIPESHUB_CONNECTOR_CACHE_MAX_BYTES": "connectorCacheMaxBytes",
}


class ConnectorCacheDeclared(unittest.TestCase):
    def test_compose_declares_each_setting_with_its_default(self) -> None:
        for env in SETTINGS:
            self.assertRegex(COMPOSE, rf"- {env}=\$\{{{env}:-", env)
        self.assertIn("GITHUB_FULL_SYNC_CONTENT_SOURCE=${GITHUB_FULL_SYNC_CONTENT_SOURCE:-auto}", COMPOSE)
        for env in ("PIPESHUB_CONNECTOR_CACHE_DIR", "PIPESHUB_CONNECTOR_SCRATCH_DIR"):
            self.assertRegex(COMPOSE, rf"{env}=\$\{{{env}:-/data/pipeshub/", f"{env} is not a directory of the data volume")

    def test_the_chart_renders_each_setting_from_a_value_that_exists(self) -> None:
        for env, key in SETTINGS.items():
            self.assertIn(key, VALUES["config"], key)
            self.assertRegex(HELPERS, rf"- name: {env}\n\s+value: \{{\{{ \.Values\.config\.{key} \| quote \}}\}}", env)

    def test_the_chart_defaults_put_the_cache_on_the_data_volume(self) -> None:
        config = VALUES["config"]
        self.assertEqual(config["githubFullSyncContentSource"], "auto")
        for key in ("connectorCacheDir", "connectorScratchDir"):
            self.assertTrue(config[key].startswith("/data/pipeshub/"), key)
        self.assertTrue(VALUES["persistence"]["enabled"], "the data volume the cache is on is persistent by default")
        self.assertIsNotNone(re.search(r"mountPath: /data/pipeshub", (ROOT / "helm" / "pipeshub-ai" / "templates" / "deployment.yaml").read_text()))


if __name__ == "__main__":
    unittest.main()
