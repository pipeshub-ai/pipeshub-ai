# syntax=docker/dockerfile:1
# App image. Slow layers live in Dockerfile.base and are pulled, not rebuilt:
#   PYTHON_DEPS_IMAGE   pipeshubai/pipeshub-ai-base:python-deps-<hash>
#   RUNTIME_BASE_IMAGE  pipeshubai/pipeshub-ai-base:runtime-<hash>
#   MODELS_IMAGE        pipeshubai/pipeshub-ai-base:models-bge-<hash>
#                       (only the full target; default builds that stage here)
#
# Targets:
#   runtime-slim   no embedding/reranker weights, Chromium downloaded on first use.
#                  About 1.5 GB compressed once the dependency layers settle.
#   runtime        slim plus baked Chromium and the BGE embedding + reranker models.
#                  Works without Hugging Face or the Playwright CDN.
#
# Local full build (downloads the model layer on first build):
#   docker build -t pipeshub-ai:latest .
# Slim:
#   docker build --target runtime-slim -t pipeshub-ai:slim .
ARG PYTHON_DEPS_IMAGE=pipeshubai/pipeshub-ai-base:python-deps
ARG RUNTIME_BASE_IMAGE=pipeshubai/pipeshub-ai-base:runtime
ARG MODELS_IMAGE=models-download

FROM ${PYTHON_DEPS_IMAGE} AS python-deps
SHELL ["/bin/bash", "-o", "pipefail", "-c"]
# Reconcile the base with the hashed lock (SEC-SC-07) checked out in this build.
# When the base was published from this lock pip skips every package, so the
# site-packages layer copied below stays byte-identical across releases.
# REQUIRE_CURRENT_BASE=1 (the release build) fails instead of silently
# installing a delta.
# A base published before unclecode-litellm was excluded still carries that fork,
# which installs into the same litellm/ directory as the real package. Both leave
# together so the locked litellm is installed whole.
WORKDIR /app/python
COPY backend/python/pyproject.toml ./
COPY backend/python/requirements/ ./requirements/
ENV PIP_ROOT_USER_ACTION=ignore
ARG REQUIRE_CURRENT_BASE=0
RUN --mount=type=cache,target=/root/.cache/pip,sharing=locked \
    set -eux; \
    snap() { find /usr/local/lib/python3.12/site-packages -type f -printf '%P %s\n' | sort | sha256sum | awk '{print $1}'; }; \
    before="$(snap)"; \
    if python3 -m pip show -q unclecode-litellm 2>/dev/null; then \
        python3 -m pip uninstall -y --disable-pip-version-check unclecode-litellm litellm; \
    fi; \
    sh requirements/install.sh runtime; \
    after="$(snap)"; \
    if [ "$REQUIRE_CURRENT_BASE" = "1" ] && [ "$before" != "$after" ]; then \
        echo "python-deps base does not match backend/python/requirements; rebuild it from Dockerfile.base"; \
        exit 1; \
    fi

# Used only when MODELS_IMAGE is left at its default. Release builds pass the
# published models image and BuildKit skips this stage.
# Same weights as the models stage of Dockerfile.base.
FROM python-deps AS models-download
RUN python -c "from sentence_transformers import SentenceTransformer; SentenceTransformer('BAAI/bge-large-en-v1.5', device='cpu')" && \
    python -c "from sentence_transformers import CrossEncoder; CrossEncoder(model_name='BAAI/bge-reranker-base')" && \
    python -c "from huggingface_hub import hf_hub_download; hf_hub_download('docling-project/docling-layout-heron-onnx', 'model.onnx', revision='40bde044036bb181c130ddf6c51792187268748f')"

FROM ${MODELS_IMAGE} AS models

# Pinned by digest (SEC-SC-11); Dependabot moves the digest and the tag together.
# Every Node stage below builds from this one.
FROM node:24-slim@sha256:dc26ae92c9fb15cf6b1d63e20f0944b2efe0f115b20e00be48fb23fceb061c54 AS node-bin

# Chromium for the full target. A base built from this Dockerfile.base already
# has the matching revision and both installs are no-ops; an older base gets it
# downloaded here. The drivers' node is a symlink to /usr/bin/node in a current
# base, so that binary is supplied for this stage only.
FROM python-deps AS browsers
COPY --from=node-bin /usr/local/bin/node /usr/bin/node
ENV PLAYWRIGHT_BROWSERS_PATH=/root/.cache/ms-playwright \
    PATCHRIGHT_BROWSERS_PATH=/root/.cache/ms-playwright
RUN python -m playwright install chromium && \
    python -m patchright install chromium

# -----------------------------------------------------------------------------
# Node.js backend. Dependencies and the TypeScript build are separate stages
# so a source change does not rebuild node_modules.
# -----------------------------------------------------------------------------
FROM node-bin AS nodejs-backend
WORKDIR /app/backend
COPY backend/nodejs/apps/package.json backend/nodejs/apps/package-lock.json backend/nodejs/apps/tsconfig.json ./
# No install scripts on any architecture: the lock ships every native part prebuilt (sharp, msgpackr-extract),
# and what the scripts would add is telemetry (@scarf/scarf), a bun binary nothing runs, or a version notice
# (contracts/supply-chain/install-scripts.json). An allowlisted `npm rebuild` would run here if one were needed.
RUN --mount=type=cache,target=/root/.npm,sharing=locked \
    npm ci --ignore-scripts
COPY backend/nodejs/apps/src ./src
RUN npm run build
# tsc does not emit .hbs, and emailTemplates.ts reads them from ${process.cwd()}/src
# at runtime, so every template under src is staged here with its path kept.
WORKDIR /app/backend/src
RUN mkdir -p /app/templates && find . -name '*.hbs' -exec cp --parents {} /app/templates/ \;

FROM node-bin AS nodejs-prod-deps
WORKDIR /app/backend
COPY backend/nodejs/apps/package.json backend/nodejs/apps/package-lock.json ./
# Type declarations, source maps, docs and tests are not loaded at runtime.
# License files stay. bun is a dependency of @pipeshub-ai/mcp that this server
# never executes (it imports the package's ESM); the platform-variant binaries
# are most of node_modules, so they are removed here until that package stops
# declaring bun as a runtime dependency.
RUN --mount=type=cache,target=/root/.npm,sharing=locked \
    npm ci --omit=dev --ignore-scripts && \
    find node_modules -type d \( -name test -o -name tests -o -name __tests__ -o -name __mocks__ \) -prune -exec rm -rf {} + && \
    find node_modules -type f \( -name '*.d.ts' -o -name '*.d.mts' -o -name '*.d.cts' -o -name '*.map' -o -name '*.md' \) ! -iname 'LICENSE*' -delete && \
    rm -rf node_modules/bun node_modules/@oven node_modules/@img/sharp-wasm32

# -----------------------------------------------------------------------------
# Frontend. Static export so the Node.js API can serve files from backend/dist/public.
# -----------------------------------------------------------------------------
FROM node-bin AS frontend-build
WORKDIR /app/frontend
COPY frontend/package.json frontend/package-lock.json ./
# The web export never runs Electron; its postinstall downloads a ~100MB binary
# from GitHub, which stalls and fails the whole build on slow/emulated networks.
ENV ELECTRON_SKIP_BINARY_DOWNLOAD=1
# No install scripts (C644-FU-1): optional packages stay in, so the lock's own platform builds of next's SWC and
# unrs-resolver's napi binding are installed from it and nothing is fetched outside the lock at build time.
RUN --mount=type=cache,target=/root/.npm,sharing=locked \
    npm config set legacy-peer-deps true && \
    npm ci --ignore-scripts
COPY frontend/ ./
RUN --mount=type=cache,target=/app/frontend/.next/cache,sharing=locked \
    ELECTRON_STATIC=1 npm run build && \
    mkdir -p /out && \
    cp -a out/. /out/

# -----------------------------------------------------------------------------
# Slim runtime. Chromium is not in the image; ensure_chromium() downloads it
# into /data/pipeshub on first use. Embedding and reranker weights are not
# baked either.
# -----------------------------------------------------------------------------
FROM ${RUNTIME_BASE_IMAGE} AS runtime-slim
WORKDIR /app

# uid/gid 1000 matches the Helm chart's runAsUser. Home stays /root so local
# storage file:// URLs and existing volume mounts keep working.
# docker-entrypoint.sh hands root-owned data from earlier releases over to it.
# The account must exist (torch resolves its cache directory through getpass),
# and /home/user, the HOME the Helm chart sets, must be writable by it.
RUN groupadd --gid 1000 pipeshub && \
    useradd --uid 1000 --gid 1000 --home-dir /root --no-create-home \
        --shell /usr/sbin/nologin pipeshub && \
    install -d -o 1000 -g 1000 /root/.cache /root/.local /home/user /app/python/logs /data/pipeshub /data/pipeshub/ms-playwright && \
    chown 1000:1000 /root
# PIPESHUB_LOCAL_REPO_STORE: repositories pushed by `pipeshub index` are mirrored on
# the data volume, so they survive the container being replaced.
# PIPESHUB_OMP_DEFAULT caps ML thread fan-out (PyTorch/OpenBLAS/MKL); runtime_threads.py
# applies it to all libraries unless OMP_NUM_THREADS is set (in .env, say), which wins.
ENV HOME=/root \
    HF_HOME=/root/.cache/huggingface \
    NLTK_DATA=/root/nltk_data \
    PLAYWRIGHT_BROWSERS_PATH=/data/pipeshub/ms-playwright \
    PATCHRIGHT_BROWSERS_PATH=/data/pipeshub/ms-playwright \
    FASTEMBED_CACHE_PATH=/root/.cache/fastembed \
    PIPESHUB_LOCAL_REPO_STORE=/data/pipeshub/local-repos \
    PIPESHUB_OMP_DEFAULT=2 \
    PYTHONWARNINGS="ignore::SyntaxWarning"

COPY --link --from=python-deps /usr/local/lib/python3.12/site-packages /usr/local/lib/python3.12/site-packages
COPY --link --from=python-deps /usr/local/bin /usr/local/bin
COPY --link --chown=1000:1000 --from=python-deps /root/.cache/fastembed /root/.cache/fastembed
COPY --link --chown=1000:1000 --from=python-deps /root/nltk_data /root/nltk_data

COPY --link --from=nodejs-backend /app/backend/dist ./backend/dist
COPY --link --from=nodejs-backend /app/templates ./backend/src
COPY --link --from=nodejs-backend /app/backend/src/modules/api-docs/pipeshub-openapi.yaml ./backend/src/modules/api-docs/pipeshub-openapi.yaml
COPY --link --from=nodejs-prod-deps /app/backend/node_modules ./backend/dist/node_modules
COPY --link --from=frontend-build /out ./backend/dist/public
COPY --link backend/python/app/ /app/python/app/
COPY --link backend/python/harness_core/ /app/python/harness_core/
COPY --link backend/python/harness_engines/ /app/python/harness_engines/
COPY --link --chmod=755 deployment/process_monitor.sh /app/process_monitor.sh
COPY --link --chmod=755 deployment/docker-entrypoint.sh /usr/local/bin/docker-entrypoint.sh

# Bytecode for the app's own code, built here: the code is root-owned and the services run as uid 1000, so none can
# write __pycache__, and every process compiled every module it imports on every start. That cost each service its
# start time and kept the compiler's peak in its heap: the idle harness worker held about 45 MiB of it (R25OPS-FU-1).
RUN python -m compileall -q -j 0 /app/python/app /app/python/harness_core /app/python/harness_engines

# The durable worker imports the query container directly, unlike query_main
# which imports edition_config first. Instantiate it during the image build so
# import-order cycles cannot ship as a worker restart loop.
RUN cd /app/python && python -c 'from app.containers.query import QueryAppContainer; QueryAppContainer.init("agent_harness_worker_build_check")'

# process_monitor.sh writes /app/process_monitor.log and the Node server writes
# under /app/backend. Each --link copy recreates its parent directories as root,
# so ownership is set after the copies, without recursing into them.
RUN chown 1000:1000 /app /app/backend

# A container logs to stdout and the platform keeps it (Compose's logging
# driver, the kubelet). Node's file logs are opt-in to a declared, writable
# NODE_LOG_DIR, so no uid needs a writable path inside the image to log.
ENV NODE_LOG_FILES=false

# The sandbox plane this image speaks: 2 is the broker behind the Docker API proxy's broker profile (R43-SOCK).
# rollback.sh reads it to warn before a rollback that would lose code execution; raise it with an incompatible change.
LABEL ai.pipeshub.sandbox-plane.version="2"

# What this image can run, for the installer and the chart to choose by (an image without the label predates them all
# and gets the upstream layout): the sandbox broker and egress proxy, SECRET_KEY read from a file, the agent harness.
# release_tooling_test.sh keeps install.sh's list equal to this one.
LABEL ai.pipeshub.capabilities="sandbox-broker,secret-key-file,agent-harness"

# Which build this image is; each service returns it from /health. Declared
# last so a new commit rebuilds only these layers. With no build args the
# variables are empty and the services report null.
ARG APP_VERSION=""
ARG GIT_COMMIT=""
ARG BASE_HASH=""
ARG NPM_LOCK_HASH=""
ENV APP_VERSION=${APP_VERSION} \
    GIT_COMMIT=${GIT_COMMIT}
LABEL org.opencontainers.image.version=${APP_VERSION} \
      org.opencontainers.image.revision=${GIT_COMMIT} \
      org.pipeshub.base-hash=${BASE_HASH} \
      org.pipeshub.npm-lock-hash=${NPM_LOCK_HASH}

EXPOSE 3000 8002 8092 8093
ENTRYPOINT ["/usr/local/bin/docker-entrypoint.sh"]
CMD ["/app/process_monitor.sh"]

# -----------------------------------------------------------------------------
# Full runtime: slim plus baked Chromium and the embedding/reranker models.
# -----------------------------------------------------------------------------
FROM runtime-slim AS runtime
ENV PLAYWRIGHT_BROWSERS_PATH=/root/.cache/ms-playwright \
    PATCHRIGHT_BROWSERS_PATH=/root/.cache/ms-playwright
COPY --link --chown=1000:1000 --from=browsers /root/.cache/ms-playwright /root/.cache/ms-playwright
COPY --link --chown=1000:1000 --from=models /root/.cache/huggingface /root/.cache/huggingface
