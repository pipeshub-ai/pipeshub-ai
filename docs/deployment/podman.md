# PipesHub on Podman

**Status: not yet tested on a live platform.** The overlay merges with `docker compose config`; no container has been
started on Podman.

Scope: rootful Podman 5 or later, driven by Docker Compose 2.29.1 or later against Podman's API socket.
`podman-compose` and rootless Podman are not supported. Docker installs are unaffected.

## Set up

```bash
sudo systemctl enable --now podman.socket
export DOCKER_HOST=unix:///run/podman/podman.sock   # as root
cd deployment/docker-compose
[ -f .env ] || install -m 600 env.template .env     # keeps an existing .env and its SECRET_KEY
chmod 600 .env                                      # it holds every secret
# Turn the code sandbox off (see "Limits") and keep every other profile, such as broker-kafka:
sed -i -E ':a
s/^(COMPOSE_PROFILES=(.*,)?)sandbox(-broker)?(,|$)/\1/
ta
s/^(COMPOSE_PROFILES=.*),$/\1/
s/^SANDBOX_MODE=.*/SANDBOX_MODE=/' .env
mkdir -p updates/inbox updates/outbox
# Podman has no `local` log driver, which the Compose files default to:
grep -q "^LOG_DRIVER=[\"']\{0,1\}[a-z]" .env || printf '\nLOG_DRIVER=k8s-file\n' >> .env
```

Now edit `.env`:

- Set `SECRET_KEY` and every password before the first start, and keep a copy of `SECRET_KEY` somewhere safe. Stored
  credentials cannot be read without it.
- For the first start, set `APP_BIND_ADDRESS=127.0.0.1`, also if this `.env` already ran PipesHub on Docker. Podman does
  not share Docker's volumes, so this is a new install with no administrator yet.

Then start PipesHub. The first line stops you if the sandbox is still on:

```bash
services=$(docker compose -f docker-compose.yml -f docker-compose.podman.yml -p pipeshub-ai config --services) &&
  if grep -E 'sandbox|socket-proxy|egress-proxy' <<<"$services"; then
    echo "Not started: remove the sandbox profiles from COMPOSE_PROFILES in .env" >&2
  else
    docker compose -f docker-compose.yml -f docker-compose.podman.yml -p pipeshub-ai up -d
  fi
```

## With other Compose files

`docker-compose.podman.yml` goes **directly after** `docker-compose.yml`; the other files follow it, in the order their
own headers give. For example, for PostgreSQL alone:

```bash
docker compose -f docker-compose.yml -f docker-compose.podman.yml -f docker-compose.postgres-only.yml -p pipeshub-ai up -d
```

The PostgreSQL files remove services that the Podman file changes. With the Podman file last, Compose stops with
`has neither an image nor a build context specified`: move it up.

With SELinux enforcing, the monitoring files and the local model server (the `local-llm` profile) mount directories of
this repository without labelling them. Label those once before you start them:

```bash
sudo chcon -R -t container_file_t ../monitoring local-ai
```

If `LOCAL_LLM_MODELS_DIR` or `LOCAL_LLM_API_KEY_FILE` names another path, label that one instead. `local-ai` must
exist; leave it out of the command if you do not run the local model server.

## Logs

`LOG_DRIVER` in `.env` (`k8s-file` or `journald`) is the log driver of the app, the bundled databases and queues, the
sandbox services and the HTTPS proxy. `postgres`, `pgbouncer`, `pipeshub-migrate`, `pg-backup`, `pg-restore-copy`,
`pipeshub-placement`, `pipeshub-fold`, `pipeshub-upkeep`, `postgres-exporter`, `pgbouncer-exporter`, `prometheus` and `grafana` set none and
keep Podman's own driver and limits. With `k8s-file` each log is capped
at `LOG_MAX_SIZE` (20 MB). Podman, up to at least 6.2, ignores `LOG_MAX_FILE`, and
[conmon](https://github.com/containers/conmon) older than 2.2 empties the file when it reaches the cap, so no older lines
are kept. Set `LOG_DRIVER=journald` to keep history under the journal's retention.

## First sign-in

**The first person who signs up becomes the administrator.** Releases after 1.3.0 also ask that person for a one-time
setup token: `PIPESHUB_SETUP_TOKEN` from `.env`, or, when that is empty, the one in the app's log (search for `Setup token`). The overlay publishes the app on `127.0.0.1` only, unless
`APP_BIND_ADDRESS` in `.env` names another address. Open `http://localhost:3000` on the host, or through an SSH tunnel, and create the admin account
before you change the bind address or put a proxy in front.

`install.sh` does not detect Podman yet, so run Compose yourself and pass both `-f` files on every command.

Only if you try code execution on a test machine, in `.env`:

| Variable | Value |
| --- | --- |
| `DOCKER_SOCKET` | the API socket, default `/run/podman/podman.sock` |
| `DOCKER_GID` | `stat -c %g /run/podman/podman.sock` |

## Limits

- **Code execution: leave it off** (no `sandbox` or `sandbox-broker` profile in `COMPOSE_PROFILES`). The sandboxes'
  network isolation relies on a Docker bridge option that Podman ignores, so a sandbox may reach services on the host.
  The overlay's socket and log settings let you try it on a test machine only. With SELinux enforcing, the proxy is
  also refused the socket; the overlay does not turn labelling off.
- The sandbox log setting needs an app image that reads `DOCKER_PROXY_LOG_DRIVER`; older images ignore it.
- Qdrant runs without its `io_uring` seccomp profile and reads with mmap.
- gVisor is not offered.
