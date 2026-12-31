# Agent harness: air-gapped install

Checklist item C15.04 (OP-04), part of the [operator guide](operator-guide.md). An air-gapped install has no
route to the internet: images come from a private registry or from archives, models run inside the network, and
nothing phones home. This page lists everything a PipesHub install with the agent harness fetches, and how to
supply each piece offline. The settings named here are checked against the shipped files by
`backend/python/tests/cohesion/test_wp87_air_gapped.py`.

## What an install fetches

| What | Where it normally comes from | Offline |
|---|---|---|
| The PipesHub image (app, sandbox broker and egress proxy share it) | Docker Hub `pipeshubai/pipeshub-ai` | A private registry (`PIPESHUB_IMAGE`) or `docker load` |
| The code sandbox image (`run_code`) | Docker Hub `pipeshubai/pipeshub-sandbox` | A private registry (`SANDBOX_DOCKER_IMAGE`) or `docker load` |
| Store images (MongoDB, Redis, Qdrant, Neo4j, …) | Docker Hub, Quay | Load them under the same names (Compose), or set each repository (Helm) |
| Coding-engine images (`pxh-*-tools`) | Built on the deployment by `deployment/sandbox-images/engine-build.sh` | Build on a connected host, then `docker load` on the Docker host the sandbox broker uses |
| Engine binaries | The engines' release downloads, at image build time only | Inside the images; nothing is downloaded at run time |
| Skills | Built-in packs ship in the image; an org's own skills are stored in its graph | Nothing to mirror; set `SKILL_IMPORT_FROM_INTERNET=false` (Helm: `config.skillImportFromInternet`) so imports from npm, GitHub, the skill catalog or a URL are refused before any request, and import a skill from an uploaded archive |
| Embedding and layout models | Hugging Face, at image build time (the `latest` image) or at first use (`slim`) | Use the `latest` image, or carry a filled model cache; set `HF_HUB_OFFLINE=1` |
| Chat and engine models | A hosted provider | An in-network endpoint: Ollama, LM Studio or any OpenAI-compatible server ([ai-models.md](../../ai-models.md)) |

## Images

### Docker Compose

`install.sh` and `docker-compose.yml` read the PipesHub images from two settings, written to `.env`:

- `PIPESHUB_IMAGE` (default `pipeshubai/pipeshub-ai`) with `IMAGE_TAG`: the app, the sandbox broker and the
  egress proxy;
- `SANDBOX_DOCKER_IMAGE` (default `pipeshubai/pipeshub-sandbox:${IMAGE_TAG}`): the code sandbox.

Name both when you install; the installer writes them to `.env` (the sandbox image as `SANDBOX_DOCKER_IMAGE`):

```sh
PIPESHUB_IMAGE=registry.internal:5000/pipeshubai/pipeshub-ai PIPESHUB_VERSION=<tag> \
PIPESHUB_SANDBOX_IMAGE=registry.internal:5000/pipeshubai/pipeshub-sandbox:<tag> \
  ./install.sh --no-pull
```

**From the release's offline bundle (recommended).** Each signed release attaches, per CPU architecture,
`pipeshub-offline-<version>-<arch>.manifest`, its signature `….manifest.sigstore.json`, the archive parts it names
(`….tar.gz.00`, `.01`, …: every image of a default install),
`pipeshub-offline-<version>-<arch>-deploy.tar.gz` (the Compose files and `install.sh`), `….SHA256SUMS` and
`sigstore-trusted-root.json`. Copy them into one folder on the host.

Check them **before unpacking the deploy archive**: the installer is inside it. The signature is checked against
`sigstore-trusted-root.json`, which travels in the same folder, so whoever can replace the folder can replace it too.
Compare it first with the SHA-256 below, taken from a source that did not travel with the bundle: open this page on
github.com from a connected machine, at the tag of the release you are installing.

| File | SHA-256 |
|---|---|
| `sigstore-trusted-root.json` | `6494e21ea73fa7ee769f85f57d5a3e6a08725eae1e38c755fc3517c9e6bc0b66` |

Then run this in the folder, with the root SHA-256, version and architecture filled in. It needs `cosign` (v2.4 or
newer, checked against its published checksum) on the `PATH`, and stops at the first check that fails:

```bash
root_sha256=<the SHA-256 above, from github.com>
m=pipeshub-offline-<version>-<arch>.manifest
deploy=pipeshub-offline-<version>-<arch>-deploy.tar.gz
echo "$root_sha256  sigstore-trusted-root.json" | sha256sum -c - \
  && cosign verify-blob --offline --new-bundle-format --bundle "$m.sigstore.json" --trusted-root sigstore-trusted-root.json \
    --certificate-identity-regexp '^https://github\.com/pipeshub-ai/pipeshub-ai/\.github/workflows/release-publish\.yml@refs/tags/v[0-9]' \
    --certificate-oidc-issuer https://token.actions.githubusercontent.com "$m" \
  && grep -q "^file $deploy " "$m" \
  && awk -v f="$deploy" '$1 == "file" && $2 == f { print $3 "  " $2 }' "$m" | sha256sum -c - \
  && tar -xzf "$deploy"
```

`….SHA256SUMS` checks that every file was copied whole; it is not signed, so it proves nothing about their origin.
Then `cd deployment/docker-compose` and run:

```sh
./install.sh --offline-bundle /media/pipeshub/pipeshub-offline-<version>-amd64.manifest
```

Before anything is loaded, the installer checks the manifest's signature offline: it was signed by
`release-publish.yml` at a version tag (keyless Sigstore), and the transparency-log proof in the `.sigstore.json` is
checked against the Sigstore trusted root the installer pins by SHA-256. Then each part's SHA-256 against the
signed manifest, then `docker load`, then that every image the manifest names is present. Any failure stops the
install with what to do; nothing is loaded or started. `--offline-bundle` implies `--no-pull` and takes the version
from the manifest. `PIPESHUB_IMAGE_VERIFY=warn` does not skip the signature here (the release signs every bundle it
publishes); `off` skips it and still checks the checksums. PipesHub's releases are signed
keyless; `PIPESHUB_IMAGE_PUBKEY` is only for a bundle or mirror you signed with your own key.

With `--no-pull` (or `PIPESHUB_NO_PULL=1`) the installer uses the images already on the host instead of refreshing
them, and an upgrade keeps the sandbox image you set. Docker still pulls an image the install names and the host
lacks, so load every image first: `docker compose config --images` lists them. The installer's outbound check
only warns, so the install completes without a route out. Further Compose files, such as your own network or
proxy settings, go in `PIPESHUB_COMPOSE_OVERRIDES` (colon-separated); every later `install.sh` command reads them
from `.env`.

The store images are named in `docker-compose.yml` without a registry setting. Load them onto the host under
the names the file uses (pull from your mirror and `docker tag` to the name, or `docker load` an archive saved on
a connected host):

| Service | Image |
|---|---|
| `mongodb` | `mongo:8.0.17` (`MONGO_IMAGE_TAG` sets the tag) |
| `mongodb-users` | `mongo:8.0.17` (the same image) |
| `redis` | `redis:7.4.12-bookworm` |
| `qdrant` | `qdrant/qdrant:v1.20.2`; upgrading a volume last opened by 1.15 also needs `qdrant/qdrant:v1.15.5`, `v1.16.3`, `v1.17.1`, `v1.18.3` and `v1.19.2`, which `install.sh` runs one after another (Qdrant migrates one minor release at a time; the `qdrant` service's storage guard refuses a volume more than one minor behind its image, see [ADVANCED_DEPLOYMENT.md](../../../deployment/docker-compose/ADVANCED_DEPLOYMENT.md#qdrant-storage-upgrades)) |
| `neo4j` | `neo4j:5.26.0` |
| `neo4j-users` | `neo4j:5.26.0` (the same image) |
| `arango` | `arangodb:3.12.4` |
| `arango-users` | `arangodb:3.12.4` (the same image) |
| `etcd` | `quay.io/coreos/etcd:v3.5.17` |
| `zookeeper` | `confluentinc/cp-zookeeper:7.9.0` |
| `kafka-1` | `confluentinc/cp-kafka:7.9.0` |
| `kafka-init` | `confluentinc/cp-kafka:7.9.0` (the same image) |
| `web-readers-gateway` | `nginx:1.27.5-alpine` |
| `searxng` | `searxng/searxng:2026.9.30-a9d990033` |
| `crawl4ai` | `unclecode/crawl4ai:0.9.4` |
| `postgres` | `pipeshubai/postgres:18-11` (`PG_IMAGE`, `PG_MAJOR` and `PG_IMAGE_REV` set it; built from `deployment/docker-compose/postgres`) |
| `pgbouncer` | `pipeshubai/postgres:18-11` (the same image) |
| `pipeshub-migrate` | `pipeshubai/pipeshub-migrate:latest` (`PIPESHUB_MIGRATE_IMAGE` and `IMAGE_TAG` set it; built from `backend/db/Dockerfile`) |
| `postgres-exporter` | `quay.io/prometheuscommunity/postgres-exporter:v0.20.1@sha256:ac5ec343104fae0e2d84a27bb8d69b38430a11910c5382cad85d478d2bab713e` (`postgres-metrics` profile, on by default with PostgreSQL) |
| `pgbouncer-exporter` | `quay.io/prometheuscommunity/pgbouncer-exporter:v0.12.1@sha256:30f31b6c2efdad3647f8182cc7c1a3a19e42bae5d17387694989f969371c230d` (`postgres-metrics` profile, on by default with PostgreSQL) |
| `local-llm` | `ghcr.io/ggml-org/llama.cpp@sha256:7749304db2a3d77d469eaebd7c7d094a54e132ad3e060955531bca4cdcba0373` (`local-ai` profile; its model file is copied into `LOCAL_LLM_MODELS_DIR`, see `deployment/docker-compose/scripts/local-ai-model.sh`) |

Only the services of your profile run (`slim` uses Neo4j and Redis; `full` adds ArangoDB, etcd and Kafka; web search
is optional and needs the internet anyway). The PostgreSQL services run only under the `postgres` and
`postgres-migrate` profiles. Releases from 2.0 publish their two images; for a checkout ahead of a release, build them on
a connected host. Either way `docker load` them under these names. With every image on the host, `install.sh --no-pull` and
`--offline-bundle` build nothing (each image must be there for the platform its service runs on: the service's
`platform:`, else `DOCKER_DEFAULT_PLATFORM`, when one is set); by hand, start with `docker compose up -d --no-build`.
The migration image must be the one of the app image's release, which has the same tag. If a Compose file of your own sets
`pull_policy: build` on the migration job, the installer uses the image it finds only when it was built from this checkout
(the image records a digest of its source and its Dockerfile, `backend/db/source-digest.sh`).
Otherwise it names the image, and Compose rebuilds it, which needs the internet. On an air-gapped host, build it from
this checkout on a connected host and `docker load` it again. To take this checkout's digest, the installer exports the
Dockerfile's `source` stage with `docker build --target source --output type=local,...`, which needs no internet but
does need BuildKit (the `docker buildx` plugin; `docker buildx version` checks it, and `DOCKER_BUILDKIT=0` turns it
off) and a checkout it can read. When that export fails, the installer says it could not check the image, not that the
image differs, and Compose rebuilds it, which needs the internet: reloading the image does not help, so install the
buildx plugin and run again. With PostgreSQL, the installer also turns on the `postgres-metrics` profile unless you run it with
`PIPESHUB_PG_METRICS=off`, so mirror the two exporter images above as well, or turn the profile off. The monitoring
overlay takes `PROMETHEUS_IMAGE` and `GRAFANA_IMAGE`.

`local-llm` is named by digest, and `docker load` restores an image's tags, not the digest it was pulled by, on
Docker's classic image store. So the offline host, and the connected host that saves the image, must use Docker's
containerd image store (`docker info -f '{{.DriverStatus}}'` names the containerd snapshotter; [Docker: containerd
image store](https://docs.docker.com/engine/storage/containerd/)). Save it under a tag and check the digest name on
the offline host before you install:

```bash
# Connected host
docker pull ghcr.io/ggml-org/llama.cpp@sha256:7749304db2a3d77d469eaebd7c7d094a54e132ad3e060955531bca4cdcba0373
docker tag ghcr.io/ggml-org/llama.cpp@sha256:7749304db2a3d77d469eaebd7c7d094a54e132ad3e060955531bca4cdcba0373 \
  ghcr.io/ggml-org/llama.cpp:pipeshub-local-llm
docker save ghcr.io/ggml-org/llama.cpp:pipeshub-local-llm -o local-llm.tar
# Offline host: the second command must print the image, not "No such image"
docker load -i local-llm.tar
docker image inspect -f '{{.Id}}' ghcr.io/ggml-org/llama.cpp@sha256:7749304db2a3d77d469eaebd7c7d094a54e132ad3e060955531bca4cdcba0373
```

An image saved by its digest alone loads untagged, and the digest name does not find it.

### Helm

The chart prefixes `global.imageRegistry` to every image it renders: the PipesHub image (app and sandbox broker
pods), every store, the sandbox image (`SANDBOX_DOCKER_IMAGE`), the broker's Docker-in-Docker sidecar and the docker
proxy; it also passes it to the bundled MongoDB and Redis charts. The image path is kept, so the mirror holds
`quay.io/coreos/etcd` as `registry.internal:5000/coreos/etcd`. An image you set to a reference naming its own
registry (for example `other.example/etcd`) keeps that registry. Coding-engine images use
`agentHarness.engineImageRegistry`, which defaults to `global.imageRegistry`. The Bitnami charts refuse a registry
they do not know unless `global.security.allowInsecureImages` is true. A values file for a mirror at
`registry.internal:5000`:

```yaml
global:
  imageRegistry: registry.internal:5000
  security:
    allowInsecureImages: true
config:
  skillImportFromInternet: "false"
```

Add `imagePullSecrets` if the registry needs credentials. The chart's MongoDB and Redis charts are vendored, so
`helm dependency build` needs no network. With this file every image the chart renders comes from the mirror
(the test renders the chart with it and checks every `image:`). Its `config` block turns off skill import from the
internet.

### Coding-engine images

The engine images are pinned by name in `backend/python/harness_engines/allowlist.json`. The sandbox broker runs
only these names, and only an image it finds on its own Docker daemon or can pull under that exact name. With
`HARNESS_ENGINE_IMAGE_REGISTRY` set (Compose `.env`, passed to `pipeshub-ai` and `sandbox-broker`; Helm
`agentHarness.engineImageRegistry`), the worker asks for and the broker allows `{registry}/{name}` instead, and
the bare name is no longer allowed; digest and binary pins still hold:

| Engine | Image |
|---|---|
| opencode, ACP-opencode | `pxh-opencode-tools:1.18.34-ph7` |
| Codex | `pxh-codex-tools:0.160.0-ph7` |
| Claude Code | `pxh-claude-code-tools:2.1.319-ph7` |
| Gemini CLI | `pxh-gemini-tools:0.63.0-ph7` |
| Goose | `pxh-goose-tools:1.57.0-ph7` |
| Qwen Code | `pxh-qwen-tools:0.26.5-ph7` |
| DeepSeek Harness | `pxh-dsh-tools:0.2.2-rc.1-l4-ph7` |

Claude Code has one row per version this release accepts; you need the image of only the one your admin's
`claude` binary is, and new conversations use the newest one present.

On a connected host with the same CPU architecture, build each engine you will run
(`deployment/sandbox-images/engine-build.sh KIND`; DeepSeek Harness's build also installs the npm tree of its pinned lock, so it needs the npm registry; Claude Code takes the admin's own binary with `--binary PATH`, or, on a host that already runs PipesHub (it needs that install's `.env`), with `./install.sh --add-claude-code PATH`, which checks the binary against the accepted versions first;
and `--asset PATH` takes a release download you carried in), save them, and load them on the Docker host the
broker uses:

```sh
docker save pxh-opencode-tools:1.18.34-ph7 pxh-codex-tools:0.160.0-ph7 | gzip > pxh-engines.tar.gz
docker load -i pxh-engines.tar.gz
```

Or push them to your mirror under the same names and set `HARNESS_ENGINE_IMAGE_REGISTRY=registry.internal:5000`.
Without that setting a copy in your registry under another name is not used: pull it and `docker tag` it to the
name above. An image
the broker can neither find nor pull makes its engine unavailable (`broker.engine_image_unavailable`), and admins
see it refused before any run starts; the other engines keep working. The chart ships no egress proxy, which
engine sandboxes need, so coding engines run on Compose until the deferred Helm agent-sandbox work (P5.3).

Coding engines are off until `./install.sh --enable-engines` turns them on. With the images loaded it needs no
network and nothing on the host but Docker: it reads which images the app image's own allowlist names with the app
image's own Python (`docker run --pull=never --network none`, so the app image must be loaded first), looks for them
under the names the worker runs (`{registry}/{name}` with `HARNESS_ENGINE_IMAGE_REGISTRY`, pulled from that
registry when they are missing here) and builds nothing. Only building a missing image needs more on the host:
`engine-build.sh` runs there with `curl`, `python3`, `sha256sum`, `tar` and a route to github.com, pypi.org and
registry.npmjs.org, and the installer names the first one missing before it changes anything. A clone of the
repository is used for the build only when its allowlist pins exactly the images the app image names.
gVisor's download needs a route out, so on an air-gapped host install it by hand first
([GVISOR.md](../../../deployment/docker-compose/GVISOR.md), "By hand", with the files carried in); without it the
installer says so and engine runs are refused.

## Models

- **Chat and engine models.** Add an Ollama, LM Studio or OpenAI-compatible model in Workspace → **AI models**
  with its in-network address. The Model Gateway serves engines from the same configured models, so engines need
  no route out either.
- **Embeddings.** With no embedding model saved, the built-in embedding server (port 8002) runs `BAAI/bge-large-en-v1.5`
  (`BAAI/bge-m3` when `PIPESHUB_AI_MODE` is a Private mode; `python -m app.ai_mode.prefetch` fetches it). The `latest` image
  carries bge-large; the `slim` image downloads it on first use. Offline, use `latest`, or fill the `pipeshub_hf_cache`
  volume on a connected host, then set `HF_HUB_OFFLINE=1` and `TRANSFORMERS_OFFLINE=1` in `.env`.
- **Document layout.** The image carries the models Docling's PDF pipeline loads (the layout model
  `docling-project/docling-layout-heron` and the table model `docling-project/docling-models`, both table modes) in
  `/opt/pipeshub/docling-models`, at pinned commits, with their licence texts and a `NOTICE`. A complex PDF parses
  with no route out and no fill step. Check the directory on any host with:

  ```sh
  docker run --rm --entrypoint python -w /app/python IMAGE -m app.modules.parsers.pdf.docling_models verify
  ```

  A directory you mount elsewhere is named by `PIPESHUB_DOCLING_MODELS_DIR`; `off` makes Docling read the Hugging
  Face cache as before, and `DOCLING_ARTIFACTS_PATH` (Docling's own setting) wins over both. Only an image built
  with `BUNDLE_DOCLING_MODELS=0`, or an install that sets `off`, needs the cache filled. On a connected host, with
  the same image, this (with `off`, so the image's copy is not used) builds the parser's own converter and prints each model it now holds:

  ```sh
  docker compose -p pipeshub-ai run --rm --no-deps -w /app/python \
    -e PIPESHUB_DOCLING_MODELS_DIR=off pipeshub-ai \
    python -m app.modules.parsers.pdf.docling_models
  ```

  The fill stops with an error when `DOCLING_ARTIFACTS_PATH` is set in that container (Docling would read that
  directory and download nothing), so run it without that variable. The offline host then runs without it too, or
  sets the same variable and mounts that directory.

  The Compose files do not forward `PIPESHUB_DOCLING_MODELS_DIR` or `DOCLING_ARTIFACTS_PATH` from `.env`: the `-e`
  above applies to the fill container only. Pass the setting to the running service with an override file, with the
  directory mounted when you name one:

  ```yaml
  # docker-compose.override.yml
  services:
    pipeshub-ai:
      environment:
        - PIPESHUB_DOCLING_MODELS_DIR=off          # or the mounted directory, e.g. /models/docling
      # volumes:
      #   - ./docling-models:/models/docling:ro
  ```

  A named directory that fails `verify DIR` (run it on the connected host first) is not used: the parser falls back
  to the Hugging Face cache (log line `docling.models.source source=hub reason=verify_failed`), and offline that
  works only when the cache was filled as above.

  Then move the `pipeshub_hf_cache` volume to the air-gapped host (for example `tar` it out of a container that
  mounts it) before the first start, and keep `HF_HUB_OFFLINE=1`. The cache holds what was current when you filled
  it, and stays so offline.

## Checked with no route out

`deployment/e2e/run.sh airgap` (C15.04) runs the stack from a source tree on Docker networks with no route out
(`docker-compose.airgap.yml`): the `pipeshub` network is made internal like the others, only `pxh-ingress` (an
inbound-only forwarder, `ingress.py`) joins a routed network to publish the ports, nothing is pulled, and the
scripted model in the network serves chat, engines and embeddings. Once the stack is up, `airgap_check.py` proves
that every network of the stack is internal and that the app container can neither connect to a public address
nor resolve a public name; then a durable coding-engine run (opencode in a broker sandbox, its egress through the
proxy to the gateways only) and the chat-loop harness project run on it. It runs the app from the tree on
`python:3.12-slim`, not the shipped image.

`deployment/docker-compose/tests/airgap_install_smoke.sh` (R25-OPS) runs this page as written, with the image built
from the repository's `Dockerfile`: it lists every image the install names with `docker compose config --images`
and stops if one is missing (nothing is pulled), checks Docling's models are in the image (and fills a volume with
`python -m app.modules.parsers.pdf.docling_models` as an image built without them needs), then runs `install.sh --yes --no-pull` with `PIPESHUB_IMAGE`,
`PIPESHUB_SANDBOX_IMAGE`, `TELEMETRY_COLLECTION_FLAG=false`, `UPDATE_CHECK=off`, `HF_HUB_OFFLINE=1` and `HARNESS_ENGINE_RUNS=true`, and
an overlay (`PIPESHUB_COMPOSE_OVERRIDES`) that makes the `pipeshub` network internal and publishes the app only
through the inbound-only ingress. On that install, `airgap_check.py` holds (every network internal but the
ingress's, the app can neither connect out nor resolve a name), a scripted chat turn answers, an engine agent's
job runs opencode in a broker sandbox and finishes, and Docling parses a PDF with its own models.
Run with the drill option, it also rehearses [DR-DRILL.md](../DR-DRILL.md) on that install. This lane's host has no gVisor, so its engines
run on hardened runc (`PIPESHUB_ENGINES_WITHOUT_GVISOR=true`); keep gVisor in production.

## Phoning home

- **Product telemetry** is on unless you set `TELEMETRY_COLLECTION_FLAG=false` (Helm: `telemetry.collection.enabled`).
  Turn it off on an air-gapped install.
- **The update check** asks GitHub once a day, when an admin opens the app, whether a newer release is out, and
  sends no data about the install. It is on unless you set `UPDATE_CHECK=off` (Helm: `updateCheck.enabled: "off"`).
  Turn it off on an air-gapped install; without a route out it only fails quietly and retries hourly. `install.sh`
  does not save it, so put `UPDATE_CHECK=off` in your `PIPESHUB_ENV_EXTRA` file on a first install, or add the line to `.env`.
- **Skill import** from npm, GitHub, the skill catalog or a URL is refused with `SKILL_IMPORT_FROM_INTERNET=false`
  (Helm: `config.skillImportFromInternet: "false"`). Uploading a skill as a `.zip` or `.tar.gz` still works. The
  installer does not write this key, and a value exported in your shell is lost when the installer re-runs itself
  with `sudo`, so keep it in the `.env` file the installer writes next to the Compose files:
  - At install time, put `SKILL_IMPORT_FROM_INTERNET=false` in a file and pass it as `PIPESHUB_ENV_EXTRA=<file>`;
    the installer appends that file to the `.env` it writes, and later runs keep the line.
  - On a running install, add the line to `.env` and recreate the app:
    `docker compose -p <project> --env-file .env up -d --force-recreate --no-deps pipeshub-ai` (with the same `-f`
    files as your install).
- **Engines** run with their telemetry, update checks and sharing off, fixed in their launch settings, and their
  sandboxes reach only PipesHub's gateways through the egress proxy.
- **Connectors and web search** need the services they connect to; an air-gapped install indexes only sources
  inside the network.
