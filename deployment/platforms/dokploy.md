# Dokploy

Community template, **not yet tested on a live platform**. Read [README.md](README.md) first. Size and cost: a
server with 4 vCPU and 16 GB RAM, see the README table.

Release 1.3.0 makes whoever signs up first the administrator, so do the steps in this order.

## Steps

1. Create a **Compose** service and paste [`dokploy/docker-compose.yml`](dokploy/docker-compose.yml).
2. In its environment, set each of these. Generate every secret with `openssl rand -hex 32`:

   ```
   SECRET_KEY=
   PIPESHUB_SETUP_TOKEN=
   MONGO_PASSWORD=
   REDIS_PASSWORD=
   NEO4J_PASSWORD=
   QDRANT_API_KEY=
   ```

3. **Required: turn on isolated deployment** (under **Advanced**, **Enable Isolated Deployment**) and save.
4. **Do not add a domain or a proxy yet.** The app is published on the server's `127.0.0.1:3100` only (port 3000
   belongs to Dokploy itself).
5. **Deploy.**
6. On your own computer, open an SSH tunnel to the server that runs the containers, and leave it running:

   ```bash
   ssh -N -L 3000:127.0.0.1:3100 user@your-server
   ```

   Open <http://localhost:3000> and create the administrator account.
7. **Only after the account exists**, add a domain for the service `pipeshub`, container port 3000, with **HTTPS**
   and a certificate. Set `FRONTEND_PUBLIC_URL` to that `https://` address and `TRUST_PROXY` to `1`, then redeploy.
   Without `TRUST_PROXY`, all visitors share one sign-in limit. If you change the domain later, change
   `FRONTEND_PUBLIC_URL` too.

## Why isolation is required

Without it, adding a domain puts the `pipeshub` container on `dokploy-network`, which your other projects with a
domain share. **Other projects on the server can then call the app's embedding port (8002) and document-parsing port
(8081) without a login**, using its CPU and memory and starting model downloads. The app in release 1.3.0 listens on
other internal ports too (8000, 8088, 8091). Dokploy's
[documentation](https://docs.dokploy.com/docs/core/docker-compose/utilities) also warns that a service name on the
shared network can be answered by another project's container; the store names here carry a `pipeshub-` prefix as
a second safeguard, which does not replace isolation.

Dokploy marks this switch as deprecated (read in release v0.31.13), and newer builds may not show it. If yours does
not, deploy PipesHub only on a Dokploy server that runs no other project. Its replacement, per-service networks, does
not help here: detaching a service that has a domain from the shared network breaks its routing
([Dokploy networks](https://docs.dokploy.com/docs/core/networks)).

## Templates and `template.toml`

`dokploy/template.toml` and `meta.json` follow the layout of the
[Dokploy templates repository](https://github.com/Dokploy/templates) (read 2026-12-24). They are not in that
catalogue, and no logo file is included yet; its rules also ask for `expose` instead of the loopback port this file
publishes.

An import fills the secrets with `${hash:N}`, which Dokploy draws from a cryptographically secure source. Do not
change them to `${password:N}`, which in v0.31.13 uses
[`Math.random()`](https://github.com/Dokploy/dokploy/blob/v0.31.13/packages/server/src/templates/index.ts).
The import creates no domain. Turn on isolated deployment (step 3) before the first deploy: the template file cannot
do it.
