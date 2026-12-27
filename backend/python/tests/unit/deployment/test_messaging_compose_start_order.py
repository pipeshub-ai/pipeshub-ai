"""Kafka of the messaging integration compose file starts only once ZooKeeper is healthy.

Kafka's start script waits 40 s for ZooKeeper and then exits, and the container stays down; a runner that is slow to start ZooKeeper made
the `messaging · kafka` job fail in its start step. `tests/integration/messaging/check_start_order.sh` shows it against a ZooKeeper that
starts 55 s late (needs Docker); this test pins the two lines that make it pass.
"""

from pathlib import Path

import yaml

COMPOSE = Path(__file__).resolve().parents[5] / "deployment/docker-compose/integration/docker-compose.integration.messaging.yml"


def _services() -> dict:
    return yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))["services"]


def test_kafka_waits_for_zookeeper_to_be_healthy() -> None:
    depends_on = _services()["kafka-messaging-it"]["depends_on"]
    assert isinstance(depends_on, dict), "a plain list of services waits only for the container to start"
    assert depends_on["zookeeper-messaging-it"] == {"condition": "service_healthy"}


def test_zookeeper_reports_when_it_accepts_connections() -> None:
    health = _services()["zookeeper-messaging-it"]["healthcheck"]
    assert "zk-ready" in " ".join(health["test"])
    assert health["retries"] * _seconds(health["interval"]) > 60, "the probe outlasts a slow runner, not only Kafka's 40 s"


def _seconds(value: str) -> int:
    return int(value.rstrip("s"))


def test_the_start_order_script_finds_the_compose_file_it_brings_up() -> None:
    """``check_start_order.sh`` builds the compose path from its own directory; a wrong number of parent directories makes it fail before it
    starts a broker."""
    import re

    script = COMPOSE.parents[3] / "backend/python/tests/integration/messaging/check_start_order.sh"
    path = re.search(r"^compose=\$here/(\S+)$", script.read_text(encoding="utf-8"), re.MULTILINE)
    assert path is not None
    assert (script.parent / path.group(1)).resolve() == COMPOSE
