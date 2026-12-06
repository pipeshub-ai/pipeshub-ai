#!/usr/bin/env bash
# Let one stack trust every simulator TLS front it runs.
#
#   deployment/docker-compose/integration/merge-sim-ca-bundles.sh <tls dir>...
#
# Each simulator's make-certs.sh writes <tls dir>/ca-bundle.pem: the default roots plus a CA made for that front.
# A front's compose override points the PipesHub container's SSL_CERT_FILE at that file, and replaces another
# front's file at the same path, so with two fronts on one stack only the last one's CA would be trusted. This
# rewrites every given directory's ca-bundle.pem as the union of all of them (each certificate once), so whichever
# file the container ends up reading trusts every front. Run it after all the make-certs.sh runs, before the
# stack starts. Never use the bundles outside the test stack.
set -euo pipefail

[ "$#" -ge 1 ] || { echo "usage: merge-sim-ca-bundles.sh <tls dir>..." >&2; exit 2; }
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT

for dir in "$@"; do
  [ -s "$dir/ca-bundle.pem" ] || { echo "$dir/ca-bundle.pem is missing or empty" >&2; exit 1; }
done
# One certificate per line (PEM bodies are base64, so a space-free join is safe), then each distinct one back to PEM.
for dir in "$@"; do cat "$dir/ca-bundle.pem"; done |
  awk '/-----BEGIN CERTIFICATE-----/{c=$0; next} /-----END CERTIFICATE-----/{print c "|-----END CERTIFICATE-----"; c=""; next} c!=""{c=c "|" $0}' |
  awk '!seen[$0]++' | tr '|' '\n' > "$work/merged.pem"
[ -s "$work/merged.pem" ] || { echo "no certificates found" >&2; exit 1; }
for dir in "$@"; do
  cp "$work/merged.pem" "$dir/ca-bundle.pem"
  chmod 644 "$dir/ca-bundle.pem"
done
echo "$(grep -c 'BEGIN CERTIFICATE' "$work/merged.pem") certificates now trusted from $# TLS director$([ "$#" = 1 ] && echo y || echo ies)"
