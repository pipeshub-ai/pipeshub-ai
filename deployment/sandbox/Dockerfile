# Pinned by digest (SEC-SC-11); Dependabot moves the digest and the tag together.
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

# Pinned to a patch release: 3.12.11 fixed tarfile's 'data' filter bypasses (CVE-2025-4517 and related). Bump
# deliberately, never below 3.12.11; the digest pins it (SEC-SC-11) and is that release's.
FROM python:3.12.14-slim@sha256:f77ac9e44ae96ef2c90b8053ea08c31f8be030f824196b0ae4db6d462c84e51f

LABEL maintainer="pipeshub" \
      description="Unified sandbox for Python, TypeScript, SQLite, and PostgreSQL code execution"

# System deps: Cairo/Pango for SVG/PDF rendering (WeasyPrint also loads pangoft2 and harfbuzz-subset),
# SQLite, PostgreSQL client, curl.
# iptables: containers on the egress bridge install their egress firewall at start
# (app/agent_loop_lib/sandbox/coding/egress_firewall.py), then drop to `sandbox`
# with no capabilities via setpriv (util-linux). Without iptables, networked runs
# fall back to no network.
# upgrade: the digest-pinned base keeps the Debian packages it was published with, so without it a rebuild still
# ships every base-layer CVE (libc, OpenSSL, zlib, Kerberos) that Debian has fixed since.
RUN apt-get update --error-on=any && \
    apt-get upgrade -y --no-install-recommends && \
    apt-get install -y --no-install-recommends \
        libcairo2 \
        libpango-1.0-0 \
        libpangocairo-1.0-0 \
        libpangoft2-1.0-0 \
        libharfbuzz-subset0 \
        fonts-dejavu-core \
        sqlite3 \
        postgresql-client \
        curl \
        gnupg \
        tzdata \
        iptables \
    && rm -rf /var/lib/apt/lists/*

# Node.js 24 LTS matches the application runtime (22 is the minimum).
# Node.js comes from the digest-pinned official image, not a remote setup script piped to a shell (SEC-D-11).
COPY --from=node-runtime /usr/local/bin/node /usr/local/bin/node
COPY --from=node-runtime /usr/local/lib/node_modules/npm /usr/local/lib/node_modules/npm
RUN ln -s ../lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm && \
    ln -s ../lib/node_modules/npm/bin/npx-cli.js /usr/local/bin/npx && \
    node --version && \
    test "$(node -p "require('/usr/local/lib/node_modules/npm/node_modules/tar/package.json').version")" = 7.5.24

# Global Node tools, from a committed lock (integrity-checked by npm ci)
COPY tsx/package.json tsx/package-lock.json /opt/tsx/
RUN npm ci --prefix /opt/tsx --omit=dev --ignore-scripts --no-audit --no-fund && \
    ln -s /opt/tsx/node_modules/.bin/tsx /usr/local/bin/tsx && \
    npm cache clean --force

# Python data-science and document-generation packages (requirements.in), installed from the hashed
# lock: wheels only, every file checked against its sha256, nothing resolved at build time (SEC-SC-07).
COPY requirements.lock /tmp/requirements.lock
# pip reaches PyPI with Groups limited to classic curves: OpenSSL 3.5 also offers ML-KEM, which makes the
# ClientHello span two packets, and some networks drop that handshake to PyPI's CDN so pip times out.
RUN printf 'openssl_conf=c\n[c]\nssl_conf=s\n[s]\nsystem_default=d\n[d]\nGroups=X25519:secp256r1:secp384r1\n' > /tmp/no-mlkem.cnf && export OPENSSL_CONF=/tmp/no-mlkem.cnf && \
    pip install --no-cache-dir --root-user-action=ignore --disable-pip-version-check \
        --require-hashes --only-binary=:all: --no-deps -r /tmp/requirements.lock && \
    rm /tmp/requirements.lock /tmp/no-mlkem.cnf

# Non-root user. The runtime also pins this user explicitly so an image built
# on this one cannot silently replace the image default with root.
RUN useradd --create-home --shell /bin/bash sandbox

# Directories the sandbox user needs to write into at runtime.
# /src   — container cwd; programs write output files here
# /output — $OUTPUT_DIR; alternate artifact output path
# /install — npm install --prefix target for TypeScript packages
# /deps, /node_modules — pip install --target and the packages a run reads
# The root is read-only at run time (SEC-A-04): each of these is the container's
# own anonymous volume, which starts as this directory and its owner.
RUN mkdir -p /src /output /install /deps /node_modules && \
    chown sandbox:sandbox /src /output /install /deps /node_modules && \
    chmod 750 /src /output /install /deps /node_modules
USER sandbox
WORKDIR /home/sandbox

# Pre-install Node packages in the sandbox user's home. The office-document
# creation libraries (pptxgenjs/docx/exceljs/pdfkit/pdf-lib) are deliberately
# pre-installed: the builtin skill packs steer agents to Node for document
# CREATION, and if only the Python equivalents are pre-installed the model
# takes the zero-friction path (python-pptx et al.) despite the guidance.
# Versions are locked so the execution environment cannot drift between builds.
COPY --chown=sandbox:sandbox package.json package-lock.json remove-unused-image-size.mjs ./
RUN npm ci --omit=dev --ignore-scripts && \
    node remove-unused-image-size.mjs && \
    rm package-lock.json remove-unused-image-size.mjs && \
    node -e "const ExcelJS=require('exceljs'); const PptxGenJS=require('pptxgenjs'); new ExcelJS.Workbook(); new PptxGenJS().addSlide().addText('sandbox dependency check',{x:1,y:1,w:4,h:1});" && \
    npm cache clean --force

WORKDIR /src
