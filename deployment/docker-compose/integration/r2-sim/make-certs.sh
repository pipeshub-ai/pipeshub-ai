#!/usr/bin/env bash
# Certificates for the Cloudflare R2 simulator's TLS front (docker-compose.integration.r2-sim.yml).
#
#   deployment/docker-compose/integration/r2-sim/make-certs.sh <out-dir> [<base CA bundle>]
#
# Writes to <out-dir>:
#   tls.pem, tls.key  the front's certificate for the test account's R2 host names, signed by a CA made here
#   ca-bundle.pem     <base CA bundle> plus that CA: the PipesHub container's SSL_CERT_FILE (aiohttp, which
#                     fetches the presigned URLs) and AWS_CA_BUNDLE (botocore, which ignores SSL_CERT_FILE).
#                     It replaces the default trust store of both, so it must keep the public roots the
#                     container's other outbound calls rely on: AI providers, and the live suites that share
#                     the shard. To use this override together with another one that replaces the trust store
#                     (sharepoint-sim), pass that one's ca-bundle.pem as <base CA bundle> and list this file
#                     after it.
# The CA's key is deleted once the certificate is signed, so nothing else can be issued under it, and
# both certificates expire in two days. Never use the bundle outside the test stack.
set -euo pipefail

out=${1:?usage: make-certs.sh <out-dir> [<base CA bundle>]}
base=${2:-/etc/ssl/certs/ca-certificates.crt}
[ -s "$base" ] || { echo "base CA bundle $base is missing or empty" >&2; exit 1; }

# The suite's fixed account (R2_ACCOUNT_ID in integration-tests/connectors/cloudflare_r2_sim.env): the
# connector derives these names from it, and the compose file gives them to r2-tls as network aliases.
account=a4ba2024313b269dadf44478fda4de2b
hosts=("$account.r2.cloudflarestorage.com" "$account.eu.r2.cloudflarestorage.com")
mkdir -p "$out"
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT

openssl req -x509 -newkey rsa:2048 -nodes -days 2 -sha256 \
  -subj "/CN=PipesHub integration tests Cloudflare R2 simulator CA" \
  -addext "basicConstraints=critical,CA:TRUE,pathlen:0" \
  -addext "keyUsage=critical,keyCertSign,cRLSign" \
  -keyout "$work/ca.key" -out "$work/ca.pem" 2>/dev/null

san=$(printf 'DNS:%s,' "${hosts[@]}")
openssl req -newkey rsa:2048 -nodes -sha256 -subj "/CN=${hosts[0]}" \
  -keyout "$out/tls.key" -out "$work/tls.csr" 2>/dev/null
printf 'subjectAltName=%s\nbasicConstraints=critical,CA:FALSE\nkeyUsage=critical,digitalSignature,keyEncipherment\nextendedKeyUsage=serverAuth\n' \
  "${san%,}" > "$work/ext.cnf"
openssl x509 -req -in "$work/tls.csr" -CA "$work/ca.pem" -CAkey "$work/ca.key" -CAcreateserial \
  -days 2 -sha256 -extfile "$work/ext.cnf" -out "$out/tls.pem" 2>/dev/null

cat "$base" "$work/ca.pem" > "$out/ca-bundle.pem"
# Read by nginx and by the PipesHub process, whatever user they run as.
chmod 644 "$out/tls.pem" "$out/tls.key" "$out/ca-bundle.pem"
echo "Cloudflare R2 simulator TLS material in $out"
