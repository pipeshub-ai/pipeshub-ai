#!/usr/bin/env bash
# One parse-pod measurement in one container: the real Docling service app beside the real parsing registry, governor and
# parse pool, with the probe read every 100 ms during each parse. Usage:
#   run_container.sh IMAGE MEM PRELOAD(0|1) CORPUS_DIR FILE [FILE...]     (FILE a+b runs two parses at once)
# Needs the repo at $CODE (default: backend/python of this checkout) and the HuggingFace cache for Docling's models; an
# image older than the checkout may lack a dependency (install it into /tmp/pa first). One container, at most 4g.
set -euo pipefail
IMAGE=$1; MEM=$2; PRE=$3; CORPUS=$4; shift 4
HERE=$(cd "$(dirname "$0")" && pwd)
CODE=${CODE:-$(cd "$HERE/../../../.." && pwd)}
HF=${HF_CACHE:-$HOME/.cache/huggingface}
docker run --rm -e PRE="$PRE" -e DRIVER="${DRIVER:-pod_driver.py}" -e LOCAL_DOCLING_RECYCLED="${LOCAL_DOCLING_RECYCLED:-}" --memory "$MEM" --memory-swap "$MEM" --cpus 1.5 --entrypoint bash \
  -v "$HERE":/m:ro -v "$CORPUS":/corpus:ro -v "$CODE":/code:ro -w /code -v "$HF":/root/.cache/huggingface:ro \
  -e HF_HUB_OFFLINE=1 -e PYTHONPATH=/code -e OMP_NUM_THREADS=2 -e PYTHONDONTWRITEBYTECODE=1 "$IMAGE" -c '
mkdir -p /tmp/pa; export PYTHONPATH=/code:/tmp/pa
python /m/docling_app.py > /tmp/dl.log 2>&1 &
for i in $(seq 1 90); do curl -s localhost:8081/health >/dev/null && break; sleep 2; done
python /m/${DRIVER:-pod_driver.py} /corpus '"$*"' 2>&1 | tee /tmp/driver_raw.txt | grep -E "^(\{|##)|Error|Traceback" | cut -c1-900'
