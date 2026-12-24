# PipesHub on Podman

**Status: not yet tested on a live platform.** The overlay merges with `docker compose config`; no container has been
started on Podman.

Scope: rootful Podman 5 or later, driven by Docker Compose 2.24.4 or later against Podman's API socket.
`podman-compose` and rootless Podman are not supported. Docker installs are unaffected.

## Set up

```bash
sudo systemctl enable --now podman.socket
export DOCKER_HOST=unix:///run/podman/podman.sock   # as root
cd deployment/docker-compose
[ -f .env ] || cp env.template .env                 # keeps an existing .env and its SECRET_KEY
# env.template turns the code sandbox on. Turn it off (see "Limits"):
sed -i 's/^COMPOSE_PROFILES=.*/COMPOSE_PROFILES=graph-neo4j/; s/^SANDBOX_MODE=.*/SANDBOX_MODE=/' .env
mkdir -p updates/inbox updates/outbox
```

Now edit `.env`: set `SECRET_KEY` and every password before the first start, and keep a copy of `SECRET_KEY` somewhere
safe. Stored credentials cannot be read without it. Then start PipesHub:

```bash
docker compose -f docker-compose.yml -f docker-compose.podman.yml -p pipeshub-ai up -d
```

## First sign-in

**The first person who signs up becomes the administrator.** `env.template` publishes the app on `127.0.0.1` only
(`APP_BIND_ADDRESS`). Open `http://localhost:3000` on the host, or through an SSH tunnel, and create the admin account
before you change the bind address or put a proxy in front.

`install.sh` does not detect Podman yet, so run Compose yourself and pass both `-f` files on every command.

Only if you try code execution on a test machine, in `.env`:

| Variable | Value |
| --- | --- |
| `DOCKER_SOCKET` | the API socket, default `/run/podman/podman.sock` |
| `DOCKER_GID` | `stat -c %g /run/podman/podman.sock` |
| `LOG_DRIVER` | `k8s-file` (default) or `journald` |

## Limits

- **Code execution: leave it off** (no `sandbox` or `sandbox-broker` profile in `COMPOSE_PROFILES`). The sandboxes'
  network isolation relies on a Docker bridge option that Podman ignores, so a sandbox may reach services on the host.
  The overlay's socket and log settings let you try it on a test machine only. With SELinux enforcing, the proxy is
  also refused the socket; the overlay does not turn labelling off.
- The sandbox log setting needs an app image that reads `DOCKER_PROXY_LOG_DRIVER`; older images ignore it.
- Qdrant runs without its `io_uring` seccomp profile and reads with mmap.
- gVisor is not offered.
