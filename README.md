# Airco controller

Self-hosted controller for Mitsubishi Heavy Industries aircons with the WF-RAC
WiFi module (e.g. SRK50ZS-WFT). Replaces the Smart M-Air app with:

- a **local web dashboard** (no cloud, no account),
- **Apple Home / Siri** support via a built-in HomeKit bridge,
- a REST/WebSocket API for automations (iOS Shortcuts can call it too).

It talks directly to each unit's WiFi module over the local network using
[pywfrac](https://pypi.org/project/pywfrac/). The Smart M-Air app keeps
working in parallel (the module allows 4 operator clients; we use one).

## Quick start (local / Windows)

```powershell
# 1. one-time setup
py -3.12 -m venv .venv        # or any Python >= 3.11
.venv\Scripts\pip install -r requirements.txt
Copy-Item config.example.yaml config.yaml   # then edit it (name, pin, time zone)

# 2. run it
.venv\Scripts\python -m airco.main
```

Open `http://localhost:8090` — the **login page always comes first** (there is
no open mode). The password is `web.password` from `config.yaml` (or the
`AIRCO_PASSWORD` env var); leave it empty and the first start generates a
**one-time password**, printed once in the console log — log in with it and
set your own under **Manage → Login & security** (changing it signs out every
device). **No devices configured yet?**
Open the **Manage** tab → *Scan for modules* → each found module is probed
read-only (MAC, firmware, current state) so you can identify it → give it a
name → *Add*. Adding by IP manually works too. Everything is saved to
`config.yaml` immediately and applied without a restart.

*How scanning works:* these WiFi modules have a half-compliant mDNS stack —
they ignore "list all services" browsing but answer targeted queries for
their own instance name (the module MAC). The scanner therefore resolves
every MAC in a known-module registry (`data/known_macs.json`) directly, and
only uses browsing as a best-effort fallback for brand-new modules. The
registry learns MACs automatically from every probe, scan and add, and a
passive listener running in the background records MACs from the modules'
unsolicited mDNS announcements (they re-associate WiFi roughly hourly), so
new modules get discovered over time without any manual entry.

The HomeKit pairing QR and PIN are shown on the Control tab (and in the
console at startup). In the iOS Home app: *Add Accessory → More options… →
enter the code or scan the QR.* Renaming a device in the Manage tab updates
its name in the Home app live (no re-pairing).

Optional CLI helpers:

```powershell
.venv\Scripts\python scripts\discover.py          # list modules on the LAN
.venv\Scripts\python scripts\verify.py --write-test  # connectivity + harmless write test
```

## Tests

```powershell
.venv\Scripts\python scripts\smoke_test.py   # full stack, no hardware needed
```

## Deployment (Docker / Synology)

The Docker image is **built on GitHub** (Actions, every push to `main`) and
published to `ghcr.io/sarguhn/mbaircohomekit` (multi-arch). On the NAS
everything runs through the **Container Manager UI — no command line** (full
guide in `DEPLOY.md`):

- **Project** → Create → paste the compose file from `DEPLOY.md` → Build →
  Start. The NAS pulls the prebuilt image; it never builds anything itself,
  so the project folder only holds `config.yaml` + `data/`.
- **Remote access (optional):** one extra `cloudflared` container created in
  Container Manager → Container (Cloudflare Tunnel, outbound-only,
  Access-protected). LAN-only installs simply skip it.

Updates: push from the workstation → Container Manager → Project → Action →
**Build** → **Start** (~1 min downtime). `config.yaml` and `data/` are per-site
volumes — never committed, never shared between homes (each site gets its own
random PIN/password and its own operator identity).

**Storage & permissions**: the container runs as uid 1000. A one-shot
`airco-init` service re-chowns `./data` *and* `config.yaml` before the app
starts — no manual `chown`, no SSH. If the data dir is still unwritable the
app degrades gracefully (statistics fall back to a temp file, login sessions
to memory) instead of crash-looping.

## Configuration (`config.yaml`)

| key | meaning |
|---|---|
| `home.name` | name of the HomeKit bridge in the Home app |
| `home.pin` | 8-digit HomeKit pairing code (random; only used for fresh pairings — existing pairings keep working) |
| `poll_interval` | seconds between status reads per unit (module limit: 1 req/s) |
| `time_zone` | IANA zone sent to the module (module has no RTC) |
| `web.host` / `web.port` | dashboard listen address |
| `web.password` | web UI login password (empty = no login). Env override: `AIRCO_PASSWORD` |
| `homekit.port` | HomeKit accessory port (default 51827) |
| `units[].name` | shown in the dashboard and as the Home app accessory name (Manage tab) |
| `units[].host` | module IP (reserve it in DHCP) |
| `units[].indoor_temp_offset` | degrees added to indoor temp in HomeKit (sensor reads ~1–3 °C high when off; use e.g. `-2`) |
| `units[].mac` | module MAC, filled in automatically when adding via the UI (used to reject duplicates) |
| `units[].outdoor_group` | free-text label of the outdoor unit this indoor unit shares (multi-split). Same label = energy statistics are counted once (set it in the Manage tab) |
| `pricing` | electricity price schedule (Manage tab → Electricity pricing): `currency`, `apply_to_history`, and `rates` — each `{rate, start, end?}`, `end` absent = current price. Periods must not overlap |

Units are managed from the **Manage** tab (add with probe / rename / edit /
remove); the table above is what the UI writes back to `config.yaml`.

## Pricing & costs

The **Manage tab → Electricity pricing** section holds your price schedule:
one or more `{price per kWh, start date, end date}` periods — the current
contract has no end date, periods may not overlap (validated on save). The
Statistics tab then shows a **Costs chart** (bars per outdoor unit +
cumulative line) and per-group cost chips, and every control card shows
**"Since tracking ≈ €X"** — total running cost since history tracking began.

Costs are always computed as *measured energy × the rate active at that
time*, at view time — so signing a new contract and editing a rate
retroactively re-prices the entire history. Standing charges and fixed
contract fees are not part of the measured data and not included.

When you set your **first** price, a dialog asks whether to apply it to all
past data as well (stored as `pricing.apply_to_history`); otherwise energy
from before the first start date stays unpriced. Deleting all prices hides
everywhere and resets that choice.

## What lives where

- **Home app**: power, heat/cool/auto/off, target temperature, fan speed,
  dry mode (as a dehumidifier). Siri and Home automations work on these.
- **Web dashboard only**: vane/swing direction (HomeKit has no standard
  service for it), error codes, compressor state, module scan, scheduling
  (phase 2).
- **Data**: `data/identity.json` (our operator identity — keep it or the
  module sees a new client), `data/homekit.state` (pairing; delete to
  re-pair), `data/history.db` (statistics time series; delete to start
  fresh). The whole folder is per-site state — never share it between homes.

## Notes / limits of the WF-RAC protocol

- The module enforces **1 request/second** and a **60-second write lock**
  after each command; pywfrac handles both (commands from web and HomeKit
  are coalesced into one write).
- The module **re-associates WiFi roughly hourly** by design; the controller
  marks a unit offline after 3 failed polls and recovers automatically.
- Swing direction, energy data and error codes are not part of the HomeKit
  service model, so they stay in the web UI.

## Development workflow

- **`main` is stable.** It only changes via a pull request from `dev`
  (branch protection: PR required + green "Smoke tests" check; direct pushes
  are rejected). Merging `dev → main` *is* the release decision.
- **`dev` is the workbench.** Push freely; CI runs the smoke suite and
  publishes a `dev` image tag (plus `sha-dev-<full sha>` for exact
  rollback) — never `latest`. See DEPLOY.md → *Testing & development
  builds* for running those on a NAS.
- **Releasing:** bump `__version__` in `airco/__init__.py` on `dev` (e.g. to
  `1.0.2`), open the PR `dev → main`, merge when ready, then tag the merge
  with the matching number (`git tag v1.0.2 && git push --tags`) and create
  a GitHub Release from that tag. CI then publishes `latest`, `sha-<full>`
  and the version tags (`v1.0.2`, `1.0.2`, `1.0`, `1`); users can pin any
  of them. Afterwards `git merge main` into `dev` to resync. The version
  history starts at `v1.0.1` (PR #1) — the first release under this scheme.
- **Confirm before pushing.** The usual loop is: change → local smoke suite
  (`python scripts/smoke_test.py`) and/or local preview → *ask the
  maintainer whether the change should be pushed* → push → CI. Automated
  agents working in this repo must not push without that confirmation.

## Roadmap

- [x] Phase A: local controller (discovery, verification, web UI, HomeKit)
- [x] Phase A.5: device-management UI (scan + probe + add/rename/remove, live HomeKit renames)
- [x] Phase B: Docker image
- [x] Phase C: deploy on Synology (Container Manager, host networking)
- [x] Remote access via Cloudflare Tunnel + Access (LAN-only variant also supported)
- [x] Web UI login (password + session cookie), randomized HomeKit PIN
- [x] Statistics tab: activity over time, mode breakdown, measured energy from
      unit counters with multi-split dedup (outdoor-unit groups), runs + kWh/run
- [x] Electricity pricing (Manage tab) → cost charts, cost chips and
      "since tracking" running-cost on the control cards
- [x] Statistics range picker: presets + custom date range (calendar picker)
      and chart-resolution control (Auto / 10 min / 1 h / 3 h / 1 day / 1 week /
      1 month)
- [x] Container Manager UI-only deployment: prebuilt ghcr.io image via
      GitHub Actions, pull-only project, cloudflared as its own container
- [ ] Scheduling (weekly timers), MQTT export
- [ ] Polish: expired-session browsers should redirect to /login instead of
      retrying the WebSocket forever; CSV export of statistics