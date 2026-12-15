"""One aircon unit behind its WF-RAC WiFi module.

Wraps a :class:`pywfrac.Repository` with state caching, online tracking and
batched command application. All pywfrac rate limiting (1 request/second)
and the module's 60-second write-lock handling live inside the repository.
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from typing import Any

import aiohttp
from pywfrac import (
    Aircon,
    AirconCommands,
    AirFlow,
    OperationMode,
    Repository,
    WfRacAccountTableFullError,
    WfRacConnectionError,
    WfRacError,
    describe_error_code,
)

from .config import UnitConfig

LOGGER = logging.getLogger(__name__)

MODES: dict[str, OperationMode] = {
    "auto": OperationMode.AUTO,
    "cool": OperationMode.COOL,
    "heat": OperationMode.HEAT,
    "fan": OperationMode.FAN,
    "dry": OperationMode.DRY,
}
_MODE_NAMES = {int(m): n for n, m in MODES.items()}

FANS: dict[str, AirFlow] = {
    "auto": AirFlow.AUTO,
    "quiet": AirFlow.QUIET,
    "low": AirFlow.LOW,
    "medium": AirFlow.MEDIUM,
    "high": AirFlow.HIGH,
}
_FAN_NAMES = {int(f): n for n, f in FANS.items()}

# swing values accepted from the web UI / HomeKit translation layer
_SWING_UD = {"auto": 0, "1": 1, "2": 2, "3": 3, "4": 4}
_SWING_LR = {"auto": 0, **{str(i): i for i in range(1, 8)}}

_REREGISTER_AFTER = 600.0  # retry a failed operator registration every 10 min


def translate_changes(changes: dict[str, Any]) -> dict[Any, Any]:
    """Map friendly change names to ``{AirconCommands: value}`` params."""
    params: dict[Any, Any] = {}
    if "power" in changes:
        params[AirconCommands.Operation] = bool(changes["power"])
    if "mode" in changes:
        mode = changes["mode"]
        if mode not in MODES:
            raise ValueError(f"unknown mode {mode!r}")
        params[AirconCommands.OperationMode] = int(MODES[mode])
    if "target_temp" in changes:
        params[AirconCommands.PresetTemp] = float(changes["target_temp"])
    if "fan" in changes:
        fan = changes["fan"]
        if fan not in FANS:
            raise ValueError(f"unknown fan {fan!r}")
        params[AirconCommands.AirFlow] = int(FANS[fan])
    if "swing_vertical" in changes:
        val = str(changes["swing_vertical"]).lower()
        if val not in _SWING_UD:
            raise ValueError(f"unknown swing_vertical {val!r}")
        params[AirconCommands.WindDirectionUD] = _SWING_UD[val]
    if "swing_horizontal" in changes:
        val = str(changes["swing_horizontal"]).lower()
        if val not in _SWING_LR:
            raise ValueError(f"unknown swing_horizontal {val!r}")
        params[AirconCommands.WindDirectionLR] = _SWING_LR[val]
    if not params:
        raise ValueError("empty change set")
    return params


class AirconUnit:
    """A single unit with cached state and a command lock."""

    OFFLINE_AFTER = 3  # consecutive connection failures before marking offline

    def __init__(
        self,
        cfg: UnitConfig,
        session: aiohttp.ClientSession,
        operator_id: str,
        device_id: str,
        time_zone: str,
    ) -> None:
        self.name = cfg.name
        self._cfg = cfg
        self.host = cfg.host
        self.port = cfg.port
        self.indoor_temp_offset = cfg.indoor_temp_offset
        self._repo = Repository(
            session,
            hostname=cfg.host,
            port=cfg.port,
            operator_id=operator_id,
            device_id=device_id,
            time_zone=time_zone,
        )
        self._airco_id: str | None = None
        self._latest: Aircon | None = None
        self._firmware: dict | None = None
        self._expires: int | None = None
        self._lock = asyncio.Lock()
        self._consecutive_failures = 0
        self._last_register_try = 0.0
        self.online = False
        self.registered = False
        self.error: str | None = None
        self.updated_at: float | None = None

    @property
    def airco_id(self) -> str | None:
        return self._airco_id

    @property
    def config(self) -> UnitConfig:
        return self._cfg

    def set_name(self, name: str) -> None:
        self.name = name

    def set_offset(self, offset: float) -> None:
        self._cfg.indoor_temp_offset = offset
        self.indoor_temp_offset = offset

    def reconfigure(self, cfg: UnitConfig) -> None:
        """Point the unit at a new host/port (or update mac/offset) and reset caches."""
        self._cfg = cfg
        self.host = cfg.host
        self.port = cfg.port
        self.indoor_temp_offset = cfg.indoor_temp_offset
        self.name = cfg.name
        self._repo = Repository(
            self._repo._session,
            hostname=cfg.host,
            port=cfg.port,
            operator_id=self._repo._operator_id,
            device_id=self._repo._device_id,
            time_zone=self._repo._time_zone,
        )
        self._airco_id = None
        self._latest = None
        self._firmware = None
        self.registered = False
        self.online = False
        self.error = None

    async def connect(self) -> None:
        """Identify the unit, detect its account-management format and register."""
        info = await self._repo.get_info()
        self._airco_id = info.get("airconId")
        status = await self._repo.async_get_status(self._airco_id)
        self._repo.detect_account_management(status)
        self._latest = status.aircon
        self._firmware = _firmware_dict(status.firmware)
        self._expires = status.expires
        self.online = True
        self._consecutive_failures = 0
        self.error = None
        await self._try_register(force=True)

    async def _try_register(self, force: bool = False) -> None:
        if not force and time.time() - self._last_register_try < _REREGISTER_AFTER:
            return
        self._last_register_try = time.time()
        try:
            await self._repo.async_register(self._airco_id, self._repo._time_zone)
            self.registered = True
            LOGGER.info("[%s] operator registered", self.name)
        except WfRacAccountTableFullError as exc:
            self.registered = False
            self.error = f"operator table full: {exc}"
            LOGGER.warning("[%s] operator table full, reads still work: %s", self.name, exc)
        except WfRacError as exc:
            self.error = f"registration failed: {exc}"
            LOGGER.warning("[%s] registration failed: %s", self.name, exc)

    async def poll(self) -> dict:
        """Read current status and refresh the cache. Never raises."""
        if self._airco_id is None:
            return self.snapshot()  # never connected yet
        try:
            status = await self._repo.async_get_status(self._airco_id)
        except (WfRacConnectionError, OSError, asyncio.TimeoutError) as exc:
            self._consecutive_failures += 1
            if self._consecutive_failures >= self.OFFLINE_AFTER:
                if self.online:
                    LOGGER.warning("[%s] marked offline (%d failed polls)", self.name, self._consecutive_failures)
                self.online = False
            self.error = str(exc)
            return self.snapshot()
        except WfRacError as exc:
            self.error = str(exc)
            LOGGER.debug("[%s] poll refused: %s", self.name, exc)
            return self.snapshot()

        self._consecutive_failures = 0
        self.online = True
        self.error = None  # clear transient poll errors on success
        self._latest = status.aircon
        self._firmware = _firmware_dict(status.firmware)
        self._expires = status.expires
        self.updated_at = time.time()
        if not self.registered:
            await self._try_register()
        return self.snapshot()

    async def apply(self, changes: dict[str, Any]) -> dict:
        """Apply one batch of user changes as a single setAirconStat.

        Raises :class:`WfRacError` (or ValueError on bad input) on failure.
        """
        async with self._lock:
            if self._airco_id is None:
                await self.connect()  # self-heal; raises on failure
            base = self._latest
            if base is None:
                status = await self._repo.async_get_status(self._airco_id)
                base = status.aircon
            params = translate_changes(changes)
            LOGGER.debug("[%s] applying %s", self.name, params)
            result = await self._repo.async_send_command(self._airco_id, base, params)
            self._latest = result
            self.online = True
            self._consecutive_failures = 0
            self.error = None
            self.updated_at = time.time()
            return self.snapshot()

    def snapshot(self) -> dict:
        """JSON-serializable view of the unit's current state."""
        a = self._latest
        out: dict[str, Any] = {
            "name": self.name,
            "host": f"{self.host}:{self.port}",
            "outdoor_group": self._cfg.outdoor_group,
            "online": self.online,
            "registered": self.registered,
            "error": self.error,
            "updated_at": self.updated_at,
            "indoor_temp_offset": self.indoor_temp_offset,
            "firmware": self._firmware,
            "aircon": None,
        }
        if a is None:
            return out

        out["aircon"] = aircon_view(a)
        return out


def aircon_view(a: Aircon) -> dict:
    """JSON-serializable view of an Aircon state object (shared by unit + probe)."""
    mode = int(a.OperationMode) if a.OperationMode is not None else None
    fan = int(a.AirFlow) if a.AirFlow is not None else None
    ud = int(a.WindDirectionUD) if a.WindDirectionUD is not None else None
    lr = int(a.WindDirectionLR) if a.WindDirectionLR is not None else None

    setpoint_range = None
    if mode is not None and a.Capabilities is not None:
        try:
            setpoint_range = list(a.Capabilities.setpoint_range(OperationMode(mode)))
        except Exception:  # pragma: no cover - defensive
            setpoint_range = None

    return {
        "operation": bool(a.Operation),
        "mode": _MODE_NAMES.get(mode) if mode is not None else None,
        "mode_raw": mode,
        "fan": _FAN_NAMES.get(fan) if fan is not None else None,
        "fan_raw": fan,
        "target_temp": a.PresetTemp,
        "indoor_temp": a.IndoorTemp,
        "outdoor_temp": a.OutdoorTemp,
        "indoor_humidity": a.IndoorHumidity,
        # per-run energy counter reported by the unit (0.25 kWh steps, resets
        # at power-on, holds its last value while off); None = not reported
        "electric": a.Electric,
        "error_code": a.ErrorCode or None,
        "error_text": describe_error_code(a.ErrorCode) if a.ErrorCode else None,
        "compressor_running": bool(a.CompressorRunning),
        "swing_vertical": "auto" if ud == 0 else str(ud),
        "swing_horizontal": "auto" if lr == 0 else str(lr),
        "swing_horizontal_supported": bool(a.Capabilities.wind_direction_lr) if a.Capabilities else True,
        "setpoint_range": setpoint_range,
        "cool_hot_judge": bool(a.CoolHotJudge),
    }


async def probe_host(
    session: aiohttp.ClientSession, host: str, port: int = 51443
) -> dict:
    """Read-only probe of a module: identity + firmware + current state.

    Uses throwaway operator ids (reads need no registration, so no operator
    slot is consumed). Raises WfRacError/OSError when unreachable.
    """
    repo = Repository(
        session,
        hostname=host,
        port=port,
        operator_id=uuid.uuid4().hex,
        device_id=str(uuid.uuid4()),
        time_zone="UTC",
    )
    info = await repo.get_info()
    airco_id = info.get("airconId")
    status = await repo.async_get_status(airco_id)
    return {
        "host": host,
        "port": port,
        "mac": info.get("macAddress"),
        "aircon_id": airco_id,
        "method": repo.method,
        "firmware": _firmware_dict(status.firmware),
        "aircon": aircon_view(status.aircon),
    }


def _firmware_dict(firmware) -> dict | None:
    if firmware is None:
        return None
    return {
        "firm_type": getattr(firmware, "firm_type", None),
        "mcu": getattr(firmware, "mcu", None),
        "wireless": getattr(firmware, "wireless", None),
    }