# Deploying Airco on Synology with remote access (Cloudflare Tunnel)

This guide takes the aircon controller from your workstation to your Synology NAS
and makes it reachable securely from anywhere. **Everything on the NAS runs
through the Container Manager UI — no command line, no SSH.**

## How it works

```
iPhone (anywhere)
   │  https://airco.<your-domain>
   ▼
Cloudflare edge ── TLS + Cloudflare Access (one-time PIN sent to your email)
   │  outbound-only tunnel (no open ports on your router)
   ▼
Synology  ┌─ cloudflared container (optional) ──► http://127.0.0.1:8090
          └─ airco container ──► LAN ──► WF-RAC WiFi modules (port 51443)
```

- **Remote control** goes through the web UI, protected by Cloudflare Access.
- **HomeKit** stays LAN-only on purpose. Remote control in the iOS Home app is
  provided by iCloud + a Home Hub (your Apple TVs already qualify) — the bridge
  never needs to be exposed to the internet, and tunneling port 51827 would
  gain nothing.
- Nothing listens on your router: the tunnel is an outbound connection from the
  NAS, so there is no port forwarding and no attack surface.

## One codebase, UI-only deployment

The Docker image is **built on GitHub**, not on the NAS: `.github/workflows/ci.yml`
runs the test suite on every push and publishes images per branch — pushes to
`main` (stable releases) move `ghcr.io/sarguhn/mbaircohomekit:latest`
(multi-arch: x86_64 + ARMv8, so any Synology model works); pushes to `dev`
publish a separate `:dev` test tag instead. The NAS only ever **pulls**
images — the project folder holds just `config.yaml` and `data/`, no source
code.

Two pieces, both managed in Container Manager:

- **Project `airco`** — a paste-in compose file (Part 2.2) that runs the
  `airco-init` + `airco` services. This is the app itself; LAN-only and remote
  installs are identical here.
- **Container `airco-cloudflared`** *(remote installs only)* — one extra
  container created in the Container wizard (Part 2.4). LAN-only installs
  simply skip it.

**Update flow after a release lands on `main`** (workstation → NAS):

1. The `dev → main` release pull request is merged (see README →
   *Development workflow*); CI publishes the new `latest`.
2. Watch the build: your repo → **Actions** tab → "CI" (~3–5 min the first
   time, faster afterwards).
3. On the NAS: Container Manager → **Project** → `airco` → **Action → Build**
   (pulls the new image, recreates the containers), then **Action → Start**.
   The app is down for about a minute.

That's the whole update. No `git pull`, no file copying, no SSH. To run
in-development code on the NAS instead of waiting for a release, see
*Testing & development builds* below.

`config.yaml` and `data/` are per-site volumes — never touched by updates,
never committed to git.

## Prerequisites

- Synology DSM 7.2+, Container Manager installed
- Your DNS zone is on Cloudflare and you have a Cloudflare account (free tier
  is sufficient: Access supports up to 50 users) — *remote installs only*
- The aircon controller repo on GitHub (public — it is)

---

## Part 0 — One-time GitHub setup (2 minutes)

The first push to `main` after this guide was written already triggered the
image build. Make the image downloadable without a login:

1. Open your repo on GitHub → **Packages** in the right sidebar →
   `mbaircohomekit` (if it's not there: your avatar → **Your packages**).
2. **Package settings** → **Change visibility** → **Public** → confirm.

Until this is done, the NAS pull fails with `not found` / `manifest unknown`.
It's a one-time click; later builds stay public.

---

## Part 1 — Cloudflare (about 10 minutes, all in the dashboard)

*Skip this part for a LAN-only install (see the variant section at the bottom).*

### 1.1 Create the tunnel

1. Open [one.dash.cloudflare.com](https://one.dash.cloudflare.com) → **Networks → Tunnels**.
2. **Create a tunnel** → choose **Cloudflared** → name it `airco` → Save.
3. Copy the **tunnel token** (a long `eyJ...` string). You'll paste it into
   the cloudflared container's command (step 2.4).

### 1.2 Expose the web UI as a public hostname

4. In the same tunnel wizard → **Public hostname** tab:
   - Subdomain: `airco` (or whatever you like), Domain: your domain
   - Type: **HTTP**
   - URL: `http://127.0.0.1:8090`
     (resolved from the cloudflared container's perspective; the container
     runs with host networking, so this is the NAS's own web UI)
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

## Part 2 — Synology (about 10 minutes, all clicks)

### 2.1 Prepare the project folder

1. In **File Station** create a folder, e.g. `/docker/airco`.
2. Put a **`config.yaml`** in it — this is the only file you need:
   - *Migrating an existing install?* Copy the `config.yaml` and the whole
     `data/` folder from your current project folder (File Station drag &
     drop). History, HomeKit pairing and unit list carry over.
   - *Fresh install?* Create a text file named `config.yaml` (File Station →
     Create → Text File) and fill in at least `home.name`, `home.pin` and
     `time_zone`. `web.password` may stay empty: on first start the app then
     generates a **one-time login password** and prints it once in the
     container log (Part 3 explains where to look). Everything else can be
     set up from the web UI afterwards (onboarding mode).
3. **No ownership fixes needed.** A one-shot `airco-init` service in the
   project re-chowns the project folder, `./data` *and* `config.yaml` for
   the app user (uid 1000) automatically on every start. Saving config from
   the web UI rewrites `config.yaml` in place, so the *file* must be
   writable by the app — which `airco-init` guarantees.

> ⚠️ Create `config.yaml` as a **file**, and do it *before* the first Build —
> if the file is missing when Docker starts, it creates a *folder* of that
> name instead (Docker behavior), which you'd then have to delete via File
> Station.

### 2.2 Create the Project

4. Container Manager → **Project** → **Create**.
5. **Project name**: `airco`. **Path**: `/docker/airco` (the folder from 2.1).
6. **Source**: choose the built-in editor (or "Create docker-compose.yml")
   and paste exactly this:

   ```yaml
   services:
     airco-init:
       image: busybox:latest
       container_name: airco-init
       user: root
       command: ["sh", "-c", "chown -R 1000:1000 /data && chmod 755 /data && chown 1000:1000 /project && { chown 1000:1000 /config.yaml 2>/dev/null || true; }"]
       volumes:
         - .:/project
         - ./data:/data
         - ./config.yaml:/config.yaml

     airco:
       image: ghcr.io/sarguhn/mbaircohomekit:latest
       pull_policy: always
       container_name: airco
       network_mode: host
       restart: unless-stopped
       depends_on:
         airco-init:
           condition: service_completed_successfully
       environment:
         - AIRCO_PASSWORD=${AIRCO_PASSWORD:-}
       volumes:
         - ./config.yaml:/app/config.yaml
         - ./data:/app/data
   ```

   (This mirrors `docker-compose.yml` in the repo — keep the two in sync when
   you change one. The repo copy is the reference.)
7. Leave the Web Station portal option unchecked. **Done**.

   The first run downloads `busybox` + the airco image and builds the
   containers. `airco-init` shows as *exited (0)* afterwards — that's correct,
   it's a one-shot fixer.

### 2.3 Build and start

8. Project → `airco` → **Action → Build** (`docker compose up --build` —
   pulls the image), then **Action → Start**.
9. Watch the logs once: Project → `airco` → container `airco` → **Log**.
   You should see the units connect and `HomeKit bridge built`.

### 2.4 Remote access: the cloudflared container (optional)

10. Container Manager → **Container** → **Create**.
11. **Image**: `cloudflare/cloudflared:latest` (it downloads from Docker Hub).
12. Settings:
    - **Container name**: `airco-cloudflared`
    - **Auto restart**: enable
    - **Network**: *Use the same network as Docker Host* (required — the
      tunnel targets `127.0.0.1:8090` = the NAS itself)
    - **Execution command**:
      `tunnel --no-autoupdate run --token eyJ...`
      (your token from step 1.1)
13. Apply. The container's log should show `Registered tunnel connection`
    within seconds. Remote access works immediately — no Cloudflare-side
    changes needed when you reinstall (the tunnel and its token persist).

### 2.5 Migrating from an older (command-line) install

If the NAS currently runs the stack from a git checkout via SSH:

1. Do 2.1 first (copy `config.yaml` + `data/` to `/docker/airco`).
2. Container Manager → **Container** tab → for each of `airco`, `airco-init`
   and `airco-cloudflared`: **Action → Stop**, then **Action → Delete**.
   Deleting the cloudflared *container* does not affect the Cloudflare-side
   tunnel — the same token works for the new one.
3. Create the Project (2.2), Build + Start (2.3), create the cloudflared
   container (2.4).
4. **Home app**: the bridge reappears with its old identity (copied
   `data/homekit.state`) — usually no re-pairing needed. If it shows as
   "not responding" for a while, remove the accessory and re-pair with the
   PIN from the Control tab.
5. Never run old and new stack at the same time: two instances on the LAN
   mean two HomeKit bridges and two writers competing for the units'
   60-second write lock.

**Fresh install from the workstation instead?** Start fresh on the NAS —
remove the old "Airco" bridge/accessories in the iOS Home app, then scan the
new QR code from the NAS web UI (Control tab). **Do NOT copy
`data/homekit.state`** from the workstation — the old pairing belongs to the
workstation bridge. Everything else in `data/` (operator identity, known-MAC
registry) carries over fine. Stop the workstation app once the NAS stack is
verified.

**Web UI login:** the login page always comes first — there is no open mode.
The password is `web.password` from `config.yaml`, or `AIRCO_PASSWORD` from
the container environment — or, on a fresh install where neither is set, a
**one-time generated password** printed exactly once in the container log
(Part 3). Keep password and PIN secret; rotate the web password in the UI
(Manage → Login & security — changing it signs out every device) and the
PIN via the Control tab; `config.yaml` edits apply on a project Build/Start.

---

## Part 3 — Verification checklist

- [ ] **LAN UI:** open `http://<synology-ip>:8090` — the login page comes up.
      If `config.yaml` has no `web.password`, the one-time password is in the
      container log (Container Manager → project → `airco` → Log; look for the
      generation line — it is printed only once). Log in with it, then set
      your own under **Manage → Login & security**. Afterwards the dashboard
      loads with your units online and temperatures shown.
- [ ] **Remote UI:** on a phone **not** on Wi-Fi (mobile data), open
      `https://airco.<your-domain>` — first the Cloudflare Access PIN by email,
      then the app's own login page (same password); after both, the dashboard
      loads and controls respond.
- [ ] **Home app:** bridge present (re-pair via the QR/PIN from the Control
      tab if it vanished).
- [ ] **HomeKit remote:** phone off Wi-Fi, control a unit from the Home app /
      Siri — this proves the Apple TV hub path works.
- [ ] **HomeKit LAN:** with the phone back on Wi-Fi, everything still responds.
- [ ] **Statistics:** open the Statistics tab — data from before the migration
      is still there (the `data/` folder was copied, not recreated).

---

## LAN-only variant (no Cloudflare)

For a site that only needs control inside the home:

1. Follow Part 2 as written — the Project is identical. **Skip step 2.4**
   (no cloudflared container). No Zero Trust account or domain needed.
2. Generate **fresh random** `home.pin` and `web.password` for `config.yaml` —
   never reuse another site's values. From any shell with Python:
   ```
   python -c "import secrets;print(''.join(secrets.choice('0123456789') for _ in range(8)))"
   python -c "import secrets,string;print(''.join(secrets.choice(string.ascii_letters+string.digits) for _ in range(18)))"
   ```
   (or the same via `docker run --rm python:3.12-slim python -c ...`)
3. Create `data/`, add the units via the Manage tab (Scan for modules), pair
   the Home app with the fresh QR/PIN.
4. Verification: only the **LAN UI** and **Home app** items from Part 3 apply.
   HomeKit stays LAN-only by design; remote Home control then works via
   iCloud if that home has an Apple TV / HomePod as hub.

---

## Operations

- **Update after a release:** the `dev → main` PR is merged → wait for the
  GitHub Actions build → Project → **Action → Build** → **Action → Start**
  (~1 min down). Container Manager shows no "update available" badge for
  ghcr.io images — that's normal; **Build** is the update button.
- **Rollback:** Project → **YAML Configurations** → change the image tag to a
  `sha-...` (or version like `v1.0.1`) tag from an earlier Actions run →
  save → **Build**.
- **Logs:** Container Manager → project → container → Log (or Container tab →
  container → Log). `airco-init` exiting with code 0 is normal.
- **Backup:** the project folder contains everything — `config.yaml` (units,
  pricing, PIN, password) and `data/` (operator identity, HomeKit pairing,
  known-module registry, statistics history). Include it in Hyper Backup.
- **Add/rename/remove units & prices:** use the web UI (Manage tab) — changes
  are written to `config.yaml` and applied live (no restart).
- **Config edits by hand:** File Station → edit `config.yaml` in the project
  folder → Project → **Build** → **Start** to apply.

## Testing & development builds (optional)

`latest` only moves when a version is released to `main`. To try
in-development code on the NAS, point the project's **YAML Configurations**
at a development tag instead of `:latest`, then **Action → Build** →
**Action → Start**:

- `ghcr.io/sarguhn/mbaircohomekit:dev` — newest workbench build (moving tag)
- `ghcr.io/sarguhn/mbaircohomekit:sha-dev-<full sha>` — one exact workbench
  build, for rollback to a known dev state

Caveat: on one NAS there is one instance (host networking), so a dev build
shares `config.yaml` and `data/` — including your real history — with
day-to-day use. Config saves are crash-safe, but treat dev testing as
test-on-live-data. Switching back to stable: paste the normal YAML
(`:latest`) → **Build** → **Start**.

## Troubleshooting

- **"I never wrote down the one-time password"** (fresh install, no
  `web.password` anywhere): the generated password is printed only once, at
  first start. Two File-Station-only ways back in: delete or rename
  `data/web_password` and restart the project (a new one-time password is
  generated and logged), or put `web.password: "…"` in `config.yaml` and
  restart. Either way, set a proper one under Manage → Login & security once
  you are in.
- **Build fails with `not found` / `manifest unknown` (ghcr.io)** — the
  package isn't public yet (Part 0) or the image name in the YAML is typo'd.
- **New version didn't appear after a push** — check the Actions tab first
  (did the build finish?), then make sure you used **Action → Build** (not
  just Start/Restart), which re-pulls the `latest` tag.
- **Container crash-loops with `sqlite3.OperationalError: unable to open
  database file`** — `./data` is not writable by the app user. The one-shot
  `airco-init` service fixes this automatically on every start; if it
  persists, check File Station's folder permissions for `/docker/airco/data`
  (the folder must exist and the share must allow the `docker` group / root
  operations — airco-init runs as root, so this is rare). Current builds
  also degrade gracefully (temp-file statistics) instead of crashing.
- **Adding/editing a unit (or saving prices) fails with "config.yaml could
  not be written … Permission denied"** — the app user (uid 1000) can't
  write `config.yaml` itself (saving rewrites the file in place). `airco-init`
  chowns `config.yaml` (and the folder, `./data`) on every start, so this
  means the init didn't run or the file was replaced afterwards. Check the
  `airco-init` container shows *exited (0)*, then rebuild (Project → **Action
  → Build** → **Start**). If it persists, over SSH once:
  `sudo chown 1000:1000 /volume1/docker/airco/config.yaml`.
  (Older builds wrote a temp file *inside* the project folder and renamed it —
  that can't work with Docker's single-file mount; current builds write in
  place and keep a crash-recovery copy in `data/config.yaml.bak`.)
- **`config.yaml` turned into a folder** — it was missing at first start and
  Docker created a directory (2.1 note). Delete the folder in File Station,
  create the text file, then Build → Start.
- **A unit shows "reconnecting"** — normal for a few minutes after the module
  re-associates WiFi (it does this about hourly by design). It recovers on its
  own; the passive listener re-learns its address.
- **A command seems slow** — each module enforces a 60-second write lock after
  every change and 1 request/second; the app queues and coalesces commands.
- **Remote UI asks for a PIN every time** — shorten/lengthen the Access policy
  session duration (step 1.3.8).
- **Tunnel not connecting** — check the `airco-cloudflared` container log; the
  token in its execution command must match the tunnel in Zero Trust, and the
  container must use host networking (step 2.4.12).
- **Module not found after a network change** — re-run a scan in the Manage
  tab; known MACs are tracked in `data/known_macs.json` and new modules are
  learned passively (may take up to ~1 h for their next WiFi announcement).

---

## Appendix — command-line fallback (optional)

The UI flow needs no CLI, but for completeness the classic way still works
from a checkout of the repo:

```bash
git clone https://github.com/Sarguhn/MBAircoHomekit.git && cd MBAircoHomekit
# config.yaml + .env (optional) as before
sudo docker compose pull        # fetches ghcr.io/sarguhn/mbaircohomekit:latest
sudo docker compose up -d
# updates:  git pull && sudo docker compose pull && sudo docker compose up -d
# build locally instead of pulling:
sudo docker build -t ghcr.io/sarguhn/mbaircohomekit:latest . && sudo docker compose up -d
```

The Dockerfile, compose file and scripts remain in the repo for local
development and this fallback path.
