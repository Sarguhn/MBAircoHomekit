# Deploying Airco on Synology with remote access (Cloudflare Tunnel)

This guide takes the aircon controller from your workstation to your Synology NAS
and makes it reachable securely from anywhere.

## How it works

```
iPhone (anywhere)
   │  https://airco.<your-domain>
   ▼
Cloudflare edge ── TLS + Cloudflare Access (one-time PIN sent to your email)
   │  outbound-only tunnel (no open ports on your router)
   ▼
Synology  ┌─ cloudflared container ──► http://127.0.0.1:8090
          └─ airco container ──► LAN ──► 3× WF-RAC WiFi modules (port 51443)
```

- **Remote control** goes through the web UI, protected by Cloudflare Access.
- **HomeKit** stays LAN-only on purpose. Remote control in the iOS Home app is
  provided by iCloud + a Home Hub (your Apple TVs already qualify) — the bridge
  never needs to be exposed to the internet, and tunneling port 51827 would
  gain nothing.
- Nothing listens on your router: the tunnel is an outbound connection from the
  NAS, so there is no port forwarding and no attack surface.

## Two variants, one codebase

The compose file supports both deployments; the difference is one `.env` line:

- **LAN-only** (no remote access): start normally → only the `airco` container
  runs. See *LAN-only variant* below.
- **Remote** (this guide's full flow): `COMPOSE_PROFILES=remote` in `.env` →
  the `cloudflared` container starts too and Parts 1 & 3 apply.

Code updates propagate to every deployment the same way: `git pull` in the
project folder, then rebuild (Container Manager → Project → Build, or
`sudo docker compose up -d --build`). `config.yaml` and `data/` are volumes —
never touched by updates, never committed to git.

## Prerequisites (all already in place)

- Synology DSM current, Container Manager installed
- Your DNS zone is on Cloudflare and you have a Cloudflare account (free tier
  is sufficient: Access supports up to 50 users)
- The aircon controller project (this folder) with your 3 units configured

---

## Part 1 — Cloudflare (about 10 minutes, all in the dashboard)

### 1.1 Create the tunnel

1. Open [one.dash.cloudflare.com](https://one.dash.cloudflare.com) → **Networks → Tunnels**.
2. **Create a tunnel** → choose **Cloudflared** → name it `airco` → Save.
3. Copy the **tunnel token** (a long `eyJ...` string). You'll put it in `.env`
   on the NAS (step 2.2).

### 1.2 Expose the web UI as a public hostname

4. In the same tunnel wizard → **Public hostname** tab:
   - Subdomain: `airco` (or whatever you like), Domain: your domain
   - Type: **HTTP**
   - URL: `http://127.0.0.1:8090`
     (this is resolved from the cloudflared container's perspective = the NAS host)
5. Save. Cloudflare creates the DNS record automatically.

### 1.3 Put Cloudflare Access in front of it

6. Go to **Access → Applications** (in Zero Trust) → **Add an application** →
   **Self-hosted**.
7. Application domain: `airco.<your-domain>` (match step 4).
8. Add a policy:
   - Action: **Allow**
   - Include → Rule: **Emails** → your email address
   - (Optional) session duration: 24 hours — how long a verified device stays
     logged in before the PIN prompt again.
9. Save.

That's Cloudflare done. From now on, every visit to
`https://airco.<your-domain>` gets a one-time PIN by email before anything
loads — including from devices already on your LAN (they just use the tunnel
like everyone else; simplest and safest).

---

## Part 2 — Synology (about 10 minutes)

### 2.1 Prepare the project folder

1. In File Station create a folder, e.g. `/docker/airco`.
2. Get the project into it — either:
   - **git clone** (recommended, makes updates a `git pull` + rebuild):
     clone your private repo into `/docker/airco`, then
     `cp config.example.yaml config.yaml` and edit it (2.3), or
   - **copy files** from the workstation project:
     `Dockerfile`, `docker-compose.yml`, `.env.example`, `requirements.txt`,
     the whole `airco/` folder (including `airco/static/`), the whole
     `scripts/` folder, `config.yaml` **and** the whole `data/` folder (see 2.3).

   Either way, let the container's app user (uid 1000) write your files:
   `sudo chown 1000:1000 config.yaml` and `sudo chown -R 1000:1000 data`.
   The one-shot `airco-init` service re-chowns `./data` automatically on
   every start, so the `config.yaml` step is the one that matters.

### 2.2 Configure the secret

3. In the project folder, copy `.env.example` to `.env` (save with **LF** line
   endings) and set the remote profile + your tunnel token from step 1.1:
   ```
   COMPOSE_PROFILES=remote
   CLOUDFLARE_TUNNEL_TOKEN=eyJ....
   ```
   (LAN-only deployments leave `COMPOSE_PROFILES=` empty — see the
   *LAN-only variant* section below.)

### 2.3 Migration notes (from the workstation)

4. In the copied `config.yaml`, set your time zone:
   ```yaml
   time_zone: "Europe/Amsterdam"
   ```
5. **HomeKit pairing:** start fresh on the NAS — in the iOS Home app remove the
   old "Airco" bridge/accessories, then scan the new QR code shown in the NAS
   web UI (Manage-free: it's on the Control tab). **Do NOT copy `data/homekit.state`**
   — the old pairing belongs to the workstation bridge; the fresh QR uses the
   random `home.pin` from the copied config. Everything else in `data/` (operator
   identity, known-MAC registry) carries over fine.
6. **Stop the workstation app** once the NAS stack is up and verified. Two
   instances on the LAN would mean two HomeKit bridges with the same name/PIN
   and two writers competing for the units' 60-second write lock.

   **Web UI login:** the copied `config.yaml` carries the random `web.password`;
   the NAS web UI asks for it at `/login` before showing anything (or set
   `AIRCO_PASSWORD` in `.env`). Keep password and PIN secret; rotate both via
   `config.yaml` + restart.

### 2.4 Run it

7. Container Manager → **Projects** → **Create** → choose **Compose** →
   name it `airco` → path `/docker/airco` → it reads the
   `docker-compose.yml` → **Finish/Build**.
   (Or via SSH: `cd /docker/airco && sudo docker compose up -d --build`.)
8. Watch the logs once: Container Manager → Project airco → `airco` → Log.
   You should see the 3 units connect and `HomeKit bridge built`.

---

## Part 3 — Verification checklist

- [ ] **LAN UI:** open `http://<synology-ip>:8090` — the app's login page asks
      for `web.password`; after logging in the dashboard loads with 3 units
      online and temperatures shown.
- [ ] **Remote UI:** on a phone **not** on Wi-Fi (mobile data), open
      `https://airco.<your-domain>` — first the Cloudflare Access PIN by email,
      then the app's own login page (`web.password`); after both, the dashboard
      loads and controls respond.
- [ ] **Home app:** re-pair via the QR from the NAS UI (step 2.3.5).
- [ ] **HomeKit remote:** phone off Wi-Fi, control a unit from the Home app /
      Siri — this proves the Apple TV hub path works.
- [ ] **HomeKit LAN:** with the phone back on Wi-Fi, everything still responds.

---

## LAN-only variant (no Cloudflare)

For a site that only needs control inside the home. Same project folder,
same build — just without the tunnel:

1. Follow Part 2, but in `.env` leave `COMPOSE_PROFILES=` **empty** (and
   `CLOUDFLARE_TUNNEL_TOKEN=` unused). A plain start then runs only the
   `airco` container — no Zero Trust account or domain needed.
2. Generate **fresh random** `home.pin` and `web.password` in `config.yaml`
   — never reuse another site's values (from a shell in the project folder):
   ```
   sudo docker run --rm python:3.12-slim python -c "import secrets;print(''.join(secrets.choice('0123456789') for _ in range(8)))"
   sudo docker run --rm python:3.12-slim python -c "import secrets,string;print(''.join(secrets.choice(string.ascii_letters+string.digits) for _ in range(18)))"
   ```
3. `mkdir data`, add the units via the Manage tab (Scan for modules), pair
   the Home app with the fresh QR/PIN.
4. Verification: only the **LAN UI** and **Home app** items from Part 3 apply.
   HomeKit stays LAN-only by design; remote Home control then works via
   iCloud if that home has an Apple TV / HomePod as hub.

---

## Operations

- **After any `.env` change:** RECREATE, don't just restart — env values are
  baked in at container creation (`sudo docker compose up -d --force-recreate`,
  or Container Manager → Project → Build). And keep `.env` on **LF** line
  endings: a trailing `\r` becomes part of the password/token.

- **Logs:** Container Manager → project → container → Log (or
  `sudo docker logs -f airco`).
- **Update after code changes:** Container Manager → Project → Build, or
  `sudo docker compose up -d --build` in the project folder.
- **Backup:** the folder contains everything — `config.yaml` (units) and
  `data/` (operator identity, HomeKit pairing, known-module registry).
  Include it in Hyper Backup if you like.
- **Add/rename/remove units:** use the Manage tab in the web UI — changes are
  written to `config.yaml` and applied live (no restart).

## Troubleshooting

- **Container crash-loops with `sqlite3.OperationalError: unable to open
  database file`** — `./data` (or `config.yaml`) is not writable by the
  container's app user (uid 1000), e.g. after copying files via File
  Station. Fix: `sudo chown -R 1000:1000 data && sudo chown 1000:1000
  config.yaml`, then restart the project. The one-shot `airco-init`
  service normally prevents this for `data/`, and current builds degrade
  gracefully (temp-file statistics) instead of crashing.
- **A unit shows "reconnecting"** — normal for a few minutes after the module
  re-associates WiFi (it does this about hourly by design). It recovers on its
  own; the passive listener re-learns its address.
- **A command seems slow** — each module enforces a 60-second write lock after
  every change and 1 request/second; the app queues and coalesces commands.
- **Remote UI asks for a PIN every time** — shorten/lengthen the Access policy
  session duration (step 1.3.8).
- **Tunnel not connecting** — check `cloudflared` container logs; the token in
  `.env` must match the tunnel in Zero Trust.
- **Module not found after a network change** — re-run a scan in the Manage
  tab; known MACs are tracked in `data/known_macs.json` and new modules are
  learned passively (may take up to ~1 h for their next WiFi announcement).