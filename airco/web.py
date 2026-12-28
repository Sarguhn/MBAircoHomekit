"""FastAPI web UI, REST API and WebSocket state stream.

Includes the device-management API (add/rename/edit/remove units) used by
the web UI. Adding a unit requires a successful read-only probe of the
module, so typos and duplicate modules are rejected up front.
"""

from __future__ import annotations

import asyncio
import io
import logging
import time
import urllib.parse
from pathlib import Path
from typing import Any, Awaitable, Callable

import qrcode
import qrcode.image.svg
from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response
from pydantic import BaseModel
from pywfrac import WfRacError

from . import discovery
from .auth import COOKIE_NAME, Auth
from .config import DATA_DIR, PriceRate, Pricing, UnitConfig, save_config, validate_pricing
from .history import BUCKETS, HOURLY_RETENTION_DAYS
from .homekit import HomeKitBridge
from .manager import AircoManager
from .unit import probe_host

LOGGER = logging.getLogger(__name__)

STATIC_DIR = Path(__file__).resolve().parent / "static"


def _save_config_or_409(config) -> None:
    """save_config, turning write failures into a clear API error.

    Saving writes config.yaml in place, so it needs the FILE to be writable
    by the app user (uid 1000) — airco-init chowns it on every start. A
    failure here means that didn't happen (see DEPLOY.md troubleshooting).
    Callers must roll back their in-memory changes when this raises, or
    scans would claim units are "already configured" that never reached disk.
    """
    try:
        save_config(config)
    except OSError as exc:
        raise HTTPException(
            status_code=409,
            detail=(
                "config.yaml could not be written "
                f"({exc.strerror or exc}) — the app cannot write the config "
                "file; see DEPLOY.md (Troubleshooting)"
            ),
        ) from exc

VALID_MODES = {"auto", "cool", "heat", "fan", "dry"}
VALID_FANS = {"auto", "quiet", "low", "medium", "high"}

PROBE_TIMEOUT = 20.0  # seconds per module probe during scan/add

# Injectable for tests: async (session, host, port) -> probe dict
Prober = Callable[..., Awaitable[dict]]


class Command(BaseModel):
    """One command batch; only the fields that are set are applied."""

    power: bool | None = None
    mode: str | None = None
    target_temp: float | None = None
    fan: str | None = None
    swing_vertical: str | None = None
    swing_horizontal: str | None = None


class UnitAdd(BaseModel):
    name: str
    host: str
    port: int = 51443
    indoor_temp_offset: float = 0.0
    outdoor_group: str = ""


class UnitUpdate(BaseModel):
    name: str | None = None
    host: str | None = None
    port: int | None = None
    indoor_temp_offset: float | None = None
    outdoor_group: str | None = None  # "" clears the group link


class PriceRateBody(BaseModel):
    rate: float
    start: str
    end: str | None = None  # None/"" = current price


class PricingBody(BaseModel):
    currency: str | None = None
    apply_to_history: bool | None = None  # omit = keep current value
    rates: list[PriceRateBody] = []


STATS_RANGES = {"24h": 24.0, "7d": 24 * 7.0, "30d": 24 * 30.0, "12mo": 24 * 365.0}


class PasswordBody(BaseModel):
    """Body of POST /api/password. Module-level on purpose: the file uses
    postponed annotations, so FastAPI can only resolve body models that are
    real module globals (a class nested in create_app() ends up as a query
    parameter)."""

    password: str = ""
    confirm: str = ""


def create_app(
    manager: AircoManager,
    homekit: HomeKitBridge,
    prober: Prober | None = None,
    known: discovery.KnownModules | None = None,
) -> FastAPI:
    probe = prober or probe_host
    app = FastAPI(title="Airco controller", docs_url=None, redoc_url=None)
    auth = Auth(manager.config, DATA_DIR)

    # ------------------------------------------------------------- auth gate

    if auth.enabled:

        @app.middleware("http")
        async def require_login(request: Request, call_next: Callable[..., Awaitable[Response]]) -> Response:
            path = request.url.path
            if path in ("/login", "/logout", "/favicon.ico"):
                return await call_next(request)
            if auth.check_cookie(request.cookies.get(COOKIE_NAME)):
                return await call_next(request)
            if path.startswith("/api/"):
                return JSONResponse({"detail": "not authenticated"}, status_code=401)
            return RedirectResponse("/login", status_code=303)

    @app.get("/login")
    def login_page() -> Response:
        if not auth.enabled:
            return RedirectResponse("/", status_code=303)
        return FileResponse(STATIC_DIR / "login.html")

    @app.post("/login")
    async def login_submit(request: Request) -> Response:
        body = (await request.body()).decode("utf-8", "replace")
        candidate = (urllib.parse.parse_qs(body).get("password") or [""])[0]
        if auth.check_password(candidate):
            resp = RedirectResponse("/", status_code=303)
            resp.set_cookie(COOKIE_NAME, auth.token, httponly=True, samesite="lax",
                            max_age=30 * 24 * 3600)
            return resp
        return RedirectResponse("/login?error=1", status_code=303)

    @app.get("/logout")
    def logout() -> Response:
        resp = RedirectResponse("/login" if auth.enabled else "/", status_code=303)
        resp.delete_cookie(COOKIE_NAME)
        return resp

    @app.post("/api/password")
    def change_password(body: PasswordBody) -> dict:
        """Set the web UI password from the UI (Manage → Login & security).

        Written through the hardened in-place save_config; the session token
        is password-derived, so every device (this one included) is signed
        out and must log in again with the new password.
        """
        if auth.source == "env":
            raise HTTPException(
                status_code=409,
                detail="the password comes from AIRCO_PASSWORD — change it in the container environment",
            )
        if len(body.password) < 8:
            raise HTTPException(status_code=400, detail="password must be at least 8 characters")
        if body.password != body.confirm:
            raise HTTPException(status_code=400, detail="passwords do not match")
        old = manager.config.web_password
        manager.config.web_password = body.password
        try:
            _save_config_or_409(manager.config)
        except Exception:
            manager.config.web_password = old  # keep memory = disk
            raise
        auth.set_password(body.password)
        LOGGER.info("web UI password changed from the UI — all sessions invalidated")
        return {"ok": True}

    @app.get("/")
    def index() -> FileResponse:
        return FileResponse(STATIC_DIR / "index.html")

    @app.get("/vendor/chart.umd.min.js")
    def vendor_chartjs() -> FileResponse:
        # Chart.js 4.4.1 (MIT) — vendored so the UI works fully offline/LAN
        return FileResponse(STATIC_DIR / "vendor" / "chart.umd.min.js")

    @app.get("/api/state")
    def state() -> dict:
        data = manager.state()
        # which password source is active — the UI shows the "change your
        # one-time password" nudge only while it is the generated one
        data["auth"] = {"source": auth.source}
        return data

    @app.get("/api/auth/onetime")
    def auth_onetime() -> dict:
        """The generated one-time password — authenticated callers only, and
        only while it is the active source (the first-login modal shows it in
        case the container-log line was missed)."""
        if auth.source != "onetime":
            raise HTTPException(status_code=404, detail="not using a generated password")
        return {"password": auth.password}

    @app.get("/api/stats")
    def stats(
        range: str = "7d",
        units: str = "",
        start: float | None = None,
        end: float | None = None,
        bucket: str = "auto",
    ) -> dict:
        """Aggregated statistics: activity (on/mode seconds) per unit and
        energy deduplicated per outdoor-unit group.

        ``range``: a preset key (24h/7d/30d/12mo) or ``custom`` with explicit
        ``start``/``end`` (epoch seconds, end-of-day inclusive is the client's
        job). ``bucket``: "auto" (default) or one of BUCKETS — the engine
        clamps finer-than-raw buckets outside the raw retention window.
        """
        now = time.time()
        bsel = bucket.strip().lower()
        bucket_val: int | None = None
        if bsel not in ("", "auto"):
            try:
                bucket_val = int(bsel)
            except ValueError:
                bucket_val = -1  # not in BUCKETS -> 400 below
            if bucket_val not in BUCKETS:
                raise HTTPException(
                    status_code=400,
                    detail=f"invalid bucket {bucket!r} (auto or one of {', '.join(str(b) for b in BUCKETS)})",
                )
        if range.strip().lower() == "custom":
            if start is None or end is None:
                raise HTTPException(
                    status_code=400,
                    detail="range=custom needs start and end (epoch seconds)",
                )
            t0, t1 = float(start), float(end)
            if t0 >= t1:
                raise HTTPException(status_code=400, detail="start must be before end")
            if t1 < now - HOURLY_RETENTION_DAYS * 86400:
                raise HTTPException(
                    status_code=400,
                    detail=f"end is before the retained history (~{HOURLY_RETENTION_DAYS} days)",
                )
        else:
            hours = STATS_RANGES.get(range.strip().lower())
            if hours is None:
                raise HTTPException(status_code=400, detail=f"invalid range {range!r}")
            t0, t1 = now - hours * 3600, now
        if manager.history is None:
            raise HTTPException(status_code=503, detail="statistics history disabled")
        names: list[str] | None = None
        want = [u.strip() for u in units.split(",") if u.strip()]
        if want and want != ["all"]:
            unknown = [u for u in want if u not in manager.units]
            if unknown:
                raise HTTPException(
                    status_code=404, detail=f"unknown unit(s): {', '.join(unknown)}"
                )
            names = want
        data = manager.history.stats(
            names, t0, t1, manager._group_map(), manager.config.poll_interval,
            bucket=bucket_val,
            # custom ranges keep their exact start (partial first bucket);
            # presets align the grid so bucket edges stay stable over time
            align=range.strip().lower() != "custom",
        )
        # cost per energy row from the CURRENT price schedule (applied at
        # query time, so editing a rate retroactively re-prices everything)
        pricing = manager.config.pricing
        priced = bool(pricing.rates)
        for row in data.get("energy", []):
            r = pricing.rate_at(row["t"]) if priced else None
            row["cost"] = round(row["kwh"] * r, 4) if r is not None else None
        cost_totals: dict[str, float] = {}
        for row in data.get("energy", []):
            if row.get("cost") is not None:
                cost_totals[row["group"]] = round(
                    cost_totals.get(row["group"], 0.0) + row["cost"], 4
                )
        data["totals"]["cost"] = cost_totals
        data["pricing"] = {"priced": priced, "currency": pricing.currency}
        return data

    @app.get("/api/pricing")
    def get_pricing() -> dict:
        p = manager.config.pricing
        return {
            "currency": p.currency,
            "apply_to_history": p.apply_to_history,
            "rates": [{"rate": r.rate, "start": r.start, "end": r.end} for r in p.rates],
            "has_history": manager.history.has_history() if manager.history else False,
        }

    @app.put("/api/pricing")
    def put_pricing(body: PricingBody) -> dict:
        p = manager.config.pricing
        currency = (body.currency if body.currency is not None else p.currency).strip() or "€"
        if len(currency) > 4:
            raise HTTPException(status_code=400, detail="currency symbol must be at most 4 characters")
        rates = [
            PriceRate(rate=float(b.rate), start=(b.start or "").strip(),
                      end=(b.end or "").strip() or None)
            for b in body.rates
        ]
        err = validate_pricing(rates)
        if err:
            raise HTTPException(status_code=400, detail=err)
        rates.sort(key=lambda r: r.start)
        old = (p.currency, p.rates, p.apply_to_history)
        p.currency = currency
        p.rates = rates
        if body.apply_to_history is not None:
            p.apply_to_history = body.apply_to_history
        elif not rates:
            p.apply_to_history = False  # nothing left to extend backwards
        try:
            _save_config_or_409(manager.config)
        except Exception:
            p.currency, p.rates, p.apply_to_history = old  # keep memory = disk
            raise
        LOGGER.info("pricing updated: %d period(s), currency %s", len(rates), currency)
        return get_pricing()

    @app.get("/api/costs")
    def costs() -> dict:
        """Total cost per outdoor-unit group over all stored history, at the
        current price schedule. Drives the control-card cost chips."""
        p = manager.config.pricing
        priced = bool(p.rates)
        result: dict = {"priced": priced, "currency": p.currency, "groups": {}}
        if priced and manager.history is not None:
            totals = manager.history.cost_totals(
                manager._group_map(), manager.config.poll_interval, p.rate_at
            )
            result["groups"] = {
                g: {"kwh": round(v["kwh"], 1), "cost": round(v["cost"], 2),
                    "priced_kwh": round(v["priced_kwh"], 1)}
                for g, v in totals.items()
            }
        return result

    # ------------------------------------------------------------- commands

    @app.post("/api/units/{name}/command")
    async def command(name: str, cmd: Command) -> dict:
        if name not in manager.units:
            raise HTTPException(status_code=404, detail=f"unknown unit {name!r}")
        changes: dict[str, Any] = cmd.model_dump(exclude_none=True)
        if not changes:
            raise HTTPException(status_code=400, detail="empty command")
        if changes.get("mode") and changes["mode"] not in VALID_MODES:
            raise HTTPException(status_code=400, detail=f"invalid mode {changes['mode']!r}")
        if changes.get("fan") and changes["fan"] not in VALID_FANS:
            raise HTTPException(status_code=400, detail=f"invalid fan {changes['fan']!r}")
        if "target_temp" in changes:
            unit = manager.units[name]
            low, high = 18.0, 30.0
            aircon = unit.snapshot().get("aircon") or {}
            if aircon.get("setpoint_range"):
                low, high = aircon["setpoint_range"]
            t = changes["target_temp"]
            if not (low <= t <= high):
                raise HTTPException(
                    status_code=400, detail=f"target_temp must be between {low} and {high}"
                )
        manager.request_command(name, changes)
        return {"status": "queued", "unit": name, "changes": changes}

    # ---------------------------------------------------------- management

    async def _do_probe(host: str, port: int) -> dict:
        try:
            return await asyncio.wait_for(
                probe(manager.session, host, port), timeout=PROBE_TIMEOUT
            )
        except (WfRacError, OSError, asyncio.TimeoutError) as exc:
            raise HTTPException(
                status_code=502,
                detail=f"probe of {host}:{port} failed — is the module powered on and reachable? ({exc})",
            ) from exc

    def _find_by_mac(mac: str | None) -> UnitConfig | None:
        if not mac:
            return None
        for u in manager.config.units:
            if u.mac and u.mac.lower() == mac.lower():
                return u
        return None

    @app.post("/api/units")
    async def add_unit(body: UnitAdd) -> dict:
        name = body.name.strip()
        host = body.host.strip()
        if not name or not host:
            raise HTTPException(status_code=400, detail="name and host are required")
        if name in manager.units:
            raise HTTPException(status_code=409, detail=f"a unit named {name!r} already exists")
        if any(u.host == host for u in manager.config.units):
            raise HTTPException(status_code=409, detail=f"{host} is already configured")

        info = await _do_probe(host, body.port)
        existing = _find_by_mac(info.get("mac"))
        if existing is not None:
            raise HTTPException(
                status_code=409,
                detail=f"this module is already configured as {existing.name!r}",
            )

        ucfg = UnitConfig(
            name=name,
            host=host,
            port=body.port,
            indoor_temp_offset=body.indoor_temp_offset,
            mac=str(info.get("mac") or ""),
            outdoor_group=(body.outdoor_group or "").strip(),
        )
        manager.config.units.append(ucfg)
        try:
            _save_config_or_409(manager.config)
        except Exception:
            # no ghost entry: a failed save must not leave the unit in
            # memory (scans would then claim it is "already configured")
            manager.config.units.remove(ucfg)
            raise
        if known is not None and ucfg.mac:
            known.add(ucfg.mac)
        manager.add_unit(ucfg)
        homekit.add_unit(ucfg)
        LOGGER.info("unit %r added at %s:%d", name, host, body.port)
        return {"status": "added", "unit": ucfg.name, "probe": info}

    @app.patch("/api/units/{name}")
    async def update_unit(name: str, body: UnitUpdate) -> dict:
        unit = manager.units.get(name)
        if unit is None:
            raise HTTPException(status_code=404, detail=f"unknown unit {name!r}")
        ucfg = unit.config
        changes = body.model_dump(exclude_none=True)
        if not changes:
            raise HTTPException(status_code=400, detail="nothing to update")

        new_name = (changes.get("name") or "").strip() or name
        if new_name != name and new_name in manager.units:
            raise HTTPException(status_code=409, detail=f"a unit named {new_name!r} already exists")
        new_host = (changes.get("host") or "").strip() or ucfg.host
        if new_host != ucfg.host and any(u.host == new_host for u in manager.config.units if u.name != name):
            raise HTTPException(status_code=409, detail=f"{new_host} is already configured")

        host_changed = new_host != ucfg.host or (changes.get("port") is not None and changes["port"] != ucfg.port)
        old = (ucfg.name, ucfg.host, ucfg.port, ucfg.indoor_temp_offset, ucfg.outdoor_group, ucfg.mac)
        ucfg.name = new_name
        ucfg.host = new_host
        if changes.get("port") is not None:
            ucfg.port = changes["port"]
        if changes.get("indoor_temp_offset") is not None:
            ucfg.indoor_temp_offset = changes["indoor_temp_offset"]
        group_changed = False
        if changes.get("outdoor_group") is not None:
            new_group = changes["outdoor_group"].strip()
            if new_group != ucfg.outdoor_group:
                ucfg.outdoor_group = new_group
                group_changed = True
        if host_changed:
            ucfg.mac = ""  # different address => identity unknown until re-probed

        try:
            _save_config_or_409(manager.config)
        except Exception:
            (ucfg.name, ucfg.host, ucfg.port, ucfg.indoor_temp_offset,
             ucfg.outdoor_group, ucfg.mac) = old  # keep memory = disk
            raise
        if group_changed and manager.history is not None:
            # rollups inside the raw window were deduplicated with the old
            # grouping — rebuild them from raw samples with the new one
            manager.history.invalidate_group_rollups()
        if new_name != name:
            manager.rename_unit(name, new_name)
            homekit.rename_unit(name, new_name)
        if host_changed:
            unit.reconfigure(ucfg)
        else:
            unit.set_name(new_name)
            unit.set_offset(ucfg.indoor_temp_offset)
            homekit.set_offset(new_name, ucfg.indoor_temp_offset)
        return {"status": "updated", "unit": new_name}

    @app.delete("/api/units/{name}")
    async def delete_unit(name: str) -> dict:
        if name not in manager.units:
            raise HTTPException(status_code=404, detail=f"unknown unit {name!r}")
        # save first: a failed write must not leave the unit running in
        # memory while missing from disk (it would come back on restart)
        ucfg = next(u for u in manager.config.units if u.name == name)
        manager.config.units.remove(ucfg)
        try:
            _save_config_or_409(manager.config)
        except Exception:
            manager.config.units.append(ucfg)
            raise
        manager.remove_unit(name)  # stops tasks (config.units already filtered)
        homekit.remove_unit(name)
        LOGGER.info("unit %r removed", name)
        return {"status": "removed", "unit": name}

    # -------------------------------------------------------------- homekit

    @app.get("/api/homekit")
    def homekit_info() -> dict:
        return {
            "paired": homekit.paired,
            "pin": homekit.pin,
            "name": manager.config.home_name,
            "units": list(manager.units),
        }

    @app.get("/api/homekit/qr.svg")
    def homekit_qr() -> Response:
        payload = homekit.setup_payload
        if not payload:
            raise HTTPException(status_code=503, detail="homekit bridge not built")
        img = qrcode.make(payload, image_factory=qrcode.image.svg.SvgPathImage)
        buf = io.BytesIO()
        img.save(buf)
        return Response(content=buf.getvalue(), media_type="image/svg+xml")

    # ---------------------------------------------------------------- scan

    @app.get("/api/scan")
    async def scan(timeout: float = 6.0) -> dict:
        """Find modules: targeted resolves of known MACs first (reliable),
        then a best-effort browse burst for brand-new ones, then read-only
        probes. Known-but-unreachable MACs are reported separately."""
        # MACs worth a direct instance query: registry + configured units.
        macs: set[str] = set()
        if known is not None:
            macs.update(known.all())
        for u in manager.config.units:
            if u.mac:
                macs.add(u.mac.lower())

        found: dict[str, dict] = {}  # mac -> module dict (targeted results win)
        if macs:
            unresolved = sorted(macs)
            for attempt in range(2):  # the modules answer mDNS sporadically
                results = await discovery.resolve_many(unresolved, timeout=4.0)
                unresolved = [m for m, info in results.items() if info is None]
                for mac, info in results.items():
                    if info is None or mac in found:
                        continue
                    if known is not None:
                        known.add(mac)
                    found[mac] = {**info, "source": "known"}
                if not unresolved or attempt == 1:
                    break
                await asyncio.sleep(0.3)
            unreachable = unresolved
        else:
            unreachable = []

        # Best-effort browse burst for modules nobody has seen before.
        for m in await discovery.scan(timeout):
            mac = str(m.get("name", "")).lower()
            if not mac or mac in found:
                continue
            if known is not None:
                known.add(mac)
            found[mac] = {**m, "source": "browse"}

        # A module that missed its targeted query may still turn up in the browse.
        unreachable = [mac for mac in unreachable if mac not in found]

        async def enrich(m: dict) -> dict:
            addrs = m.get("addresses") or []
            if not addrs:
                return {**m, "probe": None, "probe_error": "no address resolved"}
            host = addrs[0]
            try:
                info = await asyncio.wait_for(
                    probe(manager.session, host, m.get("port") or 51443),
                    timeout=PROBE_TIMEOUT,
                )
                if known is not None and info.get("mac"):
                    known.add(str(info["mac"]))
                return {**m, "probe": info, "probe_error": None}
            except (WfRacError, OSError, asyncio.TimeoutError) as exc:
                return {**m, "probe": None, "probe_error": str(exc)}

        ordered = sorted(found.items(), key=lambda kv: (kv[1].get("source") != "known", kv[0]))
        enriched = await asyncio.gather(*(enrich(m) for _, m in ordered))
        # mark modules that are already configured
        for m in enriched:
            mac = (m.get("probe") or {}).get("mac") or m.get("name")
            host = (m.get("addresses") or [""])[0]
            m["configured"] = any(
                (u.mac and mac and u.mac.lower() == str(mac).lower()) or u.host == host
                for u in manager.config.units
            )
        return {"modules": enriched, "unreachable": unreachable}

    # ----------------------------------------------------------- websocket

    @app.websocket("/ws")
    async def ws(websocket: WebSocket) -> None:
        if auth.enabled and not auth.check_cookie(websocket.cookies.get(COOKIE_NAME)):
            await websocket.close(code=4401)
            return
        await websocket.accept()
        queue = manager.add_ws_client()
        try:
            await websocket.send_json(manager.state())
            while True:
                state = await queue.get()
                await websocket.send_json(state)
        except (WebSocketDisconnect, RuntimeError):
            pass
        finally:
            manager.remove_ws_client(queue)

    return app