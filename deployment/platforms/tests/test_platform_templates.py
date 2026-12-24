"""What every platform template must hold. Run from the repository root:

python3 -m unittest discover -s deployment/platforms/tests
"""

import json
import os
import re
import shutil
import subprocess
import sys
import unittest
from pathlib import Path

import yaml

HERE = Path(__file__).resolve().parents[1]
COMPOSE_FILES = ("compose.yaml", "coolify/pipeshub.yaml", "dokploy/docker-compose.yml")
APP = "pipeshub"

# Images that can be pulled without a build, by index digest; each has amd64 and arm64. Redis keeps the digest the
# repository's other files pin, which is older than what its tag serves.
PUBLISHED = {
    "pipeshubai/pipeshub-ai:1.3.0-slim@sha256:7c3bac5a294e32809c74bd7564dd72b9061b7072628e0cbc5e1f5050a4248b7b",
    "mongo:8.0.17@sha256:9814652e33f0cf8b9fddea8b46dfc9d8e19b130dcfdd7b510ca58bb0d40c8b71",
    "redis:7.4.12-bookworm@sha256:2e3eb11462c4e3759e6972678dd051d150ff54b1e60714b3c33b701260172a90",
    "qdrant/qdrant:v1.15@sha256:0fb8897412abc81d1c0430a899b9a81eb8328aa634e7242d1bc804c1fe8fe863",
    "neo4j:5.26.0@sha256:5a015e53de1895e7eee1574ae0325cf8c4b89587222778108c594bdd45a474b5",
}
# Where each service keeps what must outlive the container.
DATA_MOUNTS = {
    APP: {
        "pipeshub-data:/data/pipeshub",
        "pipeshub-files:/root/.local",
        "pipeshub-models:/root/.cache/huggingface",
    },
    "pipeshub-mongodb": {"mongodb-data:/data/db"},
    "pipeshub-redis": {"redis-data:/data"},
    "pipeshub-qdrant": {"qdrant-data:/qdrant/storage"},
    "pipeshub-neo4j": {"neo4j-data:/data", "neo4j-logs:/logs"},
}
# Pinned whole: a check that always passes would still look like a health check.
HEALTH_CHECKS = {
    APP: [
        "CMD-SHELL",
        "curl -sf http://localhost:3000/api/v1/health/services -o /tmp/hc.json && "
        'python3 -c "import json,sys; s=json.load(open(\'/tmp/hc.json\')).get(\'services\') or {}; '
        "sys.exit(0 if all(s.get(k)=='healthy' for k in ('query','connector','indexing','docling')) else 1)\"",
    ],
    "pipeshub-mongodb": ["CMD", "mongosh", "--quiet", "--norc", "--eval", "db.adminCommand('ping')"],
    "pipeshub-redis": ["CMD-SHELL", "redis-cli ping | grep -q PONG"],
    "pipeshub-qdrant": ["CMD-SHELL", "bash -c ':> /dev/tcp/127.0.0.1/6333' || exit 1"],
    "pipeshub-neo4j": ["CMD-SHELL", "wget --no-verbose --tries=1 --spider http://localhost:7474 || exit 1"],
}
SECRET_NAME = re.compile(r"PASSWORD|SECRET_KEY|API_KEY|TOKEN|_AUTH$|REDISCLI_AUTH")
# The user's own credentials, needed only for the Slack bot: passed through, and empty unless set.
OPTIONAL_SECRETS = ("BOT_TOKEN", "SLACK_SIGNING_SECRET")
FORBIDDEN_KEYS = (
    "build",
    "profiles",
    "privileged",
    "cap_add",
    "devices",
    "network_mode",
    "pid",
    "ipc",
    "userns_mode",
    "container_name",
    "networks",
    "extends",
    "env_file",
)


def load(name):
    return yaml.safe_load((HERE / name).read_text())


def environment(service):
    env = service.get("environment", {})
    if isinstance(env, list):
        return dict(item.split("=", 1) if "=" in item else (item, None) for item in env)
    return env


class TemplateRules(unittest.TestCase):
    def services(self):
        for name in COMPOSE_FILES:
            for service_name, service in load(name)["services"].items():
                with self.subTest(file=name, service=service_name):
                    yield name, service_name, service

    def test_only_published_pinned_images_and_no_build(self):
        for _, _, service in self.services():
            self.assertIn(service["image"], PUBLISHED)
            self.assertNotIn("pull_policy", service)

    def test_no_forbidden_keys_or_reset_tags(self):
        for _, _, service in self.services():
            self.assertEqual([k for k in FORBIDDEN_KEYS if k in service], [])
        for name in COMPOSE_FILES:
            self.assertNotIn("!reset", (HERE / name).read_text())
            self.assertNotIn("!override", (HERE / name).read_text())

    def test_volumes_are_named_never_bind_mounts(self):
        for name, _, service in self.services():
            declared = load(name)["volumes"]
            for volume in service.get("volumes", []):
                source = volume.split(":", 1)[0]
                self.assertIn(source, declared, f"{volume} is not a named volume")

    def test_data_is_kept_on_volumes(self):
        for name in COMPOSE_FILES:
            services = load(name)["services"]
            self.assertEqual(set(services), set(DATA_MOUNTS), name)
            for service_name, service in services.items():
                with self.subTest(file=name, service=service_name):
                    self.assertEqual(set(service.get("volumes", [])), DATA_MOUNTS[service_name])

    def test_nothing_is_read_from_the_host(self):
        for name in COMPOSE_FILES:
            with self.subTest(file=name):
                self.assertLessEqual(set(load(name)), {"x-logging", "services", "volumes"})

    def test_every_store_requires_the_password_the_app_sends(self):
        for name in COMPOSE_FILES:
            with self.subTest(file=name):
                services = load(name)["services"]
                app = environment(services[APP])
                secret = {key: app[key] for key in ("REDIS_PASSWORD", "QDRANT_API_KEY", "NEO4J_PASSWORD")}
                mongo = environment(services["pipeshub-mongodb"])["MONGO_INITDB_ROOT_PASSWORD"]
                self.assertIn(f":{mongo}@pipeshub-mongodb:", app["MONGO_URI"])
                command = services["pipeshub-redis"]["command"]
                self.assertEqual(command[command.index("--requirepass") + 1], secret["REDIS_PASSWORD"])
                qdrant = environment(services["pipeshub-qdrant"])["QDRANT__SERVICE__API_KEY"]
                self.assertEqual(qdrant, secret["QDRANT_API_KEY"])
                neo4j = environment(services["pipeshub-neo4j"])["NEO4J_AUTH"]
                self.assertEqual(neo4j, f"neo4j/{secret['NEO4J_PASSWORD']}")

    def test_host_model_servers_stay_reachable(self):
        for name in COMPOSE_FILES:
            with self.subTest(file=name):
                app = load(name)["services"][APP]
                self.assertIn("host.docker.internal:host-gateway", app["extra_hosts"])
                self.assertEqual(environment(app)["OLLAMA_API_URL"], "http://host.docker.internal:11434")

    def test_no_docker_socket_or_unconfined_profile(self):
        for name, _, service in self.services():
            text = json.dumps(service)
            self.assertNotIn("docker.sock", text)
            self.assertNotIn("unconfined", text)
            self.assertIn("no-new-privileges:true", service["security_opt"])
        for name in COMPOSE_FILES:
            env = environment(load(name)["services"][APP])
            self.assertEqual(env["SANDBOX_MODE"], "")

    def test_every_service_limits_logs_and_has_a_health_check(self):
        for _, _, service in self.services():
            options = service["logging"]["options"]
            self.assertTrue(options["max-size"])
            self.assertTrue(options["max-file"])
            self.assertNotIn("disable", service["healthcheck"])
            self.assertEqual(service["restart"], "always")

    def test_health_checks_probe_their_service(self):
        for _, service_name, service in self.services():
            self.assertEqual(service["healthcheck"]["test"], HEALTH_CHECKS[service_name])

    def test_every_host_the_app_calls_exists(self):
        for name in COMPOSE_FILES:
            services = load(name)["services"]
            known = set(services) | {"localhost", "host.docker.internal"}
            for key, value in environment(services[APP]).items():
                # The public address is the user's, filled in by a variable.
                if not re.search(r"_(URI|URL|HOST|BACKEND)$", key) or value.startswith("${"):
                    continue
                with self.subTest(file=name, variable=key):
                    host = re.split(r"[:/?]", value.split("://")[-1].rsplit("@", 1)[-1])[0]
                    self.assertIn(host, known)

    def test_only_the_web_port_is_exposed(self):
        for name, service_name, service in self.services():
            ports = service.get("ports", []) + service.get("expose", [])
            if service_name != APP:
                self.assertEqual(ports, [])
            elif name == "compose.yaml":
                self.assertEqual(ports, ["${APP_BIND_ADDRESS:-127.0.0.1}:${APP_PORT:-3000}:3000"])
            elif name.startswith("dokploy"):
                self.assertEqual(ports, ["3000"])
            else:
                self.assertEqual(ports, [])
                self.assertIn("SERVICE_URL_PIPESHUB_3000", environment(service))

    def test_no_default_or_literal_secret(self):
        for name, _, service in self.services():
            for key, value in environment(service).items():
                if key in OPTIONAL_SECRETS:
                    self.assertEqual(value, "${%s:-}" % key)
                    continue
                if not SECRET_NAME.search(key):
                    continue
                if name == "coolify/pipeshub.yaml":
                    pattern = r"(neo4j/)?\$\{SERVICE_PASSWORD_(64_)?[A-Z0-9]+\}"
                else:
                    pattern = r"(neo4j/)?\$\{[A-Z0-9_]+:\?[^}]+\}"
                self.assertRegex(str(value), rf"^{pattern}$", key)
            text = json.dumps(service)
            # Secrets inside connection strings and commands: required, never `:-` defaults.
            for optional in OPTIONAL_SECRETS:
                text = text.replace("${%s:-}" % optional, "")
            self.assertIsNone(re.search(r"\$\{[A-Z0-9_]*(PASSWORD|SECRET|TOKEN|API_KEY)[A-Z0-9_]*:?-", text))
        for name in COMPOSE_FILES:
            env = environment(load(name)["services"][APP])
            for key in ("MONGO_URI", "REDIS_URL"):
                self.assertRegex(env[key], r"://[a-z]*:\$\{[^}]+\}@", key)

    def test_the_setup_token_is_required(self):
        value = environment(load("compose.yaml")["services"][APP])["PIPESHUB_SETUP_TOKEN"]
        self.assertTrue(value.startswith("${PIPESHUB_SETUP_TOKEN:?"), value)


class Generated(unittest.TestCase):
    def test_generated_files_match_the_source(self):
        result = subprocess.run([sys.executable, str(HERE / "generate.py"), "--check"], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_dokploy_fills_every_required_variable(self):
        required = set(re.findall(r"\$\{([A-Z0-9_]+):\?", (HERE / "dokploy/docker-compose.yml").read_text()))
        toml = (HERE / "dokploy/template.toml").read_text()
        filled = set(re.findall(r"^([A-Z0-9_]+) =", toml.split("[config.env]")[1], re.M))
        self.assertEqual(required - filled, set())

    def test_portainer_asks_for_every_required_variable_without_a_default(self):
        required = set(re.findall(r"\$\{([A-Z0-9_]+):\?", (HERE / "compose.yaml").read_text()))
        template = json.loads((HERE / "portainer/templates.json").read_text())["templates"][0]
        asked = {e["name"]: e for e in template["env"]}
        self.assertEqual(required - set(asked), set())
        self.assertEqual([n for n in required if "default" in asked[n]], [])
        self.assertTrue((HERE.parents[1] / template["repository"]["stackfile"]).is_file())


class ComposeConfig(unittest.TestCase):
    def test_every_variant_passes_docker_compose_config(self):
        if not shutil.which("docker"):
            if os.environ.get("CI"):
                self.fail("docker is required in CI")
            self.skipTest("docker is not installed")
        for name in COMPOSE_FILES:
            with self.subTest(file=name):
                text = (HERE / name).read_text()
                values = {v: "abcdefgh12345678" for v in re.findall(r"\$\{([A-Z0-9_]+)", text)}
                env = {"PATH": os.environ["PATH"], "HOME": os.environ.get("HOME", "/"), **values}
                env.update(APP_BIND_ADDRESS="127.0.0.1", APP_PORT="3000", APP_MEMORY_LIMIT="8G")
                env.update(QDRANT_MEMORY_LIMIT="4G", LOG_LEVEL="info", TRUST_PROXY="1", PIPESHUB_SKIP_SLACKBOT="true")
                command = ["docker", "compose", "--env-file", os.devnull, "-f", str(HERE / name), "config", "-q"]
                result = subprocess.run(command, capture_output=True, text=True, env=env)
                self.assertEqual(result.returncode, 0, result.stderr)

    def test_a_missing_secret_stops_the_deployment(self):
        if not shutil.which("docker"):
            self.skipTest("docker is not installed")
        command = ["docker", "compose", "--env-file", os.devnull, "-f", str(HERE / "compose.yaml"), "config", "-q"]
        env = {"PATH": os.environ["PATH"], "HOME": os.environ.get("HOME", "/")}
        result = subprocess.run(command, capture_output=True, text=True, env=env)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("set ", result.stderr)


if __name__ == "__main__":
    unittest.main()
