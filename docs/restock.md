# Quartermaster restock control (private feature)

Armada can act as the control plane for Quartermaster: the launcher, the distributor's AutoRestock plugin and
every worker plugin connect to Armada's `/restock` Socket.IO namespace, and Armada relays orders between them.

The feature is **off by default and completely hidden**: no menu entry, every `/restock/...` page returns 404, and
the `/restock` namespace refuses every connection. Never turn it on for a shared or managed install; whoever is an
admin on the install can start and close your game clients and make the distributor hand out items.

## Turning it on

Set these in the environment (or `.env`):

| Variable | Meaning |
|---|---|
| `ARMADA_RESTOCK_ENABLED=true` | Enables the feature. Anything else (or unset) keeps it off. |
| `ARMADA_PUBLIC_URL=https://armada.example.com` | The URL clients connect to; shown on the key page. |
| `ARMADA_TLS_CERT`, `ARMADA_TLS_KEY` | Optional: certificate and key files for gunicorn to serve HTTPS itself. |
| `ARMADA_TRUSTED_PROXIES` | Optional: reverse proxies whose `X-Forwarded-For` is trusted (default loopback). |

Restart Armada. Admins then get **Restock Keys** in their user menu.

## Keys

Create one key per client on **Restock Keys**. The key decides who the client is:

- **Launcher**: the Quartermaster Launcher on the game PC. Not tied to an account.
- **Distributor**: the distributor's plugin. Set the account nickname its client runs on (as named in the launcher).
- **Worker**: one per account's plugin, with that account's nickname. Tick **External** for a friend's account:
  it is only restocked when ticked for a manual run, never used as a supplier, and never in scheduled runs.

A key is shown once. Revoking it disconnects its client immediately. Only one distributor and one launcher can be
connected at a time; a client reconnecting with the same key replaces its old connection.

## TLS

Clients refuse plain `http://` / `ws://` URLs unless the server is `localhost`, so Armada must be reached over HTTPS.

**Reverse proxy (recommended).** With [Caddy](https://caddyserver.com/), which gets certificates automatically:

```
armada.example.com {
    reverse_proxy 127.0.0.1:5000
}
```

Make Armada itself reachable only through the proxy. Running it directly, keep `ARMADA_HOST=127.0.0.1`. In
Docker, `ARMADA_HOST` has no effect (gunicorn binds `0.0.0.0` inside the container): publish the port on loopback
only, e.g. `ports: ["127.0.0.1:5000:5000"]`.

For the failed-login limit, Armada takes the client address from the **last** `X-Forwarded-For` entry, but only
when the connection comes from a trusted proxy (`ARMADA_TRUSTED_PROXIES`, comma-separated addresses or networks;
default `127.0.0.1/32,::1/128`). In Docker the proxy reaches Armada from the bridge gateway, so set e.g.
`ARMADA_TRUSTED_PROXIES=172.16.0.0/12`; otherwise every client shares the proxy's address and a few bad attempts
lock everyone out for a minute.

**gunicorn directly.** Set `ARMADA_TLS_CERT` and `ARMADA_TLS_KEY` to the certificate chain and private key files.

## A friend's client

The friend's plugin connects to `ARMADA_PUBLIC_URL` with a worker key marked External. Only Armada's HTTPS port has
to be reachable from the internet (port-forward it to the Armada host if it is at home); nothing on the game PC
listens on a port.

## Security notes

- Keys are stored as SHA-256 hashes; Armada cannot show a key again.
- After 5 failed key checks in a minute from one address, further attempts from it are refused for the rest of the
  minute.
- A client that has not authenticated within 10 seconds is disconnected.
- Messages a client is not allowed to send are dropped and logged under `Restock`.
