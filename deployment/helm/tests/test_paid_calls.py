"""Run: python3 -m unittest discover -s deployment/helm/tests -p 'test_paid_calls.py'

The paid-call endpoint (port 8094, in the application pods) renders whenever parsing.enabled: a Service whose
selector includes the pod label that only this release's application pods carry (so a pod of the previous release,
rolling beside them, never receives a call), the container port, the one NetworkPolicy edge from the parsing pods,
and the parsing pods' mode and endpoint address. parsing.podMode accepts only remoteLegacy and remotePaidCore; the
default changes nothing. Renders with helm (skipped when absent).
"""

import shutil
import subprocess
import unittest
from typing import Any

import yaml

from test_parsing_drain import ON, parsing_pod, render_error
from test_parsing_probes import CHART, SECRETS

LABEL = "pipeshub.ai/paid-calls"
NP = ("--set", "networkPolicy.enabled=true", "--set", "parsing.podCidrs=10.244.0.0/16", "--set", "config.internalRoutesPublicAccess=deny")


def docs(*args: str) -> list[dict[str, Any]]:
    out = subprocess.run(["helm", "template", "ci", str(CHART), *SECRETS, *args], check=True, capture_output=True, text=True).stdout
    return [d for d in yaml.safe_load_all(out) if d]


def app_pod(rendered: list[dict[str, Any]]) -> dict[str, Any]:
    return next(d for d in rendered if d["kind"] == "Deployment" and d["metadata"]["name"] == "ci-pipeshub-ai")["spec"]["template"]


@unittest.skipUnless(shutil.which("helm"), "helm is not on PATH")
class PaidCalls(unittest.TestCase):
    def test_nothing_renders_while_parsing_is_off(self) -> None:
        rendered = docs()
        self.assertFalse([d for d in rendered if d["metadata"]["name"].endswith("-paid-calls")])
        pod = app_pod(rendered)
        self.assertNotIn(LABEL, pod["metadata"]["labels"])
        container = pod["spec"]["containers"][0]
        self.assertNotIn(8094, [p["containerPort"] for p in container["ports"]])
        self.assertNotIn("PAID_CALLS_ENABLED", {e["name"] for e in container["env"]})

    def test_the_service_selects_only_labelled_application_pods_of_this_release(self) -> None:
        rendered = docs(*ON)
        service = next(d for d in rendered if d["kind"] == "Service" and d["metadata"]["name"] == "ci-pipeshub-ai-paid-calls")
        selector = service["spec"]["selector"]
        self.assertEqual(selector[LABEL], "true")
        self.assertEqual(selector["app.kubernetes.io/component"], "main")
        self.assertEqual([(p["port"], p["targetPort"]) for p in service["spec"]["ports"]], [(8094, "paid-calls")])
        pod = app_pod(rendered)
        # the selector is satisfied by the application pod and by no parsing pod
        self.assertTrue(selector.items() <= pod["metadata"]["labels"].items())
        parsing = next(d for d in rendered if d["kind"] == "Deployment" and d["metadata"]["name"].endswith("-parsing"))
        self.assertFalse(selector.items() <= parsing["spec"]["template"]["metadata"]["labels"].items())
        container = pod["spec"]["containers"][0]
        self.assertIn(("paid-calls", 8094), [(p["name"], p["containerPort"]) for p in container["ports"]])
        self.assertEqual({e["name"]: e.get("value") for e in container["env"]}["PAID_CALLS_ENABLED"], "true")

    def test_the_default_is_remote_legacy_and_names_the_endpoint(self) -> None:
        _, env = parsing_pod(*ON)
        self.assertEqual(env["PARSING_POD_MODE"], "remoteLegacy")
        self.assertEqual(env["PAID_CALLS_URL"], "http://ci-pipeshub-ai-paid-calls:8094")

    def test_remote_paid_core_is_accepted_and_nothing_else_is(self) -> None:
        _, env = parsing_pod(*ON, "--set", "parsing.podMode=remotePaidCore")
        self.assertEqual(env["PARSING_POD_MODE"], "remotePaidCore")
        for bad in ("component", "remotepaidcore", "true", "local"):
            self.assertIn("is not one of: remoteLegacy, remotePaidCore", render_error(*ON, "--set", f"parsing.podMode={bad}"), bad)

    def test_the_network_policy_adds_exactly_one_edge_parsing_pods_to_the_endpoint(self) -> None:
        rendered = docs(*ON[:2], *NP)
        policies = {d["metadata"]["name"]: d for d in rendered if d["kind"] == "NetworkPolicy"}
        parsing = policies["ci-pipeshub-ai-parsing"]
        egress_8094 = [r for r in parsing["spec"]["egress"] if any(p.get("port") == 8094 for p in r.get("ports", []))]
        self.assertEqual(len(egress_8094), 1)
        self.assertEqual(egress_8094[0]["to"][0]["podSelector"]["matchLabels"]["app.kubernetes.io/component"], "main")
        to_app = policies["ci-pipeshub-ai-parsing-to-app"]
        ports = {p["port"] for r in to_app["spec"]["ingress"] for p in r["ports"]}
        self.assertEqual(ports, {3001, 8094})
        self.assertEqual(
            to_app["spec"]["ingress"][0]["from"][0]["podSelector"]["matchLabels"]["pipeshub.ai/workload"], "parsing",
        )


    def test_the_table_row_budget_is_one_value_in_both_deployments(self) -> None:
        """The pod batches by INDEXING_TABLE_ROW_BATCH_SIZE and core derives the row ceiling from
        MAX_TABLE_ROWS_FOR_LLM. The parsing pod inherits extraEnv, so a value set there alone reaches both and is
        accepted; a parsing.extraEnv value that differs from the inherited one is refused at render."""
        core = ("--set", "parsing.podMode=remotePaidCore")
        for name in ("MAX_TABLE_ROWS_FOR_LLM", "INDEXING_TABLE_ROW_BATCH_SIZE"):
            # remoteLegacy: core serves no pod call, so a value on one Deployment only is accepted, as before.
            parsing_pod(*ON, "--set-json", f'extraEnv=[{{"name":"{name}","value":"50"}}]')
            _, inherited = parsing_pod(*ON, *core, "--set-json", f'extraEnv=[{{"name":"{name}","value":"50"}}]')
            self.assertEqual(inherited[name], "50", name)
            differs = render_error(*ON, *core, "--set-json", f'extraEnv=[{{"name":"{name}","value":"50"}}]',
                                   "--set-json", f'parsing.extraEnv=[{{"name":"{name}","value":"60"}}]')
            self.assertIn("must use one value", differs, name)
            only_pod = render_error(*ON, *core, "--set-json", f'parsing.extraEnv=[{{"name":"{name}","value":"50"}}]')
            self.assertIn("must use one value", only_pod, name)
            both = (*core, "--set-json", f'extraEnv=[{{"name":"{name}","value":"50"}}]',
                    "--set-json", f'parsing.extraEnv=[{{"name":"{name}","value":"50"}}]')
            _, pod_env = parsing_pod(*ON, *both)
            self.assertEqual(pod_env[name], "50")
            # valueFrom entries are not compared (the render cannot read what they resolve to): a reference on either
            # side, with a literal or a reference on the other, is accepted.
            ref = f'{{"name":"{name}","valueFrom":{{"configMapKeyRef":{{"name":"c","key":"k"}}}}}}'
            lit = f'{{"name":"{name}","value":"50"}}'
            parsing_pod(*ON, *core, "--set-json", f"extraEnv=[{ref}]")
            parsing_pod(*ON, *core, "--set-json", f"parsing.extraEnv=[{ref}]")
            parsing_pod(*ON, *core, "--set-json", f"extraEnv=[{lit}]", "--set-json", f"parsing.extraEnv=[{ref}]")
            parsing_pod(*ON, *core, "--set-json", f"extraEnv=[{ref}]", "--set-json", f"parsing.extraEnv=[{lit}]")
            parsing_pod(*ON, *core, "--set-json", f"extraEnv=[{ref}]", "--set-json", f"parsing.extraEnv=[{ref}]")
            # a later literal entry of the same name replaces a reference, and is compared again
            replaced = render_error(*ON, *core, "--set-json", f"extraEnv=[{lit}]",
                                    "--set-json", f'parsing.extraEnv=[{ref},{{"name":"{name}","value":"60"}}]')
            self.assertIn("must use one value", replaced, name)
            app_env = {e["name"]: e.get("value") for e in app_pod(docs(*ON, *both))["spec"]["containers"][0]["env"]}
            self.assertEqual(app_env[name], "50")

    def test_the_table_ceilings_are_not_settable_from_the_parsing_pod(self) -> None:
        """The ceilings are core's: the parsing pod's environment is not where they are read (no caller moves a ceiling)."""
        _, env = parsing_pod(*ON)
        self.assertFalse({"PAID_CALLS_TABLE_CALLS_PER_RECORD", "PAID_CALLS_TABLE_ROWS_PER_RECORD"} & set(env))

    def test_a_tls_secret_encrypts_the_hop_on_both_sides(self) -> None:
        tls = ("--set", "parsing.paidCalls.tlsSecretName=paid-calls-tls")
        rendered = docs(*ON, *tls)
        pod = app_pod(rendered)
        env = {e["name"]: e.get("value") for e in pod["spec"]["containers"][0]["env"]}
        self.assertEqual(env["PAID_CALLS_TLS_CERT_FILE"], "/etc/paid-calls-tls/tls.crt")
        self.assertEqual(env["PAID_CALLS_TLS_KEY_FILE"], "/etc/paid-calls-tls/tls.key")
        parsing = next(d for d in rendered if d["kind"] == "Deployment" and d["metadata"]["name"].endswith("-parsing"))
        parsing_spec = parsing["spec"]["template"]["spec"]
        parsing_env = {e["name"]: e.get("value") for e in parsing_spec["containers"][0]["env"]}
        self.assertEqual(parsing_env["PAID_CALLS_URL"], "https://ci-pipeshub-ai-paid-calls:8094")
        self.assertEqual(parsing_env["PAID_CALLS_CA_FILE"], "/etc/paid-calls-tls/ca.crt")
        for spec in (pod["spec"], parsing_spec):
            volume = next(v for v in spec["volumes"] if v["name"] == "paid-calls-tls")
            self.assertEqual(volume["secret"]["secretName"], "paid-calls-tls")
            mount = next(m for m in spec["containers"][0]["volumeMounts"] if m["name"] == "paid-calls-tls")
            self.assertEqual((mount["mountPath"], mount["readOnly"]), ("/etc/paid-calls-tls", True))

    def test_each_side_mounts_only_its_own_tls_files(self) -> None:
        """The parsing pods check the endpoint's certificate and never hold its private key."""
        rendered = docs(*ON, "--set", "parsing.paidCalls.tlsSecretName=paid-calls-tls")
        parsing = next(d for d in rendered if d["kind"] == "Deployment" and d["metadata"]["name"].endswith("-parsing"))
        for side, pod, files in (
            ("parsing", parsing["spec"]["template"], ["ca.crt"]),
            ("application", app_pod(rendered), ["tls.crt", "tls.key"]),
        ):
            with self.subTest(side):
                # every volume of the Secret, so a second one without items is caught too
                volumes = [v["secret"] for v in pod["spec"]["volumes"] if v.get("secret", {}).get("secretName") == "paid-calls-tls"]
                self.assertEqual(
                    [[(i["key"], i["path"]) for i in v.get("items", [])] for v in volumes],
                    [[(name, name) for name in files]],
                )

    def test_without_a_tls_secret_the_hop_is_plain_http_and_mounts_nothing(self) -> None:
        rendered = docs(*ON)
        pod = app_pod(rendered)
        names = {e["name"] for e in pod["spec"]["containers"][0]["env"]}
        self.assertFalse({"PAID_CALLS_TLS_CERT_FILE", "PAID_CALLS_TLS_KEY_FILE"} & names)
        self.assertNotIn("paid-calls-tls", [v["name"] for v in pod["spec"]["volumes"]])
        _, env = parsing_pod(*ON)
        self.assertNotIn("PAID_CALLS_CA_FILE", env)


if __name__ == "__main__":
    unittest.main()
