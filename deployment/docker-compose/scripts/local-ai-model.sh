#!/usr/bin/env bash
# Download the chat model the local-ai profile serves, and check it against its pinned SHA-256.
#
#   scripts/local-ai-model.sh [DIR]      DIR: where the model goes (default: $LOCAL_LLM_MODELS_DIR or ./local-ai/models)
#
# The model is Gemma 4 E4B, Google's quantization-aware 4-bit build (Q4_0), from Hugging Face. Its repository asks
# each account to accept the Gemma terms first: accept them on the model page, then set HF_TOKEN to a read token.
# A file already in DIR with the right checksum is kept. A wrong one is never served: the script fails.
# Air-gapped hosts: copy the file into DIR by other means; the script then only checks it.
set -euo pipefail

MODEL_REPO="google/gemma-4-E4B-it-qat-q4_0-gguf"
MODEL_FILE="gemma-4-E4B_q4_0-it.gguf"
MODEL_SHA256="676c35070db6dbe52f93e9c864ee0fba4eddea94b9c875d9cb10daff453fbaee"
MODEL_URL="https://huggingface.co/${MODEL_REPO}/resolve/main/${MODEL_FILE}"

here="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
dir="${1:-${LOCAL_LLM_MODELS_DIR:-${here}/local-ai/models}}"
case "$dir" in /*) ;; *) dir="${here}/${dir#./}" ;; esac
target="${dir}/${MODEL_FILE}"

sha256_of() {
  if command -v sha256sum >/dev/null 2>&1; then sha256sum "$1" | cut -d' ' -f1
  else shasum -a 256 "$1" | cut -d' ' -f1; fi
}

mkdir -p "$dir"
if [[ -f "$target" ]]; then
  if [[ "$(sha256_of "$target")" == "$MODEL_SHA256" ]]; then
    echo "local-ai: ${MODEL_FILE} is present and verified"
    exit 0
  fi
  echo "local-ai: ${target} does not match the pinned checksum; remove it and run this again" >&2
  exit 1
fi

command -v curl >/dev/null 2>&1 || { echo "local-ai: curl is needed to download the model" >&2; exit 1; }
partial="${target}.partial"
auth=()
if [[ -n "${HF_TOKEN:-}" ]]; then
  # From a private file, so the token never appears in the process list.
  header_file="$(mktemp)"
  trap 'rm -f "$header_file"' EXIT
  chmod 600 "$header_file"
  printf 'Authorization: Bearer %s\n' "$HF_TOKEN" > "$header_file"
  auth=(--header "@${header_file}")
fi
echo "local-ai: downloading ${MODEL_FILE} (about 5.2 GB) from ${MODEL_REPO}"
if ! curl -fL --retry 3 --continue-at - ${auth[@]+"${auth[@]}"} -o "$partial" "$MODEL_URL"; then
  echo "local-ai: the download failed. If the answer was 401 or 403, accept the Gemma terms on" >&2
  echo "  https://huggingface.co/${MODEL_REPO} and set HF_TOKEN to a read token." >&2
  exit 1
fi
if [[ "$(sha256_of "$partial")" != "$MODEL_SHA256" ]]; then
  rm -f "$partial"
  echo "local-ai: the downloaded file does not match the pinned checksum; it was removed" >&2
  exit 1
fi
mv "$partial" "$target"
echo "local-ai: ${MODEL_FILE} downloaded and verified"
