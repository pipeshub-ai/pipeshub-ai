# Coolify

Community template, **not yet tested on a live platform**. Read [README.md](README.md) first. Size and cost: a
server with 4 vCPU and 16 GB RAM, see the README table.

Release 1.3.0 makes whoever signs up first the administrator, so do the steps in this order.

## Steps

1. In your project, add a resource and choose **Docker Compose Empty**.
2. Paste the contents of [`coolify/pipeshub.yaml`](coolify/pipeshub.yaml).
3. **Do not add a domain or a proxy yet.** The template has no `SERVICE_URL_` variable, so Coolify has no public
   address to create, and the app is published on the server's `127.0.0.1:3100` only. Leave
   `FRONTEND_PUBLIC_URL` at `http://localhost:3000`.
4. **Deploy.** Coolify generates the passwords; they are listed under **Environment Variables** and persist between
   deployments. `SERVICE_PASSWORD_64_SETUPTOKEN` is the setup token.
5. On your own computer, open an SSH tunnel to the server that runs the containers, and leave it running:

   ```bash
   ssh -N -L 3000:127.0.0.1:3100 user@your-server
   ```

   Open <http://localhost:3000> and create the administrator account.
6. **Only after the account exists**, add a domain to the `pipeshub` service with HTTPS and its port
   (`https://pipeshub.example.com:3000`), set `FRONTEND_PUBLIC_URL` to `https://pipeshub.example.com` and `TRUST_PROXY` to
   `1`, and redeploy. Without `TRUST_PROXY`, all visitors share one sign-in limit.

Variable names follow Coolify's [Docker Compose documentation](https://coolify.io/docs/knowledge-base/docker/compose)
(read 2026-12-24): `SERVICE_PASSWORD_<ID>` is 32 characters and `SERVICE_PASSWORD_64_<ID>` is 64. The same page
says a service needs a domain to be public.

Model servers on the Coolify server are reached as `host.docker.internal`; see the README.

To check on a real server: that the first image pull and start finish within Coolify's limits, that no address is
created before you add one, and that chat answers stream through its proxy.
