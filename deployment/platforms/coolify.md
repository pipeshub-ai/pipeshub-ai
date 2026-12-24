# Coolify

Community template, **not yet tested on a live platform**. Read [README.md](README.md) first, in particular the warning
about who becomes administrator. Size and cost: a server with 4 vCPU and 16 GB RAM, see the README table.

1. In your project, add a resource and choose **Docker Compose Empty**.
2. Paste the contents of [`coolify/pipeshub.yaml`](coolify/pipeshub.yaml).
3. Set the domain of the `pipeshub` service, with HTTPS. The service listens on port 3000.
4. Deploy. Coolify generates the passwords; they are listed under **Environment Variables** and persist between
   deployments. `SERVICE_PASSWORD_64_SETUPTOKEN` is the setup token.
5. Open the domain and create the administrator account at once.

Variable names follow Coolify's [Docker Compose documentation](https://coolify.io/docs/knowledge-base/docker/compose)
(read 2026-12-24): `SERVICE_PASSWORD_<ID>` is 32 characters, `SERVICE_PASSWORD_64_<ID>` is 64, and
`SERVICE_URL_PIPESHUB_3000` routes the domain to port 3000.

Model servers on the Coolify server are reached as `host.docker.internal`; see the README.

To check on a real server: that the first image pull and start finish within Coolify's limits, that chat answers
stream through its proxy, and that changing the domain updates `FRONTEND_PUBLIC_URL`.
