# syntax=docker/dockerfile:1.29.0@sha256:572cebbc2b15e6f84c077742952674889cb63cd5e9b80abdffcbe587b6f19183
# Slow layers (APT, Rust, Python deps, ML models, runtime stack) live in Dockerfile.base.
# Override with local tags if registry images are missing:
#   docker build --build-arg PYTHON_DEPS_IMAGE=myreg/python-deps --build-arg RUNTIME_BASE_IMAGE=myreg/runtime .
# Slim app image (no pre-baked BGE; ~1.3 GB smaller — model downloads on first use):
#   docker build --build-arg PYTHON_DEPS_IMAGE=pipeshubai/pipeshub-ai-base:python-deps-slim --build-arg IMAGE_VARIANT=slim \
#     -t pipeshubai/pipeshub-ai:slim .
ARG PYTHON_DEPS_IMAGE=pipeshubai/pipeshub-ai-base:python-deps
ARG RUNTIME_BASE_IMAGE=pipeshubai/pipeshub-ai-base:runtime

FROM ${PYTHON_DEPS_IMAGE} AS python-deps
# The base image bakes in dependencies as of its publish time. Reconcile with the
# current hashed lock (SEC-SC-07) so packages added or moved since the base was
# published end up in the app image at their locked version and file. pip skips
# packages already at their locked version, so this is a fast no-op when the base is
# current and installs only the delta otherwise. The base carries the build toolchain
# (it is built FROM build-base in Dockerfile.base), so a locked source archive can still
# compile here.
WORKDIR /app/python
COPY backend/python/pyproject.toml ./
COPY backend/python/requirements/ ./requirements/
ENV PIP_ROOT_USER_ACTION=ignore
# A base image published before the fork was excluded still carries unclecode-litellm, which installs into the
# same litellm/ directory as the real package. Both leave together so the locked litellm is installed whole.
RUN --mount=type=cache,target=/root/.cache/pip,sharing=locked \
    if python3 -m pip show -q unclecode-litellm 2>/dev/null; then \
      python3 -m pip uninstall -y --disable-pip-version-check unclecode-litellm litellm; \
    fi && \
    sh requirements/install.sh runtime --project . --editable && \
    crawl4ai-setup && \
    playwright install chromium


# The Docling PDF models (layout and TableFormer, both table modes), downloaded at build time at pinned commits and
# checked against the sizes and sha256 in docling_models.py, so the first PDF parse needs no download and an install
# with no route out parses PDFs with no fill step. BUNDLE_DOCLING_MODELS=0 builds an image without them (Docling then
# downloads them on first use, or `python -m app.modules.parsers.pdf.docling_models` fills a cache).
# Runs on the build host's own platform: the files are the same for every architecture. The Hugging Face token, when one
# is needed, is the build secret HF_TOKEN (--secret id=HF_TOKEN,src=FILE); it is never an ARG or ENV.
FROM --platform=$BUILDPLATFORM ${PYTHON_DEPS_IMAGE} AS docling-models
ARG BUNDLE_DOCLING_MODELS=1
COPY backend/python/app/modules/parsers/pdf/docling_models.py /tmp/docling_models.py
COPY deployment/docling-models/LICENSES/ /tmp/LICENSES/
# The files are built under /out and copied from /out/opt: BuildKit gives the parent directories of a COPY --link
# destination the mtime of the copy, so only a source root that holds /opt and /opt/pipeshub itself, at a fixed mtime,
# keeps the layer's digest the same across cold builds.
RUN --mount=type=secret,id=HF_TOKEN,required=false \
    if [ "$BUNDLE_DOCLING_MODELS" = "1" ]; then \
      python /tmp/docling_models.py bake /out/opt/pipeshub/docling-models; \
    else \
      mkdir -p /out/opt/pipeshub/docling-models; \
    fi && \
    chmod 755 /out/opt /out/opt/pipeshub /out/opt/pipeshub/docling-models && \
    touch -d @0 /out/opt/pipeshub/docling-models /out/opt/pipeshub /out/opt

FROM node:24-slim@sha256:115c0283a4266dd3efe6c0cd3841738842d8fd66fb8b4fd2eebbaee2ff7d27b8 AS node-runtime
# npm 11.21.3 bundles tar 7.5.22; 7.5.24 (same dependencies) fixes CVE-2026-140242 in the archives npm and npx
# unpack. Swapped here, in the stage every image copies npm from, so no copy of npm keeps the old tar.
# The pack and install at the end prove that npm still packs and unpacks archives with it.
RUN cd /tmp && npm pack --silent tar@7.5.24 && \
    test "$(node -p "'sha512-'+require('crypto').createHash('sha512').update(require('fs').readFileSync('tar-7.5.24.tgz')).digest('base64')")" \
        = "sha512-to/OxuCk5DeVONcjjODT7aeoRq5NIPPlfPc0tNML+wLlnf6u5BcJz97Uukv3pT3jzorkFhUevylkAiBr+ZmV2w==" && \
    dir=/usr/local/lib/node_modules/npm/node_modules/tar && rm -rf "$dir" && mkdir -p "$dir" && \
    tar -xzf tar-7.5.24.tgz -C "$dir" --strip-components=1 && rm -f tar-7.5.24.tgz && \
    test "$(node -p "require('$dir/package.json').version")" = 7.5.24 && \
    mkdir -p /tmp/npm-check/use && cd /tmp/npm-check && printf '{"name":"npm-check","version":"1.0.0"}' > package.json && \
    npm pack --silent && cd use && printf '{"name":"use","version":"1.0.0","dependencies":{"npm-check":"file:../npm-check-1.0.0.tgz"}}' > package.json && \
    npm install --package-lock-only --ignore-scripts --offline --no-audit --no-fund --silent && npm ci --ignore-scripts --offline --no-audit --no-fund --silent && \
    test -f node_modules/npm-check/package.json && cd / && rm -rf /tmp/npm-check /root/.npm

FROM ${RUNTIME_BASE_IMAGE} AS runtime-base

# Presentation previews are converted to PDF at request time. The published
# runtime base historically included Writer and Calc only, leaving the soffice
# wrapper present but unable to load PPT/PPTX files.
# Install CJK fallback fonts until they are available in the published runtime
# base image. LibreOffice uses these when documents reference unavailable fonts.
# git: the worker's repository_fetch (WP-63) clones public repositories outside the sandbox with the distribution's git.
# ripgrep: storage search runs grep stages through it (same: until the base has it).
# Tesseract: the CPU OCR fallback (app/modules/ocr), here so an image on an older published base has it too, with its
# Hindi model, which reads the Devanagari lines of scans (checked by hash at the end of the build). OCRmyPDF never uses
# Ghostscript (AGPL); the check keeps it out.
# Node.js comes from the digest-pinned official image, not a remote setup script piped to a shell (SEC-D-11).
# A newer published base has npm already: it is removed first, so that files of two versions never mix.
RUN rm -rf /usr/local/lib/node_modules/npm
COPY --from=node-runtime /usr/local/bin/node /usr/local/bin/node
COPY --from=node-runtime /usr/local/lib/node_modules/npm /usr/local/lib/node_modules/npm
RUN ln -sf ../lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm && \
    ln -sf ../lib/node_modules/npm/bin/npx-cli.js /usr/local/bin/npx && \
    node --version
RUN --mount=type=cache,target=/var/cache/apt,sharing=locked \
    apt-get update && apt-get install -y --no-install-recommends \
    libreoffice-impress-nogui fonts-noto-cjk git ripgrep \
    tesseract-ocr tesseract-ocr-osd tesseract-ocr-eng tesseract-ocr-hin \
    && rm -rf /var/lib/apt/lists/* /tmp/* /var/tmp/* \
    && ! command -v gs && test "$(dpkg -l | grep -c ghostscript)" = 0

# -----------------------------------------------------------------------------
# Stage 1: Node.js Backend Build
# -----------------------------------------------------------------------------
# Compiled once, on the builder's own architecture: under emulation this stage took half an hour. Only the modules
# below differ by architecture.
FROM --platform=$BUILDPLATFORM node:24-slim@sha256:115c0283a4266dd3efe6c0cd3841738842d8fd66fb8b4fd2eebbaee2ff7d27b8 AS nodejs-backend
WORKDIR /app/backend

COPY backend/nodejs/apps/package*.json ./
COPY backend/nodejs/apps/tsconfig.json ./

# No install scripts on any architecture: the lock ships every native part prebuilt (sharp, msgpackr-extract),
# and what the scripts would add is telemetry (@scarf/scarf), a bun binary nothing runs, or a version notice
# (contracts/supply-chain/install-scripts.json). A package that needed an
# `npm rebuild` could not be built in this stage: it needs one on the image's own architecture.
RUN --mount=type=cache,target=/root/.npm,sharing=locked \
    npm ci --ignore-scripts

COPY backend/nodejs/apps/src ./src
# The licence public keys the image trusts, written into the source before it is compiled. Release builds pass
# both (release-publish.yml) and fail without a key; other builds pass neither and read the key from env at run time.
ARG PIPESHUB_LICENSE_PUBLIC_KEYS=""
ARG PIPESHUB_LICENSE_KEYS_REQUIRED=""
COPY backend/nodejs/apps/docker/pin-license-keys.js ./docker/
RUN node docker/pin-license-keys.js src/ee/modules/license/license-trust.ts
RUN npm run build

# tsc does not emit .hbs, and emailTemplates.ts reads them from ${process.cwd()}/src
# at runtime, so every template under src is staged here with its path kept.
# The same goes for the API reference a plug-in brings (openapi-overlay.yaml in
# its directory).
RUN mkdir -p /app/templates && cd src && find . \( -name '*.hbs' -o -path './plugins/*/openapi-overlay.yaml' \) -exec cp --parents {} /app/templates/ \;

# The modules the image runs with: no dev dependencies, and the prebuilt native parts of the image's architecture.
ARG TARGETARCH
RUN --mount=type=cache,target=/root/.npm,sharing=locked \
    rm -rf node_modules && \
    npm ci --omit=dev --ignore-scripts --os=linux --libc=glibc --cpu="$(echo "$TARGETARCH" | sed 's/^amd64$/x64/')"

# -----------------------------------------------------------------------------
# Stage 2: Frontend Build (Next.js in `frontend/`)
# -----------------------------------------------------------------------------
# Static export so the Node.js API can serve files from `backend/dist/public`.
# The files are the same for every architecture, so they are built once, on the builder's own: under emulation this
# stage took an hour.
FROM --platform=$BUILDPLATFORM node:24-slim@sha256:115c0283a4266dd3efe6c0cd3841738842d8fd66fb8b4fd2eebbaee2ff7d27b8 AS frontend-build
WORKDIR /app/frontend
# Next.js sends anonymous usage data to Vercel from `next build` unless this is set.
ENV NEXT_TELEMETRY_DISABLED=1

COPY frontend/package*.json ./

# No install scripts (C644-FU-1): optional packages stay in, so the lock's own platform builds of next's SWC and
# unrs-resolver's napi binding are installed from it and nothing is fetched outside the lock at build time.
RUN --mount=type=cache,target=/root/.npm,sharing=locked \
    npm config set legacy-peer-deps true && \
    npm ci --ignore-scripts

COPY frontend/ ./

# V8's default heap scales with the build host's memory (about 2 GB in an 8 GB
# container), and `next build` outgrew it and died with "JavaScript heap out of
# memory". A fixed limit makes the build behave the same on every host; raise it
# with --build-arg FRONTEND_BUILD_HEAP_MB=... if needed.
ARG FRONTEND_BUILD_HEAP_MB=4096
# Force static export for container builds by setting the env flag that
# `frontend-new/next.config.mjs` already uses to enable `output: 'export'`.
RUN NODE_OPTIONS="--max-old-space-size=${FRONTEND_BUILD_HEAP_MB}" ELECTRON_STATIC=1 npm run build && \
    node scripts/compress-static.mjs out && \
    mkdir -p /out && \
    cp -a out/. /out/

# -----------------------------------------------------------------------------
# Stage 3: Final Runtime Image
# -----------------------------------------------------------------------------
FROM runtime-base AS runtime
WORKDIR /app

# Unprivileged runtime user (uid/gid 1000, matching the Helm chart's runAsUser).
# Its home stays /root so every on-disk path is unchanged across the upgrade:
# local storage records absolute file:// URLs under ~/.local, and existing
# volumes and custom mounts target /root/.local and /root/.cache/huggingface.
# docker-entrypoint.sh hands root-owned data from earlier releases over to it.
# The account must exist (torch resolves its cache directory through getpass),
# and /home/user, the HOME the Helm chart sets, must be writable by it.
RUN groupadd --gid 1000 pipeshub && \
    useradd --uid 1000 --gid 1000 --home-dir /root --no-create-home \
        --shell /usr/sbin/nologin pipeshub && \
    install -d -o 1000 -g 1000 /root/.cache /root/.local /home/user && \
    chown 1000:1000 /root
ENV HOME=/root
# Repositories pushed through the Local Repository API are mirrored on the data volume, so they survive the container being replaced.
ENV PIPESHUB_LOCAL_REPO_STORE=/data/pipeshub/local-repos
# Pinned so the baked models are still found when HOME is overridden (the
# Helm chart sets HOME=/home/user).
ENV HF_HOME=/root/.cache/huggingface \
    NLTK_DATA=/root/nltk_data \
    PLAYWRIGHT_BROWSERS_PATH=/root/.cache/ms-playwright

# Point fastembed at the pre-populated cache we copy in below, matching the
# FASTEMBED_CACHE_PATH used at build time in the python-deps stage.
ENV FASTEMBED_CACHE_PATH=/root/.cache/fastembed

# Cap ML thread fan-out (PyTorch/OpenBLAS/MKL). runtime_threads.py applies this
# default to all libraries unless OMP_NUM_THREADS is set (in .env, say), which wins.
ENV PIPESHUB_OMP_DEFAULT=2

# Several third-party deps (talon, pysbd, ...) ship regex string literals with
# unescaped backslashes and hit Python 3.12+'s SyntaxWarning at import time.
# We don't control their source, and new deps can hit this same issue, so
# suppress the class globally rather than patching each import site.
ENV PYTHONWARNINGS="ignore::SyntaxWarning"

# Copy Python site-packages from build stage
COPY --from=python-deps /usr/local/lib/python3.12/site-packages /usr/local/lib/python3.12/site-packages
COPY --from=python-deps /usr/local/bin /usr/local/bin

# Copy ML model data (dense HF embeddings + reranker, sparse fastembed, NLTK)
COPY --chown=1000:1000 --from=python-deps /root/.cache/huggingface /root/.cache/huggingface
COPY --chown=1000:1000 --from=python-deps /root/.cache/fastembed /root/.cache/fastembed
COPY --chown=1000:1000 --from=python-deps /root/nltk_data /root/nltk_data

# Layout model for the pdfplumber PDF parser (tables, figures), so it needs no
# download at runtime. Only its own cache dir is handed over: a chown of the
# whole cache would copy every baked model into this layer.
RUN python -c "from huggingface_hub import hf_hub_download; hf_hub_download('docling-project/docling-layout-heron-onnx', 'model.onnx', revision='40bde044036bb181c130ddf6c51792187268748f')" && \
    chown -R 1000:1000 /root/.cache/huggingface/hub/models--docling-project--docling-layout-heron-onnx

# The Docling PDF models, root-owned and read-only to the services (uid 1000). Outside HF_HOME on purpose: an existing
# volume mounted there would hide them. --link keeps the layer independent of the ones before it.
COPY --link --from=docling-models /out/opt /opt

# Copy Playwright browser binaries
COPY --chown=1000:1000 --from=python-deps /root/.cache/ms-playwright /root/.cache/ms-playwright
# The system libraries the browser links against (libatk, libnss3, ...): the copy above brings only its own files. The
# list is the installed Playwright's, for this Debian release. The build fails when a library is still missing: at run
# time the web connector would only fall back to plain HTTP and store pages built by scripts nearly empty.
RUN --mount=type=cache,target=/var/cache/apt,sharing=locked \
    set -e; \
    python -m playwright install-deps chromium; \
    rm -rf /var/lib/apt/lists/* /tmp/* /var/tmp/*; \
    browsers=$(find "$PLAYWRIGHT_BROWSERS_PATH" -type f \( -name chrome-headless-shell -o -name headless_shell -o -name chrome \)); \
    test -n "$browsers" || { echo "no Chromium under $PLAYWRIGHT_BROWSERS_PATH" >&2; exit 1; }; \
    missing=$(ldd $browsers | grep 'not found' || true); \
    test -z "$missing" || { echo "Chromium cannot start, libraries missing: $missing" >&2; exit 1; }

# Copy Node.js backend (already pruned)
COPY --from=nodejs-backend /app/backend/dist ./backend/dist
COPY --from=nodejs-backend /app/templates ./backend/src
COPY --from=nodejs-backend /app/backend/src/modules/api-docs/pipeshub-openapi.yaml ./backend/src/modules/api-docs/pipeshub-openapi.yaml
COPY --from=nodejs-backend /app/backend/node_modules ./backend/dist/node_modules

# Copy frontend build (normalized to /out by the selected frontend stage)
COPY --from=frontend-build /out ./backend/dist/public

# Copy Python application code
COPY backend/python/app/ /app/python/app/
COPY backend/python/harness_core/ /app/python/harness_core/
COPY backend/python/harness_engines/ /app/python/harness_engines/
# The default CPU OCR engine's models (OnnxTR), pinned by sha256 in app/modules/ocr/models.py, baked in like the
# embedding and layout models so no OCR model is downloaded at run time. Air-gapped hosts fetch them with the same
# script and point OCR_MODEL_DIR at the folder.
RUN python /app/python/app/modules/ocr/models.py fetch /root/.cache/pipeshub-ocr && \
    chown -R 1000:1000 /root/.cache/pipeshub-ocr
ENV OCR_MODEL_DIR=/root/.cache/pipeshub-ocr
# Fail the build, not every scanned file, when an engine is missing: Tesseract and its Hindi model, OnnxTR's models,
# RapidOCR's models.
RUN python /app/python/app/modules/ocr/models.py engines /root/.cache/pipeshub-ocr
# The engine image build files (Dockerfiles, licences, the pinned tool locks), beside this release's allowlist, so
# `install.sh --enable-engines` builds the engine images from the pinned app image instead of downloading source it
# could not verify (supply chain DOWNLOAD-HASH). The installer copies them out with harness_engines' allowlist.json and
# pipeshub/ into the repository layout engine-build.sh reads.
COPY deployment/sandbox-images/ /app/engine-src/deployment/sandbox-images/
# .dockerignore drops Dockerfiles and *.md everywhere: fail here, not at the first --enable-engines, if it drops one.
RUN sh /app/engine-src/deployment/sandbox-images/check-build-files.sh /app/python/harness_engines

# Bytecode for the app's own code, built here: the code is root-owned and the services run as uid 1000, so none can
# write __pycache__, and every process compiled every module it imports on every start. That cost each service its
# start time and kept the compiler's peak in its heap: the idle harness worker held about 45 MiB of it (R25OPS-FU-1).
RUN python -m compileall -q -j 0 /app/python/app /app/python/harness_core /app/python/harness_engines

# The durable worker imports the query container directly, unlike query_main
# which imports edition_config first. Instantiate it during the image build so
# import-order cycles cannot ship as a worker restart loop.
RUN cd /app/python && python -c 'from app.containers.query import QueryAppContainer; QueryAppContainer.init("agent_harness_worker_build_check")'

# Copy the process monitor script
COPY deployment/process_monitor.sh /app/process_monitor.sh

RUN chmod +x /app/process_monitor.sh && \
    install -d -o 1000 -g 1000 /app/python/logs /data/pipeshub && \
    chown 1000:1000 /app /app/backend

# Code stays root-owned (read-only to the app); only the dirs above, which the
# services create log and state files in, belong to the runtime user. The image
# starts as root so the entrypoint can take over data from earlier root-running
# releases; it drops to uid 1000 with no capabilities before any service starts.
COPY --chmod=755 deployment/docker-entrypoint.sh /usr/local/bin/docker-entrypoint.sh

# A container logs to stdout and the platform keeps it (Compose's logging
# driver, the kubelet). Node's file logs are opt-in to a declared, writable
# NODE_LOG_DIR, so no uid needs a writable path inside the image to log.
ENV NODE_LOG_FILES=false

# The sandbox plane this image speaks: 2 is the broker behind the Docker API proxy's broker profile (R43-SOCK).
# rollback.sh reads it to warn before a rollback that would lose code execution; raise it with an incompatible change.
LABEL ai.pipeshub.sandbox-plane.version="2"

# What this image can run, for the installer and the chart to choose by (an image without the label predates them all
# and gets the upstream layout): the sandbox broker and egress proxy, SECRET_KEY read from a file, the agent harness,
# the engine image build files under /app/engine-src, the Private AI modes (model calls held to local models), and the
# shallow /health/live route of the parsing service (the chart probes liveness there only when the capability is listed),
# and the app's /api/v1/health/ready route (the chart probes readiness there only when ready-probes is listed),
# and TLS to a Qdrant or Neo4j with a private CA (QDRANT_TLS_*, NEO4J_TLS_*).
# release_tooling_test.sh keeps install.sh's list equal to this one.
LABEL ai.pipeshub.capabilities="sandbox-broker,secret-key-file,agent-harness,engine-build-files,ai-mode,live-probes,gvisor-release-floor,ready-probes,external-store-tls,kafka-env-config"

# Which build this image is; each service returns it from /health. Declared
# last so a new commit rebuilds only these layers. With no build args the
# variables are empty and the services report null.
ARG APP_VERSION=""
ARG GIT_COMMIT=""
# "slim" on the slim release image: the update notice's upgrade command keeps a slim install on X.Y.Z-slim.
ARG IMAGE_VARIANT=""
ENV APP_VERSION=${APP_VERSION} \
    GIT_COMMIT=${GIT_COMMIT} \
    PIPESHUB_IMAGE_VARIANT=${IMAGE_VARIANT}
LABEL org.opencontainers.image.version=${APP_VERSION} \
      org.opencontainers.image.revision=${GIT_COMMIT}

EXPOSE 3000 8002 8092 8093

ENTRYPOINT ["/usr/local/bin/docker-entrypoint.sh"]
CMD ["/app/process_monitor.sh"]
