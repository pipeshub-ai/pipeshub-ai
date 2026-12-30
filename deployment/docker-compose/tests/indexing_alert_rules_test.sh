#!/usr/bin/env bash
# The indexing alert rules (deployment/monitoring/prometheus/indexing.rules.yml) with the promtool of the Prometheus image the monitoring
# overlay runs: the rules parse, the unit test fires MembershipSyncTokenUnpublished on a synthetic series and keeps it quiet on a healthy
# one, prometheus.yml loads the rules, and the overlay mounts exactly the file prometheus.yml reads.
set -euo pipefail
cd "$(dirname "$0")/../../monitoring/prometheus"
image="$(sed -nE 's/.*\$\{PROMETHEUS_IMAGE:-([^}]+)\}.*/\1/p' ../../docker-compose/docker-compose.monitoring.yml)"
[ -n "$image" ] || { echo "no Prometheus image in docker-compose.monitoring.yml" >&2; exit 1; }
work="$(mktemp -d)"; trap 'rm -rf "$work"' EXIT
touch "$work/worker-credential"   # promtool check config stats the harness job's credential file
chmod 755 "$work"; chmod 644 "$work/worker-credential"
promtool() { docker run --rm --network none --memory 256m --entrypoint promtool "$@"; }
promtool -v "$PWD:/w:ro" -w /w "$image" check rules indexing.rules.yml
promtool -v "$PWD:/w:ro" -w /w/tests "$image" test rules indexing.rules.test.yml
promtool -v "$PWD/prometheus.yml:/etc/prometheus/prometheus.yml:ro" -v "$work:/run/pxh-monitoring:ro" \
  -v "$PWD/agent-harness.rules.yml:/etc/prometheus/rules/agent-harness.rules.yml:ro" \
  -v "$PWD/indexing.rules.yml:/etc/prometheus/rules/indexing.rules.yml:ro" \
  -v "$PWD/indexing.scrape.yml:/etc/prometheus/scrape.d/indexing.yml:ro" \
  "$image" check config /etc/prometheus/prometheus.yml
grep -qF -- "- ../monitoring/prometheus/indexing.rules.yml:/etc/prometheus/rules/indexing.rules.yml:ro" ../../docker-compose/docker-compose.monitoring.yml \
  || { echo "docker-compose.monitoring.yml does not mount indexing.rules.yml" >&2; exit 1; }
grep -qF -- "- ../monitoring/prometheus/indexing.scrape.yml:/etc/prometheus/scrape.d/indexing.yml:ro" ../../docker-compose/docker-compose.monitoring.yml \
  || { echo "docker-compose.monitoring.yml does not mount indexing.scrape.yml" >&2; exit 1; }
grep -qF -- "PIPESHUB_METRICS_ENABLED=true" ../../docker-compose/docker-compose.monitoring.yml \
  || { echo "docker-compose.monitoring.yml does not enable the operator metrics the scrape job reads" >&2; exit 1; }
echo "indexing alert rules: ok"
