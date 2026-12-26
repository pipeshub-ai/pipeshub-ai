# Model server on its own machine

A Private AI mode can run its chat model on a machine of its own, so the model gets every core and all the memory of
that machine. PipesHub (the app, its stores, the embedder, the reranker and OCR) runs on another host of the same
private network. A single-box install uses the `local-ai` profile of `deployment/docker-compose` instead
(`install.sh --ai-mode cpu`).

## Topology

```text
  PipesHub host                                   Model machine
  ┌──────────────────────────────┐               ┌──────────────────────────────────┐
  │ install.sh --ai-mode cpu     │  HTTP + key   │ install-model-server.sh --mode … │
  │   --model-url http://<ip>:8080/v1 ──────────▶ │ llama.cpp on <private ip>:8080   │
  │   --model-key-file <key>     │  private LAN  │ (pinned image, key, health check) │
  └──────────────────────────────┘               └──────────────────────────────────┘
```

| Port | On | From | What |
|---|---|---|---|
| 8080 (`--port`) | the model machine's private address | the PipesHub host only | OpenAI-compatible API (`/v1/chat/completions`, `/v1/models`, `/props`, `/health`) |

Nothing on the model machine is reachable from the internet, and the model machine needs no outbound access after
the image and the model are downloaded.

## Install

On the model machine (it needs Docker, `curl` and `python3`), from a checkout of this repository (the package uses `deployment/docker-compose/scripts/local-ai-model.sh` to download and check the model):

For `gpu_small` and `gpu_large` the machine also needs, on Linux, the NVIDIA driver and the
[NVIDIA Container Toolkit](https://docs.nvidia.com/datacenter/cloud-native/container-toolkit/latest/install-guide.html)
registered with Docker (`sudo nvidia-ctk runtime configure --runtime=docker`, then restart Docker). Docker alone
cannot give a container the GPU. Check that a container sees it before you run the script:

```bash
docker run --rm --gpus all ubuntu nvidia-smi
```

If that fails, fix it first: the script downloads the model and removes a running CPU server before it starts the GPU
one, which would then not start.

```bash
cd deployment/model-server
./install-model-server.sh --mode cpu            # or gpu_small, gpu_large; --bind <private ip> --port <n>
```

| Mode | Model | Slots × context | Notes |
|---|---|---|---|
| `cpu` | Gemma 4 E4B, QAT Q4_0 (5.2 GB) | 2 × 8K | llama.cpp on every core of the machine |
| `gpu_small` | Gemma 4 26B-A4B, QAT Q4_0 (14.4 GB) | 4 × 16K | llama.cpp with CUDA, every layer on the GPU |
| `gpu_large` | Gemma 4 26B-A4B, QAT Q4_0 | 8 × 32K | as above; needs the VRAM for eight 32K slots |

`cpu` is for evaluation and proofs of concept: two slots answer two questions at a time, slowly. Use `gpu_small` or
`gpu_large` in production, where more people ask at once and expect faster answers.

The script:
- refuses a `--bind` address that is not private (10/8, 172.16/12, 192.168/16, 100.64/10, fc00::/7): a public,
  wildcard (`0.0.0.0`), loopback or link-local address is refused. Without `--bind` it takes the machine's first
  private IPv4 address;
- generates the API key once into `secrets/api-key` and keeps it on later runs. Run as root, the file belongs to the
  server's own user (10001), 0600. Otherwise it is yours, 0640, readable by your primary group or by
  `MODEL_SERVER_GID`; the script refuses a group that anyone else is in (or `users`, `staff` and the like), so re-run
  it with sudo or set `MODEL_SERVER_GID` to a group only you are in;
- writes `.env` (0600) with the mode's settings, downloads the model and checks its pinned SHA-256, starts the server
  and waits for its health check;
- prints the URL and the key file's path, never the key.

Copy the key file to the PipesHub host over a private channel (for example `scp`), then on that host:

```bash
cd deployment/docker-compose
./install.sh --ai-mode cpu --model-url http://<private ip>:8080/v1 --model-key-file /path/to/api-key
```

`install.sh` (with `python3` on the PipesHub host) refuses a URL whose host is not private (an address, or a name that
resolves to one) before it writes anything. It also refuses a URL with a user name or password, a backslash or
percent-encoding in it, and an IPv4 address not written as four decimal numbers without leading zeros. It puts the key in `.env` (0600) as `LOCAL_LLM_API_KEY`. The app sends that key to that URL only. It
checks the address again on every connection: a name that later resolves to a public address is refused when it is
dialled. Then add the model in Workspace → AI Models as an OpenAI-compatible model at the same URL, declared local (any
key works in the form: the app sends the real one).

## Firewall

Only the PipesHub host should reach the model port. On Linux, Docker publishes the port through its own rules, ahead
of `ufw` and `firewalld`, so a `ufw deny` does not block it. The bind address limits which interface listens, not who
connects: any host on that private network can reach it. Add the rule to Docker's `DOCKER-USER` chain, which Docker
evaluates before its own (the iptables backend, Docker's default):

```bash
# Drops new connections to the model port from any address but the PipesHub host's; use your --port for 8080.
sudo iptables -I DOCKER-USER -p tcp -m conntrack --ctorigdstport 8080 --ctdir ORIGINAL \
  ! -s <PipesHub host ip> -j DROP
```

`--ctorigdstport` matches the published port (Docker has rewritten the destination by then), and `--ctdir ORIGINAL`
leaves the server's replies alone. The rule is lost on reboot: save it with your distribution's tool (for example
`sudo netfilter-persistent save` on Debian and Ubuntu). With Docker's nftables firewall backend, which has no
`DOCKER-USER` chain, enforce the rule in front of the machine instead: a network firewall, or the security group of a
cloud VM (restrict it there on a cloud VM in any case). The API key still protects every request. See Docker's
[packet filtering and firewalls](https://docs.docker.com/engine/network/packet-filtering-firewalls/).

## Key rotation

1. On the model machine: `rm secrets/api-key && ./install-model-server.sh --mode <mode>`. A new key is written and
   the server restarts with it. The run keeps the saved address, port and models directory, and settings you added to
   `.env` such as `MEMORY_LIMIT`. If it stops before the server starts, run it again: the server is still restarted
   with the new key.
2. Copy the new key to the PipesHub host and run
   `./install.sh --ai-mode <mode> --model-url <url> --model-key-file <new key>`, then restart the app
   (`docker compose up -d`). Calls fail with 401 between the two steps.

## TLS

The server speaks plain HTTP on the private network. To encrypt it, put a reverse proxy on the model machine (for
example Caddy or nginx) that terminates TLS with a certificate from your internal CA, listens on the private address,
and forwards to the server on `127.0.0.1`. Then bind the server to loopback behind the proxy by editing
`docker-compose.yml`'s `ports`, and use `https://<private ip or private name>:<port>/v1` as `--model-url`. The proxy's
address must still be private: the locality rule is the same for HTTPS.

The app calls the model from its Python services inside the `pipeshub-ai` container, which does not see the Docker
host's trust store. Mount a CA bundle into that container and point `SSL_CERT_FILE` at it: the app's HTTP client
(httpx, under the OpenAI and Ollama clients) then trusts that file instead of its built-in roots. So the bundle must
hold the usual public roots as well as your internal CA, or calls to cloud providers stop verifying. On the PipesHub
host, in `deployment/docker-compose`:

```bash
# The host's public roots: /etc/ssl/certs/ca-certificates.crt on Debian and Ubuntu,
# /etc/pki/tls/certs/ca-bundle.crt on RHEL and its relatives.
cat /etc/ssl/certs/ca-certificates.crt /path/to/internal-ca.pem > ca-bundle.pem
cat > ca.override.yml <<'EOF'
services:
  pipeshub-ai:
    volumes:
      - ./ca-bundle.pem:/etc/pipeshub/ca-bundle.pem:ro
    environment:
      - SSL_CERT_FILE=/etc/pipeshub/ca-bundle.pem
EOF
PIPESHUB_COMPOSE_OVERRIDES="$PWD/ca.override.yml" ./install.sh --ai-mode cpu \
  --model-url https://<private name>:<port>/v1 --model-key-file /path/to/api-key
```

`install.sh` saves the override in `.env`, so later runs keep it. Rebuild `ca-bundle.pem` when the internal CA or the
host's roots change. Keep certificate verification on: do not switch to `http://` or turn verification off to get past
a certificate error; fix the bundle instead.

## Operating it

- Logs and status: `docker compose ps`, `docker compose logs -f`.
- Change slots, context or threads: edit `.env` and run `docker compose up -d`. More slots cost memory per slot.
- The flags in `docker-compose.yml` keep conversations' cached prompts apart (no host-RAM prompt cache, no idle-slot
  cache, no KV shifting, one KV buffer per slot, no `/slots` endpoint). Do not add `--slot-save-path`, `--props`,
  `-lv` or `--swa-full`.
- The weights stay in memory: they load into anonymous memory (`-lm none`, no mmap) and the server starts with no
  swap (`memswap_limit` equals `MEMORY_LIMIT`). Every token reads all the weights, so swapped-out weights slow an answer
  to a crawl. Keep `MEMORY_LIMIT` above the model plus its KV cache; past it the server is restarted, not swapped.
  With runc older than 1.6.0 under Docker's systemd cgroup driver, a systemd reload (package upgrades run one) can lift
  that limit while the server runs; runc 1.6.0 and later keep it. Check the version with
  `docker info --format '{{.RuncCommit.ID}}'` or `runc --version`: Docker's own packages ship runc in `containerd.io`,
  a distribution's in its `runc` package, and not every host can get 1.6.0 from its packages yet. So every 5 minutes
  the server checks and, once part of it is in swap, logs `model_server.swapped`. Restart the service to apply the
  limit again. Once runc is 1.6.0 or later, restart it once more: a running container keeps what the older runc set
  until it restarts. With `MEMORY_LIMIT=0` there is no limit to apply, so the warning can appear at any time, right after a restart
  too.
