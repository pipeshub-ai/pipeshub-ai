"""connectors/s3_sim.env and cloudflare_r2_sim.env name what the simulator's fixture file declares, at the address the compose files publish.

The env files are what the test process signs with and looks for; s3-sim/fixtures.yaml and
the seeder are what the simulator holds once the suites' fixtures ran. A value changed in one and not the
other shows up here rather than as a confusing AccessDenied in the s3 or cloudflare_r2 suite.
"""

from __future__ import annotations

import re
from pathlib import Path
from urllib.parse import urlparse

import yaml
from connector_lifecycle import RESOURCE_NAME
from connectors import s3_sim_seed as seed

REPO = Path(__file__).resolve().parents[2]
CONNECTORS = REPO / "integration-tests" / "connectors"
IT_COMPOSE = REPO / "deployment" / "docker-compose" / "integration"
S3_COMPOSE = IT_COMPOSE / "docker-compose.integration.s3-sim.yml"
FIXTURES = yaml.safe_load((IT_COMPOSE / "s3-sim" / "fixtures.yaml").read_text())
R2_COMPOSE = IT_COMPOSE / "docker-compose.integration.r2-sim.yml"


def _env(name: str) -> dict[str, str]:
    values = {}
    for raw in (CONNECTORS / name).read_text().splitlines():
        line = raw.strip()
        if line and not line.startswith("#"):
            key, _, value = line.partition("=")
            values[key] = value
    return values


def _account(account_id: str) -> dict:
    (account,) = [a for a in FIXTURES["accounts"] if a["id"] == account_id]
    return account


def test_s3_env_names_the_fixture_key_role_and_buckets() -> None:
    env = _env("s3_sim.env")
    account_id = env["S3_ROLE_ARN"].split(":")[4]
    account = _account(account_id)
    (user,) = [p for p in account["principals"] if p["access_key"] == env["S3_ACCESS_KEY"]]
    assert user["secret"] == env["S3_SECRET_KEY"]
    user_arn = f"arn:aws:iam::{account_id}:user/{user['name']}"
    # s3_assume_role_test.py assumes the role with the suite's key and external id.
    (role,) = [r for r in account["roles"] if env["S3_ROLE_ARN"] == f"arn:aws:iam::{account_id}:role/{r['name']}"]
    assert user_arn in role["trust"]
    assert role["external_id"] == env["S3_EXTERNAL_ID"]
    buckets = {b["name"]: b for b in account["buckets"]}
    assert set(buckets) == {seed.MAIN_BUCKET, seed.SECOND_BUCKET, seed.DENIED_BUCKET, seed.CORPUS_BUCKET}
    assert buckets[seed.CORPUS_BUCKET]["region"] == seed.CORPUS_REGION
    assert env["S3_REGION"] == seed.REGION
    assert env["S3_SECOND_TEST_BUCKET"] == seed.SECOND_BUCKET
    assert env["S3_UNREADABLE_BUCKET"] == seed.DENIED_BUCKET
    # Listed but refused for the suite's key: a Deny on it, not on everyone.
    (deny,) = buckets[seed.DENIED_BUCKET]["policy"]["Statement"]
    assert deny["Effect"] == "Deny" and deny["Principal"] == {"AWS": user_arn}


def test_the_shared_test_bucket_is_declared() -> None:
    # Tests never create buckets: the one every S3 test syncs must be in the fixture file.
    assert seed.MAIN_BUCKET == RESOURCE_NAME


def test_the_simulator_loads_only_the_fixture_file() -> None:
    sim = yaml.safe_load(S3_COMPOSE.read_text())["services"]["s3-sim"]
    env = sim["environment"]
    assert (env["CONNSIM_S3_BUCKETS"], env["CONNSIM_S3_OBJECTS"]) == ("0", "0")
    (volume,) = sim["volumes"]
    source, target, _ = volume.split(":")
    assert target == env["CONNSIM_S3_FIXTURES"]
    assert (S3_COMPOSE.parent / source).resolve() == (IT_COMPOSE / "s3-sim" / "fixtures.yaml").resolve()


def test_r2_env_names_the_fixture_buckets_and_the_fronted_account() -> None:
    env = _env("cloudflare_r2_sim.env")
    # "r2" is the simulator's alias for the seed's R2 account, the one the front answers for.
    buckets = {b["name"]: b.get("jurisdiction") for b in _account("r2")["buckets"]}
    assert buckets == {env["R2_TEST_BUCKET"]: None, env["R2_SECOND_TEST_BUCKET"]: None, env["R2_EU_TEST_BUCKET"]: "eu"}
    account = env["R2_ACCOUNT_ID"]
    aliases = yaml.safe_load(R2_COMPOSE.read_text())["services"]["r2-tls"]["networks"]["default"]["aliases"]
    assert sorted(aliases) == sorted([f"{account}.r2.cloudflarestorage.com", f"{account}.eu.r2.cloudflarestorage.com"])
    assert re.search(rf"^account={account}$", (IT_COMPOSE / "r2-sim" / "make-certs.sh").read_text(), re.M)
    assert (IT_COMPOSE / "r2-sim" / "nginx.conf").read_text().count(f"server_name {account}.") == 2


def test_env_reaches_the_published_port_and_the_connector_the_service() -> None:
    for compose_file, env_name, var in ((S3_COMPOSE, "s3_sim.env", "S3_TEST_ENDPOINT_URL"),
                                        (R2_COMPOSE, "cloudflare_r2_sim.env", "R2_SIM_ENDPOINT")):
        sim = yaml.safe_load(compose_file.read_text())["services"]["s3-sim"]
        (port,) = sim["ports"]
        host_ip, host_port, _ = port.split(":")
        assert urlparse(_env(env_name)[var]) == urlparse(f"http://{host_ip}:{host_port}"), compose_file.name
    compose = yaml.safe_load(S3_COMPOSE.read_text())
    (port,) = compose["services"]["s3-sim"]["ports"]
    assert f"S3_CONNECTOR_ENDPOINT_URL=http://s3-sim:{port.split(':')[2]}" in compose["services"]["pipeshub-ai"]["environment"]


def test_both_overrides_define_the_same_simulator() -> None:
    # Listed together, compose merges the two s3-sim services; they must not disagree.
    s3 = yaml.safe_load(S3_COMPOSE.read_text())["services"]["s3-sim"]
    r2 = yaml.safe_load(R2_COMPOSE.read_text())["services"]["s3-sim"]
    for key in ("image", "command", "environment", "ports", "volumes"):
        assert s3[key] == r2[key], key
