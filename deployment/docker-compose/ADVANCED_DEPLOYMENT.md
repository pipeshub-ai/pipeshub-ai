# Advanced Deployment Options

This document covers non-interactive and manual deployment scenarios for PipesHub.
For the standard interactive install, see the [Deployment Guide in the main README](../../README.md#-deployment-guide).

---

## Contents

- [Installer flags](#installer-flags)
- [Standalone one-command install](#standalone-one-command-install)
- [Deployment types (slim vs. full vs. eval)](#deployment-types-slim-vs-full-vs-eval)
- [Environment overrides for CI / scripted installs](#environment-overrides-for-ci--scripted-installs)
- [Upgrading an existing Compose install](#upgrading-an-existing-compose-install)
- [One-click upgrades from the update notice](#one-click-upgrades-from-the-update-notice)
- [MongoDB replica set](#mongodb-replica-set)
- [Backups](#backups)
- [Qdrant storage upgrades](#qdrant-storage-upgrades)
- [A second instance on the same host](#a-second-instance-on-the-same-host)
- [Manual deployment with Compose profiles](#manual-deployment-with-compose-profiles)
- [Durable agent harness topology](#durable-agent-harness-topology)
- [Code execution: sandbox broker and egress proxy](#code-execution-sandbox-broker-and-egress-proxy)
- [Remote access and HTTPS](#remote-access-and-https)
- [External databases](#external-databases)
- [Secrets and configuration](#secrets-and-configuration)
- [Store credentials](#store-credentials)
- [Sign-in challenge and hidden email addresses](#sign-in-challenge-and-hidden-email-addresses)
- [Data of a deleted organization](#data-of-a-deleted-organization)
- [OAuth dynamic registration and device grant](#oauth-dynamic-registration-and-device-grant)
- [Runtime tuning (workers and query-service flags)](#runtime-tuning-workers-and-query-service-flags)
- [Code sandbox capacity](#code-sandbox-capacity)
- [Container outbound connectivity](#container-outbound-connectivity)
- [Trusting an internal CA](#trusting-an-internal-ca)
- [Developer / local build](#developer--local-build)
- [Soak-testing adaptive concurrency](#soak-testing-adaptive-concurrency)

---

## Installer flags

`install.sh` (and the one-command installer, which runs it) accepts:

| Flag | Description |
|------|-------------|
| `-y` / `--yes` | Accept all defaults; skip interactive prompts (CI-friendly) |
| `--version TAG` | Pin a specific image tag, e.g. `--version 2.0.0` |
| `--reconfigure` | Re-run the wizard and overwrite an existing `.env`. The saved version, deployment type, stores, public URL and secrets are the defaults, so `--reconfigure --yes` keeps them |
| `--print-env-only` | Write `.env` and print the compose command without starting containers |
| `--build` | Build images from your checkout instead of pulling prebuilt ones (cloned repository only) |
| `--no-pull` | Start from the locally cached image instead of refreshing it (air-gapped hosts, or to keep a known-good image) |
| `--upgrade` | Pull or rebuild images and recreate containers; data is preserved |
| `--rotate-signing-secrets` | Replace the JWT, scoped JWT and cookie signing secrets. Every session, refresh token, password-reset link, in-flight service token, personal access token and OAuth access token stops working; users create new personal access tokens. Needs an existing `.env`; combine with `--upgrade` to rotate during an image refresh |
| `--stop` | Stop the running stack; data is preserved |
| `--status` | Show the version, the containers and the services' health. Exit status 0 healthy, 1 not healthy, 3 not installed here, 4 could not tell (`.env` cannot be read, or Docker does not answer) |
| `--status --json` | The same as one JSON object for scripts: `installed`, `healthy` (`null` when it could not tell), `dockerAnswers`, `project`, `directory`, `imageTag`, `filesRelease`, `containers`, `services`. No setting's value is in it |
| `--logs [SERVICE]` | The last 200 log lines of every service, or of one (for example `pipeshub-ai`) |
| `--support-bundle` | Write `pipeshub-support-<time>.tar.gz` into the folder you run it from: versions, services, images, container states and restart counts, health, and the names of the settings in `.env`. Only settings that name a choice (such as `DATA_STORE`) show their value; every other one shows as set or empty. Logs and the rendered Compose configuration are left out, since they can hold anything: read logs with `--logs` and attach what you have checked. Nothing is sent anywhere |
| `--allow-http` | Accept a public URL that is plain `http://` (see [Remote access and HTTPS](#remote-access-and-https)) |
| `--uninstall` | Stop the stack and remove its data volumes (irreversible). With `--yes` an install on PostgreSQL keeps its database and the volumes that data needs (files, settings, search index), so that `./install.sh` brings it back; an interactive run asks |
| `--delete-postgres` | With `--uninstall`: remove the PostgreSQL data volume and everything else |
| `-h` / `--help` | Print the options and the environment overrides |

`install.sh` refuses `--rotate-signing-secrets` together with `--stop` or `--uninstall` and exits with an error. `--stop` and `--uninstall` act on the existing stack and exit without installing, so install and upgrade flags passed with them have no effect (`--yes` still skips the uninstall confirmation). Given both, `--stop` runs and `--uninstall` does not.

---

## Standalone one-command install

The recommended quickstart downloads and runs the installer without cloning:

```bash
curl -fsSL https://get.pipeshub.com/install | bash
```

`get.pipeshub.com/install` is a 302 to
[`https://raw.githubusercontent.com/pipeshub-ai/pipeshub-ai/main/install.sh`](https://raw.githubusercontent.com/pipeshub-ai/pipeshub-ai/main/install.sh)
(the root [`install.sh`](../../install.sh) wrapper). No extra hosting is required.
The wrapper then downloads `docker-compose.yml` and the in-tree installer for the
latest GitHub **release** (or the one `--version` names, or `PIPESHUB_REF`) into `./pipeshub` and runs the same
wizard. When the latest release cannot be read (no network, or GitHub's rate limit)
it stops; it never installs from `main` unless `PIPESHUB_REF=main` says so.

Run again in a folder that already has an install, it runs the files that are there:
nothing is downloaded or pulled. To upgrade with it:

```bash
curl -fsSL https://get.pipeshub.com/install | bash -s -- --upgrade --version X.Y.Z
```

Run it in the install folder or in the folder that holds it. On the slim image, name `X.Y.Z-slim`.

Standalone-only overrides:

| Variable | Values | Default |
|----------|--------|---------|
| `PIPESHUB_REF` | branch, tag, or commit SHA to install | the release `--version` names, else the latest |
| `PIPESHUB_DIR` | directory to download deployment files into | `./pipeshub` |

```bash
# Install a specific tag into a custom directory
PIPESHUB_REF=v0.7.0 PIPESHUB_DIR=/opt/pipeshub \
  bash -c "$(curl -fsSL https://get.pipeshub.com/install)"
```

Standalone mode installs prebuilt images only. Building from source (`--build`)
requires a full clone — see [Developer / local build](#developer--local-build).

---

## Deployment types (slim vs. full vs. eval)

| | **Slim** | **Full** | **Eval** |
|---|---|---|---|
| Image | `pipeshubai/pipeshub-ai:slim` | `pipeshubai/pipeshub-ai:latest` | `pipeshubai/pipeshub-ai:slim` |
| Embedding model | Downloaded on first use | Bundled in image (~1.3 GB extra) | Downloaded on first use |
| Documents (default) | PostgreSQL | PostgreSQL | MongoDB |
| Graph DB (default) | PostgreSQL | PostgreSQL | Neo4j (required) |
| Broker (default) | Redis Streams | Kafka + Zookeeper | Redis Streams |
| KV store (default) | Redis | Redis | Redis |
| Coding sandbox | Sandbox broker + egress proxy (`sandbox` profile) | Same | **Omitted** — `run_code` unavailable |
| Slack bot process | Starts | Starts | Skipped (`PIPESHUB_SKIP_SLACKBOT=true`) |
| RAM class | 16 GB host / 8 GB Docker VM | 16 GB+ | 8 GB-class laptop |
| Recommended for | Laptops, servers | Production, air-gapped | MCP search/ask demos |

Eval is **not** a fourth image tag. It is slim plus a smaller Compose topology.
Neo4j stays: records and ACLs live in the graph store, and search is not proven
without it. Do not drop Neo4j to save RAM.

```bash
PIPESHUB_DEPLOY_TYPE=eval ./install.sh --yes
```

A new install, from prebuilt images or built from source (`--build`), puts
documents and the graph in **PostgreSQL**
(`docker-compose.postgres-docstore.yml` and `docker-compose.postgres-graph.yml`,
saved in `PIPESHUB_COMPOSE_OVERRIDES`), with **Qdrant** for vectors and **Redis**
for the KV store and broker. The installer asks first; `PIPESHUB_STORES=classic`
keeps MongoDB and Neo4j. Eval keeps them too unless `PIPESHUB_STORES=postgres`
asks otherwise: search on eval is proven on Neo4j.

With prebuilt images, the PostgreSQL tables come from the release's own
migration image, `pipeshubai/pipeshub-migrate`, which has the app image's tag.
Releases before 2.0 have none, and this installer does not install them: its
Compose files are those of 2.x, which no 1.x release was tested with. A new
install of one takes that release's own installer
(`curl -fsSL https://get.pipeshub.com/install | PIPESHUB_REF=v1.3.0 bash -s -- --version 1.3.0`).
An app image of your own (`PIPESHUB_IMAGE`) keeps MongoDB and Neo4j
unless you name its migration image in `PIPESHUB_MIGRATE_IMAGE`. With `--no-pull`,
the migration image has to be on the machine already.

These always keep MongoDB and Neo4j: an offline bundle (it carries no PostgreSQL
or migration image), a directory that already has MongoDB or graph data volumes,
and an explicit `PIPESHUB_GRAPH_DB`. An existing `.env` (`--reconfigure` and
`--upgrade` included) keeps the stores it has, and so does a
`PIPESHUB_COMPOSE_OVERRIDES` file that sets `DATA_STORE` or `DOC_STORE` itself.
Asked with `PIPESHUB_STORES` for stores one of these does not keep, the
installer stops and changes nothing.

The difference between slim and full is the bundled embedding model and the message broker
(Redis Streams for slim, Kafka for full). etcd is opt-in: choose it at the prompts or
with `PIPESHUB_KV_STORE`.

**Slim** uses no extra broker or KV-store containers (Redis handles both).  
**Full** pre-bakes the [BAAI/bge-large-en-v1.5](https://huggingface.co/BAAI/bge-large-en-v1.5) embedding model so the first query does not stall waiting for a download.
**Eval** is slim without the sandbox image pull and without the Slack bot process.

### ArangoDB is being retired

PipesHub plans to remove ArangoDB as a graph database in 3.0. PostgreSQL holds the graph of a new install.

| | |
|---|---|
| **A new install** | The installer no longer offers ArangoDB. `PIPESHUB_GRAPH_DB=arango` still works for scripts that set it, and prints this notice. |
| **An install on ArangoDB** | Keeps working on every 2.x release. It gets fixes for security, permissions and data loss, and no new features. |
| **What to do** | Move to PostgreSQL before 3.0, with the command below. Do not switch `DATA_STORE` yourself: the graph holds your records and who may see them, and changing the setting copies nothing. |
| **Kubernetes** | The Helm chart cannot put the graph on PostgreSQL yet, so a release on ArangoDB has nowhere to move until it can. |

#### Move an ArangoDB install to PostgreSQL

One command moves the documents (MongoDB) and the graph (ArangoDB) of a Docker Compose install. Search vectors, settings
and uploaded files stay where they are. Upgrade to the latest 2.x release first, with its deployment files: see
[Upgrading an existing Compose install](#upgrading-an-existing-compose-install). An install pinned to a release needs
`--version X.Y.Z` to leave it (keep the `-slim` ending if `IMAGE_TAG` in `.env` has one).

```bash
cd deployment/docker-compose                   # one-line installs: the install folder, ./pipeshub unless you chose another
scripts/move-arangodb-to-postgres.sh --check   # can this install move? PipesHub keeps running
scripts/move-arangodb-to-postgres.sh           # the move
```

An install made with the one-line installer does not have these scripts. Copy the folder `deployment/docker-compose/scripts`
of the release you run from the [repository](https://github.com/pipeshub-ai/pipeshub-ai/tags) into the install folder first,
over the `scripts` folder that is there.

**What to expect**

- `--check` reads everything and moves nothing. It does start PostgreSQL beside your databases, adds its passwords to `.env`,
  and leaves both there for the move.
- PipesHub is unavailable from the moment you confirm until the command ends. The time depends on how much you have
  indexed. The backup is often the longest part, because it includes several GB of downloaded model files. Do not upgrade or
  start PipesHub meanwhile.
- The backup is not encrypted, and it holds your settings and passwords. If you have just made one yourself, `--no-backup`
  skips it; going back after the move then means restoring yours.
- You need free disk space for the backup and for a second copy of your documents and graph.
- Back up first what the command's backup leaves out: stores you run outside this Compose project (an external Qdrant, for
  example), your own Compose files and custom CA files. See [What is in a backup](BACKUP.md#what-is-in-a-backup).
- The command checks again, stops the application, backs up the project's volumes and `.env`, copies, compares every row, and checks that
  a sample of 50 people can open the same records as before. Only then does PipesHub start on PostgreSQL.
- Everyone has to sign in again afterwards.

**If it stops partway**, it says what happened and whether PipesHub is running. Run the same command again to go on, even
after a closed terminal or a restart. If the disk filled up, free some space first. Until the comparison has passed nothing
is switched, so you can also go back to how it was:

```bash
scripts/move-arangodb-to-postgres.sh --back
```

**After it succeeds**, sign in, search for something you know and open it. The old data stays in the volumes
`<project>_mongodb_data` and `<project>_arango_data`: delete them only when you are sure. From the first start on PostgreSQL,
what people add is only there, so going back then means restoring the backup ([BACKUP.md](BACKUP.md)) and losing what came
after it. After such a restore run `./install.sh --no-pull`: it starts MongoDB and ArangoDB again, which the move had taken out.

**What it refuses**, before the application stops and with no data moved: an install with custom sources, with a connector deletion under way, with an
external MongoDB, with a Compose file of your own that sets `DATA_STORE` or `DOC_STORE`, or with anything in the documents or the graph that PostgreSQL would not hold exactly. `--check` names what
is in the way. One case shows only during the copy: a link to a category, topic or language that no longer exists. The command
names it: go back with `--back`, delete that link in ArangoDB, and run the command again.

If you installed PipesHub with `sudo`, run this command with `sudo` as well.

The command reads the install from `.env` alone. If you set `PIPESHUB_ENV_FILE`, `PIPESHUB_PROJECT`, `COMPOSE_PROJECT_NAME`,
`PIPESHUB_COMPOSE_OVERRIDES` or `COMPOSE_FILE` in your shell, it stops and asks you to unset it. Put the project name
(`COMPOSE_PROJECT_NAME`) and the extra files (`PIPESHUB_COMPOSE_OVERRIDES`) in `.env` first.

---

## Environment overrides for CI / scripted installs

All variables are optional. When set, they suppress the corresponding interactive prompt.

| Variable | Values | Default |
|----------|--------|---------|
| `PIPESHUB_DEPLOY_TYPE` | `full` \| `slim` \| `eval` | interactive |
| `PIPESHUB_STORES` | `postgres` (documents and graph on PostgreSQL, Qdrant, Redis) \| `classic` (MongoDB and Neo4j) | `postgres` for a new install, `classic` for eval, offline bundles and releases before 2.0 ([details](#deployment-types-slim-vs-full-vs-eval)); an existing `.env` keeps its stores |
| `PIPESHUB_GRAPH_DB` | `neo4j` \| `arango` (setting it picks `classic`; `arango` is [being retired](#arangodb-is-being-retired)) | per deploy type |
| `PIPESHUB_BROKER` | `kafka` \| `redis` | per deploy type |
| `PIPESHUB_KV_STORE` | `etcd` \| `redis` | per deploy type |
| `PIPESHUB_VERSION` | image tag, e.g. `latest`, `slim`, `2.0.0` | `latest` / `local` |
| `PIPESHUB_IMAGE_SOURCE` | `prebuilt` \| `local` | `prebuilt` |
| `PIPESHUB_PORT` | host port | `3000` (`3200` for a second copy) |
| `PIPESHUB_PROJECT` | Compose project name | `pipeshub-ai` |
| `PIPESHUB_PUBLIC_URL` | public HTTPS URL | _(none)_ |
| `PIPESHUB_ALLOW_HTTP` | `1` accepts a plain `http://` public URL, like `--allow-http` | refused |
| `PIPESHUB_ALLOW_UNHEALTHY` | `1` ends with exit status 0 when the app did not become healthy | exit status 1 |
| `PIPESHUB_GVISOR` | `auto` (ask; `--yes` skips) \| `install` (same as `--install-gvisor`) \| `skip` (same as `--skip-gvisor`) | `auto` |
| `APP_MEMORY_LIMIT` | memory ceiling for the app container | derived from the machine (see below) |
| `APP_MEMSWAP_LIMIT` | combined memory+swap ceiling | `APP_MEMORY_LIMIT` + 6G |
| `QDRANT_MEMORY_LIMIT` | memory ceiling for the Qdrant container; size it from [vector DB sizing](../../docs/deployment/vector-db-sizing.md) | `6G` |
| `TELEMETRY_COLLECTION_FLAG` | `true` \| `false` — product metrics/event collection in every service; `false` turns all telemetry code off | empty: on |
| `UPDATE_CHECK` | `off` turns off the daily check for a newer release (admins' update notice); it sends no data about the install. `install.sh` does not save it: add `UPDATE_CHECK=off` to `.env`, or to the `PIPESHUB_ENV_EXTRA` file on a first install | empty: on |
| `PIPESHUB_UPDATE_HELPER` | `off` skips the [one-click upgrade helper](#one-click-upgrades-from-the-update-notice) and removes one already set up; `UPDATE_CHECK=off` does the same | empty: set up where supported |

The stores' own usage reporting is off in every Compose file, whatever `TELEMETRY_COLLECTION_FLAG` says: Qdrant
(`QDRANT__TELEMETRY_DISABLED=true`), Neo4j (`NEO4J_dbms_usage__report_enabled=false`, `NEO4J_client_allow__telemetry=false`),
ArangoDB (`arangod --server.telemetrics-api=false`) and mongosh: scripted runs such as the healthcheck skip it in
any Docker container, and the MongoDB service in `docker-compose.yml` (and every file that extends it) writes
`/etc/mongosh.conf` with `forceDisableTelemetry: true` so an interactive shell reports nothing either. Redis has none. To turn one back on, override the variable or command in a Compose
override file. `tests/store_telemetry_test.py` checks every Compose file.

Next.js reports nothing either. The image builds the dashboard with `next build` and the hot-reload container runs
`next dev`; both set `NEXT_TELEMETRY_DISABLED=1`, so building an image sends no usage data to Vercel. The installed app
serves the built pages from the Node service and runs no Next.js process. `scripts/test_next_telemetry.py` checks every
Dockerfile stage and script that runs Next.js.

### App container memory

On a fresh install the installer sizes `APP_MEMORY_LIMIT` from what the machine
actually has — the Docker Desktop VM's allocation on macOS/Windows, host RAM on
Linux — less 4G reserved for the datastores and OS, and less the local model's
`LOCAL_LLM_MEMORY_LIMIT` (default 12G) when `--ai-mode cpu` runs it on the same
host, floored at 6G and capped at 32G. When the floor, the local model and the
datastores add up to more than the machine has, the installer says so. Setting
it in the environment pins it:

```bash
APP_MEMORY_LIMIT=24G APP_MEMSWAP_LIMIT=30G ./install.sh --yes
```

An existing `.env` value always wins, so `--reconfigure` never resizes a tuned
deployment.

The memory limits of all containers together can be higher than the memory of the
machine. That is on purpose: each limit is the most one container may use, not
memory set aside for it, and the containers do not normally reach their limits at
the same time. If the machine itself runs out of memory, lower `APP_MEMORY_LIMIT`
in `.env` first.

This is the most effective throughput knob in the stack. The resource governor
sizes indexing and parsing concurrency from the container's cgroup limit, so a
container sitting near its ceiling has every pool braked to its floor — a
couple of documents in flight while the CPU reads as idle. If indexing is slow
and CPU looks free, read `resource_governor.mem_pressure` from the indexing
service's `/health` before tuning anything else: above `GOVERNOR_MEM_SOFT`
(0.70) nothing grows, and above `GOVERNOR_MEM_HARD` (0.80) every pool halves
each sample.

### Example — fully non-interactive slim install

```bash
PIPESHUB_DEPLOY_TYPE=slim \
PIPESHUB_GRAPH_DB=neo4j \
PIPESHUB_BROKER=redis \
PIPESHUB_KV_STORE=redis \
  ./install.sh --yes
```

### Example — pin a specific version in CI

```bash
PIPESHUB_DEPLOY_TYPE=full \
PIPESHUB_VERSION=2.0.0 \
  ./install.sh --yes --print-env-only
```

`--print-env-only` writes `.env` and prints the Compose command without starting containers, which is useful for inspecting the generated config in a pipeline before launch.

---

## Upgrading an existing Compose install

Only `--upgrade` or `--version` changes the version. A plain `./install.sh`, after `--stop` or a reboot, starts the
images the install already runs, even on a rolling tag such as `slim` or `latest`.

The installer of 2.x starts 2.x releases only. On an install that runs a 1.x it changes nothing, and prints the command
that upgrades it, and how to keep it on 1.x with that release's own files and installer (see [Stay on 1.x](#stay-on-1x)). `--status`, `--logs`,
`--support-bundle`, `--stop`, `--uninstall` and `--print-env-only` work on it as before.

In a folder made by the one-line `curl` installer, an upgrade to another release first downloads that release's
`docker-compose.yml`, installer, helper files and `rollback.sh`, then runs that installer. Either all of them are
replaced or none, and the ones replaced are kept in `.pipeshub-releases/<release>/`. An upgrade with `--no-pull` or
`--offline-bundle` downloads nothing: copy the release's files yourself. A clone moves its files with `git`.
An install made before this behaviour gets it by running the `curl` command once with `--upgrade`.

A run that changes the version pulls the new images first. If one can neither be pulled nor is already on the host, it
names every missing image and stops with `.env`, the deployment files and the running stack as they were.

The installers record a checksum of each file they download (`.pipeshub-files.cksum`). A later upgrade that finds one
edited keeps your copy in `.pipeshub-releases/edited-<time>/` and says so. Put lasting changes in an override file
(`PIPESHUB_COMPOSE_OVERRIDES`) instead.

The installer exits with status 1 when the app did not become healthy. Set `PIPESHUB_ALLOW_UNHEALTHY=1` where a
script checks health itself.

`.env` is written to a temporary file beside it (mode 600) and renamed over it, so a full disk or a stopped run leaves
the old file whole; a linked `.env` stays a link. One run at a time changes an install: the installer, `rollback.sh`
and the one-click helper share `.pipeshub-upgrade.lock`. After a restore that did not finish (`.restore-incomplete`),
only `--stop` and `--uninstall` change anything until the restore is run again.

The lock is given back when the run ends, and one taken with `sudo` belongs to the owner of the install folder. A lock
left by a run that was killed is taken over by the next one; if it cannot be, the message names the folder to remove. An
upgrade or rollback that was cut off (power cut, `kill -9`) is recorded in `.pipeshub-swap`: the next run puts the old
files back, unless the new version had already started.

`install.sh` never runs `.env` as shell code. Earlier releases did, and the containers got the shell's reading of each
value; Docker Compose reads some lines differently. A line is taken only when both agree. Otherwise the run stops before
anything is replaced or started, naming the line and the key: a backslash, a quote or a space in an unquoted value, a
leading `~`, `$$` or a `$` that is not a reference to a variable set above, Windows line endings. Write the value the
running containers have in single quotes. Any command that was asked for a version exits non-zero unless that version is
the one saved.

A run with `sudo` leaves `.env` readable by root only, so later runs of the one-line installer and `rollback.sh` need
`sudo` too. So do `--status`, `--logs` and `--support-bundle`: they never ask for a password, so without one they stop
(`--status` with exit status 4). If you edit `IMAGE_TAG` in `.env` to a
release other than the one running, `./install.sh` stops and names the command (`--upgrade --version X.Y.Z`).

The next `./install.sh` or `./install.sh --upgrade` on a stack that still uses the old pinned names (`container_name: pipeshub-ai`, network `pipeshub-ai_network`) recreates every container. Data volumes are unchanged (they key off the Compose project name).

After that start:

- Container names are `{project}-{service}-1` (for the default project: `pipeshub-ai-pipeshub-ai-1`, `pipeshub-ai-mongodb-1`, …).
- `docker exec pipeshub-ai …` and `docker logs pipeshub-ai` no longer find a container. Use the service name:

```bash
docker compose -p pipeshub-ai exec -T pipeshub-ai bash
docker compose -p pipeshub-ai logs -f pipeshub-ai
```

- Compose creates a new network (`pipeshub-ai_pipeshub`) and does not delete `pipeshub-ai_network`. If that old network is unused: `docker network rm pipeshub-ai_network`.

The installer prints this when it detects the old pinned names.

### Stay on 1.x

The installer of 2.x starts 2.x releases only. When you run it over a 1.x install it changes nothing, and it offers either the upgrade or these steps. Use them only when it offered them. If it said that the install **cannot go back**, 2.0 has already converted the search data: see [Going back to 1.x](#going-back-to-1x) instead. The steps check the search data's own record themselves and stop before changing a file when 2.x has opened it, or when the record cannot be read.

In a checkout of the repository, check out the release's tag with the command the installer prints. In an install folder made by the one-line installer, run the steps below, after you have set the first two lines: `cd` to your install folder, and `v` to the release the installer named (`1.3.0-slim` for a slim install), or to a newer 1.x release if there is one. They stop at the first error and can be run again. The Compose file of 2.x is set aside as `docker-compose.yml.2x` first, because the one-line installer does not put 1.x files over it: an upgrade to 2.x that starts in this folder after that brings its own Compose file, which stops the installer. While an upgrade is running they stop. Steps that stop before the installer runs put the file back. Ctrl-C does too:

```bash
(
  set -eu
  cd ~/pipeshub
  v=1.3.0
  f=docker-compose.yml
  put_back() { [ -e docker-compose.yml ] || [ ! -e docker-compose.yml.2x ] || mv docker-compose.yml.2x docker-compose.yml; }
  stop() { put_back; echo "Stopped before changing anything: $*" >&2; exit 1; }
  locked() {
    o="$(head -n 1 .pipeshub-upgrade.lock/owner 2>/dev/null)" || o=""
    [ -d .pipeshub-upgrade.lock ] && { [ -z "$o" ] || ps -p "$o" >/dev/null 2>&1; }
  }
  busy="an upgrade, backup or restore is running in this folder (.pipeshub-upgrade.lock). Run these steps again once it has finished."
  ! locked || stop "$busy"
  trap put_back EXIT
  trap 'stop "interrupted."' INT TERM
  if grep -q pipeshub-qdrant-version docker-compose.yml 2>/dev/null; then mv docker-compose.yml docker-compose.yml.2x; fi
  [ -e docker-compose.yml ] || f=docker-compose.yml.2x
  ! locked || stop "$busy"

  p="${PIPESHUB_PROJECT:-$(sed -nE 's/^[[:blank:]]*(export[[:blank:]]+)?COMPOSE_PROJECT_NAME=//p' .env | tail -n 1 | sed -E 's/[[:space:]]+(#.*)?$//' | tr -d "\"'\r")}"
  volume="${p:-pipeshub-ai}_qdrant_storage"
  volumes="$(docker volume ls -q)" || stop "Docker did not list its volumes."
  record=""
  if printf '%s\n' "$volumes" | grep -qxF "$volume"; then
    image="$(sed -n 's/^ *image: *\(qdrant\/qdrant:[^ }"]*\).*/\1/p' "$f" 2>/dev/null | head -n 1)"
    record="$(docker run --rm --network none -v "$volume:/qdrant/storage:ro" --entrypoint sh "${image:-qdrant/qdrant:v1.15}" \
      -c 'for f; do [ ! -e "$f" ] || printf "r:%s\n" "$(head -n 1 "$f" | tr -d "\000 \t\r")"; done' _ \
      /qdrant/storage/.pipeshub-qdrant-version /qdrant/storage/.pipeshub-qdrant-opened)" \
      || stop "the record of the volume $volume could not be read."
  fi
  if [ -n "$record" ]; then
    ! printf '%s\n' "$record" | grep -qvE '^r:v?1\.15(\.|$)' \
      || stop "the volume $volume was opened by 2.x (or its record is damaged). See \"Going back to 1.x\"."
  else
    ! grep -qE "^[[:blank:]]*(export[[:blank:]]+)?(PIPESHUB_DATA_2X=[\"']?true|IMAGE_TAG=[\"']?v?([2-9]|[1-9][0-9]+)[.]|QDRANT_STORAGE_VERSION=[\"']?v?(1[.](1[6-9]|[2-9][0-9])|[2-9]))" .env || stop "2.x has opened this data. See \"Going back to 1.x\"."
  fi

  d="$(mktemp -d)"
  curl -fsSL https://get.pipeshub.com/install -o "$d/install.sh" || stop "the installer could not be downloaded."
  trap - EXIT INT TERM
  PIPESHUB_REF="v${v%-slim}" PIPESHUB_DIR="$PWD" bash "$d/install.sh" --upgrade --version "$v" &&
    [ -s docker-compose.yml ] && [ "$(head -n 1 .pipeshub-release 2>/dev/null)" = "v${v%-slim}" ] || {
    if ! locked && [ ! -e docker-compose.yml ] && grep -q PIPESHUB_DATA_2X install.sh; then cp -n docker-compose.yml.2x docker-compose.yml || true; fi
    echo "PipesHub $v was not installed; see the messages above. Run these steps again once that is fixed." >&2
    exit 1
  }
)
```

If you set `PIPESHUB_PROJECT` when you installed, set it here too. 1.x releases do not ship most of the override files of 2.x: take any of those out of `PIPESHUB_COMPOSE_OVERRIDES` in `.env` first.

### Going back to 1.x

There is no way back from 2.0 to a 1.x release without a backup from before the upgrade. 2.0 converts the search data to a newer Qdrant, which cannot be undone, and the older Qdrant of 1.x opens the converted data without an error, so search could be wrong with nothing to show it. `./rollback.sh`, `./install.sh` and the one-line installer therefore refuse to go back, whether a 1.x is asked for by number, by a `latest` or `slim` tag that leads to one, or by `IMAGE_TAG` in `.env`. The data volume's own record of the Qdrant that opened it counts before anything in `.env`, so restoring only an old `.env` does not make a way back. An image that carries the `ai.pipeshub.capabilities` label is a 2.x release whatever it is tagged, so a registry of your own can number its builds itself. Without that label, a version label that says 0.x or 1.x counts, then the number of the tag. An image with labels but none of these is taken as 1.x. An image whose labels cannot be read, under a tag that is no version, is not started at all. To run a 2.x build of your own that carries no labels, give it a tag that names its release (`docker tag <image> <repository>:X.Y.Z`, then `./install.sh --version X.Y.Z --no-pull`). Going back from one 2.x release to another works as before. A `rollback.sh` that fails keeps what the failed version logged in `.pipeshub-rollback-failed.log`, and one stopped with Ctrl-C says what the next run does.

1.x has no backup script, so copy the volumes and the install folder yourself **before you upgrade**. It stops PipesHub while it copies. Run it while PipesHub is running, and do not start PipesHub or an upgrade until it has finished. The first line goes to the install folder, so change it here and below if yours is elsewhere; `P` is the `COMPOSE_PROJECT_NAME` in `.env`, or `pipeshub-ai` if there is none:

```bash
cd ~/pipeshub
P=pipeshub-ai
B="$HOME/pipeshub-1.x-backup"
(
  set -e
  mkdir -m 700 "$B"
  echo "$P" > "$B/project"
  docker ps -q --filter "label=com.docker.compose.project=$P" > "$B/containers"
  docker volume ls -q --filter "label=com.docker.compose.project=$P" > "$B/volumes"
  test -s "$B/volumes"
  xargs docker stop < "$B/containers"
  cp -a . "$B/files"
  rm "$B/files/.env"
  cp -pL .env "$B/files/.env"
  for v in $(cat "$B/volumes"); do
    docker run --rm --entrypoint tar -v "$v:/data:ro" -v "$B:/backup" redis:7.4-bookworm -C /data -Sczf "/backup/$v.tar.gz" .
  done
  ls -lh "$B"
  echo "Backup complete"
)
xargs docker start < "$B/containers"
```

Upgrade only if it printed `Backup complete` and listed one `.tar.gz` for each volume, `mongodb_data`, `qdrant_storage` and the graph database's among them. If it stopped without a reason, `P` is not the project's name. After a failure, remove the backup folder and run it again. The backup holds your passwords and data: keep it where others cannot read it. A database that runs outside this install needs its own backup from the same moment.

To go back, put the copies in place of the upgraded data. **Everything added since the backup is lost.**

```bash
cd ~/pipeshub
B="$HOME/pipeshub-1.x-backup"
(
  set -e
  I="$PWD"
  ls "$B/files/.env" "$B/project"
  test -s "$B/volumes"
  [ ! -e "$I-2.x" ] || { echo "$I-2.x is in the way: move it"; exit 1; }
  for v in $(cat "$B/volumes"); do gzip -t "$B/$v.tar.gz"; done
  mkdir -p "$I-1.x"
  cp -a "$B/files/." "$I-1.x/"
  touch .restore-incomplete
  P="$(cat "$B/project")"
  PIPESHUB_PROJECT="$P" ./install.sh --stop
  [ -z "$(docker ps -q --filter "label=com.docker.compose.project=$P")" ] || { echo "$P is still running: stop it first"; exit 1; }
  for v in $(cat "$B/volumes"); do
    docker run --rm --entrypoint sh -v "$v:/data" -v "$B:/backup:ro" redis:7.4-bookworm \
      -c 'find /data -mindepth 1 -delete && tar -C /data -xzf "/backup/$1"' sh "$v.tar.gz"
  done
  mv "$I" "$I-2.x"
  mv "$I-1.x" "$I"
  echo "Restore complete"
)
```

If it did not print `Restore complete`, correct what the last line says and run it again. If `~/pipeshub` is gone, only the last step is missing: `mv ~/pipeshub-1.x ~/pipeshub`. Until then some data can be from before the upgrade and some from after, so `.restore-incomplete` keeps the installer from starting PipesHub. If a database runs outside this install, restore its own backup now, before you start PipesHub. Then look at the version in the restored folder:

```bash
cd ~/pipeshub
grep '^IMAGE_TAG=' .env
```

If it is `latest` or `slim`, it now means 2.x: change it in `.env` to the release you ran, such as `1.3.0` or `1.3.0-slim`. Then start it with `./install.sh`.

If you do not need the data, there is no backup to restore: delete it all with `./install.sh --uninstall --delete-postgres`. Then set the install folder aside, so that no file of 2.x is used again (`cd .. && mv pipeshub pipeshub-2.x`, with your folder's name), and install the 1.x release as new from there with its own installer, which makes a new `pipeshub` folder: `curl -fsSL https://get.pipeshub.com/install | PIPESHUB_REF=v1.3.0 bash -s -- --version 1.3.0`.

## One-click upgrades from the update notice

When a newer release is out, admins see an update notice with the upgrade command. Where the installer could set up a small helper on the host, the notice also offers **Upgrade now**.

How it works:

1. The admin clicks **Upgrade now** and confirms. The app writes only the release number into `updates/inbox/` next to `docker-compose.yml`. That folder is the only one the app can write to on the host.
2. The helper (`scripts/pipeshub-updater.sh`) wakes up. On Linux, systemd starts it; on macOS, a launchd agent does. It checks that the number is a published release on GitHub (not a draft or pre-release) and is newer than the release the app container is running. Then it runs `./install.sh --upgrade --version X.Y.Z --yes`, with `-slim` added on a slim install: the same upgrade you would type.
3. It reports progress in `updates/outbox/`, which the app can read but not change, and the notice shows it. It reports success only when the installer finished, the app came up healthy and the app container runs the new release. The full output goes to `.pipeshub-upgrade.log`.

The helper stops, and leaves the upgrade to you, where the installer would otherwise ask before going on: when there is no room to copy the Qdrant storage before a Qdrant upgrade. An install that builds the app from source (`IMAGE_SOURCE=local`) never gets the helper: upgrade it by updating the checkout. Nor does one whose app image does not say which release it is: an image without a version label, started from a rolling tag such as `slim` or `latest` (the 1.3.0 images were published without the label). On Linux, where the helper runs the installer as root, it is not set up while anything in the install folder, or a folder above it, is writable by every user. The image-signature settings `install.sh` ran with when it set the helper up (`PIPESHUB_IMAGE_VERIFY`, `PIPESHUB_IMAGE_VERIFY_NO_TLOG`, `PIPESHUB_IMAGE_PUBKEY`, `PIPESHUB_SIGNER_REPOSITORY`, `PIPESHUB_SIGNER_WORKFLOW`) are kept in `.pipeshub-updater.env`, each until a later run sets it again (set to empty, it goes back to the installer's default), so a one-click upgrade checks signatures as strictly. `./install.sh --uninstall` refuses while a one-click upgrade is running, and no upgrade starts while it runs.

Nothing is rolled back automatically. A release can change stored data when it upgrades, so going back is a decision for a person. If an upgrade fails, the notice says so. Read `.pipeshub-upgrade.log` first: each attempt starts with a line naming the release that was running and the one it was upgrading to, and the lines after it say what went wrong. A failure before the new release started can leave the old one running, with nothing to go back from. Going back changes the code, not the data: if the new release already rewrote stored records, restore a backup instead. `./rollback.sh` goes back to the release the helper recorded in `.pipeshub-image-history`, and checks the older image before it does. In a folder made by the one-line `curl` installer it also puts back the deployment files kept from that release. An older such folder has no `rollback.sh` until it is upgraded with the `curl` command; there, run `./install.sh --upgrade --version <the release that was running>` (add `-slim` on a slim install).

Where it is set up (the installer does this after a healthy start, and prints whether it did):

| Host | Set up when | Runs as |
|---|---|---|
| Linux | systemd is running and `install.sh` runs as root (or with sudo) | root, like `sudo ./install.sh` |
| macOS | the install folder is not under Documents, Desktop or Downloads (macOS keeps background helpers out of those) | the user who ran `install.sh` |
| Windows (WSL), others | not yet | |

Anywhere it is not set up, the notice shows the command to run instead. To turn it off, run `PIPESHUB_UPDATE_HELPER=off ./install.sh --upgrade`; `UPDATE_CHECK=off` turns it off together with the notice. Either takes effect even when that run's containers fail to start or are not healthy, and with `--stop`; a request still waiting is dropped. `./install.sh --uninstall` removes it.

### Legacy compose file: secrets are required

`docker-compose.prod-legacy.yml` no longer falls back to built-in values for `SECRET_KEY`, `MONGO_PASSWORD`, `ARANGO_PASSWORD` and `QDRANT_API_KEY`. It refuses to start until each one is set in `.env`.

Your existing data was written with whatever values the stack ran with. Do not generate new ones yet: a new `SECRET_KEY` cannot decrypt the credentials already stored, and a new database password does not change the one already in the existing database volume.

1. **Recover the values your stack uses** and put them in `.env`. Look, in this order, in:
   - your current `.env` and any `.env.bak.*` the installer left next to it;
   - wherever you keep this deployment's secrets (a secret manager, or the shell or CI environment you start Compose from);
   - the running containers, before you pull the new compose file:

     ```bash
     docker inspect pipeshub-ai --format '{{range .Config.Env}}{{println .}}{{end}}' | grep -E '^(SECRET_KEY|ARANGO_PASSWORD|QDRANT_API_KEY)='
     docker inspect mongodb --format '{{range .Config.Env}}{{println .}}{{end}}' | grep -E '^MONGO_INITDB_ROOT_(USERNAME|PASSWORD)='
     ```

     `MONGO_INITDB_ROOT_USERNAME` goes into `.env` as `MONGO_USERNAME` and `MONGO_INITDB_ROOT_PASSWORD` as `MONGO_PASSWORD`.

   Use the defaults from the previous release's `docker-compose.prod-legacy.yml` only if you know this stack ran with none of these variables set, neither in `.env` nor in the environment. If you can't recover a value, don't guess: a wrong `SECRET_KEY` leaves the stored credentials unreadable, and a wrong database password fails against the existing volume.
2. **Start the stack** with those values in `.env` and check that it is healthy.
3. **Rotate the database passwords and the Qdrant key.** The old built-in values are public, so replace them. Change each password in the database first, then in `.env`. The commands below read the passwords from variables, so they don't end up in your shell history or in the process list:

   ```bash
   read -rs CURRENT_MONGO_PW && read -rs CURRENT_ARANGO_PW   # type the current passwords
   NEW_MONGO_PW=$(openssl rand -hex 32) NEW_ARANGO_PW=$(openssl rand -hex 32)
   MONGO_USERNAME=$(sed -n 's/^MONGO_USERNAME=//p' .env); MONGO_USERNAME=${MONGO_USERNAME:-admin}   # from step 1
   export MONGO_USERNAME CURRENT_MONGO_PW NEW_MONGO_PW NEW_ARANGO_PW

   # MongoDB
   docker exec -e MONGO_USERNAME -e CURRENT_MONGO_PW -e NEW_MONGO_PW mongodb mongosh --quiet --nodb \
     --eval "const a = connect('mongodb://localhost:27017/admin'); a.auth(process.env.MONGO_USERNAME, process.env.CURRENT_MONGO_PW); a.changeUserPassword(process.env.MONGO_USERNAME, process.env.NEW_MONGO_PW)"

   # ArangoDB (arangosh reads the current password from its prompt)
   printf '%s\n' "$CURRENT_ARANGO_PW" | docker exec -i -e NEW_ARANGO_PW arango arangosh \
     --server.endpoint tcp://localhost:8529 \
     --javascript.execute-string "require('@arangodb/users').update('root', require('internal').env.NEW_ARANGO_PW)"
   ```

   Then put `NEW_MONGO_PW` in `.env` as `MONGO_PASSWORD`, `NEW_ARANGO_PW` as `ARANGO_PASSWORD`, set a new `QDRANT_API_KEY` (`openssl rand -hex 32`), and run `docker compose -f docker-compose.prod-legacy.yml up -d`. Qdrant keeps no copy of its key, so changing `.env` is enough for it.
4. **Keep `SECRET_KEY`.** Do not change it as part of this step: a new value in `.env` alone makes the saved connector and model credentials unreadable. To change the key on purpose, follow [Rotating SECRET_KEY](../../docs/secret-key-rotation.md), which says which of the two procedures fits your install. Treat it as a secret: keep `.env` readable only by the user that runs Compose.

### Beta compose files: database passwords are required

`beta/docker-compose.build.neo4j.slim.yml` and `beta/docker-compose.build.opensearch.neo4j.yml` no longer fall back to
built-in values for `MONGO_PASSWORD` and `NEO4J_PASSWORD`: Compose refuses to start until both are set in the `.env` it
reads. They also publish the app on `127.0.0.1` unless `APP_BIND_ADDRESS` says otherwise. The vector Redis (6379),
OpenSearch (9200) and OpenSearch Dashboards (5601) ports are published on `127.0.0.1` only; `APP_BIND_ADDRESS` does not
open them.

**A new stack:** set each password to its own `openssl rand -hex 24`.

**An existing stack:** MongoDB and Neo4j keep the login their volume was created with, so a new value in `.env` alone
locks the app out.

1. Read the current values from the running containers (`docker ps` lists their names):

   ```bash
   docker inspect <mongodb container> --format '{{range .Config.Env}}{{println .}}{{end}}' | grep -E '^MONGO_INITDB_ROOT_(USERNAME|PASSWORD)='
   docker inspect <neo4j container> --format '{{range .Config.Env}}{{println .}}{{end}}' | grep '^NEO4J_AUTH='
   ```

   Put them in `.env`: `MONGO_INITDB_ROOT_USERNAME` as `MONGO_USERNAME`, `MONGO_INITDB_ROOT_PASSWORD` as `MONGO_PASSWORD`,
   and the part of `NEO4J_AUTH` after `neo4j/` as `NEO4J_PASSWORD`. Do not leave out `MONGO_USERNAME`: without it the app
   signs in as `admin`, which fails if the database was created with another name.

   Compose prefers a variable exported in the shell or job it is started from to the one in `.env`. If you set any of the
   three there, change it there as well or remove it: `unset MONGO_USERNAME MONGO_PASSWORD NEO4J_PASSWORD`.
2. Check both logins while the old containers still run. Do not go on until both work:

   ```bash
   read -r MONGO_USER && read -rs MONGO_PW && export MONGO_USER MONGO_PW   # type the name, then the password, from .env
   docker exec -e MONGO_USER -e MONGO_PW <mongodb container> mongosh --quiet --nodb \
     --eval "connect('mongodb://localhost:27017/admin').auth(process.env.MONGO_USER, process.env.MONGO_PW)"   # { ok: 1 }

   docker exec -it <neo4j container> cypher-shell -u neo4j -d system   # asks for the password; :exit leaves
   ```

3. If people reach the app from other machines, or through a proxy on another machine, set `APP_BIND_ADDRESS=0.0.0.0`
   (see [Remote access and HTTPS](#remote-access-and-https)).
4. Start the stack and sign in to the app. A healthy MongoDB container does not show that the app's login is right.
5. If a password was the old built-in value, replace it: that value is public. Do one database at a time, and finish it
   before the other:

   1. Make the new password with `openssl rand -hex 24` and save it where you keep this deployment's secrets, next to the
      current one. Keep both until the last step works.
   2. Change it in the database. For MongoDB, in the shell of step 2:

      ```bash
      read -rs NEW_MONGO_PW && export NEW_MONGO_PW   # type the new password you saved
      docker exec -e MONGO_USER -e MONGO_PW -e NEW_MONGO_PW <mongodb container> mongosh --quiet --nodb \
        --eval "const a = connect('mongodb://localhost:27017/admin'); a.auth(process.env.MONGO_USER, process.env.MONGO_PW); a.changeUserPassword(process.env.MONGO_USER, process.env.NEW_MONGO_PW)"
      ```

      For Neo4j, open `cypher-shell` as in step 2 and enter
      `ALTER CURRENT USER SET PASSWORD FROM '<current>' TO '<new>';`.
   3. Put the new password in `.env`, and wherever else you export it (step 1). Start the stack again and sign in to the
      app.

   **If you were interrupted,** do not read the password from the container again: it still shows the one it was started
   with, even after the database has changed. Try the saved new password with the check of step 2, then the old one. Put
   the one that works in `.env` as in step 1, and go on from there. The two databases are independent, so check each.

---

## MongoDB replica set

The `mongodb` service runs a single-node replica set named `rs0`, so the app can
use multi-document transactions (`REPLICA_SET_AVAILABLE=true`, and `MONGO_URI`
carries `replicaSet=rs0&w=majority`). The build, legacy, beta and hot-reload
presets extend the same service. Memory is unchanged: the WiredTiger cache
(`MONGO_CACHE_GB`, 1 GB) and container limit (`MONGO_MEMORY_LIMIT`, 2 GB) are
the same flags as before; the oplog takes up to 1 GB of disk.

How it starts:

1. Before the image entrypoint runs, the container writes the internal-auth key
   to the `mongodb_replset_key` volume if it is empty (from
   `MONGO_REPLICA_SET_KEY` when set, otherwise random) and makes it owner-only.
2. `mongod` starts with authentication, `--replSet rs0`, `--oplogSize 1024` and
   the key file.
3. The healthcheck runs `rs.initiate` when the member has no config yet, and
   reports healthy only once it is a writable primary. The app waits for that.

Host tools that connect through a published 27017 port (hot-reload presets)
need `directConnection=true`: the member advertises `mongodb:27017`, which only
resolves inside the Compose network. To use an external MongoDB instead, set
`MONGO_URI`; if that server is standalone, also set `REPLICA_SET_AVAILABLE=false`.

### Upgrading a standalone install

Installs from before this change have a standalone data volume. `./install.sh`
(any mode that starts the stack, including `--upgrade`) converts it in place
before starting anything:

1. Stops the app and the standalone `mongodb`, then opens the volume with a
   throwaway `mongod` (no port, no credentials needed).
2. Prints the backup command and asks `Back up MongoDB before converting? [Y/n]`.
   With `--yes` it takes the backup without asking. The archive is written to
   `deployment/docker-compose/backups/mongodb-<project>-<timestamp>.archive.gz`
   (mode 600):

   ```bash
   docker exec <project>-mongodb-rs-migrate mongodump --archive --gzip > backups/mongodb-<project>-<timestamp>.archive.gz
   ```

3. Records the document count of every collection, starts `mongodb` as `rs0`,
   waits for a writable primary, and compares the counts. A mismatch stops the
   installer and prints the backup path.

Re-running the installer is a no-op once the volume is a replica-set member.
Starting the new compose file directly (`docker compose up -d`) also converts
the volume, because the healthcheck initiates the set, but without the backup
or the count check. Take a backup first in that case.

To restore an archive into the running service:

```bash
docker compose -p pipeshub-ai exec -T mongodb mongorestore --archive --gzip --drop \
  --username admin --password '<MONGO_PASSWORD from .env>' --authenticationDatabase admin \
  < backups/mongodb-pipeshub-ai-<timestamp>.archive.gz
```

To go back to an older release, restore its compose file and start it: a
standalone `mongod` opens a single-node replica-set volume (it logs a warning
about the replica-set config and runs without transactions).

### Backup

- Use `mongodump --archive --gzip --oplog` against the service for a
  point-in-time dump (`--oplog` needs the replica set).
- Back up the `mongodb_replset_key` volume or keep `MONGO_REPLICA_SET_KEY` in
  your secret store. A single-node set starts with a new key if the volume is
  lost, but every member of a multi-node set must share the same key.
- Back up `.env` (it holds `MONGO_PASSWORD`).

## Backups

Backups are off after an install: nothing copies your data on a schedule, and `install.sh` says so when it ends.

- **The whole install:** `scripts/pipeshub-backup.sh create` copies every data volume, `.env`, the secret files and the
  pgBackRest settings file, and `restore` brings them back. It stops PipesHub while it copies. Run it on your own
  schedule. See [BACKUP.md](BACKUP.md), also for what it leaves out: your own Compose files, and any store you run on
  another server (an external MongoDB, Redis, Qdrant or Neo4j). Back those up separately, from the same moment.
- **PostgreSQL to a point in time, without a stop:** add `docker-compose.postgres-backup.yml`, as described in
  [Backups and point-in-time restore](postgres/README.md#backups-and-point-in-time-restore-docker-composepostgres-backupyml).
  It covers only what is in PostgreSQL.

Keep a copy away from this server. If the encryption key is in a file outside `.env`
(`docker-compose.secret-key-file.yml` says how), keep that file too: without it, encrypted data cannot be read.

## Qdrant storage upgrades

Qdrant converts its storage one minor release at a time (the latest patch of each) and cannot downgrade it. An
older release still opens newer storage without an error and runs on it, so the volume records the release that
last started on it in `/qdrant/storage/.pipeshub-qdrant-version`, and every Compose file's `qdrant` command runs a
storage guard (`deployment/helm/pipeshub-ai/files/qdrant-storage-guard.sh`) before Qdrant. A start can die while
Qdrant migrates, so a second record, `/qdrant/storage/.pipeshub-qdrant-opened`, names the release that last
*finished* opening the volume: a watcher the guard starts beside Qdrant writes it once Qdrant answers `/readyz`. The
guard:

- starts Qdrant and rewrites the record when the image is the recorded release, a newer patch of it, or one minor
  newer than a release that finished opening the volume;
- refuses (exit 78, reason in `docker compose -p <project> logs qdrant`) an image older than the record (an older
  patch included), more than one minor newer, or one minor newer than a release that started and never finished
  opening it (start that release again until it is ready first);
- refuses a volume that has collections but no record unless the image is Qdrant 1.16 or older: such a volume
  comes from before the record, when PipesHub shipped 1.15. If a later release opened it, set
  `PIPESHUB_QDRANT_STORAGE_VERSION` in `.env` to that release; it is read only while the volume has no record;
- records the image on a volume without collections.

The watcher checks `/readyz` every 5 seconds, so the finished record can trail readiness by that much. Before you
stop a Qdrant you started to step a volume by hand, wait until it is written:
`docker compose -p <project> exec qdrant cat /qdrant/storage/.pipeshub-qdrant-opened` names the running release.
Stopping earlier loses nothing, but the next minor is refused until that release has started again and become
ready. `./install.sh` writes the record itself after each step it runs.

`./install.sh` (and `--upgrade`) walks an older volume to the pinned release before starting anything:

1. Takes the volume's release from its record; without one, from `PIPESHUB_QDRANT_STORAGE_VERSION` (what you say
   opened it, the same setting the guard reads), then `QDRANT_STORAGE_VERSION` in `.env` (what the installer last
   recorded), then the image of the project's existing `qdrant` container (only if its command is Qdrant itself, an
   install from before the guard, and it was ever started; a guarded container with no record on the volume never
   opened it), and otherwise 1.15.5. A recorded release that never finished opening the volume is opened again
   first, and an image older than the recorded release (an older patch included) stops the install.
2. If the pinned release is more than one minor newer, stops the app and Qdrant, offers a copy of the volume in
   `backups/`, and opens the volume with each release in between (1.16.3, 1.17.1, 1.18.3, 1.19.2) and then the
   pinned one, in a throwaway container with no network, each until every collection has loaded. The volume
   records each release before it opens it, so a rerun after a failed or interrupted step resumes from that
   release and never opens the volume with an older one.
3. Counts the points of every collection under the release it started from and under the pinned release, and
   stops before starting PipesHub if they differ. A release in between that counts differently is reported and the
   walk goes on: 1.18.3 has reported fewer points than 1.17.1 and 1.19.2 on the same storage. The starting counts
   are kept on the volume (`/qdrant/storage/.pipeshub-qdrant-upgrade-baseline`) until the pinned release counts the
   same, so a rerun after an interruption or a stop compares against them again before it starts PipesHub.

Starting a Compose file directly (`docker compose up -d`) gets the guard but not the walk: on an older volume it
refuses, and `./install.sh --upgrade` does the walk. A Compose file from before the guard has no check at all, so do
not start one on a volume a newer release opened.

`./install.sh` walks only the volume of the project it manages (`pipeshub-ai`, or `PIPESHUB_PROJECT`). A hot-reload
stack (`hot-reload/docker-compose.dev.*.yml`) is its own Compose project, so when its guard refuses an older volume,
`./install.sh --upgrade` does not reach that volume, and pointing `PIPESHUB_PROJECT` at the hot-reload project would
start the base stack on its data. The volume holds development data, so the supported path is to remove it and
index again. Removing it deletes every collection in it for good, so copy anything you need first:

1. Find the hot-reload project's name before you stop anything: `docker compose ls -a` lists every project,
   stopped ones included, with the compose files each was started from.
2. Stop it by that name: `docker compose -p <project> -f hot-reload/docker-compose.dev.<store>.yml down`.
3. Remove its Qdrant volume: `docker volume rm <project>_qdrant_storage`. This cannot be undone.
4. Start the hot-reload stack again and index the sources again.

---

## A second instance on the same host

The first install is always Compose project `pipeshub-ai` on port `3000` (or the next free port). The installer does **not** ask new users for a project name.

If `pipeshub-ai` is already running from another directory, the interactive installer offers:

1. **Update the existing stack** — manage that copy from this directory (same data and port).
2. **Install a separate instance here** — new project name, new volumes, default port **3200**. This is a full extra copy (RAM); prefer slim.
3. **Abort**

`--yes` without `PIPESHUB_PROJECT` always targets `pipeshub-ai`. It never creates a second stack on its own.

```bash
# Scripted second copy (does not touch the stack on port 3000)
PIPESHUB_PROJECT=pipeshub-eval PIPESHUB_PORT=3200 PIPESHUB_DEPLOY_TYPE=slim \
  ./install.sh --yes
```

The installer writes `COMPOSE_PROJECT_NAME` into `.env`. `--stop` and `--uninstall` in that directory read it, so they tear down **this** copy only.

Exec and logs use the service name with `-p` set to that project (see [Upgrading an existing Compose install](#upgrading-an-existing-compose-install)).

Both copies run their code sandboxes on the same Docker host, and each sizes its sandbox cap from the whole host. Give each copy its own `SANDBOX_MAX_TOTAL` and its own `SANDBOX_EGRESS_NETWORK` in its `.env` (see [Code sandbox capacity](#code-sandbox-capacity)).

---

## Manual deployment with Compose profiles

The unified [`docker-compose.yml`](docker-compose.yml) uses [Compose profiles](https://docs.docker.com/compose/profiles/) to toggle optional services. You can drive it directly without the installer:

```bash
cd pipeshub-ai/deployment/docker-compose

# Copy the template and edit secrets / URLs
cp env.template .env
$EDITOR .env
```

### Slim (Neo4j, Redis Streams, Redis KV)

```bash
DATA_STORE=neo4j \
COMPOSE_PROFILES=graph-neo4j,sandbox,sandbox-broker \
  docker compose -p pipeshub-ai up -d
```

`sandbox,sandbox-broker` runs code: `env.template` sets `SANDBOX_MODE=broker`, and
the app then needs the sandbox broker and egress proxy (profile `sandbox-broker`).
Leave both out only with `SANDBOX_MODE=` (no code execution).

### PostgreSQL documents and graph (Qdrant, Redis Streams, Redis KV)

What `install.sh` runs for a new install. Needs the `PG_*_PASSWORD` values in `.env` (see `env.template`).
Keep the files and profiles in `.env`, so that every `docker compose` command in this folder reads them, `down` and `logs`
below included: given to `up` alone, a later `down` reads the template's profiles and leaves PostgreSQL and PgBouncer running.

```bash
sed -i.bak 's/^COMPOSE_PROFILES=.*/COMPOSE_PROFILES=sandbox,sandbox-broker,postgres,postgres-migrate/' .env
echo 'COMPOSE_FILE=docker-compose.yml:docker-compose.postgres-docstore.yml:docker-compose.postgres-graph.yml' >> .env
docker compose -p pipeshub-ai up -d --build
```

### Full (ArangoDB, Kafka, etcd)

For an install that already runs ArangoDB, which is [being retired](#arangodb-is-being-retired).

```bash
DATA_STORE=arangodb KV_STORE_TYPE=etcd MESSAGE_BROKER=kafka \
COMPOSE_PROFILES=graph-arango,kv-etcd,broker-kafka,sandbox,sandbox-broker \
  docker compose -p pipeshub-ai up -d
```

### Stack lifecycle

These commands read the files and profiles `.env` names (`COMPOSE_FILE`, `COMPOSE_PROFILES`). A service whose profile they
are not given is left as it is, so a stack started with profiles or files given on the command line, as in the Slim and
Full examples, is stopped with the same ones. `COMPOSE_PROFILES='*'` stops every profile's services. For a stack `install.sh`
manages, `scripts/pipeshub-compose.sh` runs `docker compose` with the files the installer saved.

```bash
# Stop the stack (data preserved)
docker compose -p pipeshub-ai down

# Stop and remove all data volumes (destructive)
docker compose -p pipeshub-ai down -v

# Logs / exec — service name, not a fixed container name
docker compose -p pipeshub-ai logs -f pipeshub-ai
docker compose -p pipeshub-ai exec -T pipeshub-ai bash
```

### Available profiles

| Profile | Service started | When to use |
|---------|----------------|-------------|
| `graph-arango` | ArangoDB ([being retired](#arangodb-is-being-retired)) | `DATA_STORE=arangodb` |
| `graph-neo4j` | Neo4j | `DATA_STORE=neo4j` |
| `kv-etcd` | etcd | `KV_STORE_TYPE=etcd` |
| `broker-kafka` | Kafka + Zookeeper | `MESSAGE_BROKER=kafka` |
| `sandbox` | sandbox image pull, `docker-socket-proxy` (the only container with the Docker socket), `sandbox-broker`, `egress-proxy`; `-f docker-compose.sandbox-legacy.yml` (`SANDBOX_MODE=docker`) lets the app reach the same proxy | `SANDBOX_MODE=broker` (slim/full); **eval omits this** |

Always-on services (no profile needed): `redis`, `mongodb`, `qdrant`. `docker-compose.postgres-graph.yml` (a new install) removes `mongodb` and the graph servers, and the `postgres` and `postgres-migrate` profiles start PostgreSQL, PgBouncer and the migration job.

> **A profile and its variable must be set together.** `COMPOSE_PROFILES` only decides
> which containers start. Which backend the application talks to comes from the variable
> in the right-hand column. Set the profile alone and you start a container the app never
> connects to, while the app carries on using whatever the variable falls back to.
>
> Those fallbacks live in `docker-compose.yml` and apply **only when no `.env` supplies a
> value**, which is the case for the manual commands above:
>
> | Variable | Fallback in `docker-compose.yml` |
> |----------|----------------------------------|
> | `DATA_STORE` | `neo4j` |
> | `KV_STORE_TYPE` | `redis` |
> | `MESSAGE_BROKER` | `redis` |
>
> `install.sh` writes all three into `.env`, so an install it made already sets them. On the
> classic stores it writes `DATA_STORE=neo4j`; a stack that runs ArangoDB must keep
> `DATA_STORE=arangodb`. On PostgreSQL documents and graph (the default for a new install)
> `.env` still says `DATA_STORE=neo4j`, but `docker-compose.postgres-graph.yml` sets
> `DATA_STORE=postgres` in the app and wins over it.

### Durable agent harness topology

The agent harness (Beta) runs by default (ADR-OPS-06, amended 2026-11-20): with
`AGENT_HARNESS_WORKER_ENABLED` unset or `true` the worker and its gateways start and
stay idle until an org admin turns on **Agent harness** in Labs, which is off by
default. `AGENT_HARNESS_WORKER_ENABLED=false` in `.env`
(`PIPESHUB_AGENT_HARNESS=off ./install.sh` writes it) starts no worker or gateway
and serves no harness route, Labs flag or screen. `./install.sh --upgrade` keeps
the choice an `.env` already holds. What the switch
covers, and what changed for every install whatever it says:
[HARNESS-OFF.md](../../docs/agent-harness-v2/guides/HARNESS-OFF.md).

Durable run admission needs MongoDB transactions, which the base file already
provides (see [MongoDB replica set](#mongodb-replica-set)). The overlay
starts the relay and trusted worker inside the app container:

```bash
docker compose \
  -f docker-compose.yml \
  -f docker-compose.agent-harness.yml \
  -p pipeshub-ai up -d
```

With the switch on, Labs' **Agent harness** then decides per organisation. The replica-set transaction path, including the Node
admission store, is exercised by
`deployment/docker-compose/tests/agent_harness_replset_test.sh`.

## Code execution: sandbox broker and egress proxy

With the `sandbox` profile (slim and full), three more containers start from the
app image. None publishes a port.

| Container | Role | Networks | Docker socket |
|---|---|---|---|
| `docker-socket-proxy` | The Docker API policy proxy: admits only the calls the broker makes on this install's sandboxes (no privileged, host-mount or host-network container, no exec outside a sandbox), with the broker's own credential (`DOCKER_PROXY_BROKER_TOKEN`, generated by `install.sh`). Runs as uid 1000 in the socket's group (`DOCKER_GID`) | `sandbox_docker` (internal: the broker alone) | **yes, the only one** |
| `sandbox-broker` | Starts, runs and removes every code sandbox (`run_code`, agent engines). The app reaches it at `sandbox-broker:8095` with the per-deployment worker credential | `pipeshub`, `sandbox_plane`, `sandbox_docker` | no: through `docker-socket-proxy` |
| `egress-proxy` | The only way out of a sandbox that has an egress allowlist: forwards to the model and tool gateways, swapping the sandbox's placeholder for a short-lived token | `sandbox_plane`, `sandbox_kv` (both internal: no route off the host) | no |

The app container has **no Docker socket**. `SANDBOX_MODE=broker` selects this
path; a blank `SANDBOX_MODE=` turns code execution off (eval).

**Isolation.** On a Linux Docker Engine, `install.sh` installs gVisor (`runsc`)
and registers it with Docker, so sandboxes get their own kernel; it asks first
when interactive and is skipped with `--skip-gvisor` or `PIPESHUB_GVISOR=skip`.
Installing it edits `/etc/docker/daemon.json` and reloads Docker, so `--yes` alone
never does it: pass `--install-gvisor` (or `PIPESHUB_GVISOR=install`) to opt in.
It does not run on macOS, Windows, WSL, Docker Desktop, rootless Docker or a
remote daemon, and needs root or sudo. Without `runsc`, sandboxes run on
hardened runc (read-only root, all capabilities dropped, no network by default),
which shares the host kernel: the installer summary calls this **reduced
isolation**. To install gVisor yourself, register the `runsc` runtime in
`/etc/docker/daemon.json` (`sudo runsc install`) and reload Docker; the broker
finds it on its own. **Coding engines (Codex, Claude Code, opencode) require
gVisor**: without `runsc` they are refused, and only a dev or test install may
run them on hardened runc with `PIPESHUB_ENGINES_WITHOUT_GVISOR=true`. See
[GVISOR.md](./GVISOR.md).

**Addresses.** The app tells Node where the broker, the proxy's control plane
and the gateways are (`SANDBOX_BROKER_BACKEND`, `EGRESS_PROXY_CONTROL_BACKEND`,
`MODEL_GATEWAY_BACKEND`, `TOOL_GATEWAY_BACKEND`); Node writes them into
`/services/endpoints`. If `10.213.0.0/16` overlaps a network this host routes
to, set `SANDBOX_EGRESS_SUBNETS` in `.env`; if `10.212.0.0/16` does (the bridge
that sandboxes with open egress share), set `SANDBOX_OPEN_EGRESS_SUBNETS`.

An empty `SANDBOX_BROKER_BACKEND` says that this install has no broker;
`docker-compose.yml` sets the address itself, so set the empty value in an
override file, as `docker-compose.postgres-only.yml` and
`docker-compose.external-redis.yml` do. Erasing an
organization or a chat then skips the steps that end its sandboxes and remove
its sandbox folders. Where a broker is named, erasing a chat asks it only when a
run of the chat needed a coding engine, or does not record what it needed (an
older run): only engine runs keep folders there. If the install had a broker, remove what is left of it by
hand: first the containers that still use its data volume
(`docker ps -a --filter volume=pipeshub_sandbox_data` lists them, stopped ones
too; remove each with `docker rm -f`), then this install's sandboxes that never
used it (`docker ps -a --filter label=io.pipeshub.sandbox-broker.managed=1
--filter label=io.pipeshub.sandbox-broker.install=<project>`, where `<project>` is
your `SANDBOX_INSTALL_ID` or, without one, the Compose project's name), then the volume
(`docker volume rm pipeshub_sandbox_data`). Use the name you set in
`SANDBOX_DATA_VOLUME` if you changed it. Installs that share the volume lose
their sandboxes and folders too.

**Forward proxy and private hosts.** A sandbox still reaches only the hosts its own
allowlist names (an MCP server's hosts, a repository). Two settings on the
`egress-proxy` service change *how* it gets there; set them in `.env`:

| Setting | What it does |
|---|---|
| `EGRESS_UPSTREAM_PROXY` | Your forward proxy, `http://host:port` (no credentials in it). Every public destination goes through it: plain HTTP as an absolute-form request, HTTPS as a `CONNECT`. The proxy is asked for the address PipesHub resolved and checked, never the name, so it cannot be steered somewhere PipesHub refuses; the name still travels in `Host` and in TLS. The model and tool gateways never go through it |
| `EGRESS_UPSTREAM_PROXY_AUTH` | `user:password` for it (`Proxy-Authorization: Basic`). Only your proxy receives it; a sandbox never holds it and it is never logged |
| `EGRESS_UPSTREAM_NO_PROXY` | Public hosts dialled direct: names, `.domain` suffixes, networks. `*` is refused |
| `EGRESS_PRIVATE_ALLOW` | Private destinations, comma-separated: `git.corp.example:443`, `10.1.2.3:443`, `10.1.0.0/16:8443`, `[fd12::1]:443`. Private, CGNAT and other non-public addresses stay refused unless an entry names the host and port (or the address's network and port); listed ones are dialled direct, not through the upstream proxy |

What no entry opens: loopback, link-local and cloud metadata addresses, and
PipesHub's own (the egress proxy and the Docker host's address on each of its
networks, the gateways, Node, the broker, Redis and etcd, both sandbox pools).
The proxy cannot see this host's LAN address or a cluster's pod and service
ranges from inside: list those in `EGRESS_BLOCKED_CIDRS`, which wins over every
entry. A malformed setting stops the proxy at start, naming the setting.

The proxy's own networks are internal, so to reach your forward proxy or a
private host it needs a route off the host: add
`-f docker-compose.egress-tunnels.yml` (it also turns on HTTPS tunnels).

**Upgrading an install that used `SANDBOX_MODE=docker`** (or had no
`SANDBOX_MODE`, which meant docker): `./install.sh --upgrade` pulls the new
image, starts the broker and the proxy first, and switches to
`SANDBOX_MODE=broker` once the broker is healthy. If it does not become healthy
within 3 minutes, the app keeps creating sandboxes itself, through the Docker API policy proxy that
`docker-compose.sandbox-legacy.yml` adds (never the socket), and code keeps running the old way; the
installer says so, and the next run retries. Without the installer:

```bash
# keep the old path for now
docker compose -f docker-compose.yml -f docker-compose.sandbox-legacy.yml -p pipeshub-ai up -d
# switch: set SANDBOX_MODE=broker in .env (keep the sandbox profile), then
docker compose -f docker-compose.yml -p pipeshub-ai up -d
```

---

## Remote access and HTTPS

`install.sh` and `env.template` publish the app port on `127.0.0.1`, so only this machine can reach
`http://localhost:3000`. `docker-compose.yml` on its own, with no `APP_BIND_ADDRESS` set, publishes it on every
interface (`0.0.0.0`). Docker
publishes ports through its own NAT rules, which bypass `ufw` and `firewalld`, so the bind address is what keeps a
port local. A host firewall does not.

`APP_BIND_ADDRESS` in `.env` sets it. `install.sh` writes it once: `0.0.0.0` when you give it a public URL whose host
is not `localhost`, otherwise `127.0.0.1`. `PIPESHUB_BIND_ADDRESS` (environment) or an existing value in `.env`
always wins. An `.env` written before this setting existed is given the same rule on the next `./install.sh`, which
says so when it closes a port that used to be open.

The port speaks plain HTTP. Sign-in passwords and session tokens must not cross a network in the clear, so put HTTPS
in front before anyone reaches the app from another machine:

- **The bundled proxy (recommended):** see [HTTPS with the bundled proxy](#https-with-the-bundled-proxy) below.
- **Your own HTTPS proxy on this machine.** Keep `APP_BIND_ADDRESS=127.0.0.1` and point the proxy at
  `localhost:${APP_PORT}`. With [Caddy](https://caddyserver.com), which gets and renews the certificate itself:

  ```caddyfile
  pipeshub.example.com {
      reverse_proxy localhost:3000
  }
  ```

  Then set `FRONTEND_PUBLIC_URL=https://pipeshub.example.com` and `TRUST_PROXY=1`, and run `./install.sh`.
- **Cloudflare Tunnel.** `cloudflared` on this machine connects out, so no port is opened at all. Keep
  `APP_BIND_ADDRESS=127.0.0.1` and route the tunnel's hostname to `http://localhost:3000`.
- **A load balancer or proxy on another machine.** Set `APP_BIND_ADDRESS=0.0.0.0` (or the one interface it reaches
  you on). Then restrict port `${APP_PORT}` to that machine where Docker cannot bypass it: a cloud security group,
  or the `DOCKER-USER` iptables chain. `ufw` rules alone do not apply to published container ports.

`install.sh` warns when the app listens on every interface. A new public URL that is `http://` (other than this machine's own)
is refused unless you pass `--allow-http`; an install that already uses one keeps it, with a warning.

### HTTPS with the bundled proxy

`docker-compose.https.yml` runs [Caddy](https://caddyserver.com) in front of the app, so there is no proxy to set up by
hand. It gets and renews a certificate by itself, publishes ports 80 and 443, and moves the app port to `127.0.0.1`.
**On a new install, create the first account before you open 443.** Whoever signs up first becomes the administrator,
and the certificate makes the host name public at once. So:

1. Start without the proxy. Run `./install.sh --print-env-only` if there is no `.env` yet, set
   `APP_BIND_ADDRESS=127.0.0.1` and leave `FRONTEND_PUBLIC_URL` empty in it, then run `./install.sh`. From your own
   computer run `ssh -L 3000:localhost:3000 user@server` (with another `APP_PORT`, use it in both places), open
   `http://localhost:3000` and create the account.
2. Point a DNS name at the machine, open 80 and 443, set `PUBLIC_HOST` in `.env` to that name (no `http://` or
   `https://`: with one, Caddy serves no certificate or does not start) and run the command below.

Like every file here, the proxy needs a checkout of the repository: the one-line installer does not download it or
`caddy/Caddyfile`.

```bash
PIPESHUB_COMPOSE_OVERRIDES=docker-compose.https.yml ./install.sh
# or, with a -f for every other file you use:
# docker compose -f docker-compose.yml -f docker-compose.https.yml -p pipeshub-ai up -d
```

The file sets `TRUST_PROXY=1` and, when `FRONTEND_PUBLIC_URL` is empty, `https://PUBLIC_HOST`. A value of either in
`.env` wins, so remove an old `http://` address. Websockets, streamed answers and large uploads pass through; the
settings are in `caddy/Caddyfile`. Keep the `caddy_data` volume: it holds the certificates. A host that is not reachable
from the internet cannot get a public certificate: with `PUBLIC_HOST=localhost` or an IP address Caddy signs with its
own CA, which each browser has to trust. To use another certificate or proxy, keep one of the setups above.

To take the proxy away, remove its file from `PIPESHUB_COMPOSE_OVERRIDES` and run `./install.sh`, which also removes
its container. With plain `docker compose`, run `up -d` without the file and with `--remove-orphans`, or 80 and 443 stay
taken.

## External databases

Each of these files uses your own server instead of the bundled store, which then does not start:

| File | Required in `.env` | TLS |
|---|---|---|
| `docker-compose.external-mongodb.yml` | `MONGO_URI` | in the URI (`mongodb+srv://`, `tls=true`) |
| `docker-compose.external-redis.yml` | `REDIS_HOST`, `REDIS_TLS_ENABLED` | `REDIS_TLS_ENABLED=true` or `false`; `REDIS_TLS_CA_PATH` |
| `docker-compose.external-qdrant.yml` | `QDRANT_HOST`, `QDRANT_API_KEY` | on unless `QDRANT_TLS_ENABLED=false`; `QDRANT_TLS_CA_PATH` |
| `docker-compose.external-neo4j.yml` | `NEO4J_URI`, `NEO4J_PASSWORD` | `neo4j+s://`, or `NEO4J_TLS_ENABLED=true` and `NEO4J_TLS_CA_PATH` |

Without TLS, the store's password or key and your data cross the network unencrypted. Releases up to 1.3.0 cannot use
TLS with Qdrant, or `NEO4J_TLS_ENABLED`: there the `qdrant-tls-check` or `neo4j-tls-check` container stops the start
and its log says what to set (`docker compose -p pipeshub-ai logs qdrant-tls-check`). A `neo4j+s://` address and the
Redis settings work on 1.3.0.

A Redis without TLS needs `REDIS_TLS_ENABLED=false`. With `true` the app cannot connect to it, and its log shows
`ERR_SSL_WRONG_VERSION_NUMBER` or `[SSL: WRONG_VERSION_NUMBER]`.

In `.env`, put single quotes round an address or password that holds `&`, `$` or spaces, for example
`MONGO_URI='mongodb+srv://user:password@cluster.example.com/?retryWrites=true&w=majority'`.

Set the values in `.env`, then run:

```bash
PIPESHUB_COMPOSE_OVERRIDES=docker-compose.external-mongodb.yml:docker-compose.external-redis.yml ./install.sh
```

`install.sh` adds the files you name to the ones saved in `.env`, says which saved ones it added, and uses them all on
every later run. To stop using one, remove it from `PIPESHUB_COMPOSE_OVERRIDES` in `.env`, or give the whole list and
`--replace-overrides`, which saves it in place of the old one:

```bash
PIPESHUB_COMPOSE_OVERRIDES=docker-compose.https.yml ./install.sh --upgrade --replace-overrides
```

Removing an external database file brings back the bundled store, which does not hold your server's data: nothing is
copied back. The app keeps using your server while `.env` names it, so also remove `MONGO_URI`, or `REDIS_HOST`,
`REDIS_PORT`, `REDIS_USERNAME`, `REDIS_TLS_ENABLED` and `REDIS_TLS_CA_PATH`, and put the bundled store's own
`REDIS_PASSWORD`, `QDRANT_API_KEY` or `NEO4J_PASSWORD` back. Plain `docker compose` reads only the files after `-f`, so
name every one you use each time.

On a machine with no `.env` yet, run `./install.sh --print-env-only` first, then put your addresses into the file it
writes, and your server's `QDRANT_API_KEY` or `NEO4J_PASSWORD` in place of the generated one.

Put a private CA's PEM file, readable by every user, in `store-ca/` next to the Compose files (or in `STORE_CA_DIR`,
a folder of its own: on an SELinux host it is relabelled for containers);
the app sees it as `/etc/pipeshub/store-ca/<file>`. An address in `.env` alone changes nothing about which containers
run: only listing the file does, so an upgrade never drops a bundled store.

**No data is copied.** On an install that already holds data, move it to the new server first. Then add the file, start
again, and remove the old container once (`docker compose -p pipeshub-ai rm -sf mongodb`); a container that is only stopped starts
again with Docker. Its volume stays. Each file's
header says what else applies to it. `install.sh` steps that work on a bundled store (its upgrades, backups and
store logins) are not for an external one.

External Redis does not work with the sandbox broker (`SANDBOX_MODE=broker`, profile `sandbox-broker`): the egress
proxy is on internal networks only and cannot reach it. With `docker-compose.external-redis.yml` in
`PIPESHUB_COMPOSE_OVERRIDES`, `install.sh` therefore keeps `SANDBOX_MODE=docker`, hardened or not; with plain
`docker compose`, set it yourself. This costs isolation: the app container holds the credential of the Docker API proxy
and can create containers through it, sandboxes get no allowlisted way out or short-lived tokens (the egress proxy does
not run), and coding engines are not available. Keep the bundled Redis if you need those. On an install that ran the
broker, `install.sh` turns the engines off and removes the broker and egress proxy containers; with plain
`docker compose`, run `docker compose -p pipeshub-ai rm -sf sandbox-broker egress-proxy` once.

The bundled stores log with Docker's `local` driver, capped by `LOG_MAX_SIZE` and `LOG_MAX_FILE`, so a tool that reads
`*-json.log` files or a journal no longer sees them. `LOG_DRIVER` names another driver that takes those two limits
(`json-file`; `k8s-file` on Podman).

#### Supported combinations

Files are layered after `docker-compose.yml`, in the order shown, as `docker-compose.<name>.yml`. An empty profile cell
means the `COMPOSE_PROFILES` of `env.template`. CI renders every row.

| Combination | Files | `COMPOSE_PROFILES` |
|---|---|---|
| Default | | |
| HTTPS | `https` | |
| Parsing container | `parsing` | |
| Parsing container, etcd | `parsing` | `graph-neo4j,kv-etcd,sandbox` |
| Parsing container, HTTPS | `parsing` `https` | |
| External MongoDB | `external-mongodb` | |
| External Redis | `external-redis` | `graph-neo4j,sandbox` |
| External Redis, parsing container | `parsing` `external-redis` `external-redis.parsing` | `graph-neo4j,sandbox` |
| External Qdrant | `external-qdrant` | |
| External Neo4j | `external-neo4j` | |
| All four external, HTTPS | `external-mongodb` `external-redis` `external-qdrant` `external-neo4j` `https` | `graph-neo4j,sandbox` |
| Sandbox egress tunnels | `egress-tunnels` | |
| Secret key from a file | `secret-key-file` | |
| Harness preset | `agent-harness` | |
| Legacy sandbox file | `sandbox-legacy` | |
| Monitoring | `agent-harness` `monitoring` | |
| Monitoring with PostgreSQL alerts | `agent-harness` `monitoring` `monitoring-postgres` | `graph-neo4j,sandbox,postgres,postgres-metrics` |
| PostgreSQL document store | `postgres-docstore` | `graph-neo4j,sandbox,postgres,postgres-migrate` |
| Shadow reads during the move | `docstore-shadow` | `graph-neo4j,sandbox,postgres,postgres-migrate` |
| PostgreSQL documents and graph | `postgres-docstore` `postgres-graph` | `sandbox,postgres,postgres-migrate` |
| PostgreSQL only | `postgres-only` | `sandbox` |
| PostgreSQL only, backups | `postgres-only` `postgres-backup` | `sandbox` |
| PostgreSQL only, parsing container | `postgres-only` `parsing` `postgres-only.parsing` | `sandbox` |
| PostgreSQL only, egress tunnels (no effect without the broker) | `postgres-only` `egress-tunnels` | `sandbox` |
| PostgreSQL only, HTTPS, secret key from a file | `postgres-only` `https` `secret-key-file` | `sandbox` |
| PostgreSQL only, monitoring | `postgres-only` `agent-harness` `monitoring` `monitoring-postgres` | `sandbox,postgres-metrics` |

#### Combinations that do not render

| Combination | Files | `COMPOSE_PROFILES` |
|---|---|---|
| External Redis with the sandbox broker | `external-redis` | `graph-neo4j,sandbox,sandbox-broker` |
| PostgreSQL only, parsing container without its third file | `postgres-only` `parsing` | `sandbox` |
| PostgreSQL only, egress tunnels, with the sandbox broker profile (that install has no broker) | `postgres-only` `egress-tunnels` | `sandbox,sandbox-broker` |
| The retired MongoDB login file | `mongo-app-user` | |

### HTTPS with the bundled proxy

`docker-compose.https.yml` runs [Caddy](https://caddyserver.com) in front of the app, so there is no proxy to set up by
hand. It gets and renews a certificate by itself, publishes ports 80 and 443, and moves the app port to `127.0.0.1`.
**On a new install, create the first account before you open 443.** Whoever signs up first becomes the administrator,
and the certificate makes the host name public at once. So:

1. Start without the proxy. Run `./install.sh --print-env-only` if there is no `.env` yet, set
   `APP_BIND_ADDRESS=127.0.0.1` and leave `FRONTEND_PUBLIC_URL` empty in it, then run `./install.sh`. From your own
   computer run `ssh -L 3000:localhost:3000 user@server` (with another `APP_PORT`, use it in both places), open
   `http://localhost:3000` and create the account.
2. Point a DNS name at the machine, open 80 and 443, set `PUBLIC_HOST` in `.env` to that name (no `http://` or
   `https://`: with one, Caddy serves no certificate or does not start) and run the command below.

Like every file here, the proxy needs a checkout of the repository: the one-line installer does not download it or
`caddy/Caddyfile`.

```bash
PIPESHUB_COMPOSE_OVERRIDES=docker-compose.https.yml ./install.sh
# or, with a -f for every other file you use:
# docker compose -f docker-compose.yml -f docker-compose.https.yml -p pipeshub-ai up -d
```

The file sets `TRUST_PROXY=1` and, when `FRONTEND_PUBLIC_URL` is empty, `https://PUBLIC_HOST`. A value of either in
`.env` wins, so remove an old `http://` address. Websockets, streamed answers and large uploads pass through; the
settings are in `caddy/Caddyfile`. Keep the `caddy_data` volume: it holds the certificates. A host that is not reachable
from the internet cannot get a public certificate: with `PUBLIC_HOST=localhost` or an IP address Caddy signs with its
own CA, which each browser has to trust. To use another certificate or proxy, keep one of the setups above.

To take the proxy away, remove its file from `PIPESHUB_COMPOSE_OVERRIDES` and run `./install.sh`, which also removes
its container. With plain `docker compose`, run `up -d` without the file and with `--remove-orphans`, or 80 and 443 stay
taken.

## External databases

Each of these files uses your own server instead of the bundled store, which then does not start:

| File | Required in `.env` | TLS |
|---|---|---|
| `docker-compose.external-mongodb.yml` | `MONGO_URI` | in the URI (`mongodb+srv://`, `tls=true`) |
| `docker-compose.external-redis.yml` | `REDIS_HOST`, `REDIS_TLS_ENABLED` | `REDIS_TLS_ENABLED=true` or `false`; `REDIS_TLS_CA_PATH` |
| `docker-compose.external-qdrant.yml` | `QDRANT_HOST`, `QDRANT_API_KEY` | on unless `QDRANT_TLS_ENABLED=false`; `QDRANT_TLS_CA_PATH` |
| `docker-compose.external-neo4j.yml` | `NEO4J_URI`, `NEO4J_PASSWORD` | `neo4j+s://`, or `NEO4J_TLS_ENABLED=true` and `NEO4J_TLS_CA_PATH` |

Without TLS, the store's password or key and your data cross the network unencrypted. Releases up to 1.3.0 cannot use
TLS with Qdrant, or `NEO4J_TLS_ENABLED`: there the `qdrant-tls-check` or `neo4j-tls-check` container stops the start
and its log says what to set (`docker compose -p pipeshub-ai logs qdrant-tls-check`). A `neo4j+s://` address and the
Redis settings work on 1.3.0.

A Redis without TLS needs `REDIS_TLS_ENABLED=false`. With `true` the app cannot connect to it, and its log shows
`ERR_SSL_WRONG_VERSION_NUMBER` or `[SSL: WRONG_VERSION_NUMBER]`.

In `.env`, put single quotes round an address or password that holds `&`, `$` or spaces, for example
`MONGO_URI='mongodb+srv://user:password@cluster.example.com/?retryWrites=true&w=majority'`.

Set the values in `.env`, then run:

```bash
PIPESHUB_COMPOSE_OVERRIDES=docker-compose.external-mongodb.yml:docker-compose.external-redis.yml ./install.sh
```

`install.sh` adds the files you name to the ones saved in `.env`, says which saved ones it added, and uses them all on
every later run. To stop using one, remove it from `PIPESHUB_COMPOSE_OVERRIDES` in `.env`, or give the whole list and
`--replace-overrides`, which saves it in place of the old one:

```bash
PIPESHUB_COMPOSE_OVERRIDES=docker-compose.https.yml ./install.sh --upgrade --replace-overrides
```

Removing an external database file brings back the bundled store, which does not hold your server's data: nothing is
copied back. The app keeps using your server while `.env` names it, so also remove `MONGO_URI`, or `REDIS_HOST`,
`REDIS_PORT`, `REDIS_USERNAME`, `REDIS_TLS_ENABLED` and `REDIS_TLS_CA_PATH`, and put the bundled store's own
`REDIS_PASSWORD`, `QDRANT_API_KEY` or `NEO4J_PASSWORD` back. Plain `docker compose` reads only the files after `-f`, so
name every one you use each time.

On a machine with no `.env` yet, run `./install.sh --print-env-only` first, then put your addresses into the file it
writes, and your server's `QDRANT_API_KEY` or `NEO4J_PASSWORD` in place of the generated one.

Put a private CA's PEM file, readable by every user, in `store-ca/` next to the Compose files (or in `STORE_CA_DIR`,
a folder of its own: on an SELinux host it is relabelled for containers);
the app sees it as `/etc/pipeshub/store-ca/<file>`. An address in `.env` alone changes nothing about which containers
run: only listing the file does, so an upgrade never drops a bundled store.

**No data is copied.** On an install that already holds data, move it to the new server first. Then add the file, start
again, and remove the old container once (`docker compose -p pipeshub-ai rm -sf mongodb`); a container that is only stopped starts
again with Docker. Its volume stays, and `install.sh` says so on every launch until you remove it
(`docker volume rm pipeshub-ai_mongodb_data`, after the container), which deletes the old data. Each file's header says
what else applies to it. `install.sh` steps that work on a bundled store (its upgrades, backups and store logins) are not
for an external one.

External Redis does not work with the sandbox broker (`SANDBOX_MODE=broker`, profile `sandbox-broker`): the egress
proxy is on internal networks only and cannot reach it. With `docker-compose.external-redis.yml` in
`PIPESHUB_COMPOSE_OVERRIDES`, `install.sh` therefore keeps `SANDBOX_MODE=docker`, hardened or not; with plain
`docker compose`, set it yourself. This costs isolation: the app container holds the credential of the Docker API proxy
and can create containers through it, sandboxes get no allowlisted way out or short-lived tokens (the egress proxy does
not run), and coding engines are not available. Keep the bundled Redis if you need those. On an install that ran the
broker, `install.sh` turns the engines off and removes the broker and egress proxy containers; with plain
`docker compose`, run `docker compose -p pipeshub-ai rm -sf sandbox-broker egress-proxy` once.

The bundled stores log with Docker's `local` driver, capped by `LOG_MAX_SIZE` and `LOG_MAX_FILE`, so a tool that reads
`*-json.log` files or a journal no longer sees them. `LOG_DRIVER` names another driver that takes those two limits
(`json-file`; `k8s-file` on Podman).

#### Supported combinations

Files are layered after `docker-compose.yml`, in the order shown, as `docker-compose.<name>.yml`. An empty profile cell
means the `COMPOSE_PROFILES` of `env.template`. CI renders every row.

| Combination | Files | `COMPOSE_PROFILES` |
|---|---|---|
| Default | | |
| HTTPS | `https` | |
| Parsing container | `parsing` | |
| Parsing container, etcd | `parsing` | `graph-neo4j,kv-etcd,sandbox` |
| Parsing container, HTTPS | `parsing` `https` | |
| External MongoDB | `external-mongodb` | |
| External Redis | `external-redis` | `graph-neo4j,sandbox` |
| External Redis, parsing container | `parsing` `external-redis` `external-redis.parsing` | `graph-neo4j,sandbox` |
| External Qdrant | `external-qdrant` | |
| External Neo4j | `external-neo4j` | |
| All four external, HTTPS | `external-mongodb` `external-redis` `external-qdrant` `external-neo4j` `https` | `graph-neo4j,sandbox` |
| Sandbox egress tunnels | `egress-tunnels` | |
| Secret key from a file | `secret-key-file` | |
| Harness preset | `agent-harness` | |
| Legacy sandbox file | `sandbox-legacy` | |
| Monitoring | `agent-harness` `monitoring` | |
| Monitoring with PostgreSQL alerts | `agent-harness` `monitoring` `monitoring-postgres` | `graph-neo4j,sandbox,postgres,postgres-metrics` |
| PostgreSQL document store | `postgres-docstore` | `graph-neo4j,sandbox,postgres,postgres-migrate` |
| Shadow reads during the move | `docstore-shadow` | `graph-neo4j,sandbox,postgres,postgres-migrate` |
| PostgreSQL documents and graph | `postgres-docstore` `postgres-graph` | `sandbox,postgres,postgres-migrate` |
| PostgreSQL only | `postgres-only` | `sandbox` |
| PostgreSQL only, backups | `postgres-only` `postgres-backup` | `sandbox` |
| PostgreSQL only, parsing container | `postgres-only` `parsing` `postgres-only.parsing` | `sandbox` |
| PostgreSQL only, egress tunnels (no effect without the broker) | `postgres-only` `egress-tunnels` | `sandbox` |
| PostgreSQL only, HTTPS, secret key from a file | `postgres-only` `https` `secret-key-file` | `sandbox` |
| PostgreSQL only, monitoring | `postgres-only` `agent-harness` `monitoring` `monitoring-postgres` | `sandbox,postgres-metrics` |

#### Combinations that do not render

| Combination | Files | `COMPOSE_PROFILES` |
|---|---|---|
| External Redis with the sandbox broker | `external-redis` | `graph-neo4j,sandbox,sandbox-broker` |
| PostgreSQL only, parsing container without its third file | `postgres-only` `parsing` | `sandbox` |
| PostgreSQL only, egress tunnels, with the sandbox broker profile (that install has no broker) | `postgres-only` `egress-tunnels` | `sandbox,sandbox-broker` |
| The retired MongoDB login file | `mongo-app-user` | |

## Secrets and configuration

The installer generates strong, random credentials for you — database passwords,
API keys, and the application secret key — and stores them in
`deployment/docker-compose/.env`, the single configuration file for your
deployment.

What the installer does to protect them:

- Creates `.env` with owner-only permissions (`chmod 600`), so other users on the
  machine cannot read it.
- Keeps `.env` out of version control (it is listed in `.gitignore`), so secrets
  are never committed.
- Generates a unique random value per install — there are no shared or default
  passwords.

Worth knowing:

- As with essentially all Docker Compose deployments, values in `.env` are stored
  as plain text and passed to containers as environment variables. Anyone with
  root or Docker access on the host can read them, so treat host access as
  equivalent to credential access.
- `--reconfigure` saves timestamped `.env.bak.*` backups (also owner-only). These
  contain previous secrets — remove ones you no longer need.

### Store credentials

Every store starts only with its credential, and the app refuses to start against one that answers without it
(SEC-D-06, ADR-OPS-03):

| Store | Credential | Notes |
|---|---|---|
| Redis | `REDIS_PASSWORD` | `--requirepass` when the password is set; `docker compose exec redis redis-cli` signs in by itself (`REDISCLI_AUTH`). |
| Qdrant | `QDRANT_API_KEY` | |
| MongoDB | `MONGO_PASSWORD` | Kept on the volume: never change it in `.env` alone. |
| Kafka (`broker-kafka`) | `KAFKA_PASSWORD` (user `KAFKA_USERNAME`, default `pipeshub`) | SCRAM-SHA-512. `kafka-init` writes the user at each start, so changing the password and restarting rotates it. ZooKeeper is reachable by Kafka alone. |
| etcd (`kv-etcd`) | client certificates | TLS with `--client-cert-auth`. `etcd-tls` keeps a CA in its own volume and gives the app, the egress proxy and the sandbox broker one certificate each, renewed before expiry on any start. |

On the hardened profile (`PIPESHUB_HARDENED=true`), the Redis and MongoDB containers also exit with an error when their password is empty, and name the variable on stderr. `STORE_AUTH_CHECK=warn` lets them start without one, for a store protected another way. With no profile set, they exit the same way on a new install (an empty data volume), so a fresh `docker compose up` without `install.sh` gets no open store; set `PIPESHUB_HARDENED=false` to choose the compatibility profile there. An existing store with no profile set, and the compatibility profile, are unchanged: they start open and warn, and the app logs one warning at start that names the open stores. The admin health report (`GET /api/v1/health`, `deployment.securityProfile`) says `compatibility` or `hardened`.

An interactive `./install.sh --upgrade` on the compatibility profile offers to switch to the hardened one (Enter accepts). Switching generates the missing store passwords, adds MongoDB's root user to its volume before MongoDB starts with authentication (the data is not changed), and keeps the app port where it is published: an install on every interface gets `APP_BIND_ADDRESS=0.0.0.0` written to `.env` (set `127.0.0.1` to keep it on this machine). Only a new install binds `127.0.0.1` by default. When MongoDB already has its root user but `.env` has no `MONGO_PASSWORD`, the switch stops before it writes or stops anything and says to set the password first. `PIPESHUB_HARDENED=true ./install.sh --upgrade --yes` switches without a prompt; `--yes` alone, or a run with no terminal, keeps the profile.

`install.sh` generates `REDIS_PASSWORD`, `QDRANT_API_KEY`, `MONGO_PASSWORD` and `KAFKA_PASSWORD`. The main
`docker-compose.yml` renders with any of them empty, and that store then has no login. On the hardened profile the app
refuses to start against it unless `STORE_AUTH_CHECK=warn`; on the compatibility profile it starts and logs each
finding. `docker-compose.build.neo4j.yml` and `docker-compose.prod-legacy.yml` refuse to render with an empty
`REDIS_PASSWORD`, `QDRANT_API_KEY` or `MONGO_PASSWORD`. `./install.sh --upgrade` fills in any that an older `.env` lacks and says which; MongoDB's and the graph
database's passwords are the exception, because those stores keep theirs on their volume.

#### The app's own store logins

A new install signs the app in to MongoDB and ArangoDB with logins of its own, not as the stores' administrators, and
adds the logins a move to PostgreSQL uses apart from the app's. The `mongodb-users`, `arango-users` and `neo4j-users`
services write them at each start from `.env`, before the app starts; a changed password takes a restart.

| Store | App login | Other login | What the app's login may do |
|---|---|---|---|
| MongoDB | `MONGO_APP_USERNAME` (`pipeshub_app`), `MONGO_APP_PASSWORD` | the administrator (`MONGO_USERNAME`) | `readWrite` and `collMod` on `MONGO_DB_NAME`; nothing on `admin` or any other database |
| ArangoDB | `ARANGO_APP_USERNAME` (`pipeshub_app`), `ARANGO_APP_PASSWORD` | `pipeshub_fencer` (`ARANGO_FENCER_PASSWORD`), `_system` access to set the server's read-only mode; `root` | read and write `es`, the app's database (`ARANGO_DB_NAME` in `.env` does not change it), which `arango-users` creates; no access to `_system` |
| Neo4j | `neo4j` (unchanged) | `pipeshub_migrator` (`NEO4J_MIGRATOR_PASSWORD`) | Neo4j Community has no roles: both may do everything. The migrator can end the app's connections and still sign in. |

The app's MongoDB name and password go into its connection string as written, so `mongodb-users` takes only letters,
digits and `. _ ~ -` in them (the installer generates hex) and refuses any other before it writes the user.

An existing MongoDB user keeps its roles when `mongodb-users` runs again, so taking `readWrite` away (as a move to
PostgreSQL does) lasts across restarts. It gets the `collMod` role back only while MongoDB is the store: while the
`docstore_fence` collection's fence reads `retired`, it is left off, and going back to MongoDB gives it back. An existing user of that name with a role on any other database (`admin`
included) is not the app's: `mongodb-users` refuses it and leaves it unchanged. `arango-users` likewise refuses an existing
account with access to any database but `es` (`_system` included).

`./install.sh --upgrade` keeps an existing install's app on the administrator's logins and says so.
`./install.sh --upgrade --store-users` generates the passwords, and the next start creates the logins and moves the
app to them; the data stays where it is. Run it before a move to PostgreSQL. The move's scripts
(`scripts/docstore-migrate.sh` and the scripts that use it) then hand the migration tool the administrator's MongoDB
login for that run only: the tool lists every connection and takes the app's write role away at the switch, with its
`collMod` role (a TTL index's expiry decides what MongoDB deletes), which the app's login may not do. `docker-compose.mongo-app-user.yml` from an earlier release is retired: it put that login in the
app's container, and listed in `PIPESHUB_COMPOSE_OVERRIDES` it now stops Compose and says to remove it. To go back, empty `MONGO_APP_USERNAME`,
`MONGO_APP_PASSWORD`, `ARANGO_APP_USERNAME` and `ARANGO_APP_PASSWORD` in `.env` and restart. An app image from before
this release cannot use the ArangoDB login (it asks `_system` for its database), so go back before you roll such an
image back. `tests/store_users_test.sh` checks all of this on real containers.

**Upgrading a manual (`cp env.template .env`) install:** set the missing values, each from `openssl rand -hex 24`,
then `docker compose up -d`. Redis, Qdrant and Kafka take the new value on restart, and no data is lost. etcd moves to
TLS by itself.

**An external store protected another way** (a private network with no login): the app refuses it by default and
names what to set. If you accept that, set `STORE_AUTH_CHECK=warn`: the app then starts and logs each finding.
For an external Kafka without SASL, also set `KAFKA_USERNAME=` (empty).

### Sign-in challenge and hidden email addresses

Off when blank. Set it in `.env`, then run `docker compose up -d`.

| Variable | Effect |
|---|---|
| `HIDE_EMAIL` | `true` leaves the email address of other people out of every user list and profile the API returns. |

### History kept by etcd

Only with `KV_STORE_TYPE=etcd`. etcd keeps the old versions of every setting, deleted ones and their (encrypted)
credentials too. The `etcd` service drops them once an hour, keeping the last hour's (`--auto-compaction-retention 1h`),
so a deleted value can be read for one to two hours more. An install from before this setting drops its whole old history
an hour after the first start with it. There is nothing to do.

- The file on disk does not shrink, the freed space is used again. To give it back once:
  `docker compose exec etcd etcdctl --endpoints=https://localhost:2379 --cacert=/tls/ca.crt --cert=/tls/tls.crt --key=/tls/tls.key defrag`
  (etcd answers nothing while it runs, a few seconds). It also takes the old values out of the data file; the
  write-ahead log beside it keeps them until etcd rotates it.
- In a Compose file whose etcd has no TLS (`docker-compose.prod-legacy.yml`, the hot-reload files) the command is
  `docker compose exec etcd etcdctl --endpoints=http://localhost:2379 defrag`.
- If etcd already refuses writes (`mvcc: database space exceeded`), run that command after the first compaction, and then
  once more with `alarm disarm` in place of `defrag`.
- **Your own etcd** (outside this file): set `--auto-compaction-retention=1h` there.

### Data of a deleted organization

Deleting an organization ends all access to it at once and cannot be undone. Its stored data (documents, search index,
chats, files, accounts) stays until a background task, `orgPurge`, erases it. By default that task only logs what it
would delete, so nothing is erased.

To erase the data, set `JANITOR_ORG_PURGE_DRY_RUN=false` in `.env` and run `docker compose up -d`. The task runs every
hour and erases every organization that was deleted longer ago than the waiting period, including ones deleted before you
set this. What it erased cannot be restored.

The waiting period is 30 days and also applies to other deleted items. To change it (1 to 3650 days), read the settings
with `GET /api/v1/configurationManager/platform/settings`, change `softDeleteGraceDays` in `dataRetention`, and send the
whole `dataRetention` back with `POST` to the same path: a value you leave out of it goes back to its default.

### Using an external secrets manager (optional, for stricter environments)

The defaults above are appropriate for most self-hosted, single-tenant
deployments on a trusted host. If your security policy requires that secrets
never be written to disk in plain text, you can supply them from a secrets
manager instead of `.env` — for example Docker/Swarm secrets, HashiCorp Vault,
or your cloud provider's KMS / Secrets Manager — and inject the values into the
containers at runtime. The Compose services read standard environment variables,
so any tool that can populate the container environment will work.

---

### Internal routes and public access

`INTERNAL_ROUTES_PUBLIC_ACCESS` controls requests that reach `/internal/` API routes from outside. `deny` answers 404. `log` records them and lets them through. Left blank (the default), it is `deny` on either security profile. An explicit `log` or `deny` always wins, so an install that sets `log` keeps it.

A request counts as internal only when its source address is loopback (`127.0.0.0/8`, `::1`) or inside `INTERNAL_ROUTES_TRUSTED_CIDRS`, and it carries no `Forwarded`, `X-Forwarded-For` or `X-Real-IP` header. Everything else is public. `log` records the request and lets it through; `deny` answers 404. A private address that is not loopback, such as the Docker gateway that a published port shows for an outside client, is public unless you list it.

`INTERNAL_ROUTES_TRUSTED_CIDRS` is a comma-separated list such as `10.20.0.0/16,fd00::/8`. It is empty by default. Each entry must lie wholly inside private address space (RFC 1918, `100.64.0.0/10`, `fc00::/7`); anything else, including a public or match-all range, is ignored with a warning and never widens access.

`INTERNAL_ROUTES_TRUSTED_PATHS` limits what a peer in those ranges may reach: a comma-separated list of paths, each starting with `/` and naming an `/internal/` segment. An entry ending in `/` is a prefix, such as `/api/v1/document/internal/paid-results/`; any other entry is that exact path. A listed peer is admitted only on a matching path (a path with `..`, `%`, `\` or `//` never matches); every other internal route stays loopback-only. Unset means a listed peer reaches every internal route. Set but empty, or with no usable entry, means it reaches none (entries that are not valid are ignored with a warning). A listed range admits every address in it (other pods, a node's bridge address, a load balancer that targets pod addresses), so keep it as narrow as you can and enforce it with a NetworkPolicy that your network plugin applies. The Helm chart requires that in deny mode when the parsing pods are enabled, and refuses a CIDR or path the guard would ignore. The base `docker-compose.yml` does not pass this variable to the app container, so a value in `.env` alone does nothing: the parsing overlay passes it, and any other Compose setup that sets `INTERNAL_ROUTES_TRUSTED_CIDRS` should add `INTERNAL_ROUTES_TRUSTED_PATHS` to the `pipeshub-ai` service's `environment` in an override file.

- The all-in-one image, the Compose files in this repo and the Helm chart run Node and the services that call it in one container (one pod on Kubernetes), so those calls arrive over loopback and need nothing. Parsing in its own container or pods is the exception.
- The parsing overlay (`docker-compose.parsing.yml`) runs parsing in its own container, which calls the app's paid-result routes across the Compose network (`PIPESHUB_NODE_ENDPOINT`, `http://pipeshub-ai:3000` by default). With `deny`, the default, set `INTERNAL_ROUTES_TRUSTED_CIDRS` to that network's range (`docker network inspect`); the overlay sets `INTERNAL_ROUTES_TRUSTED_PATHS` to the paid-result prefix, so that range reaches nothing else. In `log` mode those calls are logged and served. The Helm chart's parsing pods are covered above.
- If your services call the API across a network, set `INTERNAL_ROUTES_TRUSTED_CIDRS` to the ranges they come from. To find them, set `log` for a while: a service address that is logged is one `deny` refuses.
- A test stack that calls these routes from the host, through the published port, sets `log` (the `integration/` Compose files do).

A reverse proxy or tunnel that runs on the same host or in the same container reaches the API over loopback. It must set `X-Forwarded-For` (or `Forwarded` or `X-Real-IP`), as nginx, Traefik, Caddy and most load balancers do when configured for it. A proxy that strips these headers makes every public request look internal.

The value is read without regard to case or surrounding spaces. An unknown value is logged at startup and treated as blank, so a typo denies.

These routes also require their scoped token.

## OAuth dynamic registration and device grant

PipesHub's authorization server advertises RFC 7591 dynamic client registration
and RFC 8628 device authorization. Coding agents use these to obtain a **user**
access token (never `client_credentials` through DCR).

| Variable | Default | Effect |
|----------|---------|--------|
| `PIPESHUB_ENABLE_DCR` | on (`false` disables it) | `POST /api/v1/oauth2/register` |
| `PIPESHUB_ENABLE_DEVICE_GRANT` | on | `POST /api/v1/oauth2/device_authorization` and the device `grant_type` |
| `PIPESHUB_ENABLE_CIMD` | on (`false` disables it) | An https URL that serves an OAuth Client ID Metadata Document is accepted as `client_id` |
| `MCP_ALLOWED_ORIGINS` | none | Extra browser origins (comma-separated) allowed to call `/mcp`, e.g. a browser-based MCP inspector |

`/mcp` refuses a request whose `Origin` header is not this instance's own
origin, one in `ALLOWED_ORIGINS`, or one in `MCP_ALLOWED_ORIGINS` (403). Desktop,
CLI and hosted AI clients send no `Origin` and are not affected. Each account
may make `MAX_REQUESTS_PER_MINUTE` requests a minute to `/mcp`; the API calls a
tool makes on its behalf are not counted again. An address is limited only on
requests with an invalid or expired token, so many users behind one address
(an office, or a hosted AI client) do not share a limit.

A code tool (`/api/v1/code-graph/*`) whose graph store stops answering (a hung,
not a failed, Neo4j, ArangoDB or PostgreSQL) answers 503 with `Retry-After: 5`
after `CODE_GRAPH_DEADLINE_SECONDS` (45 by default, `0` turns it off). On a
hung PostgreSQL the answer can come up to about 5 s later, while the cancelled
statement is rolled back. Keep the setting under 55 s, so the 503 reaches the
MCP server and the web app's code tools before they stop waiting at 60 s. The
web app's repository list (`/repos`) stops waiting at 15 s, so with a setting above
that (the default included) it shows its own timeout error instead of the 503.
Compose does not pass it on: set it in the query service's `environment:`.

`/mcp` accepts OAuth access tokens and personal access tokens, not web session
tokens. A client that sends the RFC 8707 `resource` parameter (this instance's
`/mcp` URL) gets an access token whose audience is `/mcp`; `/mcp` refuses a
token whose audience is anything else. Tokens without an audience are accepted
as before.

Discovery: `GET {origin}/.well-known/openid-configuration` lists
`device_authorization_endpoint` and the device grant type only while the
device grant is on, and `registration_endpoint` only when DCR is on. When
the instance has an organization, discovery also includes
`pipeshub_device_client_id` (`pipeshub-agent`): the official public device
client, created automatically, device_code + refresh_token only, never
`client_credentials`. Agents use that `client_id` to start the TV-code
flow. It is hidden from Developer Settings. Public clients that
self-register still use `token_endpoint_auth_method: none`. Request
`urn:ietf:params:oauth:grant-type:device_code` in `grant_types` if a
*self-registered* agent will poll the device grant. The user completes
consent at `/oauth/device`. DCR is on by default so MCP clients can
register themselves. Operators who do not want unauthenticated
self-registration set `PIPESHUB_ENABLE_DCR=false`. The consent screen
warns when the app registered itself (`isDynamic`) rather than being the
official agent app or created by an administrator.

DCR refuses `client_credentials`. Tokens issued after device consent carry the
logged-in user's `userId` and `orgId`.

With client ID metadata documents on, discovery includes
`client_id_metadata_document_supported: true`, and MCP clients that publish
their metadata at an https URL (Claude Code, VS Code and others) use that URL
as `client_id` with no registration step. PipesHub fetches the document when
a signed-in user opens the authorization page, accepts only public clients
(`token_endpoint_auth_method: none`, PKCE required) and the redirect URIs the
document lists, and refuses documents on loopback or private addresses. A
loopback redirect URI listed without a port matches any port (RFC 8252). The
consent screen shows the document's host next to the unreviewed-app warning,
because the name and logo come from the client.

---

## Runtime tuning (workers and query-service flags)

These live in `.env` alongside the rest of your configuration. The defaults below keep
the earlier behaviour except two: the stored-record cache is on (up to 512 MiB per query
worker; `PIPESHUB_RECORD_CACHE_BYTES=0` turns it off and restores the earlier memory use),
and storage search runs ripgrep on 2 threads per search (`GREP_THREADS`).

Compose forwards **only** the variables it enumerates, so a name that is not listed in
the compose file never reaches the container. All of these are wired; setting them in
`.env` is enough.

### Query-service workers

The query service runs in one process by default. Raising this starts that many separate
query processes.

| Variable | Values | Default |
|----------|--------|---------|
| `QUERY_UVICORN_WORKERS` | integer | `1` |
| `QUERY_MAX_TURNS_PER_WORKER` | integer, `0` for no limit | `40` |

A question over a worker's limit waits, in order, for up to 60 seconds; after that it is answered with HTTP 503 and
`Retry-After: 30`. Raise the worker count before the limit: a worker is one process on one CPU core.

Two per-process budgets the query service can reach are divided by the worker count
(`backend/python/app/utils/worker_scaling.py`), so N workers do not each claim the whole
amount: concurrent LLM calls for chat-attachment enrichment (24, so 6 each at 4 workers)
and the storage connection limit (100, so 25 each).

Everything else still multiplies, so size the host accordingly:

- The PDF rasteriser and docling process pools have a floor of one worker each, so at 4
  query workers you get 4 rasteriser subprocesses rather than the 2 a single process uses.
- Database and broker connection pools are not divided at all — N query workers means N
  Neo4j, Qdrant, Mongo and Redis pools.

Two things to know before raising it:

- Each worker re-imports the connector SDKs at startup (~25 modules), so start-up time and
  resident memory scale with the count. Budget against `APP_MEMORY_LIMIT`.
- Telemetry is reported per process. Each worker's metrics carry a `processId`, so a
  collector that ignores that field will see the workers' counters as one noisy series.

The other services' `*_UVICORN_WORKERS` variables are already forwarded by Compose but are
not documented here.

### API processes

The API (Node.js) runs in one process by default, and one process uses one CPU for its
work. When that CPU stays full, `NODEJS_WORKERS` starts more processes behind the same ports.

| Variable | Values | Default |
|----------|--------|---------|
| `NODEJS_WORKERS` | `1` to `8` | `1` |

Each process takes a few hundred MB, and more while files are uploaded: one request that
uploads files to a chat can be up to 512 MB. Each also opens its own database connections, as
it needs them: up to 64 to MongoDB, or up to 13 to PostgreSQL.
Before raising it:

- It needs Redis. Without one the setting is ignored, with a warning in the log.
- Local folder sync from a desktop app needs `1`: only the process the app is connected to
  knows it. So do browsers that cannot open a WebSocket, for live updates.
- The limit on requests per minute counts in each process, so it allows that many times more.
  So do most limits per person, such as those on MCP calls a minute or on two file uploads to
  a chat at once. The limits on signing in hold for all processes together.
- A process that ends is started again, but one that hangs is not noticed: the others go on
  answering the health check, and what is connected to it hangs too. Folder moves in local
  storage that it had begun keep the organization's next ones waiting. Restart the container then.
- Only the first process puts back connector schedules that went missing, so while that one
  hangs, none are put back.
- `METRICS_PORT` shows the first process only, and `/metrics` on the internal port the one
  that happens to answer.

The Compose files in this folder pass the setting on, except those for hot reload, which start
the API another way. In the Helm chart it is `config.nodejsWorkers`: raise the pod's limits with
it, or run more replicas of the app instead.

### Many agents on the MCP code tools

What bounds many agents calling the `pipeshub_code_*` tools at once:

- `/mcp` admits `MAX_REQUESTS_PER_MINUTE` (2000 under Compose when unset; 1000 when the app runs without it) requests a minute **per account**, shared by every
  agent signed in as that account, and counted in each Node process: N app replicas admit N times that.
  Past it the client gets `429` with `Retry-After`. Agents that run under one account share the budget, so
  give heavy automation its own account or raise the limit.
- Each tool call waits at most 60 s for the query service, with no retry. When the graph cannot answer, the
  tool result is an error; its JSON holds `retry_after_s` only when the answer carried a `Retry-After` (a
  `503` from the query service does). A call that could not reach the query service, or timed out, has only
  `error`.
- Tool calls run in the query service, so `QUERY_UVICORN_WORKERS` (above) sets how many worker processes run
  them on separate cores. It is not a cap on concurrent calls: within a worker, calls overlap while they wait
  on the graph.
- Each query worker remembers, for at most 30 s (`CODE_REPO_CACHE_TTL_S` in the query service's own
  environment, which Compose does not forward; 0 turns it off, larger values read as 30), which code repositories a connector holds and whether a person may read a repository, so
  repeated calls do not list the organisation's repositories again. It is dropped as soon as a permission
  change moves the permission epochs, and is off without a shared epoch store. Every file and symbol a tool
  returns is still access-checked on each call.

### Query-service flags

| Variable | Values | Default |
|----------|--------|---------|
| `PIPESHUB_AGENT_TRANSPORT` | `langchain` \| `direct` (`azure_direct` is a deprecated alias for `direct`) | `langchain` |
| `PIPESHUB_ACCESSIBLE_RECORDS_CACHE` | blank (on) \| a disabled value | on |
| `PIPESHUB_ACCESSIBLE_RECORDS_CACHE_TTL` | seconds | `300` |
| `PIPESHUB_SIGNED_URL_CACHE_SECONDS` | seconds, `0` disables, capped at `3000` | `0` |
| `PIPESHUB_RECORD_CACHE_BACKEND` | `memory` \| `redis` | `memory` |
| `PIPESHUB_RECORD_CACHE_BYTES` | bytes per worker, capped at 512 MiB; `0` turns the cache off (`redis` too) | 512 MiB |
| `GREP_THREADS` | threads per search, capped at half the container's CPUs | 2 |
| `PIPESHUB_AGENT_MAX_TURN_OUTPUT_CHARS` | characters, `0` removes the limit | `1000000` |
| `PIPESHUB_AGENT_MAX_TURNS` | turns, `1` to `200` | `15` |
| `PIPESHUB_AGENT_MAX_TURNS_DEEP_RESEARCH` | turns, `1` to `200` | `30` |

`direct` calls model providers without the LangChain layer. A provider with no direct
transport, or with credentials it cannot use, falls back to LangChain for that turn
rather than failing it; an unrecognised value logs a warning and falls back too.

The stored-record cache keeps recently read records for 60 seconds. `memory` keeps them
decoded in each query worker, so it uses up to `PIPESHUB_RECORD_CACHE_BYTES` per worker.
`redis` keeps the stored JSON in Redis instead, shared by all workers and with nothing held
in the process; it is a little slower because each hit is decoded again. The bundled Redis
also holds the configuration and the event queue and has no memory limit, so before choosing
`redis` give Redis a `maxmemory` with the `volatile-ttl` (or `volatile-lru`) policy, which
evicts only keys that expire, such as these cache entries. Or set `REDIS_CACHE_URL` to a
second Redis: the caches go there and it may use `allkeys-lru`, while the main Redis stays on
`noeviction` (services refuse to start when the main Redis uses an `allkeys-*` policy). Records written with
append-only persistence on also go to its file on disk. Only records the storage service
returns inline (local storage) are cached by either backend; reads through signed URLs (S3,
Azure Blob) are not. If Redis cannot be reached when a worker first needs it, that worker
reads records from storage without a cache until it restarts.

Storage search runs grep through ripgrep when the image has it and the command can be
reproduced exactly; otherwise it runs GNU grep. `GREP_THREADS` sets ripgrep's threads per
search. It is capped at half the CPUs the container may use, so concurrent searches leave
CPU for answering, and defaults to 2 (more threads make one idle search faster but
served fewer chats under load).

`PIPESHUB_SIGNED_URL_CACHE_SECONDS` is clamped to 3000 in code, keeping it under the
3600-second signing lifetime so a URL handed out at the end of its cached life still has
time left to use. A value that is not a number falls back to the default rather than
failing to start.

`PIPESHUB_AGENT_MAX_TURNS` and `PIPESHUB_AGENT_MAX_TURNS_DEEP_RESEARCH` cap the model turns one agent chat
takes before it must answer (deep research uses the second). Raise them for long tasks such
as coding work; each turn is a model call. They are read on every request, a value above 200
is lowered to 200, and a value that is not a whole number of at least 1 is ignored (logged
once) in favour of the default. They apply to the classic chat path only: a run on the agent
harness keeps the turn budget of its policy (`budgets.maxTurns`, 15 in the release), which
these settings do not change.

`PIPESHUB_AGENT_MAX_TURN_OUTPUT_CHARS` is a safety net for a model that never stops
writing, most often one stuck repeating itself inside a tool call on a gateway or local
server that sets no output limit of its own. It counts the characters a single agent turn
streams (answer text, reasoning and tool-call arguments together). Past the limit the
stream is closed. If the model was in the middle of a tool call, the call is not run and
the model is asked for a shorter one, as with any reply a provider cuts off. If it was
writing plain text, the user gets a short answer saying the reply grew too long and to
ask again or ask for a shorter one; the overrun itself is not saved or sent back to the
model. (With a limit set low enough that the text still fits in a prompt, the model is
asked to carry on from where it stopped instead.) The default is about twice the longest
reply any supported provider can produce, so normal answers never reach it; raise it only
if you see the "streamed more than ... characters in one turn" warning in the
query-service log for replies you expected. Blank or a value that is not a number falls
back to the default.

These are read from the container environment, so on an existing install add them to
`.env` yourself — `install.sh --upgrade` reuses your current `.env` and does not append
new keys. Every compose reference carries a default, so an absent key behaves exactly as
the table says.

> **Naming note.** The `PIPESHUB_*` variables in
> [Environment overrides for CI / scripted installs](#environment-overrides-for-ci--scripted-installs)
> are read by `install.sh` *before* `.env` is written and control the installer itself.
> The `PIPESHUB_*` variables above are read by the running service. They share a prefix but not a purpose.

---

## Code sandbox capacity

Code the agent runs (`run_code`, `install_packages`) gets a throwaway container per run. The app counts how many run at once for the **whole app container**: every query worker (`QUERY_UVICORN_WORKERS`) shares one count, kept in lock files under the container's `/tmp`. A run that finds every sandbox busy waits up to `SANDBOX_SLOT_WAIT_S` (120 s) and shows "waiting in queue", then is refused with a message the model can act on. With the sandbox broker, the same wait covers a broker that is full, engine sandboxes included.

The cap is sized from the Docker host when the app starts (the app asks the Docker proxy, which answers a filtered `/info`). It is the smallest of:

| Term | Formula (defaults) |
| --- | --- |
| Memory | `SANDBOX_MEMORY_SHARE` (0.25) × host memory ÷ 512 MB per run |
| CPU | `SANDBOX_CPU_FACTOR` (0.75) × host CPUs ÷ 0.5 CPU per run |
| Processes | 25 % of the kernel's process limit ÷ 256 per run |

It is never below `SANDBOX_MIN_TOTAL` (2). A 16 GB / 4 CPU host gets 6, 64 GB / 16 CPU gets 24, 192 GB / 48 CPU gets 72. The query log shows the result as one `sandbox capacity:` line. If Docker does not answer at startup, the app uses the minimum and retries (after 5 s, 15 s, 30 s, then every minute).

With `SANDBOX_MODE=broker` the sandbox broker starts every sandbox, so it holds the ceiling: it reads these variables the same way and sizes from its own Docker daemon, counting every sandbox it runs there (code runs and coding engine sessions alike). The app then asks the broker for the daemon's size and its ceiling, and never runs more code sandboxes than that ceiling. Both log one `sandbox capacity:` line. Before this, the broker defaulted to 50 and read 0 as no ceiling; it now reads them as the app does (ADR-CAP-02).

Sandboxes are marked first to be killed if the host runs out of memory, ahead of the databases and the app.

| Variable | Default | Meaning |
| --- | --- | --- |
| `SANDBOX_MAX_TOTAL` | sized | Replaces the computed cap (up to 1024; 0 or less means 1024). With the broker, the broker's ceiling on every sandbox of its daemon. |
| `SANDBOX_MAX_PER_ORG` | none | The most sandboxes one org may hold at once. |
| `SANDBOX_MAX_PER_REQUEST` | 2 | The most sandboxes one request (a chat turn and its sub-agents) runs at once; its other calls wait for one of them, as above, without holding a sandbox. Never above the cap; 0 or unset means 2. Applies to chat requests; the agent library's own `ControlPlane` server shares one sandbox manager across its requests and is bounded by the cap only. |
| `SANDBOX_MIN_TOTAL` | 2 | The floor, and the cap until the host has been read. Once it has, a value above what the host supports is lowered to that (with a warning). |
| `SANDBOX_MEMORY_SHARE` | 0.25 | Share of host memory sandboxes may claim (0.05–0.95). |
| `SANDBOX_CPU_FACTOR` | 0.75 | Share of host CPUs sandboxes may claim (0.1–2.0). |
| `SANDBOX_SLOT_WAIT_S` | 120 | How long a run waits for a free sandbox. |
| `SANDBOX_HOST_MEMORY_BYTES`, `SANDBOX_HOST_CPU_MILLIS` | unset | The host's size, when it cannot be read (set both). |
| `SANDBOX_MAX_RUN_TIMEOUT_S` | 300 | The most seconds one run may take (10–3600). The Docker proxy gets the same value: it removes this stack's sandbox containers older than it (at least 300 s) plus 120 s. |
| `DOCKER_PROXY_INSTANCE` | the Compose project | Names this stack on its sandbox containers; the proxy acts only on its own. |
| `DOCKER_PROXY_REAP_UNLABELED` | false | Also remove sandbox containers with no stack name (left by a proxy from before stack names) once past the same age. Leave it off while another stack on the Docker host may still run an older version; the proxy logs how many there are, at most once an hour. |

The Docker proxy has no client authentication of its own. It listens on 127.0.0.1 unless `DOCKER_PROXY_HOST` is set; the Compose files set `0.0.0.0` because the proxy publishes no port and sits only on the internal `sandbox-control` network. If you run it yourself (`python -m app.docker_proxy_main`), keep it off any network a user can reach. Stacks sharing one Docker daemon do not see each other through it: its network list and inspect show only the sandbox network and this stack's containers on it, and it removes only networks it created itself. It also bounds what a client can send, through variables you set on the `docker-socket-proxy` service: `DOCKER_PROXY_MAX_UPLOAD_MB` (default 10240, the largest file upload into a sandbox: a run's inputs or its installed packages), `DOCKER_PROXY_BODY_IDLE_TIMEOUT_S` (120) and `DOCKER_PROXY_BODY_TIMEOUT_S` (1800) for a stalled or slow upload, and `DOCKER_PROXY_MAX_CONNECTIONS_PER_CLIENT` (512).

Without the Docker proxy (the Docker socket mounted straight into the app), nothing removes a sandbox container left behind by a killed worker; find such leftovers with `docker ps -a --filter label=ai.pipeshub.sandbox` (the `ai.pipeshub.sandbox.state-id` label holds `SANDBOX_STATE_ID` when it is set) and remove them yourself.

The memory share comes on top of the app container's own limit ([App container memory](#app-container-memory)): on a small host lower `SANDBOX_MEMORY_SHARE` or set `SANDBOX_MAX_TOTAL`.

**Several stacks on one Docker host.** Each stack sizes itself from the whole host, so together they would run several times the cap. Give each stack its own `SANDBOX_MAX_TOTAL` that together fit the host, and its own `SANDBOX_EGRESS_NETWORK`: every stack defaults to the same `pipeshub_sandbox_egress` network, and one stack re-creating it can break another stack's networked runs. Stacks whose services run directly on the host as one user (not in containers, e.g. several source checkouts) also share one `/tmp`; give each its own `SANDBOX_STATE_ID` (the same value for its query and indexing processes), or they share one count.

**Network egress.** With `SANDBOX_ALLOW_NETWORK=true`, a sandbox on the egress network reaches public addresses only. Before its code starts, the container rejects link-local and cloud metadata addresses, Azure's `168.63.129.16`, the sandbox bridge, its gateway, and private, CGNAT and reserved ranges. `SANDBOX_EGRESS_ALLOW_CIDRS` (comma-separated IPv4) opens private ranges, for example an internal package mirror, but never the addresses before them in that list. DNS stays open on port 53 only (UDP and TCP) to the container's gateway, to the resolvers the Docker daemon forwards to from inside the container (its `dns` setting), and to the Azure, AWS and GCP resolvers (`168.63.129.16`, `169.254.169.253`, `169.254.169.254`). Every other port on those addresses stays closed. If name resolution still fails in networked runs, add your resolver to `SANDBOX_EGRESS_DNS_SERVERS` (comma-separated IPv4 addresses).

**Where the shared state lives.** The query and indexing workers share their sandbox counts, live limit, indexing back-off and load records through files in a private directory, `$TMPDIR/pipeshub-sandbox[-<id>]-<uid>` (`/tmp` unless `TMPDIR` is set). When `TMPDIR` can be changed by another user, because it is writable by everyone without the sticky bit (a Kubernetes `emptyDir` mounted at `/tmp`, or a 0777 bind mount) or is owned by another user, the directory goes to `~/.cache/` under `$HOME` instead, or under the account's home when `$HOME` is open to others too, and the log shows one WARNING naming both paths. Every process of the same user with the same environment picks the same place. `SANDBOX_STATE_DIR` (an absolute path, owned by the app's user or root and not open to every user) chooses the place outright. Only when no safe place exists does each worker count on its own, which the log reports with one ERROR. In the Compose files `/tmp` is the image's own (mode 1777) and the app runs as uid 1000 with `HOME=/root`, so the state is in `/tmp/pipeshub-sandbox-1000`. The Helm chart does not mount `/tmp` either, so the state is in `/tmp/pipeshub-sandbox-1000` there as well; its `HOME` (`/home/user`) is an `emptyDir` open to every user, so if you mount an `emptyDir` at `/tmp` through `extraVolumeMounts`, the state moves to the image's account home (`/root/.cache/pipeshub-sandbox-1000`), unless you set `SANDBOX_STATE_DIR`.

**Disk.** Each sandbox may write 10 GB (`SANDBOX_DISK_QUOTA`, a Docker size such as `10g`; `off` turns it off). The Docker daemon enforces this itself only on overlay2 over xfs with the `pquota` mount option, or on btrfs/zfs. Other setups, including the containerd image store (storage driver `overlayfs`), accept the setting and ignore it. On those the app checks each run's writable layer every second (`SizeRw`) and stops the run once it is past the quota; the model is told why. A fast writer can go a little past the quota between two checks, so for a hard limit use overlay2 over xfs with `pquota`. The app decides this at the first run, from the storage driver the daemon reports, and logs a warning once when it falls back to checking. `SANDBOX_DISK_WATCHDOG` (`auto`) can be set to `on` (always check) or `off` (never check). Each check has 10 s (`SANDBOX_DISK_WATCH_CHECK_TIMEOUT_S`); a check slower than that, or 3 failed checks in a row (`SANDBOX_DISK_WATCH_MAX_FAILURES`), stops the run, because a run with millions of files makes the check itself slow. Sandbox containers use Docker's `local` log driver, rotated at `10m` × 3 files (`SANDBOX_LOG_MAX_SIZE`, `SANDBOX_LOG_MAX_FILES`), so a run's output cannot fill the daemon's disk through its logs.

What a run hands back to the app is bounded as well. Of stdout and stderr the app keeps the first 192 KiB and the last 64 KiB each (`SANDBOX_STDIO_HEAD_BYTES`, `SANDBOX_STDIO_TAIL_BYTES`) and replaces the middle with a `[... N bytes truncated ...]` line. From the run's output and working directories it collects at most 25 MiB per file (`SANDBOX_OUTPUT_MAX_FILE_BYTES`, the artifact size limit), 100 MiB in total (`SANDBOX_OUTPUT_MAX_TOTAL_BYTES`) and 2000 files (`SANDBOX_OUTPUT_MAX_FILES`). Larger files are left out and the model is told which. Across all the runs of one sandbox the app keeps at most 200 MiB (`SANDBOX_OUTPUT_MAX_SANDBOX_BYTES`) and 5000 files (`SANDBOX_OUTPUT_MAX_SANDBOX_FILES`) of output; past that, new files are not kept and the model is told. A file's full size counts, so a sparse file cannot expand past the limits. A package install may hand back up to 2 GiB (`SANDBOX_DEPS_MAX_TOTAL_BYTES`). Values are in bytes.

### Live limit

Below that cap, the app also holds new runs back while the Docker host is short of memory or CPU. Every 15 s (`SANDBOX_LIVE_INTERVAL_S`) one query worker reads the host's memory and CPU through the app container's `/proc`, once the Docker daemon has been shown to run on the same machine, and moves a **live limit** between `SANDBOX_MIN_TOTAL` and the cap. Every query worker shares it. In local mode it reads the app container's own cgroup instead. Running code is never stopped; a run held back waits as above.

- **Soft line.** The limit shrinks toward the runs that fit in free memory above a soft line (`SANDBOX_HOST_MEM_SOFT_MB`; default 15 % of memory, 2–24 GB), each counted at its full 512 MB. Right after it grew, it shrinks toward the soft line only once two samples in a row are below it.
- **Hard floor.** When free memory falls below a floor (`SANDBOX_HOST_MEM_FLOOR_MB`; default 5 %, 1–8 GB) plus one run, or on memory pressure, it halves. Each run also checks free memory itself before it starts: one that would leave less than the floor gives its slot back and waits. That check is the only thing that holds back the minimum's runs.
- **CPU.** It drops by one per sample after two samples above 90 % CPU (`SANDBOX_HOST_CPU_BRAKE`) or CPU pressure above 0.75 (`SANDBOX_HOST_CPU_PSI_BRAKE`). Indexing brakes on CPU earlier (85 % / 0.60), so it yields CPU first.
- **Growth.** It grows back, by doubling steps up to what memory holds, only while runs wait for it.
- **Indexing slows down first for memory.** When a run has waited 3 s for memory, query asks indexing to slow down: indexing takes a quarter off its in-flight records and one heavy parse per sample, down to its floor, and once runs stop waiting (`SANDBOX_YIELD_TTL_S`, 20 s) waits 60 s before it grows back one step per sample. Heavy parse waits twice as long each time runs start waiting again within 4 minutes of it growing back, up to 16 minutes. Records already in flight are never cancelled. With several indexing workers, their heavy parses together are held to what one worker would keep until that wait is over. A CPU-only hold does not slow indexing. `SANDBOX_YIELD_INDEXING=off` turns this off.

**Minimum host size.** In a simulation of the live limit and indexing together (not a measurement), a 4 GB host running a sync never had the hard floor plus one run free, so code runs waited until indexing was idle and timed out while it ran. A 16 GB host served chat with a p95 wait of a few seconds during a sync. For code runs while indexing is busy, plan on 8–16 GB or more. A `SANDBOX_HOST_MEM_FLOOR_MB` that leaves no room for one run below the host's memory is logged once as an error.

The query log shows each change as `sandbox live limit` and `asking indexing to slow down` / `indexing back-off released`; the indexing log shows `limits changed: … yield=on`. `SANDBOX_LIVE_LIMIT=off` turns the live limit off and keeps the fixed cap. A daemon on another machine (`DOCKER_HOST` remote) gets no live limit. Neither does `SANDBOX_MODE=broker` while the app has no Docker proxy credential (`DOCKER_PROXY_TOKEN` empty, as the installer leaves it): the log then says `off (the sandbox broker holds the Docker access)` and the fixed cap applies. The docker proxy proves the daemon shares the app's machine through `/_pipeshub/host`; with an older proxy image that lacks it, or no proxy, the app falls back to comparing the daemon's memory total and kernel version with its own, which two identical machines would also pass, so set `SANDBOX_LIVE_LIMIT=off` (or upgrade the proxy) when the daemon may be on another machine.

**Over-commit** is off by default. `SANDBOX_MEMORY_OVERCOMMIT=N` (up to 4) counts each run at 1/N of its 512 MB for the cap and the live limit, which raises a memory-bound cap. It applies only while the live limit reads the Docker host. Each run's own check before it starts still counts its full 512 MB, so a burst of runs that use all of it cannot take free memory below the hard floor.

| Variable | Default | Meaning |
| --- | --- | --- |
| `SANDBOX_LIVE_LIMIT` | auto | `off` keeps the fixed cap. |
| `SANDBOX_LIVE_INTERVAL_S` | 15 | Seconds between samples (5–60). |
| `SANDBOX_HOST_MEM_FLOOR_MB` | 5 % (1–8 GB) | Free memory a new run must leave. |
| `SANDBOX_HOST_MEM_SOFT_MB` | 15 % (2–24 GB) | Free memory the limit keeps above. |
| `SANDBOX_HOST_CPU_BRAKE` | 0.90 | Host CPU use that brakes. |
| `SANDBOX_HOST_CPU_PSI_BRAKE` | 0.75 | Host CPU pressure (PSI some avg10) that brakes. |
| `SANDBOX_MEMORY_OVERCOMMIT` | 1.0 (off) | Count each run at 1/N of its memory for the cap (1.0–4.0); the per-run check uses its full memory. |
| `SANDBOX_YIELD_INDEXING` | on | Runs waiting for memory slow indexing down. |
| `SANDBOX_YIELD_TTL_S` | 20 | How long one request lasts once runs stop waiting (10–120). |

### Load alerts

When code runs in chat keep waiting for a sandbox, or are refused, the admins get a notification in the app, and an email if mail (SMTP) is set up. One query worker checks the last 30 minutes (`SANDBOX_ALERT_WINDOW_S`) every minute:

- **Warning** ("Code runs are waiting for capacity"): runs were held back during at least 60 % of the window, and at least 30 runs waited.
- **Critical** ("Code runs are being refused"): at least 10 runs were refused after waiting `SANDBOX_SLOT_WAIT_S`, and they are at least 5 % of all runs.

Not counted: waits for one organisation's own share of sandboxes (a bigger machine would not help), runs cancelled while waiting, and memory waits before indexing has slowed down for them (slowing indexing may still free the memory). CPU and full-slot waits count at once. The alert says why runs were held back (memory, CPU, or all slots in use) and what to do about it. An overload is not alerted again while it lasts. Once neither level has held for a full window, admins get an in-app "Code runs are no longer held back" notice, without email; a new overload after that notice is alerted in the app again, every time. The email for each level is sent at most once a day, and a critical email also counts for the warning. The query log shows `sandbox load alert fired level=…`. E2B installs never alert.

The cooldown is kept in the configuration store, so restarts do not resend. `SANDBOX_ALERT_SCOPE` names the machine whose sandboxes are counted; leave it unset in Compose. Stacks whose services run directly on one host as one user need their own `SANDBOX_STATE_ID` (above), or they share one evaluator.

Delivery limits: the in-app notification is sent every time an alert fires; the email is sent at most once a day per level (the cooldown above). The Node service that delivers alerts also caps them per hour, as a guard against floods: at most 30 alerts of one type and 4 alert emails of one level per host, and 120 alerts of a type and 12 emails of a level across all hosts. Later alerts are dropped, and later emails are skipped while the in-app notification is still sent. Only delivered alerts count; an alert that fails to store, or has no recipients, does not. These limits are kept in memory per Node process, so a restart clears them and each replica applies its own. With `ENVELOPE_SIGN=true` the query service sends each active organisation its own copy of an alert, signed under that organisation, and Node delivers it to that organisation's admins only, once. With signing off the one copy is unsigned and Node delivers it to the admins of every organisation; if `ENVELOPE_CTX_REQUIRED=true` is set without `ENVELOPE_SIGN=true`, unsigned alerts are dropped and Node and the query service each log one error at startup.

| Variable | Default | Meaning |
| --- | --- | --- |
| `SANDBOX_ALERTS` | true | `false` turns the alerts off (runs are still recorded). |
| `SANDBOX_ALERT_WINDOW_S` | 1800 | Window both levels look at (120–3600). |
| `SANDBOX_ALERT_EVAL_S` | 60 | Seconds between checks (10–600). |
| `SANDBOX_ALERT_WARN_BUSY_PCT` | 60 | Share of the window with runs held back, for a warning (1–100). |
| `SANDBOX_ALERT_WARN_MIN_WAITED` | 30 | Runs that waited, for a warning. |
| `SANDBOX_ALERT_CRIT_MIN_REFUSED` | 10 | Runs refused, for a critical alert. |
| `SANDBOX_ALERT_CRIT_REFUSED_PCT` | 5 | Refused runs as a share of all runs, for a critical alert (0–100). |
| `SANDBOX_ALERT_COOLDOWN_S` | 86400 | Each level is sent at most once in this time, unless the back-to-normal notice was sent since (60–604800). |
| `SANDBOX_ALERT_SCOPE` | install | Names the cooldown; one per machine whose sandboxes are counted. |

---

## Container outbound connectivity

PipesHub starts and indexes documents **without** outbound internet when models are
already cached locally. The default **slim** image downloads the embedding model
on first use, so leave `HF_HUB_OFFLINE` unset there. Set `HF_HUB_OFFLINE=1` only
on air-gapped hosts that already have the models (or use the full `latest` image).

In a **Private AI mode** (`PIPESHUB_AI_MODE` set to `cpu`, `gpu_small` or `gpu_large`) the container turns
the model hub clients offline itself and never downloads a model at run time. This is a setting of the whole
install: it follows `PIPESHUB_AI_MODE` (what `install.sh --ai-mode` saves), not the mode an admin picks for an
organization in the settings, because every organization shares the same model processes. An install without
`PIPESHUB_AI_MODE` keeps downloading models on first use.

`install.sh` fetches the models before it starts the stack (any Private mode, `--model-url` included). A re-run
whose volume already holds them downloads nothing; if the fetch fails, the install stops before anything starts
and prints the command below. To fetch the embedder, the reranker and Docling's layout and table models into the
model volume by hand, where huggingface.co is reachable:

```bash
docker compose -p <project> run --rm --no-deps --entrypoint /usr/local/bin/docker-entrypoint.sh \
  -e HF_HUB_OFFLINE= -e TRANSFORMERS_OFFLINE= pipeshub-ai sh -c 'cd /app/python && python -m app.ai_mode.prefetch'
```

Both also fetch or check the embedding model the install will use when it is not the pinned one: the saved embedding model when the bundled server runs it. With none saved the app uses `BAAI/bge-m3` in a Private mode, which is already in the pinned set, so nothing extra is fetched. Settings that cannot be read count as none saved on a new install, before its stack has first started (the installer passes `-e PIPESHUB_PREFETCH_NEW_INSTALL=true`), and where no stack exists (a CI job or an image build, which pass nothing). On an existing install (`-e PIPESHUB_PREFETCH_NEW_INSTALL=false`) whose settings store is not running, both fetch or check the rest and exit 2: the saved embedding model was not checked, and the installer says so and goes on. `python -m app.ai_mode.prefetch --check` lists what is missing. When Docling reads its PDF models from a directory (the one in the image, or `DOCLING_ARTIFACTS_PATH`), the check also loads them once, offline, and fails naming that directory and the fix if they do not load within 10 minutes. A damaged image directory passes, with a note, when the model cache holds a copy of Docling's models that loads: the parser then uses that copy. A load that runs out of memory or does not finish fails whatever the cache holds (the parser does not switch to the cache for those), and so does a `DOCLING_ARTIFACTS_PATH` that does not load; for these the check exits 3 and the installer stops without fetching, since a fetch cannot change them. On an air-gapped host, run the fetch on a
connected machine with `HF_HOME` set to an empty folder and copy that folder into the `<project>_pipeshub_hf_cache` volume; the installer's check then finds the models and
downloads nothing. A missing model fails its component with an `ai_mode.model_missing` log line that names the
command.

**Cloud LLMs** (Gemini, OpenAI,
Anthropic, …) and **external connectors** (Google, Slack, Microsoft, …) require
the **`pipeshub-ai` container** to reach the public internet — not just your
browser or host shell.

### Docling PDF models

The image carries the two models Docling's PDF pipeline loads (layout and table structure, both table modes) in
`/opt/pipeshub/docling-models`, so the first PDF parse makes no Hugging Face request and works with no route out.
Settings, none needed by default:

- `PIPESHUB_DOCLING_MODELS_DIR`: another directory with the same layout, or `off` to read the Hugging Face cache
  as before. A named directory is checked against the pinned hashes once per process.
- `DOCLING_ARTIFACTS_PATH` (Docling's own setting) takes precedence over both.
- `python -m app.modules.parsers.pdf.docling_models verify [DIR]` checks a directory against the pinned hashes and
  downloads nothing (with no `DIR` it checks the configured or default one). To fill the Hugging Face cache for an
  install that does not use the image's copy, run `python -m app.modules.parsers.pdf.docling_models` with no
  subcommand, with `PIPESHUB_DOCLING_MODELS_DIR=off` set.
- The log line `docling.models.source`, written when a process parses its first PDF (a process that parses none writes nothing), says where it reads the models: `image`, `operator` or `hub`
  (with a `reason`). If Docling rejects the directory, the process logs an error and fetches the models from the
  Hub instead of falling back to another parser.

### Symptoms

- **Add model** for a cloud provider hangs or fails with a connectivity / timeout error
- Connectors fail OAuth or sync with network errors
- Host can reach the internet, but `docker compose exec pipeshub-ai curl …` times out

### Diagnose

```bash
# From the installation directory (Compose reads COMPOSE_PROJECT_NAME from .env).
# Should return quickly (404 is fine; 000 means no route).
docker compose exec -T pipeshub-ai \
  curl -s -o /dev/null -m 6 -w "%{http_code}\n" https://1.1.1.1/
```

The installer prints a **warning** (not a failure) when this check fails, so
air-gapped deployments still complete.

### Common fixes

| Cause | Fix |
|-------|-----|
| Docker `"iptables": false` in `/etc/docker/daemon.json` | Remove the setting or set `"iptables": true`, then `sudo systemctl restart docker` and `docker compose up -d` |
| UFW blocking forwarded traffic (Linux) | Set `DEFAULT_FORWARD_POLICY="ACCEPT"` in `/etc/default/ufw`, then `sudo ufw reload` |
| Corporate VPN / firewall | Allow egress from the Docker bridge subnet (e.g. `172.18.0.0/16`) |
| Intentionally air-gapped | Use local models only (Ollama, LM Studio, built-in embeddings) — no fix required |

After changing Docker daemon settings, **restart Docker and bring the stack back up**:

```bash
sudo systemctl restart docker
cd deployment/docker-compose && ./install.sh --stop && ./install.sh
```

---

## Trusting an internal CA

Connectors check the TLS certificate of every server they call. When a server (for example a self-hosted wiki) uses a certificate signed by your own CA, the sync fails with `CERTIFICATE_VERIFY_FAILED`. Run these commands from `deployment/docker-compose`. Pass the CA to the installer:

```bash
cd deployment/docker-compose
./install.sh --ca-cert ./internal-root-ca.pem
# Root and intermediate CAs: repeat the flag
./install.sh --ca-cert ./internal-root-ca.pem --ca-cert ./internal-intermediate-ca.pem
```

PEM and DER files are accepted (DER needs `openssl` on the host). The installer copies the certificates to `certs/custom-ca.pem`, builds `certs/ca-bundle.pem` (the image's public CAs plus yours), and writes `docker-compose.ca.yml`, which points `SSL_CERT_FILE`, `REQUESTS_CA_BUNDLE` and `NODE_EXTRA_CA_CERTS` at them. Later runs, including `--upgrade`, keep using it and rebuild the bundle from the new image. Running `--ca-cert` again replaces the CAs; `./install.sh --remove-ca-certs` removes them.

If you run `docker compose` yourself, include the file (from the same directory): `docker compose -f docker-compose.yml -f docker-compose.ca.yml ...`. Check that the app container sees it:

```bash
docker compose -p pipeshub-ai exec pipeshub-ai printenv SSL_CERT_FILE
```

---

## Developer / local build

For building from source instead of pulling prebuilt images, clone the repository and run the installer from the repo root:

```bash
git clone https://github.com/pipeshub-ai/pipeshub-ai.git
cd pipeshub-ai
./install.sh --build
```

The installer runs `docker-compose.yml`, the file that prebuilt images use. A Compose file passes only the `.env` settings
it lists to the app; any other needs an override file.

For development on Neo4j there is also a Compose file of its own. It passes the same tuning settings (memory, indexing,
embedding and search) but not those of features it does not run, such as the sandbox broker, TLS for Redis and ArangoDB:

```bash
cd pipeshub-ai/deployment/docker-compose

# Build and start (Neo4j variant)
docker compose -f docker-compose.build.neo4j.yml -p pipeshub-ai up --build -d

# Stop
docker compose -f docker-compose.build.neo4j.yml -p pipeshub-ai down
```

The main `Dockerfile` pulls pre-built base layers from `pipeshubai/pipeshub-ai-base:python-deps` and `pipeshubai/pipeshub-ai-base:runtime` (see [`Dockerfile.base`](Dockerfile.base) for build/push instructions).  
Override the base images with `PYTHON_DEPS_IMAGE` / `RUNTIME_BASE_IMAGE` environment variables to use locally built tags.

---

## Soak-testing adaptive concurrency

The indexing/parsing pipeline sizes its own concurrency from the
`pipeshub-ai` container's CPU quota — one heavy-parse slot per CPU, ten
light-parse slots per CPU (capped at `GOVERNOR_LIGHT_PARSE_MAX`, default
256), and, for each tier's in-flight record budget, twice *that tier's own*
parse ceiling (capped at `GOVERNOR_INDEX_MAX`, default 512 per tier) — all
capped by `MAX_CONCURRENT_PARSING` / `MAX_CONCURRENT_INDEXING` when those
are set (see [`env.template`](env.template)). Leave them unset so new
images size from CPU. Hub slim still `int()`s empty strings; compose
unsets blanks at start so slim uses its built-in defaults instead of
crashing. Set an integer only if you want a hard cap;
`MAX_CONCURRENT_INDEXING` caps the two index tiers *together* as a hard
aggregate, scaled across them proportionally. Set it to 1 and there is no
room to split at all, so the light tier collapses and every record shares one
pool — light records then queue behind heavy ones, and the governor logs a
warning saying so at startup. 2 is the smallest value that keeps the split.

Heavy and light records get **separate** in-flight budgets
(`index_heavy` / `index_light`). An index permit is held for a record's
whole lifetime — including the time it spends queued for a parse slot — so
a single shared budget let a bulk PDF upload hold every permit while
Jira/Confluence records that finish in seconds never got admitted at all.
The tier is read from the record event's own `extension`/`mimeType`;
anything unrecognised classifies as heavy.

Those budgets are node-local and apply from this release. The *cluster-wide*
lease pool stays shared for one more release: `INDEXING_SPLIT_LEASE_POOLS`
defaults to off, so light records take the same `indexing` lease a
previous-build replica takes, at the same total budget. Without that, a
rolling upgrade runs both builds at once — the old one admitting every record
into `indexing` at the full budget while the new one also fills
`indexing:light` — and the fleet can exceed `MAX_CONCURRENT_INDEXING` by
`index_light` until the rollout finishes. Nothing is lost meanwhile: the
head-of-line blocking above is prevented by the node-local per-tier gates,
which are unaffected. Set `INDEXING_SPLIT_LEASE_POOLS=true` once every replica
runs this build or later.

Every pool now adapts at runtime, index included: each index tier is held
against live free memory (`GOVERNOR_INDEX_*_WORKING_SET_GB`) the same way
heavy parsing is, so one image sizes itself correctly on a 4-core/8 GiB
host and on a 48-core/96 GiB one. These two runs are a manual regression
check before a release; they are not part of CI.

Both commands below assume the compose project is up (`docker compose -p
pipeshub-ai up -d`) and run against the always-on `pipeshub-ai` container —
`8091`/`8092` (indexing/parsing health) and the app's own logs are not
published to the host, so reach them with `docker compose exec`/`logs`
rather than a host-side `curl`.

```bash
# Resource-governor snapshot for each service (ceilings, current limits,
# per-pool demand). Re-run this throughout a soak to watch limits move.
docker compose -p pipeshub-ai exec pipeshub-ai curl -s http://localhost:8091/health | jq .resource_governor
docker compose -p pipeshub-ai exec pipeshub-ai curl -s http://localhost:8092/health | jq .resource_governor

# Every limit change the governor makes, with the pressure/CPU reading that
# triggered it (one INFO line per change, not per sample).
docker compose -p pipeshub-ai logs -f pipeshub-ai | grep --line-buffered "ResourceGovernor limits changed"

# Container RSS vs. its cgroup ceiling, live.
docker stats pipeshub-ai
```

### 1. Mixed-size upload under a tight memory ceiling

Reproduces plan section 10.1: a constrained container must shrink under
memory pressure, keep small files completing while large ones are still
parsing, and finish every record without an OOM kill — with or without an
operator-pinned `MAX_CONCURRENT_INDEXING`.

1. In `.env`, set `APP_MEMORY_LIMIT=8G`. Leave `MAX_CONCURRENT_PARSING` /
   `MAX_CONCURRENT_INDEXING` / `MAX_PENDING_INDEXING_TASKS` unset.
2. `docker compose -p pipeshub-ai up -d --force-recreate pipeshub-ai`
3. Upload roughly 200 files through a knowledge base: ~150 small
   Markdown/CSV files and ~50 large PDFs, including a few scanned
   (image-only, OCR-requiring) ones.
4. While the batch runs, watch `docker stats pipeshub-ai` and the two
   commands above.
5. **Expect:** RSS plateaus below ~85% of `APP_MEMORY_LIMIT` (the governor's
   hard-pressure threshold) and the container is never OOM-killed
   (`docker compose -p pipeshub-ai ps` shows no restart); the limits-changed
   log shows at least one shrink while the PDFs are parsing, and a later
   recovery once the batch drains; several Markdown/CSV records reach a
   terminal `indexingStatus` while PDFs are still `IN_PROGRESS`; every
   record eventually reaches a terminal status (`COMPLETED`, `EMPTY`, or
   `FAILED` — none stuck `IN_PROGRESS`/`QUEUED`).
6. Repeat with `MAX_CONCURRENT_INDEXING=200` pinned and re-run step 2-5.
   **Expect:** the same outcome — the governor's derived ceilings (visible as
   `ceilings.index_heavy` / `ceilings.index_light` in the `/health` snapshot,
   summed as `ceilings.index`) still cap effective concurrency well under 200,
   so a deliberately reckless operator setting does not change the result.
7. While the PDFs are still parsing, upload a handful of small Markdown/CSV
   files. **Expect:** they reach a terminal status without waiting for the
   PDF batch to drain — `limits.index_light` and `in_use.index_light` move
   independently of `index_heavy`. This is the head-of-line blocking the
   per-tier split exists to prevent; before it, a queue of heavy records held
   every in-flight permit and light records were never admitted.

### 2. Small-record connector sync (Confluence/Jira shape)

Reproduces plan section 10.2 and is the operational proof for the
regression tests in `tests/integration/test_small_record_scaling.py`: many
millisecond-scale records must ramp `LIGHT_PARSE` concurrency up on an
idle-CPU host, rather than aliasing to "no demand" or capping on
`cpu_quota`.

1. On a host with idle/low background CPU load, run a Confluence or Jira
   sync of at least 5,000 records (a full-space/project backfill, or a
   connector's reindex action).
2. Poll `.resource_governor.limits` and `.resource_governor.demand` from the
   indexing `/health` snapshot (command above) every few seconds for the
   duration of the sync.
3. **Expect:** `limits.light_parse` ramps up from its floor (half the
   ceiling) over the first several samples rather than sitting there for the
   whole sync; `limits.index_light` ramps toward `ceilings.index_light`
   rather than being held down by heavy records, and `in_use.index_heavy`
   stays near zero because this sync has no heavy records at all;
   `resource_governor.cpu_utilisation` in the same snapshot reads as a real
   interval mean (comparable to what `top`/`docker stats` shows for the
   container), not ~0%, even though each record is milliseconds of work.
