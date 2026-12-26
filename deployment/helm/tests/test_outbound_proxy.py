"""Run: python3 -m unittest discover -s deployment/helm/tests -p 'test_*.py'

The forward proxy and private CA reach the app and parsing pods, and nothing is rendered without them. Renders the
chart with helm (skipped when helm is not on PATH).
"""

import shutil
import subprocess
import unittest

import yaml

from test_indexing_spool_env import CHART, SECRETS

VARIABLES = {
    "PIPESHUB_HTTP_PROXY", "PIPESHUB_HTTPS_PROXY", "PIPESHUB_NO_PROXY", "PIPESHUB_PROXY_ALLOWED_HOSTS",
    "PIPESHUB_CA_CERT_FILE",
}


def app_containers(*args: str) -> list[tuple[dict, dict]]:
    out = subprocess.run(
        ["helm", "template", "ci", str(CHART), *SECRETS, "--set", "parsing.enabled=true",
         "--set", "config.internalRoutesPublicAccess=log", *args],
        check=True, capture_output=True, text=True,
    ).stdout
    found = []
    for doc in (d for d in yaml.safe_load_all(out) if d and d.get("kind") == "Deployment"):
        pod = doc["spec"]["template"]["spec"]
        for container in pod["containers"]:
            env = {e["name"]: e.get("value") for e in container.get("env", [])}
            if "NODEJS_PORT" in env:
                found.append((pod, container))
    return found


@unittest.skipUnless(shutil.which("helm"), "helm is not on PATH")
class OutboundProxy(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        subprocess.run(["helm", "dependency", "build", str(CHART)], check=True, capture_output=True)

    def test_nothing_is_rendered_by_default(self) -> None:
        for pod, container in app_containers():
            self.assertFalse(VARIABLES & {e["name"] for e in container["env"]})
            self.assertNotIn("outbound-ca", {v["name"] for v in pod["volumes"]})

    def test_the_app_and_parsing_pods_get_the_proxy_and_the_ca(self) -> None:
        containers = app_containers(
            "--set", "outboundProxy.httpProxy=http://proxy:3128",
            "--set", "outboundProxy.httpsProxy=http://proxy:3128",
            "--set", "outboundProxy.noProxy=.corp.test",
            "--set", "outboundProxy.proxyResolvedHosts=git.corp.test",
            "--set", "caBundle.configMapName=corp-ca",
        )
        self.assertEqual(len(containers), 2)
        for pod, container in containers:
            env = {e["name"]: e.get("value") for e in container["env"]}
            self.assertEqual(env["PIPESHUB_HTTPS_PROXY"], "http://proxy:3128")
            self.assertEqual(env["PIPESHUB_NO_PROXY"], ".corp.test")
            self.assertEqual(env["PIPESHUB_PROXY_ALLOWED_HOSTS"], "git.corp.test")
            mount = next(m for m in container["volumeMounts"] if m["name"] == "outbound-ca")
            self.assertEqual(env["PIPESHUB_CA_CERT_FILE"], f"{mount['mountPath']}/ca.crt")
            volume = next(v for v in pod["volumes"] if v["name"] == "outbound-ca")
            self.assertEqual(volume["configMap"]["name"], "corp-ca")

    def test_names_stay_strings_and_a_missing_key_means_ca_crt(self) -> None:
        # An upgrade that reuses its stored values gets none of the defaults added since.
        for pod, _ in app_containers("--set-string", "caBundle.configMapName=1234", "--set", "caBundle.key=null"):
            volume = next(v for v in pod["volumes"] if v["name"] == "outbound-ca")
            self.assertEqual(volume["configMap"], {"name": "1234", "items": [{"key": "ca.crt", "path": "ca.crt"}]})


if __name__ == "__main__":
    unittest.main()
