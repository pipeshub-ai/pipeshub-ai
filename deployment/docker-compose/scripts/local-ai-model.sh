#!/usr/bin/env bash
# Download a chat model a local model server serves, and check it against its pinned SHA-256.
#
#   scripts/local-ai-model.sh [DIR] [MODEL_FILE]
#     DIR: where the model goes (default: $LOCAL_LLM_MODELS_DIR or ./local-ai/models)
#     MODEL_FILE: one of the pinned models below (default: the cpu mode's, gemma-4-E4B_q4_0-it.gguf)
#
# The models are Gemma 4, Google's quantization-aware 4-bit builds (Q4_0), from Hugging Face. Their repositories ask
# each account to accept the Gemma terms first: accept them on the model page, then set HF_TOKEN to a read token.
# A file already in DIR with the right checksum is kept. A wrong one is never served: the script fails.
# Air-gapped hosts: copy the file into DIR by other means (readable by everyone, as the server runs as its own user);
# the script then only checks it.
# deployment/model-server/install-model-server.sh uses this script too.
set -euo pipefail

MODEL_FILE="${2:-gemma-4-E4B_q4_0-it.gguf}"
case "$MODEL_FILE" in
  gemma-4-E4B_q4_0-it.gguf)
    MODEL_REPO="google/gemma-4-E4B-it-qat-q4_0-gguf"
    MODEL_SHA256="676c35070db6dbe52f93e9c864ee0fba4eddea94b9c875d9cb10daff453fbaee"
    MODEL_SIZE="5.2 GB" ;;
  gemma-4-26B_q4_0-it.gguf)
    MODEL_REPO="google/gemma-4-26B-A4B-it-qat-q4_0-gguf"
    MODEL_SHA256="3eca3b8f6d7baf218a7dd6bba5fb59a56ee25fe2d567b6f5f589b4f697eca51d"
    MODEL_SIZE="14.4 GB" ;;
  *) echo "local-ai: no pinned checksum for '${MODEL_FILE}'; use one of the pinned model files: gemma-4-E4B_q4_0-it.gguf, gemma-4-26B_q4_0-it.gguf" >&2
     exit 2 ;;
esac
MODEL_URL="https://huggingface.co/${MODEL_REPO}/resolve/main/${MODEL_FILE}"

here="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
dir="${1:-${LOCAL_LLM_MODELS_DIR:-${here}/local-ai/models}}"
case "$dir" in /*) ;; *) dir="${here}/${dir#./}" ;; esac
target="${dir}/${MODEL_FILE}"

sha256_of() {
  if command -v sha256sum >/dev/null 2>&1; then sha256sum "$1" | cut -d' ' -f1
  else shasum -a 256 "$1" | cut -d' ' -f1; fi
}

# The server runs as its own user (10001), not the one that put the file here: the weights (public, not a secret)
# must be readable by any user and the directory enterable, or the server starts and cannot load them.
servable() {
  chmod a+r "$target" 2>/dev/null || true
  chmod a+x "$dir" 2>/dev/null || true
  if [[ -z "$(find "$target" -maxdepth 0 -perm -004 2>/dev/null)" || -z "$(find "$dir" -maxdepth 0 -perm -001 2>/dev/null)" ]]; then
    echo "local-ai: the model server's user cannot read ${target}. As its owner, run:" >&2
    echo "  chmod a+r '${target}' && chmod a+x '${dir}'" >&2
    exit 1
  fi
}

mkdir -p "$dir"
if [[ -f "$target" ]]; then
  if [[ "$(sha256_of "$target")" == "$MODEL_SHA256" ]]; then
    servable
    echo "local-ai: ${MODEL_FILE} is present and verified"
    exit 0
  fi
  echo "local-ai: ${target} does not match the pinned checksum; remove it and run this again" >&2
  exit 1
fi

command -v curl >/dev/null 2>&1 || { echo "local-ai: curl is needed to download the model" >&2; exit 1; }
# A file of this run's own, renamed into place once verified: two runs on the same directory never write the same
# file, and nothing half-written ever has the model's name. Removed on any exit; an interruption starts over.
partial="$(mktemp "${target}.partial.XXXXXX")"
header_file=""
trap 'rm -f "$partial" ${header_file:+"$header_file"}' EXIT
trap 'exit 130' INT TERM
auth=()
if [[ -n "${HF_TOKEN:-}" ]]; then
  # From a private file, so the token never appears in the process list.
  header_file="$(mktemp)"
  chmod 600 "$header_file"
  printf 'Authorization: Bearer %s\n' "$HF_TOKEN" > "$header_file"
  auth=(--header "@${header_file}")
fi
echo "local-ai: downloading ${MODEL_FILE} (about ${MODEL_SIZE}) from ${MODEL_REPO}"
if ! curl -fL --retry 3 ${auth[@]+"${auth[@]}"} -o "$partial" "$MODEL_URL"; then
  echo "local-ai: the download failed. If the answer was 401 or 403, accept the Gemma terms on" >&2
  echo "  https://huggingface.co/${MODEL_REPO} and set HF_TOKEN to a read token." >&2
  exit 1
fi
if [[ "$(sha256_of "$partial")" != "$MODEL_SHA256" ]]; then
  echo "local-ai: the downloaded file does not match the pinned checksum; it was removed" >&2
  exit 1
fi
# mktemp makes it 0600; the server reads it as another user.
chmod 644 "$partial"
mv -f "$partial" "$target"
servable
echo "local-ai: ${MODEL_FILE} downloaded and verified"
