# Self-host platform templates

**Community templates, not yet tested on a live platform.** They pass `docker compose config` and the rules in
`tests/`; nobody has deployed them. For a tested install use `deployment/docker-compose/install.sh`.

## Before you deploy

**The pinned release, 1.3.0, does not check the setup token.** The first person who opens a new instance and signs
up becomes its administrator. So no template here creates a public address. The app is published on the server's
`127.0.0.1:3100` only; you create your account through an SSH tunnel, and only then add a domain or a proxy. Each
guide has these steps in order. Do not add a domain before your account exists, even behind a long first start.

An SSH tunnel does not reserve that port for you: until your account exists, anyone who can log in to the server, and
any program on it, can sign up first. Deploy on a server that only you use, and create the account as soon as the app
answers.

If the instance already has an account that you did not create, someone or something else can reach that port, and
whoever signed up is its administrator. Do all of this, in this order:

1. Stop the deployment.
2. Find out who or what signed up, and remove its access to the server. If you cannot tell, use a new server.
3. Delete the deployment **and all its volumes**. The account is stored in them, so it would still work after a
   restart. This deletes everything in the instance.
4. Replace every API key and password you entered in the app, at the service it belongs to.
5. Deploy again with new values for every secret. New store passwords work only because the volumes are new too.

Use Docker Engine 28 or newer: [older releases](https://docs.docker.com/engine/network/port-publishing/) let
machines on the same network segment reach ports published to localhost.

The templates already require `PIPESHUB_SETUP_TOKEN` (16 to 256 printable ASCII characters; use letters, digits, `-` and `_`). Checking it is planned for a later
release; 1.3.0 ignores it. They also set `PIPESHUB_HARDENED`, which 1.3.0 does not read either.

Browsers need HTTPS on any address other than `localhost`.

## Guides

| Platform | Guide | File |
| --- | --- | --- |
| Coolify | [coolify.md](coolify.md) | `coolify/pipeshub.yaml` |
| Dokploy | [dokploy.md](dokploy.md) | `dokploy/` |
| Portainer | [portainer.md](portainer.md) | `portainer/templates.json` |
| Hostinger and other Docker hosts | [hostinger.md](hostinger.md) | `compose.yaml` |
| Railway | [railway.md](railway.md) | none yet |
| Render | [render.md](render.md) | none yet |

## What runs

The app, MongoDB, Redis, Qdrant and Neo4j, with data in named volumes. Only the app's web port is published, on `127.0.0.1:3100` (`APP_PORT`). Code
execution and the agent harness are off, because they need the Docker socket. The `slim` image downloads its local
embedding model (about 2.5 GB) on first use unless you configure an API embedding model. The first start takes
several minutes.

Model servers on the Docker host (Ollama, LM Studio, LiteLLM) are reached as `host.docker.internal`. They must
listen on an address containers can connect to, not only `127.0.0.1`. The host is the server that runs the
containers, not your own computer.

**Telemetry is on by default.** Set `TELEMETRY_COLLECTION_FLAG=false` to turn it off.

`BOT_TOKEN` and `SLACK_SIGNING_SECRET` are passed to the app when you set them. The Slack bot also needs
`PIPESHUB_SKIP_SLACKBOT=false`.

## Where this differs from the 1.3.0 Compose file

| Setting | Here | 1.3.0 | Why |
| --- | --- | --- | --- |
| App memory limit (`APP_MEMORY_LIMIT`) | 8 GB | 10 GB | To fit a 16 GB server. Docker's default swap ceiling, twice the limit, is 16 GB, as before |
| Qdrant memory limit | 4 GB | 6 GB | To fit a 16 GB server |
| Neo4j maximum heap and container limit | 1 GB, 4 GB | 2 GB, 3 GB | A 2 GB heap and 1 GB page cache fill a 3 GB limit, and the container can be killed |
| Redis memory limit | 2 GB | none | So one store cannot take the whole server |
| CPU limits and memory reservations | none | on Qdrant and Neo4j | Docker refuses a CPU limit above the server's CPU count |
| Code execution | off | Docker sandbox | No Docker socket is mounted |
| Slack bot | off | on | Off unless you ask for it |
| App stop grace period | 60 s | 30 s | More time to finish work on a slow server |
| Images | exact version and digest | tags | The same bytes on every deployment |

## Size and monthly cost

4 vCPU, 16 GB RAM and 40 GB of free disk are recommended. 8 GB RAM is the floor for a trial: set
`APP_MEMORY_LIMIT=6G` there. These are estimates, not measurements on these templates; disk grows with your data.

The platform software is self-hosted, so the cost is the server. List prices read on 2026-12-24, before tax and
AI model usage. Check the current price before you buy.

| Server with 16 GB RAM | List price per month |
| --- | --- |
| [Hetzner CX43](https://www.hetzner.com/cloud/cost-optimized) | EUR 16.49 before VAT (shown as unavailable that day) |
| [Hostinger KVM 4](https://www.hostinger.com/pricing/vps-hosting) | USD 12.99 on a 24-month plan, renews at USD 28.99 |
| [DigitalOcean Basic](https://www.digitalocean.com/pricing/droplets) | USD 96 |

## Secrets, backup and upgrades

- Use letters and digits only in every password: some are placed in connection strings.
- Keep `SECRET_KEY` somewhere safe. It encrypts stored credentials, and they cannot be read without it.
- Do not change a store password after the first start: the stores keep the one they were created with.
- Back up every volume with the stack stopped.
- **Do not upgrade by changing one image tag.** A newer app release can need newer store versions and one-time data
  fixes that `install.sh` performs and these templates do not. Qdrant also refuses to skip minor versions. Upgrade
  only to a newer version of the whole template whose notes say the upgrade is supported; there is none yet.

## PostgreSQL-only variant: waiting

A stack that keeps everything in PostgreSQL would be smaller and simpler to upgrade. There is no template for it
because the images it needs, `pipeshubai/postgres` and `pipeshubai/pipeshub-migrate`, are not published, and these
platforms pull images rather than build them. Release 1.3.0 also ships no packaged stack for that mode.

## Changing the templates

Edit `compose.yaml`, then:

```bash
python3 deployment/platforms/generate.py
python3 -m unittest discover -s deployment/platforms/tests
```

`tests/expected.json` lists everything each service may have, as Docker Compose renders it. After a deliberate
change, run `python3 deployment/platforms/tests/rules.py --update` and review the difference. `tests/mutations.py`
holds rule breaks that the tests must report.

CI fails if a generated file differs from what `generate.py` writes, or if a generated folder holds another file.
