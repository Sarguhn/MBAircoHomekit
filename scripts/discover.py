"""Discover WF-RAC aircon modules on the LAN.

Usage:
  python scripts/discover.py                     # known-MAC registry + browse burst
  python scripts/discover.py aabbccddeeff ...  # resolve specific MACs directly (reliable)
  python scripts/discover.py 20                  # custom browse timeout in seconds
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from airco.discovery import KnownModules, resolve, resolve_many, scan  # noqa: E402


async def main() -> None:
    args = sys.argv[1:]
    results: list[dict] = []

    macs = [a for a in args if not a.isdigit()]
    timeouts = [int(a) for a in args if a.isdigit()]

    if macs:
        for mac in macs:
            for attempt in range(3):
                m = await resolve(mac, timeout=6)
                if m:
                    results.append(m)
                    break
                await asyncio.sleep(0.5)
            else:
                print(f"  {mac}: no response after 3 tries")
    else:
        # 1) targeted resolves of every MAC in the known-module registry
        known = KnownModules()
        if len(known):
            print(f"resolving {len(known)} known module MAC(s) directly…")
            resolved = await resolve_many(known.all(), timeout=5.0)
            for mac, info in resolved.items():
                if info:
                    results.append(info)
                else:
                    print(f"  {mac}: no response (offline or out of range)")
        # 2) browse burst for anything brand-new
        timeout = float(timeouts[0]) if timeouts else 10.0
        for attempt in range(1, 3):
            browsed = await scan(timeout)
            if browsed:
                seen = {r["name"].lower() for r in results}
                results.extend(m for m in browsed if m["name"].lower() not in seen)
                break
            print(f"browse attempt {attempt}: nothing new (these modules ignore browsing)")

    if not results:
        print(
            "No WF-RAC modules found. They answer targeted queries but browse poorly —\n"
            "try again, or pass known MAC addresses directly."
        )
        return

    print(f"Found {len(results)} module(s):\n")
    for m in results:
        addrs = ", ".join(m["addresses"]) or "?"
        print(f"  MAC/instance : {m['name']}")
        print(f"  address      : {addrs}")
        print(f"  port         : {m['port']}\n")
    print("Tip: reserve these addresses in your router's DHCP, then put the hosts")
    print("into config.yaml under `units:`.")
    print("\nJSON:", json.dumps(results))


if __name__ == "__main__":
    asyncio.run(main())