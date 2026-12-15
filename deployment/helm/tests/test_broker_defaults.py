"""Run: python3 -m unittest discover -s deployment/helm/tests -p 'test_*.py'  (needs helm on PATH; check_chart.sh runs it)

Every preset installs the slim app image and uses Redis Streams as the message broker (no Kafka or ZooKeeper pods).
The local preset's broker, the broker-type validation and the refusal to move a Kafka release are pinned in
test_local_preset_broker.py.

Redis then holds queued work, so it must refuse writes when full rather than evict entries, and stop below its
container limit: the bundled Redis had a 192Mi limit and no maxmemory, so a backlog got it OOM-killed and replaying
its append-only file at start filled it again. Each preset sets both.
"""

from __future__ import annotations

import re
import shutil
import subprocess
import unittest
from typing import Any

import yaml

from test_node_logging import CHART, SECRETS

APP = "ci-pipeshub-ai"
APP_VERSION = yaml.safe_load((CHART / "Chart.yaml").read_text())["appVersion"]
REPO = yaml.safe_load((CHART / "values.yaml").read_text())["image"]["repository"]
PRESETS = {
    "values.yaml": [],
    "values-local.yaml": ["-f", str(CHART / "values-local.yaml")],
    "values-cloud.yaml": ["-f", str(CHART / "values-cloud.yaml")],
    "values-eks.yaml": ["-f", str(CHART / "values-eks.yaml"), "-f", str(CHART.parent / "tests" / "values-eks-kind.yaml")],
}
UNITS = {"": 1, "b": 1, "kb": 1024, "mb": 2**20, "gb": 2**30, "k": 1000, "m": 10**6, "g": 10**9}
K8S_UNITS = {"Ki": 2**10, "Mi": 2**20, "Gi": 2**30}


def render(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["helm", "template", "ci", str(CHART), *SECRETS, *args], capture_output=True, text=True,
                          timeout=120, check=False)


def docs(*args: str) -> list[dict[str, Any]]:
    done = render(*args)
    assert done.returncode == 0, done.stderr
    return [d for d in yaml.safe_load_all(done.stdout) if d]


def app_env(rendered: list[dict[str, Any]]) -> dict[str, Any]:
    app = next(d for d in rendered if d["kind"] == "Deployment" and d["metadata"]["name"] == APP)
    container = next(c for c in app["spec"]["template"]["spec"]["containers"] if c["name"] == "pipeshub-ai")
    return {"image": container["image"], **{e["name"]: e.get("value") for e in container["env"]}}


def bytes_of(quantity: str) -> int:
    number, unit = re.fullmatch(r"(\d+)([A-Za-z]*)", quantity).groups()
    return int(number) * K8S_UNITS[unit]


def redis_maxmemory(conf: str) -> tuple[int, str]:
    size = re.search(r"(?m)^\s*maxmemory\s+(\d+)([a-zA-Z]*)\s*$", conf)
    policy = re.search(r"(?m)^\s*maxmemory-policy\s+(\S+)\s*$", conf)
    assert size and policy, conf
    return int(size.group(1)) * UNITS[size.group(2).lower()], policy.group(1)


@unittest.skipUnless(shutil.which("helm"), "helm is not on PATH")
class SlimAndRedisByDefault(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        subprocess.run(["helm", "dependency", "build", str(CHART)], check=True, capture_output=True)

    def test_every_preset_uses_redis_streams_and_runs_no_kafka(self) -> None:
        for preset, args in PRESETS.items():
            with self.subTest(preset=preset):
                rendered = docs(*args)
                self.assertEqual(app_env(rendered)["MESSAGE_BROKER"], "redis")
                names = {d["metadata"]["name"] for d in rendered if d["kind"] == "StatefulSet"}
                self.assertFalse({f"{APP}-kafka", f"{APP}-zookeeper"} & names, names)

    def test_every_preset_runs_the_slim_image(self) -> None:
        expected = {
            "values.yaml": f"{REPO}:{APP_VERSION}-slim",
            "values-local.yaml": f"{REPO}:slim",
            "values-cloud.yaml": f"{REPO}:{APP_VERSION}-slim",
        }
        for preset, image in expected.items():
            with self.subTest(preset=preset):
                self.assertEqual(app_env(docs(*PRESETS[preset]))["image"], image)
        self.assertTrue(app_env(docs(*PRESETS["values-eks.yaml"]))["image"].endswith("-slim"))

    def test_the_full_image_and_a_set_tag_are_one_value_away(self) -> None:
        self.assertEqual(app_env(docs("--set", "image.variant="))["image"], f"{REPO}:{APP_VERSION}")
        self.assertEqual(app_env(docs("--set", "image.tag=9.9.9"))["image"], f"{REPO}:9.9.9")
        done = render("--set", "image.variant=tiny")
        self.assertNotEqual(done.returncode, 0)
        self.assertIn('image.variant "tiny"', done.stderr)

    def test_kafka_is_still_one_value_away(self) -> None:
        rendered = docs(*PRESETS["values-local.yaml"], "--set", "messageBroker.type=kafka")
        self.assertEqual(app_env(rendered)["MESSAGE_BROKER"], "kafka")
        names = {d["metadata"]["name"] for d in rendered if d["kind"] == "StatefulSet"}
        self.assertLessEqual({f"{APP}-kafka", f"{APP}-zookeeper"}, names)

    def test_the_bundled_redis_refuses_writes_below_its_limit_instead_of_evicting(self) -> None:
        for preset in ("values.yaml", "values-local.yaml", "values-cloud.yaml"):
            with self.subTest(preset=preset):
                rendered = docs(*PRESETS[preset])
                conf = next(d for d in rendered if d["kind"] == "ConfigMap"
                            and d["metadata"]["name"] == "ci-redis-configuration")["data"]["redis.conf"]
                maxmemory, policy = redis_maxmemory(conf)
                self.assertEqual(policy, "noeviction")
                for sts in (d for d in rendered if d["kind"] == "StatefulSet" and d["metadata"]["name"].startswith("ci-redis-")):
                    redis = next(c for c in sts["spec"]["template"]["spec"]["containers"] if c["name"] == "redis")
                    limit = bytes_of(redis["resources"]["limits"]["memory"])
                    # The append-only file rewrite forks; the child's copied pages count against the same limit.
                    self.assertLessEqual(maxmemory, limit * 0.6, sts["metadata"]["name"])
                for module in ("redisearch.so", "rejson.so"):
                    self.assertIn(module, conf)
                self.assertRegex(conf, r"(?m)^appendonly yes$")


@unittest.skipUnless(shutil.which("helm"), "helm is not on PATH")
class RedisBrokerMustNotEvict(unittest.TestCase):
    """With Redis as the broker, a policy that evicts drops queued stream entries: the chart refuses it."""

    EVICTS = ("--set-string", "redis.commonConfiguration=appendonly yes\nmaxmemory 100mb\nmaxmemory-policy allkeys-lru")

    def refused(self, *args: str) -> str:
        done = render(*args)
        self.assertNotEqual(done.returncode, 0, "rendered")
        return done.stderr

    def test_every_preset_renders(self) -> None:
        for preset, args in PRESETS.items():
            with self.subTest(preset=preset):
                self.assertEqual(render(*args).returncode, 0)

    def test_an_evicting_override_is_refused_naming_the_value_and_the_fix(self) -> None:
        for preset in ("values.yaml", "values-local.yaml", "values-cloud.yaml"):
            with self.subTest(preset=preset):
                err = self.refused(*PRESETS[preset], *self.EVICTS)
                self.assertIn('"allkeys-lru"', err)
                self.assertIn("noeviction", err)
                self.assertIn("--reset-then-reuse-values", err)

    def test_the_override_renders_when_kafka_is_the_broker(self) -> None:
        self.assertEqual(render("--set", "messageBroker.type=kafka", *self.EVICTS).returncode, 0)

    def test_the_last_policy_wins_wherever_it_is_set(self) -> None:
        # Each case has a valid maxmemory, so the refusal is the policy under test and nothing else.
        for args, policy in (
            (("--set-string", "redis.master.configuration=maxmemory 100mb\nmaxmemory-policy allkeys-lfu"), "allkeys-lfu"),
            (("--set", "redis.master.extraFlags={--maxmemory 100mb,--maxmemory-policy allkeys-random}"), "allkeys-random"),
            (("--set-string", "redis.commonConfiguration=maxmemory 100mb\nmaxmemory-policy noeviction\nmaxmemory-policy volatile-lru"), "volatile-lru"),
        ):
            with self.subTest(args=args[-1]):
                err = self.refused(*args)
                self.assertIn(f'maxmemory-policy is "{policy}"', err)
        # any case, and a comment is not a setting
        self.assertEqual(render("--set-string", "redis.commonConfiguration=maxmemory 100mb\n# maxmemory-policy allkeys-lru\nmaxmemory-policy NOEVICTION").returncode, 0)

    def test_the_replica_role_is_checked_and_a_standalone_has_none(self) -> None:
        for preset in ("values.yaml", "values-cloud.yaml"):
            with self.subTest(preset=preset):
                err = self.refused(*PRESETS[preset], "--set-string", "redis.replica.configuration=maxmemory-policy allkeys-lru")
                self.assertIn("replica's maxmemory-policy", err)
        self.assertEqual(render("--set", "redis.architecture=standalone", "--set-string",
                                "redis.replica.configuration=maxmemory-policy allkeys-lru").returncode, 0)

    def test_every_extra_flag_is_read_so_a_flag_and_its_value_may_be_two_items(self) -> None:
        for flags in ("{--maxmemory-policy,allkeys-lru}", "{--appendonly yes,--maxmemory-policy,volatile-ttl}",
                      "{--maxmemory-policy allkeys-lru}"):
            with self.subTest(flags=flags):
                self.assertIn("maxmemory-policy", self.refused("--set", f"redis.master.extraFlags={flags}"))
        self.assertEqual(render("--set", "redis.master.extraFlags={--maxmemory-policy,noeviction}").returncode, 0)

    def test_no_policy_line_is_redis_own_default_noeviction_and_is_accepted(self) -> None:
        self.assertEqual(render("--set-string", "redis.commonConfiguration=appendonly yes\nmaxmemory 100mb").returncode, 0)

    def test_a_missing_or_zero_maxmemory_is_refused(self) -> None:
        """Without a maxmemory a backlog grows until the pod is OOM-killed, and the append-only file refills it."""
        for args in (
            ("--set-string", "redis.commonConfiguration=appendonly yes\nmaxmemory-policy noeviction"),
            ("--set-string", "redis.commonConfiguration=appendonly yes\nmaxmemory 0"),
            ("--set", "redis.master.extraFlags={--maxmemory,0}"),
            ("--set", "redis.replica.extraFlags={--maxmemory 0}"),
            ("--set-string", "redis.master.configuration=maxmemory lots"),
            # What a plain --reuse-values upgrade renders: the earlier chart set no commonConfiguration, so the
            # subchart's own (no maxmemory, no policy) applies.
            ("--set", "redis.commonConfiguration=null"),
        ):
            with self.subTest(args=args[-1]):
                err = self.refused(*args)
                self.assertIn("maxmemory", err)
                self.assertIn("--reset-then-reuse-values", err)

    def test_a_maxmemory_above_the_pod_memory_limit_is_refused(self) -> None:
        err = self.refused("--set", "redis.master.extraFlags={--maxmemory 2gb}")  # limit 1536Mi
        self.assertIn("above its memory limit 1536Mi", err)
        self.assertIn("the replica", self.refused("--set-string", "redis.replica.configuration=maxmemory 2GB"))
        # Units as Redis reads them, any case: 1536mb is the limit exactly, 1610612736 bytes too.
        for size in ("1536mb", "1536MB", "1610612736", "1g"):
            with self.subTest(size=size):
                self.assertEqual(render("--set", f"redis.master.extraFlags={{--maxmemory {size}}}").returncode, 0)
        self.assertIn("above its memory limit", self.refused("--set", "redis.master.extraFlags={--maxmemory 1537mb}"))
        # No memory limit on the role: nothing to compare against (resources without a memory limit, or no preset).
        self.assertEqual(render("--set", "redis.master.resources.requests.memory=512Mi", "--set", "redis.master.resources.limits=null", "--set", "redis.master.extraFlags={--maxmemory 64gb}").returncode, 0)
        self.assertEqual(render("--set", "redis.master.resources=null", "--set", "redis.master.resourcesPreset=none", "--set", "redis.master.extraFlags={--maxmemory 64gb}").returncode, 0)

    def test_without_resources_the_subcharts_preset_limit_is_the_one_compared(self) -> None:
        """With no resources the subchart applies resourcesPreset (nano: a 192Mi limit), so that is the pod's limit."""
        err = self.refused("--set", "redis.master.resources=null", "--set", "redis.master.extraFlags={--maxmemory 768mb}")
        self.assertIn("above its memory limit 192Mi", err)
        err = self.refused("--set", "redis.replica.resources=null", "--set", "redis.replica.resourcesPreset=small", "--set-string", "redis.replica.configuration=maxmemory 1gb")
        self.assertIn("the replica has maxmemory 1gb, above its memory limit 768Mi", err)
        self.assertEqual(render("--set", "redis.master.resources=null", "--set", "redis.master.resourcesPreset=small", "--set", "redis.master.extraFlags={--maxmemory 700mb}").returncode, 0)

    def test_a_maxmemory_setting_beside_a_template_action_is_refused(self) -> None:
        """The subchart renders its configuration with the Redis chart and its own defaults, which this chart cannot see.
        Whatever the form (a conditional on one line or several, a block that hides an end in a comment or a string, an
        action split over lines, trim markers that join lines), a configuration that has both a template action and a
        maxmemory setting is refused as a whole, and a literal one is read."""
        persist = "{{ if .Values.master.persistence }}"
        for conf in (
            'appendonly yes\nmaxmemory {{ printf "768mb" }}\nmaxmemory-policy noeviction',
            # Renders allkeys-lru in the subchart (master.persistence is a subchart default), noeviction in this chart.
            f'appendonly yes\nmaxmemory 768mb\nmaxmemory-policy {persist}allkeys-lru{{{{ else }}}}noeviction{{{{ end }}}}',
            # Safe branch last, each branch on its own line; and the safe branch first.
            f'appendonly yes\nmaxmemory 768mb\n{persist}\nmaxmemory-policy allkeys-lru\n{{{{ else }}}}\nmaxmemory-policy noeviction\n{{{{ end }}}}',
            f'appendonly yes\nmaxmemory 768mb\n{{{{ if not .Values.master.persistence }}}}\nmaxmemory-policy noeviction\n{{{{ else }}}}\nmaxmemory-policy allkeys-lru\n{{{{ end }}}}',
            f'appendonly yes\n{persist}\nmaxmemory 64gb\n{{{{ else }}}}\nmaxmemory 768mb\n{{{{ end }}}}\nmaxmemory-policy noeviction',
            'maxmemory 768mb\nmaxmemory-policy noeviction\n{{- range .Values.master.extraFlags }}\nmaxmemory-policy allkeys-lru\n{{- end }}',
            # An end hidden in a comment or a string does not close the if.
            f'maxmemory 768mb\n{persist}\n{{{{/* {{{{ end }}}} */}}}}\nmaxmemory-policy allkeys-lru\n{{{{ else }}}}\nmaxmemory-policy noeviction\n{{{{ end }}}}',
            f'maxmemory 768mb\n{persist}\n{{{{ printf "{{{{ end }}}}" }}}}\nmaxmemory-policy allkeys-lru\n{{{{ else }}}}\nmaxmemory-policy noeviction\n{{{{ end }}}}',
            # An action split over lines, and trim markers that join the next directive onto a comment.
            f'maxmemory 768mb\n{{{{\nif .Values.master.persistence }}}}\nmaxmemory-policy allkeys-lru\n{{{{ else }}}}\nmaxmemory-policy noeviction\n{{{{ end }}}}',
            'maxmemory 768mb\nmaxmemory-policy allkeys-lru\n# {{- /* */ -}}\nmaxmemory-policy noeviction',
        ):
            with self.subTest(conf=conf):
                err = self.refused("--set-string", f"redis.commonConfiguration={conf}")
                self.assertIn("template action", err)
                self.assertIn("literal values", err)
        self.assertIn("template action", self.refused("--set-string", "redis.master.configuration=maxmemory {{ .Values.x }}"))
        self.assertEqual(render("--set-string", "redis.commonConfiguration=appendonly yes\nmaxmemory 768mb\nmaxmemory-policy noeviction").returncode, 0)

    def test_a_quoted_directive_name_is_read_as_redis_reads_it(self) -> None:
        """Redis drops the quotes around a directive name, so a quoted allkeys-lru policy is still an evicting policy."""
        err = self.refused("--set-string", 'redis.commonConfiguration=maxmemory 768mb\n"maxmemory-policy" allkeys-lru')
        self.assertIn("allkeys-lru", err)
        self.assertEqual(render("--set-string", 'redis.commonConfiguration=maxmemory 768mb\n"maxmemory-policy" noeviction').returncode, 0)

    def test_the_default_and_cloud_redis_keep_the_subcharts_ephemeral_storage_request_and_limit(self) -> None:
        for preset in ("values.yaml", "values-local.yaml", "values-cloud.yaml"):
            with self.subTest(preset=preset):
                sets = [d for d in docs(*PRESETS[preset]) if d["kind"] == "StatefulSet" and d["metadata"]["name"].startswith("ci-redis-")]
                self.assertTrue(sets)
                for sts in sets:
                    redis = next(c for c in sts["spec"]["template"]["spec"]["containers"] if c["name"] == "redis")
                    self.assertEqual(redis["resources"]["requests"]["ephemeral-storage"], "50Mi", sts["metadata"]["name"])
                    self.assertEqual(redis["resources"]["limits"]["ephemeral-storage"], "2Gi", sts["metadata"]["name"])

    def test_the_chart_owned_redis_is_checked_too(self) -> None:
        err = self.refused("-f", str(CHART / "values-eks.yaml"), "-f", str(CHART.parent / "tests" / "values-eks-kind.yaml"),
                           "--set", "redis.builtin.maxmemoryPolicy=allkeys-lru")
        self.assertIn("redis.builtin.maxmemoryPolicy", err)
        eks = ("-f", str(CHART / "values-eks.yaml"), "-f", str(CHART.parent / "tests" / "values-eks-kind.yaml"))
        self.assertIn('redis.builtin has maxmemory "0"', self.refused(*eks, "--set", "redis.builtin.maxmemory=0"))
        self.assertIn("above its memory limit 2Gi", self.refused(*eks, "--set", "redis.builtin.maxmemory=3gb",
                                                                   "--set", "redis.builtin.resources.limits.memory=2Gi"))

    def test_the_check_is_wired_into_the_deployment(self) -> None:
        text = (CHART / "templates" / "deployment.yaml").read_text()
        self.assertIn('include "pipeshub-ai.validateRedisBroker"', text)
