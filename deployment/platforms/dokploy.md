# Dokploy

Community template, **not yet tested on a live platform**. Read [README.md](README.md) first, in particular the warning
about who becomes administrator. Size and cost: a server with 4 vCPU and 16 GB RAM, see the README table.

Do steps 3 and 4 **before the first deploy**.

1. Create a **Compose** service and paste [`dokploy/docker-compose.yml`](dokploy/docker-compose.yml).
2. In its environment, set each of these. Generate every secret with `openssl rand -hex 32`:

   ```
   FRONTEND_PUBLIC_URL=https://pipeshub.example.com
   SECRET_KEY=
   PIPESHUB_SETUP_TOKEN=
   MONGO_PASSWORD=
   REDIS_PASSWORD=
   NEO4J_PASSWORD=
   QDRANT_API_KEY=
   ```

3. **Required: turn on isolated deployment** (under **Advanced**, **Enable Isolated Deployment**) and save.
4. Add a domain for the service `pipeshub`, port 3000, with **HTTPS** enabled and a certificate. Use the same
   address as `FRONTEND_PUBLIC_URL`.
5. Deploy, check that the `https://` address loads, and create the administrator account at once.

### Why isolation is required

Without it, Dokploy puts the `pipeshub` container on `dokploy-network`, which your other projects with a domain
share. **Other projects on the server can then call the app's embedding port (8002) and document-parsing port (8081)
without a login**, using its CPU and memory and starting model downloads. The app in release 1.3.0 listens on other
internal ports too (8000, 8088, 8091). Dokploy's
[documentation](https://docs.dokploy.com/docs/core/docker-compose/utilities) also warns that a service name on the
shared network can be answered by another project's container; the store names here carry a `pipeshub-` prefix as
a second safeguard, which does not replace isolation.

Dokploy marks this switch as deprecated (read in release v0.31.13), and newer builds may not show it. If yours does
not, deploy PipesHub only on a Dokploy server that runs no other project. Its replacement, per-service networks, does
not help here: detaching a service that has a domain from the shared network breaks its routing
([Dokploy networks](https://docs.dokploy.com/docs/core/networks)).

### Templates and `template.toml`

`dokploy/template.toml` and `meta.json` follow the layout of the
[Dokploy templates repository](https://github.com/Dokploy/templates) (read 2026-12-24), where `${password:N}` and
`${domain}` fill the values in. They are not in that catalogue, and no logo file is included yet. If you import
them, you still have two things to do before the first deploy:

- Turn on isolated deployment as in step 3. The template file cannot do it.
- Edit the domain and enable HTTPS. Dokploy creates template domains without it (unless your role requires HTTPS),
  while `FRONTEND_PUBLIC_URL` is filled with an `https://` address.

If you change the domain later, change `FRONTEND_PUBLIC_URL` too and redeploy.
