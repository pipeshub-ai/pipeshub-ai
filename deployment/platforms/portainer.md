# Portainer

Community template, **not yet tested on a live platform**. Read [README.md](README.md) first. Size and cost: a
server with 4 vCPU and 16 GB RAM, see the README table.

Portainer does not create passwords or HTTPS for you. Release 1.3.0 makes whoever signs up first the administrator,
so do the steps in this order.

## Steps

1. Either add a stack from the Git repository `https://github.com/pipeshub-ai/pipeshub-ai` with compose path
   `deployment/platforms/compose.yaml`, or point the App Templates URL (in settings) at the raw URL of
   `deployment/platforms/portainer/templates.json`. That setting replaces the default template list.
2. Set the secrets. Generate each with `openssl rand -hex 32`. Leave `FRONTEND_PUBLIC_URL` at
   `http://localhost:3000` and `APP_BIND_ADDRESS` at `127.0.0.1`.
3. **Do not add a domain or a proxy yet.** The app listens on `127.0.0.1:3100` of the Docker host only.
4. **Deploy** the stack.
5. On your own computer, open an SSH tunnel to the Docker host, and leave it running:

   ```bash
   ssh -N -L 3000:127.0.0.1:3100 user@your-server
   ```

   Open <http://localhost:3000> and create the administrator account.
6. **Only after the account exists**, set up an HTTPS reverse proxy to `127.0.0.1:3100`, set
   `FRONTEND_PUBLIC_URL` to its `https://` address and `TRUST_PROXY` to `1`, and redeploy. Without `TRUST_PROXY`, all
   visitors share one sign-in limit. Keep the proxy on this server. If it must run on another machine, connect
   the two through an encrypted tunnel such as WireGuard and set `APP_BIND_ADDRESS` to this server's tunnel address: the
   app itself speaks plain HTTP, and a private address does not encrypt it.
   Docker's published ports bypass host firewalls such as `ufw`.

Portainer's [template documentation](https://docs.portainer.io/advanced/app-templates/format) (read 2026-12-24)
names Compose format "2" for this template type. It has not been tried on a running Portainer. Both options read
the file from the repository's default branch.
