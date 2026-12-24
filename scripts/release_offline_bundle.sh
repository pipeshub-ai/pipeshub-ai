#!/usr/bin/env bash
# Builds one architecture's offline bundle for release-publish.yml: every image of a default install (split under the
# 2 GiB asset limit), the Compose files with the installer, their checksums, and the manifest the release signs.
#
#   scripts/release_offline_bundle.sh VERSION ARCH APP_REPO@DIGEST SANDBOX_REPO@DIGEST OUT_DIR
set -euo pipefail

version="$1" arch="$2" app="$3" sandbox="$4" out="$5"
root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
name="pipeshub-offline-${version}-${arch}"
mkdir -p "$out"

list="$(python3 -I "$root/scripts/release_artifacts.py" bundle-images --version "$version")"
refs=()
while IFS= read -r ref; do
  # The first-party images are the digests the release signed, not whatever their tags name now.
  case "$ref" in
    "${app%%@*}:${version}") from="$app" ;;
    "${sandbox%%@*}:${version}") from="$sandbox" ;;
    *) from="$ref" ;;
  esac
  docker pull --platform "linux/${arch}" "$from"
  [[ "$from" == "$ref" ]] || docker tag "$from" "$ref"
  refs+=("$ref")
done <<< "$list"
for first_party in "${app%%@*}:${version}" "${sandbox%%@*}:${version}"; do
  [[ " ${refs[*]} " == *" ${first_party} "* ]] || { echo "::error::the default stack does not name ${first_party}"; exit 1; }
done
docker save "${refs[@]}" | gzip -1 | split -b 1900m -d -a 2 - "$out/${name}.tar.gz."

# Everything install.sh reads beside itself; tests and contributor stacks stay out.
deploy="${name}-deploy.tar.gz"
git -C "$root" ls-files deployment/docker-compose \
  ':!deployment/docker-compose/tests' ':!deployment/docker-compose/integration' \
  ':!deployment/docker-compose/beta' ':!deployment/docker-compose/hot-reload' \
  | tar -C "$root" -czf "$out/$deploy" -T -
cp "$root/deployment/docker-compose/sigstore-trusted-root.json" "$out/"

sha() { sha256sum "$1" | cut -d' ' -f1; }
{
  echo "pipeshub-offline-bundle 1"
  echo "version ${version}"
  echo "arch ${arch}"
  for ref in "${refs[@]}"; do echo "image ${ref}"; done
  for part in "$out/${name}.tar.gz."*; do echo "part $(basename "$part") $(sha "$part")"; done
  echo "file ${deploy} $(sha "$out/$deploy")"
} > "$out/${name}.manifest"
(cd "$out" && sha256sum "${name}.tar.gz."* "$deploy" sigstore-trusted-root.json "${name}.manifest" > "${name}.SHA256SUMS")
cat "$out/${name}.manifest"
