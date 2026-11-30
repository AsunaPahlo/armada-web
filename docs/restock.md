# Quartermaster restock control (private feature)

Armada can act as the control plane for Quartermaster: the launcher (Harbormaster), the distributor's AutoRestock plugin and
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

- **Launcher**: Harbormaster on the game PC (its `ARMADA_KEY`). Not tied to an account.
- **Client**: one per account's plugin, with that account's nickname (as named in Harbormaster's `config.json`).
  The client is its account's worker (it reports its characters and carries out orders) and a possible distributor:
  it distributes when a run section is for one of its characters on the Settings page's Distributors list. Tick
  **External** for a friend's account: it is only restocked when ticked for a manual run, never used as a supplier,
  never a distributor, and never in scheduled runs.

Distributor keys made before keys were unified keep working, as client keys (shown as "Client"). A key is shown once.
Revoking it disconnects its client immediately; revoked keys are hidden on the Keys page behind **Show revoked**
(they are kept: a revoked friend's key still marks its account as a friend's). One client per account and one
launcher can be connected at a time; a client reconnecting with the same key replaces its old connection.

## The pages

Admins get a **Restock** menu with four pages: Restock, Settings, Schedule and Keys. All of them are admin-only.

### Restock

The live page. At the top: whether the distributor, the launcher and how many workers are connected, the current
status, and the buttons **Restock now**, **Refresh** and **Abort**. Below: a supply check (what the ticked
characters need against what the suppliers can hand over) and the table of all characters, filterable by
account, region and search text, or by tanks or kits below target, and hiding characters without submarines unless
they are included or a supplier (on by default, remembered per browser).

Supplier stock in the supply check:
- **Tanks:** what the suppliers hold, plus what their FC credits can buy at the credit shop (100 credits per tank;
  each FC counted once, since suppliers in one FC share its credits). Credits come from the FC credit history Armada
  already records from the Armada plugin.
- **Kits:** what the suppliers hold, plus their retainers' kits for suppliers marked as **Supplier Characters** in the
  Armada plugin (which needs AllaganTools on that client). The line says how many suppliers had their retainers
  counted; the others count bag kits only.

- Ticks on this page apply to this run only. The defaults come from the Settings page.
- **Restock now** starts a run for the ticked characters. If the distributor is not connected, Armada starts it
  unattended (see below). Characters of an External (friend) account are only restocked when you tick them here.
- **Refresh** asks every account to report its stock again. **Abort** stops the run.
- The last report of a run is kept and shown on the page.

**Current run.** While a run or refresh is going, a card above the character table shows it live: who started it
and when, how many characters are done and skipped, a progress bar, tanks and kits given against what the plan
needs, and one row per character in the order the distributor serves them (done with what it got, skipped with
the reason, the one being worked on, next, waiting). Characters the distributor skipped before planning show as
skipped rows at the end. Below is the log of every status line, newest first. The card stays after the run ends
(with its stop reason, if any) until the next run or refresh starts. It is kept in memory only, so a restart of
Armada clears it; the finished run is still in Recent runs.

### Settings

This is where the restock settings live. The plugin's Settings tab only shows them, read-only. Edit the global tank
and kit targets, the meeting aetheryte, the step and gather timeouts, which characters are Included and which are
Suppliers, and per-character target overrides. **Save and send to distributor** stores them and pushes them to the
distributor's plugin at once; when the distributor is not connected the page says "Saved; sent when the distributor
connects", and they are sent as soon as it authenticates.

**Distributors and regions.** The Distributors list holds every distributor character in run order. Tick them in the
Distributor column (offered for your own accounts with a client key); remove or reorder them here. A run needs at
least one (a setup from before the list keeps its single distributor character). With two or more, a run is split into
*sections*: each submarine alt goes to the distributor that meets it most easily (same region first, then one whose
region can travel to the alt's, then one the alt can travel to, then a meeting world both can reach), and the
distributors run their sections one after another, each on its own client (Armada launches a section's client
through the launcher when it is not connected, and closes it after the run). The **Travel between regions** matrix
says which regions each region can travel to (today NA, EU and JP can reach OCE, nothing else); a region's
**meeting world** is where two characters from regions that can't reach each other meet when both can reach that
region (none set: that region is not used). The Restock page shows the section running, and the run ends with one
combined report. With a single distributor nothing changes: one section, planned by the plugin as before. An existing settings document
can also be imported with `POST /restock/settings/import` (keys the settings do not use are dropped).

### Schedule

Entries that start a run by themselves. Each entry has a name, the days of the week, a time, a mode and an
Enabled switch.

- Times are the **Armada host's local time** (the page shows the zone). The **Next run** column is shown in host
  time too, whatever your browser's time zone.
- Modes: **every included character**, or **included characters whose FC needs restocking soon**, which restocks
  those whose FC will need restocking within the number of days you set (characters with no FC estimate are
  included when their tanks or kits are below target).
- Scheduled runs are unattended, so Armada launches the distributor if needed (see below).
- A time that comes while a run is going is skipped. A time missed because Armada was down (or busy) for more than a
  minute is not run late.
- If nothing needs restocking, nothing is started and no client is launched.
- If a scheduled run fails before it starts (an error reading the entry or the characters), Armada sends a warning
  notice, "Scheduled restock *name* failed: ...".
- **External (friend) accounts are never part of a scheduled run**, even when their characters are Included.
- Only characters with submarines that are Included, not Suppliers and not External are ever selected.

### Keys

Create and revoke the restock keys (see above).

## Unattended runs

When you press **Restock now** or a schedule entry fires and no own client is connected, Armada does the launching
itself, through the launcher:

1. It checks that the settings are stored, the launcher is connected and a distributor is chosen.
2. It puts the launcher into restock mode and asks it for the status of the account the run's first section runs on
   (its distributor character's account).
3. If that client is not running, it asks the launcher to launch it. The account nickname must be the same as the
   account's `nickname` in Harbormaster's `config.json`. A later section whose client is not connected is launched
   the same way when its turn comes.
4. It waits up to the settings' step timeout (default 5 minutes) for the distributor's plugin to connect, then
   starts the run.
5. When the run ends, it closes the distributor's client **only if Armada launched it**, then ends restock mode.

If a step fails (launcher offline, the launch is refused, the distributor never connects, no settings or no
distributor chosen), Armada closes anything it launched, ends restock mode and sends an alert, "Restock could not
start: ...". Aborting the start yourself while it waits does the same clean-up and only sends "Restock aborted"
(info). If the launcher does not answer the close within a minute, the alert says the client "was not closed: no
answer yet": the close may still happen later, so check before closing it by hand.

**Armada restart during an unattended run.** Which client Armada launched (and so must close afterwards) is kept in
memory only. If Armada restarts while an unattended run is going, the distributor client it launched stays open
after the run: Harbormaster never closes `launch_on_request` accounts by itself. Close that client by hand, or leave
it: the next unattended run finds it running through the status check and uses it (and, since Armada did not launch
it that time, leaves it open afterwards too).

What you need for this: the launcher key connected, i.e. Harbormaster running with `ENABLE_ARMADA`, `ARMADA_URL`
and the Launcher key set; and the distributor's account in Harbormaster's `config.json` with
`"launch_on_request": true`, so that only Armada starts and stops it. Harbormaster's own README has the setup.
Accounts with `"enabled": false` in Harbormaster are ignored.

## Alerts

Restock notices (a run or refresh ended, an unattended start or a scheduled run failed) go through Armada's normal
alert channels (Discord, Pushover, email: these go to the owner) and appear in the alert history. They obey the
**alerts master switch**: with alerts off, nothing is sent or recorded and Armada only logs it.

Inside Armada only **admins** see them, and only while the feature is on: the navbar bell, the alert history and
the alert counts leave out restock notices for readonly users (and for everyone while `ARMADA_RESTOCK_ENABLED` is
off), and the live bell update goes only to admins' browsers.

## End-to-end test driver

`scripts/quartermaster_e2e.py` starts a throwaway Armada on a local port with its own SQLite database, plus
simulated distributor and worker clients (from the AutoRestock repo's `tools/E2E`) and a fake launcher (from the
Harbormaster repo's `tools/e2e_launcher.py`), then checks a run from the distributor, an Armada restart mid-run, an
unattended run through the launcher and that a friend account is never ordered. It never touches `data/armada.db`.

```
.venv\Scripts\python.exe scripts\quartermaster_e2e.py --scratch <dir> [--no-build] [--autorestock DIR] [--harbormaster DIR]
```

It prints PASS or FAIL per scenario, exits 0 when all pass, and leaves one log per process under
`<dir>\e2e-<timestamp>\`. It needs the .NET 10 SDK.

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
