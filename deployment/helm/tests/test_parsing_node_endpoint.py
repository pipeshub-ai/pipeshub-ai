"""Run: python3 -m unittest discover -s deployment/helm/tests -p 'test_parsing_node_endpoint.py'

A parsing pod runs no Node app, yet its Python workers call the Node storage routes (the paid-result cache, record
storage). The endpoints document in the key-value store names the address Node listens on from its own pod
(http://localhost:3001), which in a parsing pod is nothing. The chart gives the pod the application Service's address in
PIPESHUB_NODE_ENDPOINT, which the service puts over the stored Node addresses. Renders with helm (skipped when absent).
"""

import json
import shutil
import unittest

import subprocess

import yaml

from test_parsing_drain import ON, parsing_pod, render_error, sets
from test_parsing_probes import CHART, SECRETS

# What a refused parsing render tells the operator to set, word for word: both refusals end with it.
REMEDY = (
    "Set one of: parsing.podCidrs=<the cluster's pod CIDR> with networkPolicy.enabled=true (or hardened=true), on a CNI "
    "that enforces NetworkPolicy; or config.internalRoutesPublicAccess=log, only on a network where every peer that can "
    "reach the API is trusted."
)
NO_CIDRS = "unless their pod network is trusted"  # the first refusal: no trusted pod network
NO_NP = "needs networkPolicy.enabled=true"  # the second: a trusted pod network without a NetworkPolicy
OPEN_RULE = "admits every source in the trusted range on port 3001"  # the third: an app rule the trusted network would ride on


def app_env(*args: str) -> dict:
    """The application container's env from a render with the given extra helm arguments."""
    out = subprocess.run(["helm", "template", "ci", str(CHART), *SECRETS, *args], check=True, capture_output=True, text=True).stdout
    main = next(d for d in yaml.safe_load_all(out) if d and d["kind"] == "Deployment" and d["metadata"]["name"] == "ci-pipeshub-ai")
    return {e["name"]: e.get("value") for c in main["spec"]["template"]["spec"]["containers"] if c["name"] == "pipeshub-ai" for e in c.get("env", [])}


@unittest.skipUnless(shutil.which("helm"), "helm is not on PATH")
class ParsingNodeEndpoint(unittest.TestCase):
    def test_points_at_the_application_service_not_localhost(self) -> None:
        _, env = parsing_pod(*ON)
        # Release "ci" of chart pipeshub-ai: the application Service is "<fullname>" and serves Node on 3001.
        self.assertEqual(env["PIPESHUB_NODE_ENDPOINT"], "http://ci-pipeshub-ai:3001")
        self.assertNotIn("localhost", env["PIPESHUB_NODE_ENDPOINT"])

    def test_follows_the_release_name(self) -> None:
        _, env = parsing_pod(*ON, *sets("fullnameOverride=hub"))
        self.assertEqual(env["PIPESHUB_NODE_ENDPOINT"], "http://hub:3001")

    def test_can_be_overridden_for_a_node_outside_the_release(self) -> None:
        _, env = parsing_pod(*ON, *sets("parsing.nodeEndpoint=https://node.internal:8443"))
        self.assertEqual(env["PIPESHUB_NODE_ENDPOINT"], "https://node.internal:8443")

    def test_a_custom_node_endpoint_is_refused_when_the_service_would_refuse_it(self) -> None:
        for bad in (
            "http://user:pw@x:1", "http://2852039166:3001", "http://0x7f.0.0.1:3001", "http://0251.0376.0251.0376", "http://127.1:3001",
            "http://169.254.169.254", "http://0.0.0.0:3001", "http://a b:3001", "http://host:", "http://host:99999", "ftp://x:1",
            "http://host:3001/path", "http://host:3001/?x=1", "http://host#f", "node.internal:8443", "http://-bad.example", "http://[fe80::1]:3001",
            "http://999.1.1.1:3001", "http://224.0.0.1",
            # IPv6 the service refuses: multicast, unspecified in any spelling, link-local, mapped, metadata, malformed
            "http://[ff02::1]:3001", "http://[ff0e::5]", "http://[0:0:0:0:0:0:0:0]:3001", "http://[::0]:3001", "http://[::]:3001",
            "http://[fe80::1]", "http://[FEBF::1]", "http://[::ffff:10.0.0.5]:3001", "http://[::ffff:a00:5]", "http://[fd00:ec2::254]",
            "http://[fd00:ec2:0:0:0:0:0:254]", "http://[fd00:12345::1]:3001", "http://[1::2::3]", "http://[1:2:3:4:5:6:7:8:9]",
            "http://[1:2:3]", "http://[fd00::1.2.3.256]",
        ):
            err = render_error(*ON, *sets("parsing.nodeEndpoint=" + bad))
            self.assertIn("parsing.nodeEndpoint is not accepted: ", err, bad)
        # The error names the reason, never the value: a pasted URL may carry credentials.
        err = render_error(*ON, *sets("parsing.nodeEndpoint=http://admin:hunter2@node.internal:3001"))
        self.assertIn("user information", err)
        self.assertNotIn("hunter2", err)
        self.assertNotIn("node.internal", err)

    def test_a_host_name_longer_than_253_characters_is_refused(self) -> None:
        # The service refuses a name over 253 characters (configuration_service.py) and would ignore the override.
        labels = ["a" * 63, "b" * 63, "c" * 63]
        too_long, longest = ".".join([*labels, "d" * 62]), ".".join([*labels, "d" * 61])
        self.assertEqual((len(too_long), len(longest)), (254, 253))
        err = render_error(*ON, *sets(f"parsing.nodeEndpoint=http://{too_long}:3001"))
        self.assertIn("parsing.nodeEndpoint", err)
        _, env = parsing_pod(*ON, *sets(f"parsing.nodeEndpoint=http://{longest}:3001"))
        self.assertEqual(env["PIPESHUB_NODE_ENDPOINT"], f"http://{longest}:3001")

    def test_ordinary_custom_node_endpoints_render(self) -> None:
        for good in ("http://rel-pipeshub-ai:3001", "https://node.internal:8443", "http://10.96.28.158:3001", "https://node.internal", "http://[fd00::5]:3001", "http://svc-1a:3001/", "http://[2001:db8::1]:3001", "http://[FD00:0:0:0:0:0:0:5]", "http://[64:ff9b::10.0.0.5]:3001"):
            _, env = parsing_pod(*ON, *sets("parsing.nodeEndpoint=" + good))
            self.assertEqual(env["PIPESHUB_NODE_ENDPOINT"], good.rstrip("/"))

    def test_set_once(self) -> None:
        spec, _ = parsing_pod(*ON)
        container = next(c for c in spec["containers"] if c["name"] == "parsing")
        self.assertEqual([e["name"] for e in container["env"]].count("PIPESHUB_NODE_ENDPOINT"), 1)

    DENY = ("config.internalRoutesPublicAccess=deny",)
    CIDR = "config.internalRoutesTrustedCidrs=10.244.0.0/16"
    NP = "networkPolicy.enabled=true"

    def test_deny_mode_without_trusted_cidrs_is_refused(self) -> None:
        err = render_error(*ON, *sets(*self.DENY, self.NP))
        self.assertIn(NO_CIDRS, err)
        self.assertNotIn(NO_NP, err)

    def test_an_unset_or_unknown_mode_is_deny_as_the_guard_reads_it(self) -> None:
        # The Node guard reads an unset, blank or unknown INTERNAL_ROUTES_PUBLIC_ACCESS as deny, so the chart must too:
        # otherwise it renders parsing pods whose paid-result calls the guard answers 404.
        base = ("--set", "parsing.enabled=true")
        for mode in ((), ("config.internalRoutesPublicAccess=",), ("config.internalRoutesPublicAccess=Deny",), ("config.internalRoutesPublicAccess=junk",)):
            with self.subTest(mode=mode):
                err = render_error(*base, *sets(*mode, self.NP))
                self.assertIn(NO_CIDRS, err)
        parsing_pod(*base, *sets("config.internalRoutesPublicAccess=LOG"))
        parsing_pod(*base, *sets(self.CIDR, self.NP))

    def test_deny_mode_with_cidrs_needs_a_network_policy(self) -> None:
        err = render_error(*ON, *sets(*self.DENY, self.CIDR))
        self.assertIn(NO_NP, err)
        self.assertNotIn(NO_CIDRS, err)

    def test_deny_mode_with_cidrs_and_network_policy_renders(self) -> None:
        spec, env = parsing_pod(*ON, *sets(*self.DENY, self.CIDR, self.NP))
        self.assertTrue(env["PIPESHUB_NODE_ENDPOINT"])

    def test_there_is_no_acknowledgement_that_skips_the_network_policy(self) -> None:
        for ack in ("true", "false", "yes", '"true"'):
            err = render_error(*ON, *sets(*self.DENY, self.CIDR, f"config.internalRoutesTrustedWithoutNetworkPolicy={ack}"))
            self.assertIn(NO_NP, err, ack)
        self.assertNotIn("internalRoutesTrustedWithoutNetworkPolicy", (CHART / "values.yaml").read_text())
        self.assertNotIn("internalRoutesTrustedWithoutNetworkPolicy", (CHART / "templates" / "parsing.yaml").read_text())

    def test_deny_with_cidrs_and_no_network_policy_names_the_requirement_not_the_cidrs(self) -> None:
        # Mutant guard: dropping the "CIDRs required" check must not hide behind another message that mentions the key.
        err = render_error(*ON, *sets(*self.DENY, self.NP))
        self.assertIn(NO_CIDRS, err)
        err = render_error(*ON, *sets(*self.DENY, self.NP, "config.internalRoutesTrustedCidrs="))
        self.assertIn(NO_CIDRS, err)

    def test_each_refusal_names_exactly_what_to_set(self) -> None:
        for args in (sets(*self.DENY), sets(*self.DENY, self.NP), sets(*self.DENY, self.CIDR), sets(*self.DENY, "parsing.podCidrs=10.244.0.0/16")):
            with self.subTest(args=args):
                err = render_error("--set", "parsing.enabled=true", *args)
                self.assertIn(REMEDY, err)

    def test_an_app_ingress_rule_open_to_every_source_on_3001_refuses_a_trusted_pod_network(self) -> None:
        """The network policy is what narrows a trusted pod network to the parsing pods. A networkPolicy.ingress rule with no
        `from` admits every source, so with one on 3001 (or on every port) any address in the trusted range would pass."""
        trusted = (*self.DENY, self.CIDR, self.NP)
        for rule in (
            ("networkPolicy.ingress[0].ports[0].port=3001",),
            ("networkPolicy.ingress[0].ports[0].port=8088", "networkPolicy.ingress[0].ports[1].port=3001"),
            ("networkPolicy.ingress[0].ports[0].port=9", "networkPolicy.ingress[1].ports[0].port=3001"),
            ("networkPolicy.ingress[0].ports[0].protocol=TCP",),  # no port: every port
        ):
            with self.subTest(rule=rule):
                err = render_error("--set", "parsing.enabled=true", *sets(*trusted, *rule))
                self.assertIn(OPEN_RULE, err)
                self.assertIn("config.internalRoutesPublicAccess=log, only on a network where every peer", err)
        # A rule with a source, a rule on another port, and log mode all render.
        parsing_pod("--set", "parsing.enabled=true", *sets(*trusted, "networkPolicy.ingress[0].ports[0].port=3001", "networkPolicy.ingress[0].from[0].ipBlock.cidr=192.168.0.0/19"))
        parsing_pod("--set", "parsing.enabled=true", *sets(*trusted, "networkPolicy.ingress[0].ports[0].port=8088"))
        parsing_pod(*ON, *sets("networkPolicy.ingress[0].ports[0].port=3001"))

    def test_a_rule_reaching_3001_by_range_name_or_wide_source_is_refused_too(self) -> None:
        """Not only a missing `from` on the literal 3001: a port range over it, the port's name (`backend`) or a name the
        chart does not declare, a peer of empty selectors, and an ipBlock that overlaps the trusted range all admit its
        addresses on 3001. The app's other port names resolve to their own ports."""
        trusted = ("--set", "parsing.enabled=true", *sets(*self.DENY, self.CIDR, self.NP))

        def rule(value: dict) -> list[str]:
            return ["--set-json", "networkPolicy.ingress=" + json.dumps([value])]

        refused = {
            "range": {"ports": [{"port": 3000, "endPort": 3010}]},
            "TCP range": {"ports": [{"protocol": "TCP", "port": 3000, "endPort": 3010}]},
            "a TCP entry beside a UDP one": {"ports": [{"protocol": "UDP", "port": 3000, "endPort": 3010}, {"protocol": "TCP", "port": 3001}]},
            "port name": {"ports": [{"port": "backend"}]},
            "a name the chart does not declare": {"ports": [{"port": "web"}]},
            "any source": {"from": [{"ipBlock": {"cidr": "0.0.0.0/0"}}], "ports": [{"port": 3001}]},
            "the trusted range": {"from": [{"ipBlock": {"cidr": "10.244.0.0/16"}}], "ports": [{"port": 3001}]},
            "inside the range": {"from": [{"ipBlock": {"cidr": "10.244.3.0/24"}}], "ports": [{"port": 3001}]},
            "every namespace": {"from": [{"namespaceSelector": {}}], "ports": [{"port": 3001}]},
            "every pod": {"from": [{"podSelector": {}}]},
            "pods of an empty label map": {"from": [{"podSelector": {"matchLabels": {}}}], "ports": [{"port": 3001}]},
            "namespaces of no expressions": {"from": [{"namespaceSelector": {"matchExpressions": []}}], "ports": [{"port": 3001}]},
            "unreadable block": {"from": [{"ipBlock": {"cidr": "junk"}}], "ports": [{"port": 3001}]},
        }
        for name, value in refused.items():
            with self.subTest(refused=name):
                err = render_error(*trusted, *rule(value))
                self.assertIn(OPEN_RULE, err)
        rendered = {
            "another block": {"from": [{"ipBlock": {"cidr": "192.168.0.0/19"}}], "ports": [{"port": 3001}]},
            "an IPv6 block beside an IPv4 range": {"from": [{"ipBlock": {"cidr": "::/0"}}], "ports": [{"port": 3001}]},
            "a range below": {"ports": [{"port": 8080, "endPort": 8090}]},
            # The app serves TCP on 3001: a UDP or SCTP entry does not reach it, whatever its port.
            "UDP range": {"ports": [{"protocol": "UDP", "port": 3000, "endPort": 3010}]},
            "SCTP on 3001": {"ports": [{"protocol": "SCTP", "port": 3001}]},
            "every UDP port": {"ports": [{"protocol": "UDP"}]},
            # A named port matches the selected pod's port of that name: the app's `connector` is 8088, `query` 8000.
            "the connector port by name": {"ports": [{"port": "connector"}]},
            "the query port by name": {"ports": [{"protocol": "TCP", "port": "query"}]},
            "labelled namespaces": {"from": [{"namespaceSelector": {"matchLabels": {"team": "monitoring"}}}], "ports": [{"port": 3001}]},
            "labelled pods": {"from": [{"namespaceSelector": {}, "podSelector": {"matchLabels": {"app": "scraper"}}}]},
            "pods by expression": {"from": [{"podSelector": {"matchExpressions": [{"key": "app", "operator": "In", "values": ["scraper"]}]}}], "ports": [{"port": 3001}]},
        }
        for name, value in rendered.items():
            with self.subTest(rendered=name):
                parsing_pod(*trusted, *rule(value))
        err = render_error("--set", "parsing.enabled=true", *sets(*self.DENY, "config.internalRoutesTrustedCidrs=fd00::/8", self.NP), *rule({"from": [{"ipBlock": {"cidr": "::/0"}}]}))
        self.assertIn(OPEN_RULE, err)
        # The ingress controllers are sources on 3001 too.
        for peer in ({"namespaceSelector": {}}, {"namespaceSelector": {"matchLabels": {}}}, {"ipBlock": {"cidr": "10.0.0.0/8"}}):
            with self.subTest(controller=peer):
                err = render_error(*trusted, "--set-json", "networkPolicy.ingressControllers=" + json.dumps([peer]))
                self.assertIn("networkPolicy.ingressControllers[0]", err)
                # So are the Gateway's peers, but only while the route is on.
                gateway = ["--set-json", "httpRoute.proxies=" + json.dumps([peer]),
                           "--set-json", 'httpRoute.parentRefs=[{"name":"g","sectionName":"https"}]']
                self.assertIn("httpRoute.proxies[0]", render_error(*trusted, *gateway, "--set", "httpRoute.enabled=true"))
                parsing_pod(*trusted, *gateway)
        parsing_pod(*trusted)  # the default controller peer names its namespace

    def test_pod_cidrs_trust_the_pod_network_for_the_paid_result_routes_only_with_parsing(self) -> None:
        """parsing.podCidrs is the pod network the parsing pods call from: added to the trusted list with parsing.enabled
        (whose trusted paths default to the paid-result prefix), and not rendered without it, so a preset can carry it
        without widening an install that runs no parsing pods."""
        env = app_env("--set", "parsing.enabled=true", *sets(*self.DENY, self.NP, "parsing.podCidrs=10.244.0.0/16", self.CIDR.replace("10.244", "10.20")))
        self.assertEqual(env["INTERNAL_ROUTES_TRUSTED_CIDRS"], "10.20.0.0/16,10.244.0.0/16")
        self.assertEqual(env["INTERNAL_ROUTES_TRUSTED_PATHS"], "/api/v1/document/internal/paid-results/")
        env = app_env("--set", "parsing.enabled=true", *sets(*self.DENY, self.NP, "parsing.podCidrs=10.244.0.0/16", self.CIDR))
        self.assertEqual(env["INTERNAL_ROUTES_TRUSTED_CIDRS"], "10.244.0.0/16")
        env = app_env(*sets(*self.DENY, "parsing.podCidrs=10.244.0.0/16"))
        self.assertEqual(env["INTERNAL_ROUTES_TRUSTED_CIDRS"], "")
        self.assertNotIn("INTERNAL_ROUTES_TRUSTED_PATHS", env)
        for entry in ("8.8.8.0/24", "0.0.0.0/0", "junk"):
            err = render_error("--set", "parsing.enabled=true", *sets(*self.DENY, self.NP, "parsing.podCidrs=" + entry))
            self.assertIn(f'parsing.podCidrs entry "{entry}" is not accepted', err)

    def test_malformed_public_or_match_all_cidrs_are_refused(self) -> None:
        bad = (
            "10.244.0.0", "0.0.0.0/0", "::/0", "junk", "10.244.0.0/16;x", "10.244.0.0/16/1", "10.244.0.0/",
            "8.8.8.0/24", "999.1.1.1/16", "10.999.0.0/16", "11.0.0.0/8", "10.0.0.0/7", "172.32.0.0/16", "172.15.0.0/16",
            "172.16.0.0/11", "192.169.0.0/16", "192.168.0.0/15", "100.128.0.0/10", "100.63.0.0/16", "169.254.0.0/16",
            "64.0.0.0/2", "2001:db8::/32", "fe80::/10", "fc00::/6", "fd00::/129", "10.244.0.0/33", "010.0.0.0/8",
            "fd00:12345::/32", "fd00::1::/64", "fd00:1:2:3:4:5:6:7:8/64", "fd00:1:2:3/64", "fdg0::/16", "::ffff:10.0.0.0/103", "::ffff:8.8.8.0/120",
        )
        for entry in bad:
            for mode in (self.DENY, ()):  # refused whatever the mode: the guard would drop it
                err = render_error(*ON, *sets(*mode, self.NP, "config.internalRoutesTrustedCidrs=" + entry))
                self.assertIn("is not accepted", err, entry)

    def test_private_cidrs_are_accepted_in_any_mode(self) -> None:
        for entry in ("10.244.0.0/16", "10.0.0.0/8", "172.16.0.0/12", "172.31.255.0/24", "192.168.0.0/16", "100.64.0.0/10", "100.127.0.0/16", "fd00::/8", "fc00::/7", "fd12:3456::/32", "FD00:0:0:0:0:0:0:0/64", "fd00::10.0.0.0/120"):
            for mode in (self.DENY, ()):
                parsing_pod(*ON, *sets(*mode, self.NP, "config.internalRoutesTrustedCidrs=" + entry))
        parsing_pod(*ON, *sets(*self.DENY, self.NP, "config.internalRoutesTrustedCidrs=10.244.0.0/16\\,fd00::/8"))

    def test_junk_trusted_paths_are_refused_whatever_the_mode(self) -> None:
        for entry in ("junk", "/api/v1/document/paid-results/", "/a/internal/../b/", "/a/internal/%2e/", "/a//internal/", "api/internal/x/", "/a/internal\\\\x/", "/a/internalx/"):
            for mode in (self.DENY, ()):
                err = render_error(*ON, *sets(*mode, self.CIDR, self.NP, "config.internalRoutesTrustedPaths=" + entry))
                self.assertIn("is not accepted", err, entry)

    def test_exact_and_prefix_paths_are_accepted(self) -> None:
        for entry in ("/api/v1/document/internal/paid-results/", "/api/v1/org/internal/platform-root", "/x/internal", "/api/v1/document/internal/paid-results/\\,/api/v1/org/internal/trial"):
            # Beside the paid-result prefix, which deny mode with parsing needs (next test).
            parsing_pod(*ON, *sets(*self.DENY, self.CIDR, self.NP, "config.internalRoutesTrustedPaths=/api/v1/document/internal/paid-results/\\," + entry))
            parsing_pod(*ON, *sets(self.CIDR, "config.internalRoutesTrustedPaths=" + entry))

    def test_in_deny_mode_parsing_needs_the_paid_result_prefix_among_the_trusted_paths(self) -> None:
        """The parsing pods call the paid-result routes from the trusted pod network. A list that does not cover that
        prefix would render and leave them refused, so with parsing in deny mode the render stops. A prefix of it that
        ends in "/" covers it; the exact path without its "/" does not. Log mode, and installs without parsing, are not
        held to it."""
        for entry in ("/api/v1/org/internal/trial", "/api/v1/internal/other/", "/api/v1/document/internal/paid-results", "/api/v1/document/internal/paid-results/x/"):
            with self.subTest(refused=entry):
                err = render_error(*ON, *sets(*self.DENY, self.CIDR, self.NP, "config.internalRoutesTrustedPaths=" + entry))
                self.assertIn("does not cover the paid-result prefix /api/v1/document/internal/paid-results/", err)
        for entry in ("/api/v1/document/internal/", "/api/v1/org/internal/trial\\,/api/v1/document/internal/paid-results/"):
            with self.subTest(rendered=entry):
                parsing_pod(*ON, *sets(*self.DENY, self.CIDR, self.NP, "config.internalRoutesTrustedPaths=" + entry))
        # An unset or blank mode is deny to the guard, so it is held to the same coverage whatever `hardened` is.
        for mode in (("config.internalRoutesPublicAccess=",), ("config.internalRoutesPublicAccess=null",)):
            with self.subTest(mode=mode):
                err = render_error(*ON, *sets(*mode, self.CIDR, self.NP, "config.internalRoutesTrustedPaths=/api/v1/org/internal/trial"))
                self.assertIn("does not cover the paid-result prefix", err)
        parsing_pod(*ON, *sets("config.internalRoutesPublicAccess=log", self.CIDR, self.NP, "config.internalRoutesTrustedPaths=/api/v1/org/internal/trial"))
        self.assertEqual(app_env(*sets(*self.DENY, self.CIDR, "config.internalRoutesTrustedPaths=/api/v1/org/internal/trial"))["INTERNAL_ROUTES_TRUSTED_PATHS"], "/api/v1/org/internal/trial")

    def test_trusted_paths_default_to_the_paid_result_prefix_with_parsing(self) -> None:
        for extra in ((), ("config.internalRoutesTrustedPaths=",), ("config.internalRoutesTrustedPaths= ",)):
            with self.subTest(extra=extra):
                _, env = parsing_pod(*ON, *sets(*self.DENY, self.CIDR, self.NP, *extra))
                self.assertEqual(env["INTERNAL_ROUTES_TRUSTED_PATHS"], "/api/v1/document/internal/paid-results/")

    def test_a_trusted_path_list_with_no_path_is_refused_not_dropped(self) -> None:
        """Only commas and spaces: rendering nothing would read as "every internal route" to the guard, and rendering it
        empty as "no path"; the operator meant neither, so the render stops."""
        for value in (",", " , , ", ",,"):
            for parsing in (ON, ()):
                for mode in (self.DENY, ()):
                    with self.subTest(value=value, parsing=bool(parsing), mode=mode):
                        err = render_error(*parsing, *sets(*mode, self.CIDR, self.NP), "--set-json", f"config.internalRoutesTrustedPaths={value!r}".replace("'", '"'))
                        self.assertIn("lists no path", err)

    def test_without_parsing_trusted_cidrs_keep_every_internal_route_as_before(self) -> None:
        """No parsing pods, nothing to narrow for: the variable is not rendered, so a deny install with trusted CIDRs keeps
        the reach it had (the guard reads an unset list as every internal route and warns at start). A list the operator
        sets is rendered with or without parsing."""
        for mode in (self.DENY, ()):
            env = app_env(*sets(*mode, self.CIDR))
            self.assertNotIn("INTERNAL_ROUTES_TRUSTED_PATHS", env)
            self.assertEqual(env["INTERNAL_ROUTES_TRUSTED_CIDRS"], "10.244.0.0/16")
            env = app_env(*sets(*mode, self.CIDR, "config.internalRoutesTrustedPaths=/api/v1/org/internal/trial"))
            self.assertEqual(env["INTERNAL_ROUTES_TRUSTED_PATHS"], "/api/v1/org/internal/trial")
        self.assertEqual(app_env(*ON)["INTERNAL_ROUTES_TRUSTED_PATHS"], "/api/v1/document/internal/paid-results/")

    def test_default_install_keeps_the_guard_in_log_mode(self) -> None:
        # No deny, no CIDRs: nothing new is required and the application pods' guard settings are as they were.
        out = subprocess.run(["helm", "template", "ci", str(CHART), *SECRETS, *ON], check=True, capture_output=True, text=True).stdout
        main = next(d for d in yaml.safe_load_all(out) if d and d["kind"] == "Deployment" and d["metadata"]["name"] == "ci-pipeshub-ai")
        env = {e["name"]: e.get("value") for c in main["spec"]["template"]["spec"]["containers"] for e in c.get("env", [])}
        self.assertEqual(env["INTERNAL_ROUTES_PUBLIC_ACCESS"], "log")
        self.assertEqual(env["INTERNAL_ROUTES_TRUSTED_CIDRS"], "")
        self.assertEqual(env["INTERNAL_ROUTES_TRUSTED_PATHS"], "/api/v1/document/internal/paid-results/")

    def test_a_blank_node_endpoint_is_the_default_and_keeps_the_app_egress_rule(self) -> None:
        out = subprocess.run(
            ["helm", "template", "ci", str(CHART), *SECRETS, *ON, *sets(self.NP), "--set-string", "parsing.nodeEndpoint=   "],
            check=True, capture_output=True, text=True,
        ).stdout
        docs = [d for d in yaml.safe_load_all(out) if d]
        egress = next(d for d in docs if d["kind"] == "NetworkPolicy" and d["metadata"]["name"] == "ci-pipeshub-ai-parsing")["spec"]["egress"]
        self.assertTrue(any(r.get("ports") == [{"protocol": "TCP", "port": 3001}] for r in egress))
        _, env = parsing_pod(*ON, "--set-string", "parsing.nodeEndpoint=   ")
        self.assertEqual(env["PIPESHUB_NODE_ENDPOINT"], "http://ci-pipeshub-ai:3001")

    def test_a_custom_node_endpoint_gets_no_app_egress_rule(self) -> None:
        out = subprocess.run(
            ["helm", "template", "ci", str(CHART), *SECRETS, *ON, *sets(self.NP, "parsing.nodeEndpoint=https://node.internal:8443")],
            check=True, capture_output=True, text=True,
        ).stdout
        egress = next(d for d in yaml.safe_load_all(out) if d and d["kind"] == "NetworkPolicy" and d["metadata"]["name"] == "ci-pipeshub-ai-parsing")["spec"]["egress"]
        self.assertFalse(any(r.get("ports") == [{"protocol": "TCP", "port": 3001}] for r in egress))

    def test_the_application_pods_keep_loopback_and_do_not_get_the_override(self) -> None:
        out = subprocess.run(["helm", "template", "ci", str(CHART), *SECRETS, *ON], check=True, capture_output=True, text=True).stdout
        for d in (d for d in yaml.safe_load_all(out) if d and d["kind"] == "Deployment" and not d["metadata"]["name"].endswith("-parsing")):
            for c in d["spec"]["template"]["spec"]["containers"]:
                names = {e["name"] for e in c.get("env", [])}
                self.assertNotIn("PIPESHUB_NODE_ENDPOINT", names, d["metadata"]["name"])

    def test_network_policy_lets_parsing_pods_reach_the_app_on_3001(self) -> None:
        out = subprocess.run(
            ["helm", "template", "ci", str(CHART), *SECRETS, *ON, *sets("networkPolicy.enabled=true")],
            check=True, capture_output=True, text=True,
        ).stdout
        docs_ = [d for d in yaml.safe_load_all(out) if d]
        policies = {d["metadata"]["name"]: d for d in docs_ if d["kind"] == "NetworkPolicy"}
        labels = {d["metadata"]["name"]: d["spec"]["template"]["metadata"]["labels"] for d in docs_ if d["kind"] == "Deployment"}
        app, parsing = labels["ci-pipeshub-ai"], labels["ci-pipeshub-ai-parsing"]

        def selects(selector: dict, pod: dict) -> bool:
            return bool(selector.get("matchLabels")) and all(pod.get(k) == v for k, v in selector["matchLabels"].items())

        # Parsing egress on 3001 goes to the application pods, not to its own.
        rules = [r for r in policies["ci-pipeshub-ai-parsing"]["spec"]["egress"] if r.get("ports") == [{"protocol": "TCP", "port": 3001}]]
        self.assertEqual(len(rules), 1)
        targets = [t["podSelector"] for t in rules[0]["to"]]
        self.assertTrue(all(selects(t, app) and not selects(t, parsing) for t in targets), targets)
        # The app admits the parsing pods on 3001, and the policy applies to the application pods.
        to_app = policies["ci-pipeshub-ai-parsing-to-app"]["spec"]
        self.assertTrue(selects(to_app["podSelector"], app) and not selects(to_app["podSelector"], parsing))
        ingress = to_app["ingress"][0]
        self.assertEqual(ingress["ports"], [{"protocol": "TCP", "port": 3001}])
        self.assertTrue(all(selects(f["podSelector"], parsing) and not selects(f["podSelector"], app) for f in ingress["from"]))

    def test_an_ipv4_mapped_trusted_cidr_is_the_ipv4_range_the_guard_reads(self) -> None:
        """The Node guard normalizes ::ffff:10.244.0.0/112 to 10.244.0.0/16, so an existing entry written so keeps
        rendering (as the IPv4 range), and one that is not wholly private, or whose prefix reaches outside the mapped
        range, is still refused."""
        for entry, want in (("::ffff:10.244.0.0/112", "10.244.0.0/16"), ("::ffff:0a14:0/112", "10.20.0.0/16")):
            with self.subTest(entry=entry):
                self.assertEqual(app_env(*sets("config.internalRoutesTrustedCidrs=" + entry))["INTERNAL_ROUTES_TRUSTED_CIDRS"], want)
        for entry in ("::ffff:8.8.8.0/120", "::ffff:10.0.0.0/64", "::ffff:10.0.0.0/96"):
            with self.subTest(refused=entry):
                render_error(*sets("config.internalRoutesTrustedCidrs=" + entry))

    def test_an_uppercase_scheme_is_the_same_endpoint(self) -> None:
        """The service reads the scheme case-insensitively, so the chart does too."""
        _, env = parsing_pod(*ON, *sets("parsing.nodeEndpoint=HTTPS://node.internal:8443"))
        self.assertEqual(env["PIPESHUB_NODE_ENDPOINT"].lower(), "https://node.internal:8443")

    def test_the_node_endpoint_is_not_an_extra_env_entry(self) -> None:
        """An entry after the chart's own would win at the kubelet while the chart validated, and chose the egress rule
        for, another value; so the name is reserved to parsing.nodeEndpoint."""
        for value in ("", "http://other:3001"):
            with self.subTest(value=value):
                err = render_error(*ON, "--set-json", 'parsing.extraEnv=[{"name":"PIPESHUB_NODE_ENDPOINT","value":"%s"}]' % value)
                self.assertIn("parsing.nodeEndpoint", err)


EKS = (
    "-f", str(CHART / "values-eks.yaml"),
    "--set", "secretManagement.existingSecrets.enabled=true",
    "--set", "secretManagement.existingSecrets.appSecretName=pipeshub-ai-secrets",
    "--set", "config.frontendPublicUrl=https://pipeshub.example.com",
    "--set", "config.allowedOrigins=https://pipeshub.example.com",
)
# Each shipped preset as its install command gives it (README, deployment/helm/aws/install.sh: a new release is hardened).
LOCAL = ("-f", str(CHART / "values-local.yaml"), "--set", "hardened=true")
EKS_PRESETS = {
    "eks": (*EKS, "--set", "hardened=true"),
    "eks-single-az": (*EKS, "-f", str(CHART / "values-eks-single-az.yaml"), "--set", "hardened=true"),
    "eks-kind": (*EKS, "-f", str(CHART.parent / "tests" / "values-eks-kind.yaml")),
}


@unittest.skipUnless(shutil.which("helm"), "helm is not on PATH")
class ParsingPresets(unittest.TestCase):
    """parsing.enabled=true on each shipped preset: the local preset renders in deny mode, trusting its pod network behind
    its network policy; the EKS presets admit every source on 3001 (the ALB targets pod IPs), so they trust no pod network
    and the render says what to set. Without parsing no preset trusts anything."""

    def test_the_local_preset_renders_parsing_in_deny_mode(self) -> None:
        env = app_env(*LOCAL, "--set", "parsing.enabled=true")
        self.assertEqual(env["INTERNAL_ROUTES_PUBLIC_ACCESS"], "")
        self.assertEqual(env["INTERNAL_ROUTES_TRUSTED_CIDRS"], "10.244.0.0/16,10.42.0.0/16")
        self.assertEqual(env["INTERNAL_ROUTES_TRUSTED_PATHS"], "/api/v1/document/internal/paid-results/")

    def test_an_eks_preset_is_told_what_to_set(self) -> None:
        for name, args in EKS_PRESETS.items():
            with self.subTest(preset=name):
                err = render_error(*args, "--set", "parsing.enabled=true")
                self.assertIn(NO_CIDRS, err)
                self.assertIn(REMEDY, err)
                # Trusting the VPC as it stands is refused too: its 3001 rule admits every source.
                err = render_error(*args, *sets("parsing.enabled=true", "parsing.podCidrs=192.168.0.0/16"))
                self.assertIn(OPEN_RULE, err)
                app_env(*args, *sets("parsing.enabled=true", "config.internalRoutesPublicAccess=log"))

    def test_without_parsing_a_preset_trusts_no_pod_network(self) -> None:
        for name, args in {"local": LOCAL, **EKS_PRESETS}.items():
            with self.subTest(preset=name):
                env = app_env(*args)
                self.assertEqual(env["INTERNAL_ROUTES_TRUSTED_CIDRS"], "")
                self.assertNotIn("INTERNAL_ROUTES_TRUSTED_PATHS", env)

    def test_a_compatibility_release_is_told_what_to_set(self) -> None:
        # hardened=false leaves network policy off on the local preset: its pod network is not trusted without one.
        args = [a if a != "hardened=true" else "hardened=false" for a in LOCAL]
        err = render_error(*args, "--set", "parsing.enabled=true")
        self.assertIn(NO_NP, err)
        self.assertIn(REMEDY, err)

if __name__ == "__main__":
    unittest.main()
