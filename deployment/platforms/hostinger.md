# Hostinger and other Docker hosts

Community template, **not yet tested on a live platform**. Read [README.md](README.md) first. Size and cost: 4 vCPU
and 16 GB RAM (for example Hostinger KVM 4), see the README table.

[`compose.yaml`](compose.yaml) is self-contained. Release 1.3.0 makes whoever signs up first the administrator, so
do the steps in this order.

## Steps

1. Give the file's contents, or its raw URL, to your host's Compose manager, or copy it to the server.
2. Set the six secrets named in the file, each from `openssl rand -hex 32`, in the manager or in a `.env` file that
   only you can read. Leave `FRONTEND_PUBLIC_URL` unset.
3. **Do not add a domain or a proxy yet.** The app is published on the server's `127.0.0.1:3100` only.
4. **Deploy**, in the manager or with:

   ```bash
   docker compose -f compose.yaml up -d
   ```

5. On your own computer, open an SSH tunnel to the server, and leave it running:

   ```bash
   ssh -N -L 3000:127.0.0.1:3100 user@your-server
   ```

   Open <http://localhost:3000> and create the administrator account.
6. **Only after the account exists**, put a reverse proxy with a certificate in front of `127.0.0.1:3100`, set
   `FRONTEND_PUBLIC_URL` to its `https://` address and `TRUST_PROXY` to `1`, and deploy again. Without `TRUST_PROXY`,
   all visitors share one sign-in limit. Keep the proxy on this server. If it must run on another machine, connect
   the two through an encrypted tunnel such as WireGuard and set `APP_BIND_ADDRESS` to this server's tunnel address: the
   app itself speaks plain HTTP, and a private address does not encrypt it.
