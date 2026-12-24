# Hostinger and other Docker hosts

Community template, **not yet tested on a live platform**. Read [README.md](README.md) first, in particular the warning
about who becomes administrator. Size and cost: 4 vCPU and 16 GB RAM (for example Hostinger KVM 4), see the README
table.

[`compose.yaml`](compose.yaml) is self-contained: give its contents, or its raw URL, to your host's Compose
manager, or run it yourself:

```bash
# .env, readable only by you: FRONTEND_PUBLIC_URL and the six secrets named in compose.yaml
docker compose -f compose.yaml up -d
```

The template does not set up HTTPS. Put a reverse proxy with a certificate in front of port 3000. The port is
published on `127.0.0.1`; set `APP_BIND_ADDRESS` only if the proxy is on another machine.

A host that cannot generate secrets needs you to type them: use `openssl rand -hex 32` for each.
