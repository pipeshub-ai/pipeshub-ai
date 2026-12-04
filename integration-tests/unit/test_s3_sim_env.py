"""connectors/s3_sim.env names the account the S3 simulator seeds, at the address the compose file publishes.

The env file is what the test process signs with and looks for; seed.py is what
the simulator holds (deployment/docker-compose/integration/s3-sim/). A value changed in one and
not the other shows up here rather than as a confusing AccessDenied in the s3 suite.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import urlparse

import yaml
from connector_lifecycle import RESOURCE_NAME

if TYPE_CHECKING:
    from types import ModuleType

REPO = Path(__file__).resolve().parents[2]
ENV_FILE = REPO / "integration-tests" / "connectors" / "s3_sim.env"
SIM_DIR = REPO / "deployment" / "docker-compose" / "integration" / "s3-sim"
COMPOSE = REPO / "deployment" / "docker-compose" / "integration" / "docker-compose.integration.s3-sim.yml"


def _env() -> dict[str, str]:
    values = {}
    for raw in ENV_FILE.read_text().splitlines():
        line = raw.strip()
        if line and not line.startswith("#"):
            name, _, value = line.partition("=")
            values[name] = value
    return values


def _seed() -> ModuleType:
    spec = importlib.util.spec_from_file_location("s3_sim_seed", SIM_DIR / "seed.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_env_signs_with_the_seeded_user_and_names_its_buckets_and_role() -> None:
    env, seed = _env(), _seed()
    assert (env["S3_ACCESS_KEY"], env["S3_SECRET_KEY"]) == (seed.ACCESS_KEY_ID, seed.SECRET_ACCESS_KEY)
    assert env["S3_REGION"] == seed.REGION
    assert env["S3_SECOND_TEST_BUCKET"] == seed.SECOND_BUCKET
    assert env["S3_UNREADABLE_BUCKET"] == seed.DENIED_BUCKET
    assert (env["S3_ROLE_ARN"], env["S3_EXTERNAL_ID"]) == (seed.ROLE_ARN, seed.EXTERNAL_ID)


def test_the_shared_test_bucket_is_seeded() -> None:
    # Tests never create buckets: the one every S3 test syncs must exist from the start.
    assert _seed().MAIN_BUCKET == RESOURCE_NAME


def test_env_reaches_the_published_port_and_the_connector_the_service() -> None:
    compose = yaml.safe_load(COMPOSE.read_text())
    sim = compose["services"]["s3-sim"]
    (port,) = sim["ports"]
    host_ip, host_port, container_port = port.split(":")
    assert urlparse(_env()["S3_TEST_ENDPOINT_URL"]) == urlparse(f"http://{host_ip}:{host_port}")
    assert f"S3_CONNECTOR_ENDPOINT_URL=http://s3-sim:{container_port}" in compose["services"]["pipeshub-ai"]["environment"]


def test_the_simulator_image_is_pinned_by_digest() -> None:
    image = yaml.safe_load(COMPOSE.read_text())["services"]["s3-sim"]["image"]
    assert "@sha256:" in image, image
