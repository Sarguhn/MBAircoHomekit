"""Verify connectivity and control of WF-RAC aircon modules.

Usage:
  python scripts/verify.py                  # verify every unit from config.yaml
  python scripts/verify.py 192.168.1.50     # verify one host instead
  python scripts/verify.py --write-test     # also send current settings back (idempotent)
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import aiohttp  # noqa: E402
from pywfrac import (  # noqa: E402
    AirconCommands,
    Repository,
    WfRacAccountTableFullError,
    WfRacError,
)

from airco.config import load_config, load_identity  # noqa: E402


def print_status(a) -> None:
    print(f"    operation        : {'ON' if a.Operation else 'off'}")
    print(f"    mode             : {a.OperationMode}")
    print(f"    fan              : {a.AirFlow}")
    print(f"    setpoint         : {a.PresetTemp} C")
    print(f"    indoor temp      : {a.IndoorTemp} C")
    print(f"    outdoor temp     : {a.OutdoorTemp} C")
    if a.IndoorHumidity is not None:
        print(f"    humidity         : {a.IndoorHumidity} %")
    print(f"    swing (V/LR)     : {a.WindDirectionUD} / {a.WindDirectionLR}")
    print(f"    error code       : {a.ErrorCode or 'none'}")
    print(f"    compressor       : {'running' if a.CompressorRunning else 'stopped'}")


async def verify_host(session, host, port, time_zone, write_test) -> bool:
    operator_id, device_id = load_identity()
    repo = Repository(
        session,
        hostname=host,
        port=port,
        operator_id=operator_id,
        device_id=device_id,
        time_zone=time_zone,
    )
    print(f"  [{host}] device info")
    info = await repo.get_info()
    print(f"    airconId         : {info.get('airconId')}")
    print(f"    macAddress       : {info.get('macAddress')}")

    status = await repo.async_get_status(info["airconId"])
    repo.detect_account_management(status)
    fw = status.firmware
    print(f"  [{host}] firmware      : type={getattr(fw, 'firm_type', '?')} mcu={getattr(fw, 'mcu', '?')} wireless={getattr(fw, 'wireless', '?')}")
    print(f"  [{host}] http/https    : {repo.method}")
    print(f"  [{host}] current state :")
    print_status(status.aircon)

    try:
        await repo.async_register(info["airconId"], time_zone)
        print(f"  [{host}] operator registration : OK")
    except WfRacAccountTableFullError:
        print(f"  [{host}] operator registration : FAILED — module operator table is full "
              "(free a slot via the Smart M-Air app, then re-run)")
        return False
    except WfRacError as exc:
        print(f"  [{host}] operator registration : FAILED — {exc}")
        return False

    if write_test:
        a = status.aircon
        if not a.Operation:
            print(f"  [{host}] write test         : skipped (unit is off — turn it on and re-run, "
                  "or use the web UI)")
        else:
            params = {
                AirconCommands.OperationMode: a.OperationMode,
                AirconCommands.AirFlow: a.AirFlow,
                AirconCommands.PresetTemp: a.PresetTemp,
            }
            await repo.async_send_command(info["airconId"], a, params)
            print(f"  [{host}] write test         : OK (current settings sent back, idempotent)")
    return True


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("host", nargs="?", help="single host to verify (default: all units from config.yaml)")
    parser.add_argument("--write-test", action="store_true", help="send current settings back after reading")
    args = parser.parse_args()

    config = load_config()
    targets = [(args.host, 51443)] if args.host else [(u.host, u.port) for u in config.units]
    if not targets:
        print("Nothing to verify: no hosts given and config.yaml has no units.")
        raise SystemExit(1)

    failures = 0
    async with aiohttp.ClientSession() as session:
        for host, port in targets:
            print(f"\n=== {host}:{port} ===")
            try:
                ok = await verify_host(session, host, port, config.time_zone, args.write_test)
            except (WfRacError, OSError) as exc:
                ok = False
                print(f"  [{host}] FAILED — {exc}")
            if not ok:
                failures += 1
            await asyncio.sleep(1.1)  # stay under the module's 1 request/second limit

    print(f"\n{len(targets) - failures}/{len(targets)} unit(s) verified OK.")
    raise SystemExit(1 if failures else 0)


if __name__ == "__main__":
    asyncio.run(main())