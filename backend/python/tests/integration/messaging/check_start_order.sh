#!/usr/bin/env bash
# Brings the messaging brokers up with a ZooKeeper that starts later than Kafka's start script is willing to wait, and fails unless Kafka is
# healthy once `up --wait` returns. Without the health gate on ZooKeeper the Kafka container exits with "Timed out waiting for connection to
# Zookeeper" and `up --wait` fails. Needs Docker; leaves nothing behind.
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd)
compose=$here/../../../../../deployment/docker-compose/integration/docker-compose.integration.messaging.yml
project=${COMPOSE_PROJECT_NAME:-messaging-start-order}
cleanup() { COMPOSE_PROJECT_NAME=$project docker compose -f "$compose" -f "$here/slow_zookeeper.compose.yml" down -v >/dev/null 2>&1 || true; }
trap cleanup EXIT
COMPOSE_PROJECT_NAME=$project docker compose -f "$compose" -f "$here/slow_zookeeper.compose.yml" up -d --wait kafka-messaging-it zookeeper-messaging-it
state=$(docker inspect -f '{{.State.Health.Status}}' kafka-messaging-it)
[ "$state" = healthy ] || { echo "kafka is $state, not healthy" >&2; exit 1; }
echo "kafka started after a late ZooKeeper"
