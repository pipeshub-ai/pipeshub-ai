# Portainer

Community template, **not yet tested on a live platform**. Read [README.md](README.md) first, in particular the warning
about who becomes administrator. Size and cost: a server with 4 vCPU and 16 GB RAM, see the README table.

Portainer does not create passwords or HTTPS for you.

1. Either add a stack from the Git repository `https://github.com/pipeshub-ai/pipeshub-ai` with compose path
   `deployment/platforms/compose.yaml`, or point the App Templates URL (in settings) at the raw URL of
   `deployment/platforms/portainer/templates.json`. That setting replaces the default template list.
2. Set the variables. Generate every secret with `openssl rand -hex 32`. `FRONTEND_PUBLIC_URL` is the HTTPS
   address people open.
3. The app listens on `127.0.0.1:3000` of the Docker host. Put an HTTPS reverse proxy on that host in front of it.
   If the proxy runs elsewhere, set `APP_BIND_ADDRESS` to the private address it connects to. Docker's published
   ports bypass host firewalls such as `ufw`.
4. Deploy and create the administrator account at once.

Portainer's [template documentation](https://docs.portainer.io/advanced/app-templates/format) (read 2026-12-24)
names Compose format "2" for this template type. It has not been tried on a running Portainer. Both options read
the file from the repository's default branch.
