"""End-to-end smoke test of the whole stack without real aircon units.

Spins up manager + HomeKit bridge + web API against dummy hosts (nothing is
listening, so all module calls fail gracefully), then exercises:
  - config/identity loading
  - HomeKit bridge build, pin, setup payload (QR)
  - web endpoints: /api/state, /api/homekit, /api/homekit/qr.svg, commands
  - device management: add (probed), rename, offset, remove, duplicates
  - scan: known-MAC resolves, browse fallback, unreachable reporting
  - WebSocket state stream
  - command queue -> apply -> error capture pipeline

Usage:  python scripts/smoke_test.py
"""

from __future__ import annotations

import asyncio
import sys
import time
import zlib
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import aiohttp  # noqa: E402
import uvicorn  # noqa: E402
from pywfrac import Aircon, WfRacConnectionError  # noqa: E402

from airco import discovery as discovery_mod  # noqa: E402
from airco.config import DATA_DIR, Config, UnitConfig, load_config  # noqa: E402
from airco.discovery import KnownModules  # noqa: E402
from airco.history import HistoryStore  # noqa: E402
from airco.homekit import HomeKitBridge  # noqa: E402
from airco.manager import AircoManager  # noqa: E402
from airco.unit import aircon_view  # noqa: E402
from airco.web import create_app  # noqa: E402

WEB_PORT = 8899
HK_PORT = 51999
FAILURES: list[str] = []
SMOKE_CONFIG = Path(__file__).parent / "smoke_config.yaml"
SMOKE_KNOWN = Path(__file__).parent / "smoke_known.json"
SMOKE_DB = Path(__file__).parent / "smoke_history.db"

# scan fixtures
KNOWN_MAC = "aabbccddeeff"     # in the registry, answers targeted queries
OFFLINE_MAC = "112233445566"   # in the registry, but never answers
BROWSE_MAC = "998877665544"    # only ever found by browsing


def check(name: str, condition: bool, detail: str = "") -> None:
    status = "PASS" if condition else "FAIL"
    print(f"  [{status}] {name}" + (f" — {detail}" if detail and not condition else ""))
    if not condition:
        FAILURES.append(name)


def fake_mac(host: str) -> str:
    if host == "DUPMACHOST":
        host = "127.0.0.98"  # pretend this module is the one at 127.0.0.98
    return "FA" + format(zlib.crc32(host.encode()) & 0xFFFFFFFF, "08x")


async def fake_probe(session, host: str, port: int) -> dict:
    if host.startswith("FAIL"):
        raise WfRacConnectionError("simulated probe failure")
    return {
        "host": host,
        "port": port,
        "mac": fake_mac(host),
        "aircon_id": "000000000000",
        "method": "https",
        "firmware": None,
        "aircon": None,
    }


async def main() -> None:
    config = Config(
        home_name="SmokeTest",
        pin="12345678",
        poll_interval=2,
        time_zone="UTC",
        web_port=WEB_PORT,
        homekit_port=HK_PORT,
        path=SMOKE_CONFIG,
        units=[
            UnitConfig(name="TestA", host="127.0.0.1", outdoor_group="Outside 1"),
            UnitConfig(name="TestB", host="127.0.0.1", outdoor_group="Outside 1"),
        ],
    )
    SMOKE_CONFIG.unlink(missing_ok=True)
    SMOKE_KNOWN.unlink(missing_ok=True)
    for suffix in ("", "-wal", "-shm"):
        SMOKE_DB.with_name(SMOKE_DB.name + suffix).unlink(missing_ok=True)
    known = KnownModules(path=SMOKE_KNOWN)
    known.add(KNOWN_MAC)
    known.add(OFFLINE_MAC)
    store = HistoryStore(SMOKE_DB)
    manager = AircoManager(config, history=store)
    homekit = HomeKitBridge(
        config,
        manager,
        persist_file=str(Path(__file__).parent / "smoke_homekit.state"),
        advertise=False,  # keep the test off the LAN mDNS
    )
    # clean auth state so the one-time password is freshly generated each run
    (DATA_DIR / "web_password").unlink(missing_ok=True)
    (DATA_DIR / "session_secret").unlink(missing_ok=True)
    app = create_app(manager, homekit, prober=fake_probe, known=known)
    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=WEB_PORT, log_level="warning", lifespan="off")
    )

    loop = asyncio.get_running_loop()
    await manager.start(loop)
    homekit.build(loop)
    await homekit.start()

    print("\nHomeKit bridge:")
    check("pincode bytes", homekit.pin == "123-45-678", homekit.pin)
    check("setup payload (xhm://)", homekit.setup_payload.startswith("X-HM://"), homekit.setup_payload[:40])
    check("not paired initially", homekit.paired is False)
    check("accessories built", len(homekit._accessories) == 2)

    print("\nHomeKit state mapping (fake snapshots):")
    acc = homekit._accessories["TestA"]

    def snap(**over) -> dict:
        base = {
            "name": "TestA", "online": True, "registered": True, "error": None,
            "updated_at": None, "firmware": None,
            "aircon": {
                "operation": True, "mode": "cool", "mode_raw": 1,
                "fan": "medium", "fan_raw": 3, "target_temp": 22.5,
                "indoor_temp": 24.1, "outdoor_temp": 31.0, "indoor_humidity": None,
                "error_code": None, "error_text": None, "compressor_running": True,
                "swing_vertical": "auto", "swing_horizontal": "auto",
                "swing_horizontal_supported": True, "setpoint_range": [18, 30],
                "cool_hot_judge": False,
            },
        }
        base["aircon"].update(over)
        return base

    acc.update(snap())
    check("cool: target HC = COOL(2)", acc.char_target_hc.value == 2)
    check("cool: current HC = COOL(2)", acc.char_current_hc.value == 2)
    check("cool: target temp 22.5", acc.char_target_temp.value == 22.5)
    check("cool: fan speed 75", acc.char_rotation_speed.value == 75)
    check("cool: fan state BLOWING(2)", acc.char_fan_state.value == 2)
    check("cool: fan target MANUAL(0)", acc.char_fan_target.value == 0)
    check("cool: dehumidifier inactive", acc.char_dehum_state.value == 0)

    acc.update(snap(operation=False, fan_raw=0, fan="auto"))
    check("off: HC states OFF(0)", acc.char_target_hc.value == 0 and acc.char_current_hc.value == 0)
    check("off: fan speed 0", acc.char_rotation_speed.value == 0)
    check("off: fan state INACTIVE(0)", acc.char_fan_state.value == 0)

    acc.update(snap(mode="fan", mode_raw=3, fan_raw=0, fan="auto"))
    check("fan mode: HC stay OFF(0)", acc.char_target_hc.value == 0 and acc.char_current_hc.value == 0)
    check("fan mode: fan active", acc.char_fan_active.value == 1)

    acc.update(snap(mode="dry", mode_raw=4, fan_raw=0, fan="auto", target_temp=26.0, indoor_temp=24.1))
    check("dry: dehumidifier active+dehumidifying", acc.char_dehum_active.value == 1 and acc.char_dehum_state.value == 3)
    check("dry: HC target AUTO(3)", acc.char_target_hc.value == 3)
    check("dry: fan uncontrollable (inactive)", acc.char_fan_active.value == 0)

    acc.update(snap(mode="auto", mode_raw=0, fan_raw=0, fan="auto", cool_hot_judge=True))
    check("auto+heating judge: current HC = HEAT(1)", acc.char_current_hc.value == 1)
    check("auto: target HC = AUTO(3)", acc.char_target_hc.value == 3)

    print("\nUnit view (energy counter):")
    a = Aircon()
    a.Operation = True
    a.OperationMode = 1
    a.Electric = 1.5
    check("aircon_view exposes electric", aircon_view(a).get("electric") == 1.5)
    a.Electric = None
    check("electric None when unreported", aircon_view(a).get("electric") is None)

    serve_task = asyncio.create_task(server.serve())
    await asyncio.sleep(1.0)  # let uvicorn bind

    base = f"http://127.0.0.1:{WEB_PORT}"
    async with aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar(unsafe=True)) as session:
        print("\nAuth (no open mode — one-time generated password):")
        async with session.get(f"{base}/api/state") as r:
            check("unauthenticated /api/state -> 401", r.status == 401, str(r.status))
        gen_pw = (DATA_DIR / "web_password").read_text(encoding="utf-8").strip()
        check("one-time password generated on first start",
              len(gen_pw) == 20 and gen_pw.isalnum(), gen_pw[:3] + "…")
        async with session.post(f"{base}/login", data={"password": "definitely-wrong"},
                                allow_redirects=False) as r:
            check("wrong password -> /login?error=1",
                  r.status == 303 and "error=1" in r.headers.get("Location", ""))
        async with session.post(f"{base}/login", data={"password": gen_pw},
                                allow_redirects=False) as r:
            check("login with one-time password -> cookie set",
                  r.status == 303 and "airco_session" in r.headers.get("Set-Cookie", ""))

        print("\nWeb API:")
        async with session.get(f"{base}/api/state") as r:
            state = await r.json()
            check("GET /api/state -> 2 units", len(state.get("units", [])) == 2)
            check("unit names", [u["name"] for u in state["units"]] == ["TestA", "TestB"])

        async with session.get(f"{base}/api/homekit") as r:
            hk = await r.json()
            check("GET /api/homekit pin", hk.get("pin") == "123-45-678")
            check("GET /api/homekit paired=False", hk.get("paired") is False)

        async with session.get(f"{base}/api/homekit/qr.svg") as r:
            body = await r.text()
            check("QR svg served", r.status == 200 and "<svg" in body.lower(), r.headers.get("Content-Type", ""))

        async with session.get(f"{base}/") as r:
            html = await r.text()
            check("dashboard served", r.status == 200 and ("Airco" in html or "SmokeTest" in html))

        print("\nCommand pipeline (dummy hosts -> graceful failure):")
        async with session.post(f"{base}/api/units/TestA/command", json={"power": True}) as r:
            check("POST command -> 200 queued", r.status == 200, str(r.status))
        async with session.post(f"{base}/api/units/Nope/command", json={"power": True}) as r:
            check("POST unknown unit -> 404", r.status == 404)
        async with session.post(f"{base}/api/units/TestA/command", json={"mode": "banana"}) as r:
            check("POST invalid mode -> 400", r.status == 400)
        async with session.post(f"{base}/api/units/TestA/command", json={}) as r:
            check("POST empty -> 400", r.status == 400)

        # A command against a dead host takes a while: pywfrac probes http then
        # https and rations retries at 1/s, so poll instead of fixed-sleeping.
        unit_a = None
        deadline = asyncio.get_running_loop().time() + 25
        while asyncio.get_running_loop().time() < deadline:
            await asyncio.sleep(1.0)
            async with session.get(f"{base}/api/state") as r:
                state = await r.json()
            unit_a = next(u for u in state["units"] if u["name"] == "TestA")
            if unit_a.get("error") and "command failed" in unit_a["error"]:
                break
        check(
            "command reached module layer (error captured)",
            unit_a is not None and unit_a.get("error") is not None and "command failed" in unit_a["error"],
            str(unit_a and unit_a.get("error")),
        )

        print("\nWebSocket:")
        try:
            async with session.ws_connect(f"ws://127.0.0.1:{WEB_PORT}/ws") as ws:
                msg = await ws.receive_json()
                check("ws first message is state", "units" in msg and len(msg["units"]) == 2)
        except Exception as exc:  # pragma: no cover
            check("ws connect", False, str(exc))

        print("\nDevice management (fake prober):")
        async with session.post(f"{base}/api/units", json={"name": "AddedUnit", "host": "127.0.0.98"}) as r:
            data = await r.json()
            check("POST /api/units -> added", r.status == 200 and data.get("status") == "added", str(data))
        check("manager has AddedUnit", "AddedUnit" in manager.units)
        check("homekit has AddedUnit", "AddedUnit" in homekit._accessories)
        check("config file updated", SMOKE_CONFIG.exists() and "AddedUnit" in SMOKE_CONFIG.read_text(encoding="utf-8"))

        async with session.post(f"{base}/api/units", json={"name": "AddedUnit", "host": "127.0.0.97"}) as r:
            check("duplicate name -> 409", r.status == 409)
        async with session.post(f"{base}/api/units", json={"name": "Other", "host": "127.0.0.1"}) as r:
            check("duplicate host -> 409", r.status == 409)
        async with session.post(f"{base}/api/units", json={"name": "Broken", "host": "FAILHOST"}) as r:
            check("probe failure -> 502", r.status == 502)
        async with session.post(f"{base}/api/units", json={"name": "DupMac", "host": "DUPMACHOST"}) as r:
            check("duplicate module MAC -> 409", r.status == 409)

        async with session.patch(f"{base}/api/units/AddedUnit", json={"name": "RenamedUnit", "indoor_temp_offset": -1.5, "outdoor_group": "TempGroup"}) as r:
            check("PATCH rename+offset+group -> 200", r.status == 200)
        check("manager re-keyed", "RenamedUnit" in manager.units and "AddedUnit" not in manager.units)
        check("homekit re-keyed", "RenamedUnit" in homekit._accessories and "AddedUnit" not in homekit._accessories)
        acc2 = homekit._accessories.get("RenamedUnit")
        hk_name = None
        if acc2 is not None:
            hk_name = acc2.get_service("AccessoryInformation").get_characteristic("Name").value
        check("homekit Name characteristic updated", hk_name == "RenamedUnit", str(hk_name))
        check("offset applied", manager.units["RenamedUnit"].indoor_temp_offset == -1.5)
        cfg_text = SMOKE_CONFIG.read_text(encoding="utf-8")
        check("config has new name + offset", "RenamedUnit" in cfg_text and "-1.5" in cfg_text)
        check("group applied in manager", manager.units["RenamedUnit"].config.outdoor_group == "TempGroup")
        rt = load_config(SMOKE_CONFIG)
        check("group survives config round-trip", any(u.name == "RenamedUnit" and u.outdoor_group == "TempGroup" for u in rt.units))
        async with session.patch(f"{base}/api/units/RenamedUnit", json={"outdoor_group": ""}) as r:
            check("PATCH clear group -> 200", r.status == 200)
        check("group cleared in config", "TempGroup" not in SMOKE_CONFIG.read_text(encoding="utf-8"))

        async with session.delete(f"{base}/api/units/RenamedUnit") as r:
            check("DELETE -> 200", r.status == 200)
        check("manager dropped", "RenamedUnit" not in manager.units)
        check("homekit dropped", "RenamedUnit" not in homekit._accessories)
        check("config dropped", "RenamedUnit" not in SMOKE_CONFIG.read_text(encoding="utf-8"))

        # load_config must survive corrupt/unreadable config files (e.g. a
        # directory accidentally mounted at the config path) instead of
        # crash-looping the whole app
        bad_file = Path(__file__).parent / "smoke_bad_config.yaml"
        bad_file.write_text(": : : not yaml [[[\n", encoding="utf-8")
        try:
            bc = load_config(bad_file)
            check("corrupt config -> defaults, no crash", bc.home_name == "Airco" and bc.units == [])
            bc = load_config(Path(__file__).parent)  # a directory, not a file
            check("config path is a directory -> defaults", bc.home_name == "Airco")
        finally:
            bad_file.unlink(missing_ok=True)

        async with session.delete(f"{base}/api/units/Ghost") as r:
            check("DELETE unknown -> 404", r.status == 404)

        # An unwritable config folder (e.g. a Synology project folder the app
        # user cannot write) must fail cleanly: clear 409, NO ghost left in
        # memory (a ghost would make scans claim "already configured" for a
        # unit that never made it to disk), and memory stays = disk.
        import airco.web as web_mod

        def boom(cfg):
            raise PermissionError(13, "Permission denied")

        orig_save = web_mod.save_config
        web_mod.save_config = boom
        try:
            async with session.post(f"{base}/api/units", json={"name": "GhostUnit", "host": "127.0.0.9"}) as r:
                check("unwritable config: add -> 409", r.status == 409)
                detail = (await r.json()).get("detail", "")
                check("add error explains config write failure", "could not be written" in detail, detail)
            check("no ghost unit in config", all(u.name != "GhostUnit" for u in manager.config.units))
            check("ghost not connected", "GhostUnit" not in manager.units)
            async with session.put(f"{base}/api/pricing", json={"rates": [{"rate": 0.5, "start": "2020-01-01"}]}) as r:
                check("unwritable config: pricing -> 409", r.status == 409)
            async with session.get(f"{base}/api/pricing") as r:
                prices = (await r.json()).get("rates", [])
                check("pricing rolled back in memory", prices == [])
            async with session.patch(f"{base}/api/units/TestA", json={"indoor_temp_offset": 3.5}) as r:
                check("unwritable config: patch -> 409", r.status == 409)
            check("patch rolled back in memory", manager.units["TestA"].config.indoor_temp_offset == 0)
        finally:
            web_mod.save_config = orig_save

        print("\nScan (fake mDNS + fake prober):")
        orig_resolve_many, orig_scan = discovery_mod.resolve_many, discovery_mod.scan

        async def fake_resolve_many(names, timeout=5.0):
            return {
                n: ({"name": n, "addresses": ["10.7.7.7"], "port": 51443} if n == KNOWN_MAC else None)
                for n in names
            }

        async def fake_scan(timeout=8.0):
            return [{"name": BROWSE_MAC, "addresses": ["10.7.7.8"], "port": 51443}]

        discovery_mod.resolve_many = fake_resolve_many
        discovery_mod.scan = fake_scan
        try:
            async with session.get(f"{base}/api/scan") as r:
                data = await r.json()
                check("GET /api/scan -> 200", r.status == 200, str(r.status))
            modules = data.get("modules") or []
            check("known + browse module found", len(modules) == 2, str(len(modules)))
            check(
                "known module first, flagged source=known",
                modules and modules[0].get("source") == "known" and modules[0].get("name") == KNOWN_MAC,
            )
            check(
                "browse module flagged source=browse",
                len(modules) > 1 and modules[1].get("source") == "browse",
            )
            check(
                "both probed via fake prober",
                all(m.get("probe") and not m.get("probe_error") for m in modules),
            )
            unreachable = data.get("unreachable") or []
            check("offline known MAC reported", OFFLINE_MAC in unreachable, str(unreachable))
            check("registry learned browse MAC", BROWSE_MAC in known.all())
            check("registry learned probe MACs", fake_mac("10.7.7.7").lower() in known.all())
        finally:
            discovery_mod.resolve_many = orig_resolve_many
            discovery_mod.scan = orig_scan

        async with session.post(f"{base}/api/units", json={"name": "ScanAdd", "host": "127.0.0.99"}) as r:
            check("add unit for registry check -> 200", r.status == 200)
        check("add records MAC in registry", fake_mac("127.0.0.99").lower() in known.all())
        async with session.delete(f"{base}/api/units/ScanAdd") as r:
            check("cleanup ScanAdd", r.status == 200)

        print("\nStatistics (history store, synthetic samples):")
        group_of = {"TestA": "Outside 1", "TestB": "Outside 1"}
        a_el = [0, 0.25, 0.5, 0.75, 1.0, 0, 0.25, 0.5]     # rises, resets (power-on), rises
        b_el = [0, 0.25, 0.5, 0.75, 1.0, 1.25, 1.5, 1.75]  # rises in parallel with TestA

        def synth_snap(ts, electric):
            return {"online": True, "updated_at": ts, "aircon": {
                "operation": True, "mode": "cool", "fan": "auto",
                "compressor_running": True, "indoor_temp": 22.0,
                "target_temp": 22.0, "electric": electric,
            }}

        now = time.time()
        base_old = int((now - 3 * 3600) // 3600) * 3600
        base_new = int((now - 3600) // 3600) * 3600
        for t_base in (base_old, base_new):
            for i in range(8):
                ts = t_base + i * 60
                store.record("TestA", synth_snap(ts, a_el[i]))
                store.record("TestB", synth_snap(ts, b_el[i]))
        # parallel rises count once per group -> 7 x 0.25 kWh per set,
        # two sets -> 3.5 kWh (a naive per-unit sum would give 6.5)
        # bucket pinned: this checks the RAW-sample path (auto would pick
        # 1 h for a 24 h span and read the hourly table, empty at this point)
        s24 = store.stats(None, now - 24 * 3600, now, group_of, 20.0, bucket=600)
        kwh24 = sum(s24["totals"]["kwh"].values())
        check("raw stats: dedup energy ~3.5 kWh", abs(kwh24 - 3.5) < 0.01, str(kwh24))
        check("raw stats: on-time per unit", all(
            abs(s24["totals"]["on_seconds"][n] - 840) < 1 for n in ("TestA", "TestB")),
            str(s24["totals"]["on_seconds"]))
        check("raw stats: runs counted on counter reset",
              s24["totals"]["runs"].get("TestA") == 2 and s24["totals"]["runs"].get("TestB") == 0,
              str(s24["totals"]["runs"]))
        check("raw stats: both units reported energy",
              set(s24["totals"]["energy_reported"]) == {"TestA", "TestB"})
        store._set_meta("last_rollup", str(int(base_old / 3600) - 1))
        n_hours = store.rollup(group_of, 20.0)
        check("rollup processed hours", n_hours >= 3, str(n_hours))
        s72 = store.stats(None, now - 72 * 3600, now, group_of, 20.0, bucket=3600)
        kwh72 = sum(s72["totals"]["kwh"].values())
        check("hourly stats: dedup energy ~3.5 kWh", abs(kwh72 - 3.5) < 0.01, str(kwh72))

        print("\nStatistics (API):")
        async with session.get(f"{base}/api/stats?range=24h") as r:
            data = await r.json()
            check("GET /api/stats 24h -> 200", r.status == 200, str(r.status))
            check("24 h preset auto bucket = 1 h", data.get("bucket_seconds") == 3600,
                  str(data.get("bucket_seconds")))
            check("stats groups include Outside 1",
                  data.get("groups", {}).get("Outside 1") == ["TestA", "TestB"], str(data.get("groups")))
            kwh_api = sum(e["kwh"] for e in data.get("energy", []))
            check("API energy ~3.5 kWh (24 h preset, hourly path)", abs(kwh_api - 3.5) < 0.01, str(kwh_api))
            mode_kwh = sum(v for e in data.get("energy", []) for v in (e.get("modes") or {}).values())
            check("API energy carries mode split", abs(mode_kwh - 3.5) < 0.01, str(mode_kwh))
        async with session.get(f"{base}/api/stats?range=7d&units=TestA") as r:
            data = await r.json()
            check("stats single unit -> its group only",
                  data.get("groups") == {"Outside 1": ["TestA"]}, str(data.get("groups")))
        async with session.get(f"{base}/api/stats?range=banana") as r:
            check("stats bad range -> 400", r.status == 400)
        async with session.get(f"{base}/api/stats?range=7d&units=Nope") as r:
            check("stats unknown unit -> 404", r.status == 404)
        async with session.get(f"{base}/api/stats?range=7d") as r:
            data = await r.json()
            check("7 d preset auto bucket = 1 day", data.get("bucket_seconds") == 86400,
                  str(data.get("bucket_seconds")))
            kwh_api7 = sum(e["kwh"] for e in data.get("energy", []))
            check("API energy ~3.5 kWh (7 d preset, hourly path)", abs(kwh_api7 - 3.5) < 0.01, str(kwh_api7))
            mode_kwh7 = sum(v for e in data.get("energy", []) for v in (e.get("modes") or {}).values())
            check("API energy modes (hourly path)", abs(mode_kwh7 - 3.5) < 0.01, str(mode_kwh7))

        print("\nStatistics (custom ranges & granularity):")
        h5 = int(now - 5 * 3600)
        async with session.get(f"{base}/api/stats?range=custom&start={h5}&end={int(now)}") as r:
            data = await r.json()
            check("custom range -> 200", r.status == 200, str(r.status))
            check("custom range: auto bucket = 10 min (5 h span)", data.get("bucket_seconds") == 600)
            check("custom range: covers requested window",
                  data["to"] - data["from"] >= 5 * 3600 - 600, str(data["to"] - data["from"]))
            kwh_custom = sum(e["kwh"] for e in data.get("energy", []))
            check("custom range: raw path energy ~3.5 kWh", abs(kwh_custom - 3.5) < 0.01, str(kwh_custom))
        async with session.get(f"{base}/api/stats?range=7d&bucket=604800") as r:
            data = await r.json()
            check("manual weekly bucket honoured", data.get("bucket_seconds") == 604800)
            check("weekly buckets align to Monday",
                  (data.get("from", 0) - 4 * 86400) % 604800 == 0, str(data.get("from")))
        async with session.get(f"{base}/api/stats?range=7d&bucket=86400") as r:
            data = await r.json()
            check("manual daily bucket honoured", data.get("bucket_seconds") == 86400)
            kwh_day = sum(e["kwh"] for e in data.get("energy", []))
            check("daily bucket: hourly path energy ~3.5 kWh", abs(kwh_day - 3.5) < 0.01, str(kwh_day))
        async with session.get(f"{base}/api/stats?range=30d") as r:
            data = await r.json()
            check("auto skips 3 h: 30 d range -> daily buckets",
                  data.get("bucket_seconds") == 86400, str(data.get("bucket_seconds")))
        async with session.get(
            f"{base}/api/stats?range=custom&start={int(now - 40 * 86400)}&end={int(now)}&bucket=600"
        ) as r:
            data = await r.json()
            check("10-min bucket clamped to 1 h beyond raw retention",
                  data.get("bucket_seconds") == 3600, str(data.get("bucket_seconds")))
        async with session.get(
            f"{base}/api/stats?range=custom&start={int(now - 900 * 86400)}&end={int(now)}"
        ) as r:
            data = await r.json()
            check("start before retention -> clamped_from flag", data.get("clamped_from") is True)
        async with session.get(f"{base}/api/stats?range=custom") as r:
            check("custom without dates -> 400", r.status == 400)
        async with session.get(f"{base}/api/stats?range=custom&start={int(now)}&end={int(now - 3600)}") as r:
            check("custom start >= end -> 400", r.status == 400)
        async with session.get(f"{base}/api/stats?range=7d&bucket=abc") as r:
            check("invalid bucket -> 400", r.status == 400)
        async with session.get(f"{base}/api/stats?range=7d&bucket=999") as r:
            check("unknown bucket -> 400", r.status == 400)

        async with session.get(f"{base}/vendor/chart.umd.min.js") as r:
            body = await r.text()
            check("vendor chart.js served",
                  r.status == 200 and len(body) > 100000 and "javascript" in r.headers.get("Content-Type", ""))

        print("\nPricing & costs:")
        from datetime import date, timedelta

        async with session.get(f"{base}/api/pricing") as r:
            pr = await r.json()
            check("GET /api/pricing -> 200, empty schedule", r.status == 200 and pr["rates"] == [], str(pr))
            check("pricing reports has_history", pr.get("has_history") is True)
        today = date.today().isoformat()
        tomorrow = (date.today() + timedelta(days=1)).isoformat()
        async with session.put(f"{base}/api/pricing", json={"rates": [
                {"rate": 0.3, "start": "2026-01-01", "end": "2026-06-01"},
                {"rate": 0.4, "start": "2026-05-01"}]}) as r:
            check("overlapping periods -> 400", r.status == 400)
        async with session.put(f"{base}/api/pricing", json={"rates": [
                {"rate": 0.4, "start": "not-a-date"}]}) as r:
            check("invalid start date -> 400", r.status == 400)
        async with session.put(f"{base}/api/pricing", json={"rates": [
                {"rate": 0, "start": today}]}) as r:
            check("zero rate -> 400", r.status == 400)
        async with session.put(f"{base}/api/pricing", json={"rates": [
                {"rate": 0.4, "start": "2026-05-01", "end": "2026-05-01"}]}) as r:
            check("end not after start -> 400", r.status == 400)
        async with session.put(f"{base}/api/pricing", json={"currency": "€", "rates": [
                {"rate": 0.4, "start": "2020-01-01"}]}) as r:
            pr = await r.json()
            check("valid schedule saved", r.status == 200 and len(pr["rates"]) == 1, str(pr))
        async with session.get(f"{base}/api/stats?range=24h") as r:
            data = await r.json()
            cost_sum = sum(e["cost"] for e in data.get("energy", []) if e.get("cost") is not None)
            check("stats rows carry cost (3.5 kWh x 0.40 = 1.40)", abs(cost_sum - 1.4) < 0.01, str(cost_sum))
            check("stats totals.cost", abs(data["totals"]["cost"].get("Outside 1", 0) - 1.4) < 0.01,
                  str(data["totals"]["cost"]))
            check("stats pricing flag", data.get("pricing", {}).get("priced") is True)
        # a price starting in the future must NOT price earlier data ...
        async with session.put(f"{base}/api/pricing", json={"apply_to_history": False, "rates": [
                {"rate": 0.4, "start": tomorrow}]}) as r:
            check("future-only schedule saved", r.status == 200)
        async with session.get(f"{base}/api/stats?range=24h") as r:
            data = await r.json()
            check("no cost before first start (apply_to_history off)",
                  all(e.get("cost") is None for e in data.get("energy", [])) and not data["totals"]["cost"],
                  str(data["totals"]["cost"]))
        # ... unless the user opted in via the first-price modal choice
        async with session.put(f"{base}/api/pricing", json={"apply_to_history": True, "rates": [
                {"rate": 0.4, "start": tomorrow}]}) as r:
            check("apply_to_history flip saved", r.status == 200)
        async with session.get(f"{base}/api/stats?range=24h") as r:
            data = await r.json()
            cost_sum2 = sum(e["cost"] for e in data.get("energy", []) if e.get("cost") is not None)
            check("apply_to_history prices past data", abs(cost_sum2 - 1.4) < 0.01, str(cost_sum2))
        async with session.get(f"{base}/api/costs") as r:
            cd = await r.json()
            g = cd.get("groups", {}).get("Outside 1", {})
            check("costs: priced + group total (3.5 kWh x 0.40)",
                  cd.get("priced") is True and abs(g.get("cost", 0) - 1.4) < 0.01 and abs(g.get("kwh", 0) - 3.5) < 0.01,
                  str(cd))
        # config round-trip: the schedule must survive save_config/load_config
        reloaded = load_config(SMOKE_CONFIG)
        check("pricing survives config round-trip",
              len(reloaded.pricing.rates) == 1 and reloaded.pricing.rates[0].rate == 0.4
              and reloaded.pricing.rates[0].start == tomorrow and reloaded.pricing.apply_to_history,
              str(reloaded.pricing))
        async with session.put(f"{base}/api/pricing", json={"rates": []}) as r:
            pr = await r.json()
            check("clearing prices resets apply_to_history",
                  r.status == 200 and pr["rates"] == [] and pr["apply_to_history"] is False)
        async with session.get(f"{base}/api/costs") as r:
            cd = await r.json()
            check("costs unpriced when no prices set", cd.get("priced") is False and cd.get("groups") == {})

        print("\nAuth: password change + session invalidation:")
        async with session.post(f"{base}/api/password", json={"password": "short", "confirm": "short"}) as r:
            check("password too short -> 400", r.status == 400)
        async with session.post(f"{base}/api/password",
                                json={"password": "newpass123", "confirm": "other123"}) as r:
            check("password mismatch -> 400", r.status == 400)
        async with session.post(f"{base}/api/password",
                                json={"password": "newpass123", "confirm": "newpass123"}) as r:
            check("password change -> 200", r.status == 200, str(r.status))
        check("new password written to config.yaml",
              'password: "newpass123"' in SMOKE_CONFIG.read_text(encoding="utf-8"))
        async with aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar(unsafe=True)) as anon:
            async with anon.get(f"{base}/api/state") as r:
                check("old sessions invalidated -> 401", r.status == 401, str(r.status))
            async with anon.post(f"{base}/login", data={"password": "newpass123"},
                                 allow_redirects=False) as r:
                check("login with new password -> 303", r.status == 303)
            async with anon.get(f"{base}/api/state") as r:
                d = await r.json()
                check("auth source now config", d.get("auth", {}).get("source") == "config")
            async with anon.get(f"{base}/api/auth/onetime") as r:
                check("one-time endpoint 404 once own password set", r.status == 404)

        print("\nConfig save durability (in-place write + backup):")
        # Saving must NOT use temp-file+rename: config.yaml is a single-file
        # bind mount on the NAS (rename over it = EBUSY) and its folder may be
        # unwritable for the app user. In-place write + a backup in data/ +
        # parse-verification is the crash-safe replacement.
        import tempfile
        import airco.config as cfg_mod

        with tempfile.TemporaryDirectory() as td:
            tdp = Path(td)
            cfg_file = tdp / "config.yaml"
            cfg_file.write_text("home:\n  name: OldName\n  pin: '11111111'\n", encoding="utf-8")
            test_cfg = Config(home_name="NewName", pin="22222222", path=cfg_file)
            cfg_mod.save_config(test_cfg)
            check("in-place save: no temp file left", not (tdp / "config.yaml.tmp").exists())
            check("in-place save: contents updated", "NewName" in cfg_file.read_text(encoding="utf-8"))
            bak = cfg_mod._config_backup_path(cfg_file)
            check("backup holds previous contents", bak.exists() and "OldName" in bak.read_text(encoding="utf-8"))
            check("saved config re-parses", cfg_mod.load_config(cfg_file).home_name == "NewName")
            # a crash-corrupted LIVE config must recover from the backup
            orig_root = cfg_mod.ROOT_DIR
            try:
                cfg_mod.ROOT_DIR = tdp
                cfg_file.write_text(": : : broken [[[\n", encoding="utf-8")
                recovered = cfg_mod.load_config()  # default path = tdp/config.yaml
                check("corrupt live config recovers from backup",
                      recovered.home_name == "OldName", recovered.home_name)
            finally:
                cfg_mod.ROOT_DIR = orig_root

        print("\nHistory fallback (unwritable path):")
        blocker = Path(__file__).parent / "smoke_blocker_file"
        blocker.write_text("x", encoding="utf-8")
        try:
            bad = HistoryStore(blocker / "sub" / "history.db")  # parent is a file
            check("history degrades instead of crashing", bad.degraded)
            t = time.time()
            for ts, el in ((t, 0.25), (t + 60, 0.5)):
                bad.record("FbUnit", {"online": True, "updated_at": ts, "aircon": {
                    "operation": True, "mode": "cool", "fan": "auto",
                    "compressor_running": True, "indoor_temp": 22.0,
                    "target_temp": 22.0, "electric": el}})
            fb = bad.stats(["FbUnit"], t - 3600, t + 3600, {"FbUnit": ""}, 20.0)
            kwh_fb = sum(fb["totals"]["kwh"].values())
            check("fallback store records + queries", abs(kwh_fb - 0.25) < 0.001, str(kwh_fb))
            bad.close()
            if bad.degraded and bad.db_path.name != ":memory:":
                bad.db_path.unlink(missing_ok=True)
        finally:
            blocker.unlink(missing_ok=True)

    server.should_exit = True
    await serve_task
    await homekit.stop()
    await manager.stop()
    # clean up smoke state files (auth artifacts live in the shared data dir)
    (Path(__file__).parent / "smoke_homekit.state").unlink(missing_ok=True)
    (DATA_DIR / "web_password").unlink(missing_ok=True)
    (DATA_DIR / "session_secret").unlink(missing_ok=True)
    SMOKE_CONFIG.unlink(missing_ok=True)
    SMOKE_KNOWN.unlink(missing_ok=True)
    for suffix in ("", "-wal", "-shm"):
        SMOKE_DB.with_name(SMOKE_DB.name + suffix).unlink(missing_ok=True)
    # config backups land in <config dir>/data/ — for SMOKE_CONFIG that is
    # scripts/data/; remove it so the test leaves no trace
    smoke_data = Path(__file__).parent / "data"
    (smoke_data / "config.yaml.bak").unlink(missing_ok=True)
    try:
        smoke_data.rmdir()
    except OSError:
        pass

    print("\n" + ("ALL CHECKS PASSED" if not FAILURES else f"FAILURES: {FAILURES}"))
    raise SystemExit(1 if FAILURES else 0)


if __name__ == "__main__":
    asyncio.run(main())
