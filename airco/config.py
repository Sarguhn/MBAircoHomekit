"""Configuration loading/saving and persisted operator identity."""

from __future__ import annotations

import dataclasses
import json
import uuid
from pathlib import Path

import yaml

ROOT_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT_DIR / "data"


@dataclasses.dataclass
class UnitConfig:
    name: str
    host: str
    port: int = 51443
    indoor_temp_offset: float = 0.0
    mac: str = ""  # module MAC (from probe); used for duplicate detection
    # Free-text label of the outdoor unit this indoor unit shares (multi-split).
    # Units with the same label have their energy statistics deduplicated
    # (every running indoor unit's counter reports the WHOLE outdoor
    # consumption). Empty = solo system / not linked.
    outdoor_group: str = ""


@dataclasses.dataclass
class Config:
    home_name: str = "Airco"
    pin: str = "12345678"
    poll_interval: float = 20.0
    time_zone: str = "UTC"
    web_host: str = "0.0.0.0"
    web_port: int = 8090
    homekit_port: int = 51827
    web_password: str = ""  # web UI login; empty = no login. Env override: AIRCO_PASSWORD
    units: list[UnitConfig] = dataclasses.field(default_factory=list)
    path: Path = ROOT_DIR / "config.yaml"

    @property
    def pincode_bytes(self) -> bytes:
        """HomeKit pincode in the b"123-45-678" format pyhap expects."""
        d = self.pin
        return f"{d[:3]}-{d[3:5]}-{d[5:]}".encode()


_HEADER = """\
# Airco controller configuration
#
# Global settings are edited here by hand; units are managed from the web UI
# (this file is rewritten by the UI when units are added/renamed/removed).
#
# units: one entry per aircon unit (via its WF-RAC WiFi module).
#   name: shown in the web UI and as the HomeKit accessory name
#   host: IP address of the WF-RAC module (find it with `python scripts/discover.py`,
#         then give the module a DHCP reservation so this stays stable)
#   port: module API port (default 51443, almost certainly stays)
#   indoor_temp_offset: degrees ADDED to the reported indoor temperature in the
#         Home app (use a negative value if the sensor reads high, e.g. -2)
#   mac: module MAC address, filled in automatically when adding via the UI
#   outdoor_group: free-text label of the outdoor unit this indoor unit shares
#         (multi-split). Units with the same label get their energy statistics
#         deduplicated. Empty = solo system. Set in the Manage tab.
"""


def load_config(path: Path | None = None) -> Config:
    path = Path(path) if path else ROOT_DIR / "config.yaml"
    raw: dict = {}
    if path.exists():
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    home = raw.get("home") or {}
    web = raw.get("web") or {}
    homekit = raw.get("homekit") or {}
    units = []
    for u in raw.get("units") or []:
        if not u.get("host"):
            continue  # skip placeholder entries without a host
        units.append(
            UnitConfig(
                name=str(u.get("name") or f"Unit {len(units) + 1}"),
                host=str(u["host"]),
                port=int(u.get("port") or 51443),
                indoor_temp_offset=float(u.get("indoor_temp_offset") or 0.0),
                mac=str(u.get("mac") or ""),
                outdoor_group=str(u.get("outdoor_group") or ""),
            )
        )
    return Config(
        home_name=str(home.get("name") or "Airco"),
        pin=str(home.get("pin") or "12345678"),
        poll_interval=float(raw.get("poll_interval") or 20),
        time_zone=str(raw.get("time_zone") or "UTC"),
        web_host=str(web.get("host") or "0.0.0.0"),
        web_port=int(web.get("port") or 8090),
        homekit_port=int(homekit.get("port") or 51827),
        web_password=str(web.get("password") or ""),
        units=units,
        path=path,
    )


def save_config(config: Config, path: Path | None = None) -> None:
    """Write the config back to YAML, keeping global settings and unit list.

    Hand-written comments outside the units block are replaced by the standard
    header; unit fields survive a round-trip.
    """
    path = Path(path) if path else config.path
    lines = [_HEADER]
    lines.append("home:\n")
    lines.append(f'  name: "{config.home_name}"\n')
    lines.append(f'  pin: "{config.pin}"\n')
    lines.append(f"\npoll_interval: {config.poll_interval:g}\n")
    lines.append(f'time_zone: "{config.time_zone}"\n')
    lines.append("\nweb:\n")
    lines.append(f'  host: "{config.web_host}"\n')
    lines.append(f"  port: {config.web_port}\n")
    if config.web_password:
        lines.append(f'  password: "{config.web_password}"\n')
    lines.append("\nhomekit:\n")
    lines.append(f"  port: {config.homekit_port}\n")
    lines.append("\nunits:\n")
    if not config.units:
        lines.append("  []\n")
    for u in config.units:
        lines.append(f'  - name: "{u.name}"\n')
        lines.append(f'    host: "{u.host}"\n')
        lines.append(f"    port: {u.port}\n")
        lines.append(f"    indoor_temp_offset: {u.indoor_temp_offset:g}\n")
        if u.outdoor_group:
            lines.append(f'    outdoor_group: "{u.outdoor_group}"\n')
        if u.mac:
            lines.append(f'    mac: "{u.mac}"\n')
    tmp = path.with_suffix(".yaml.tmp")
    tmp.write_text("".join(lines), encoding="utf-8")
    tmp.replace(path)


def load_identity() -> tuple[str, str]:
    """Return (operator_id, device_id), generating and persisting on first run.

    The WF-RAC module keeps up to 4 operator slots; this install uses one
    identity registered on every unit. The Smart M-Air app keeps its own slot.
    """
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    path = DATA_DIR / "identity.json"
    if path.exists():
        data = json.loads(path.read_text(encoding="utf-8"))
        return data["operator_id"], data["device_id"]
    identity = {
        "operator_id": uuid.uuid4().hex,  # 32 chars (module allows <= 36)
        "device_id": str(uuid.uuid4()),  # 36 chars
    }
    path.write_text(json.dumps(identity, indent=2), encoding="utf-8")
    return identity["operator_id"], identity["device_id"]