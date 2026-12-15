"""HomeKit bridge: exposes each aircon unit to Apple Home / Siri.

Mapping follows the proven homebridge-mhi-wfrac plugin:
Thermostat + Fanv2 (+ optional HumidifierDehumidifier) per unit, under one
Bridge accessory. Setters dispatch to :class:`AircoManager` (coalesced);
``update()`` pushes cached device state into the characteristics.
"""

from __future__ import annotations

import asyncio
import logging

from pyhap.accessory import Accessory, Bridge
from pyhap.accessory_driver import AccessoryDriver
from pyhap.const import CATEGORY_AIR_CONDITIONER

from .config import DATA_DIR, Config
from .manager import AircoManager

LOGGER = logging.getLogger(__name__)

# HAP characteristic values (see resources/characteristics.json)
HC_OFF, HC_HEAT, HC_COOL, HC_AUTO = 0, 1, 2, 3
FAN_ACTIVE, FAN_INACTIVE = 1, 0
FAN_STATE_INACTIVE, FAN_STATE_IDLE, FAN_STATE_BLOWING = 0, 1, 2
FAN_TARGET_MANUAL, FAN_TARGET_AUTO = 0, 1
DEHUM_INACTIVE, DEHUM_DEHUMIDIFYING = 0, 3
DEHUM_TARGET_DEHUMIDIFIER = 2

_FAN_SPEED_NAMES = {25: "quiet", 50: "low", 75: "medium", 100: "high"}


class AirconAccessory(Accessory):
    """One aircon unit: Thermostat + Fanv2 + Dehumidifier services."""

    category = CATEGORY_AIR_CONDITIONER

    def __init__(
        self,
        driver: AccessoryDriver,
        display_name: str,
        unit_name: str,
        manager: AircoManager,
        indoor_temp_offset: float = 0.0,
    ) -> None:
        super().__init__(driver, display_name)
        self._unit_name = unit_name
        self._manager = manager
        self._offset = indoor_temp_offset
        self._latest: dict | None = None
        loader = driver.loader

        # --- Thermostat -----------------------------------------------------
        self.thermostat = loader.get_service("Thermostat")
        self.char_current_temp = self.thermostat.get_characteristic("CurrentTemperature")
        self.char_current_hc = self.thermostat.get_characteristic("CurrentHeatingCoolingState")
        self.char_target_hc = self.thermostat.configure_char(
            "TargetHeatingCoolingState", setter_callback=self._set_target_hc
        )
        self.char_target_temp = self.thermostat.configure_char(
            "TargetTemperature",
            properties={"minValue": 18, "maxValue": 30, "minStep": 0.5},
            setter_callback=self._set_target_temp,
        )
        self.thermostat.get_characteristic("TemperatureDisplayUnits").set_value(
            0, should_notify=False
        )  # Celsius
        self.add_service(self.thermostat)

        # --- Fanv2 -----------------------------------------------------------
        self.fan = loader.get_service("Fanv2")
        self.fan.add_characteristic(loader.get_char("RotationSpeed"))
        self.fan.add_characteristic(loader.get_char("CurrentFanState"))
        self.fan.add_characteristic(loader.get_char("TargetFanState"))
        self.char_fan_active = self.fan.configure_char("Active", setter_callback=self._set_fan_active)
        self.char_rotation_speed = self.fan.configure_char(
            "RotationSpeed",
            properties={"minValue": 0, "maxValue": 100, "minStep": 25},
            setter_callback=self._set_rotation_speed,
        )
        self.char_fan_state = self.fan.get_characteristic("CurrentFanState")
        self.char_fan_target = self.fan.configure_char(
            "TargetFanState", setter_callback=self._set_fan_target
        )
        self.add_service(self.fan)

        # --- HumidifierDehumidifier (dry mode) --------------------------------
        self.dehumidifier = loader.get_service("HumidifierDehumidifier")
        self.char_dehum_active = self.dehumidifier.configure_char(
            "Active", setter_callback=self._set_dehum_active
        )
        self.char_dehum_state = self.dehumidifier.get_characteristic("CurrentHumidifierDehumidifierState")
        self.char_dehum_target = self.dehumidifier.configure_char(
            "TargetHumidifierDehumidifierState",
            valid_values={"Dehumidifier": DEHUM_TARGET_DEHUMIDIFIER},
        )
        self.char_dehum_humidity = self.dehumidifier.get_characteristic("CurrentRelativeHumidity")
        self.add_service(self.dehumidifier)

        self.set_info_service(
            manufacturer="Mitsubishi Heavy Industries",
            model="WF-RAC",
            serial_number=unit_name,
        )

    @property
    def available(self) -> bool:
        return self._manager.is_online(self._unit_name)

    # ------------------------------------------------------------ management

    def set_unit_name(self, name: str) -> None:
        """Rename the accessory; pushes the new name to paired Home apps."""
        self._unit_name = name
        self.display_name = name
        try:
            info = self.get_service("AccessoryInformation")
            info.get_characteristic("Name").set_value(name)
        except Exception:  # pragma: no cover - defensive
            LOGGER.debug("could not update Name characteristic", exc_info=True)

    def set_offset(self, offset: float) -> None:
        self._offset = offset

    # --------------------------------------------------------------- setters

    def _send(self, changes: dict) -> None:
        self._manager.request_command(self._unit_name, changes)

    def _set_target_hc(self, value) -> None:
        if value == HC_OFF:
            self._send({"power": False})
        elif value == HC_HEAT:
            self._send({"power": True, "mode": "heat"})
        elif value == HC_COOL:
            self._send({"power": True, "mode": "cool"})
        else:  # AUTO
            self._send({"power": True, "mode": "auto", "fan": "auto"})

    def _set_target_temp(self, value) -> None:
        self._send({"target_temp": float(value)})

    def _set_fan_active(self, value) -> None:
        a = self._latest or {}
        if value == FAN_ACTIVE:
            if a.get("operation"):
                self._send({"fan": "auto"})
            else:  # unit off -> standalone fan mode
                self._send({"power": True, "mode": "fan"})
        else:  # INACTIVE
            if a.get("mode") == "fan":
                self._send({"power": False})
            else:
                self._send({"fan": "auto"})

    def _set_rotation_speed(self, value) -> None:
        speed = int(value)
        step = min(100, max(25, round(speed / 25) * 25))
        changes: dict = {"fan": _FAN_SPEED_NAMES[step] if step else "auto"}
        if not (self._latest or {}).get("operation"):
            changes.update({"power": True, "mode": "fan"})
        self._send(changes)

    def _set_fan_target(self, value) -> None:
        if value == FAN_TARGET_AUTO:
            self._send({"fan": "auto"})
        # MANUAL: nothing to do (auto fan is the only settable target here)

    def _set_dehum_active(self, value) -> None:
        if value == FAN_ACTIVE:
            self._send({"power": True, "mode": "dry"})
        else:
            self._send({"mode": "auto"})  # leave power as-is (plugin behaviour)

    # ---------------------------------------------------------------- updates

    def update(self, snapshot: dict) -> None:
        a = snapshot.get("aircon")
        if a is None:
            return
        self._latest = a

        indoor = a.get("indoor_temp")
        if indoor is not None:
            self.char_current_temp.set_value(round(indoor + self._offset, 1))
        hum = a.get("indoor_humidity")
        self.char_dehum_humidity.set_value(hum if hum is not None else 0)

        mode = a.get("mode")
        if mode != "fan":
            target = a.get("target_temp")
            if target is not None:
                self.char_target_temp.set_value(min(30.0, max(18.0, round(target * 2) / 2)))

        if not a.get("operation"):
            cur_hc = tgt_hc = HC_OFF
            fan_active, fan_speed = FAN_INACTIVE, 0
            fan_state = FAN_STATE_INACTIVE
            fan_target = FAN_TARGET_AUTO
            dehum_active = dehum_state = DEHUM_INACTIVE
        else:
            fan_active = FAN_ACTIVE
            fan_raw = a.get("fan_raw") or 0
            fan_speed = max(0, fan_raw) * 25
            fan_state = FAN_STATE_IDLE if fan_raw == 0 else FAN_STATE_BLOWING
            fan_target = FAN_TARGET_AUTO if fan_raw == 0 else FAN_TARGET_MANUAL
            dehum_active = dehum_state = DEHUM_INACTIVE
            if mode == "auto":
                tgt_hc = HC_AUTO
                cur_hc = HC_HEAT if a.get("cool_hot_judge") else HC_COOL
            elif mode == "cool":
                tgt_hc = cur_hc = HC_COOL
            elif mode == "heat":
                tgt_hc = cur_hc = HC_HEAT
            elif mode == "fan":
                tgt_hc = cur_hc = HC_OFF
            elif mode == "dry":
                dehum_active, dehum_state = FAN_ACTIVE, DEHUM_DEHUMIDIFYING
                tgt_hc = HC_AUTO
                pt = a.get("target_temp")
                cur_hc = HC_COOL if (pt is not None and indoor is not None and pt < indoor) else HC_OFF
                fan_active, fan_speed = FAN_INACTIVE, 0
                fan_state = FAN_STATE_BLOWING
                fan_target = FAN_TARGET_AUTO

        self.char_current_hc.set_value(cur_hc)
        self.char_target_hc.set_value(tgt_hc)
        self.char_fan_active.set_value(fan_active)
        self.char_rotation_speed.set_value(fan_speed)
        self.char_fan_state.set_value(fan_state)
        self.char_fan_target.set_value(fan_target)
        self.char_dehum_active.set_value(dehum_active)
        self.char_dehum_state.set_value(dehum_state)
        self.char_dehum_target.set_value(DEHUM_TARGET_DEHUMIDIFIER)


class HomeKitBridge:
    """Owns the AccessoryDriver and keeps accessories in sync with the manager."""

    def __init__(
        self,
        config: Config,
        manager: AircoManager,
        persist_file: str | None = None,
        advertise: bool = True,
    ) -> None:
        self._config = config
        self._manager = manager
        self._persist_file = persist_file
        self._advertise = advertise
        self._driver: AccessoryDriver | None = None
        self._bridge: Bridge | None = None
        self._accessories: dict[str, AirconAccessory] = {}

    def build(self, loop: asyncio.AbstractEventLoop) -> None:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        self._driver = AccessoryDriver(
            port=self._config.homekit_port,
            persist_file=self._persist_file or str(DATA_DIR / "homekit.state"),
            pincode=self._config.pincode_bytes,
            loop=loop,
            advertise=self._advertise,
        )
        self._bridge = Bridge(self._driver, self._config.home_name)
        for ucfg in self._config.units:
            acc = AirconAccessory(
                self._driver,
                ucfg.name,
                ucfg.name,
                self._manager,
                indoor_temp_offset=ucfg.indoor_temp_offset,
            )
            self._accessories[ucfg.name] = acc
            self._bridge.add_accessory(acc)
        self._driver.add_accessory(self._bridge)
        self._manager.add_listener(self._on_state)
        LOGGER.info("HomeKit bridge built: %d accessory(s), pin %s", len(self._accessories), self.pin)

    async def start(self) -> None:
        await self._driver.async_start()

    async def stop(self) -> None:
        await self._driver.async_stop()

    # ---------------------------------------------------------- unit management

    def add_unit(self, ucfg) -> None:
        """Hot-add an accessory; config_changed() makes paired homes re-fetch."""
        if self._bridge is None or self._driver is None:
            return  # not built yet — build() picks up config.units
        if ucfg.name in self._accessories:
            return
        acc = AirconAccessory(
            self._driver,
            ucfg.name,
            ucfg.name,
            self._manager,
            indoor_temp_offset=ucfg.indoor_temp_offset,
        )
        self._accessories[ucfg.name] = acc
        self._bridge.add_accessory(acc)
        self._driver.config_changed()
        LOGGER.info("HomeKit: added accessory %r", ucfg.name)

    def remove_unit(self, name: str) -> None:
        acc = self._accessories.pop(name, None)
        if acc is None or self._bridge is None or self._driver is None:
            return
        self._bridge.accessories.pop(acc.aid, None)
        self._driver.config_changed()
        LOGGER.info("HomeKit: removed accessory %r", name)

    def rename_unit(self, old_name: str, new_name: str) -> None:
        acc = self._accessories.pop(old_name, None)
        if acc is None or self._driver is None:
            return
        acc.set_unit_name(new_name)
        self._accessories[new_name] = acc
        self._driver.config_changed()
        LOGGER.info("HomeKit: renamed accessory %r -> %r", old_name, new_name)

    def set_offset(self, name: str, offset: float) -> None:
        acc = self._accessories.get(name)
        if acc is not None:
            acc.set_offset(offset)

    def _on_state(self, state: dict) -> None:
        for unit_state in state.get("units", []):
            acc = self._accessories.get(unit_state.get("name"))
            if acc is not None:
                acc.update(unit_state)

    @property
    def paired(self) -> bool:
        return bool(self._driver and self._driver.state.paired)

    @property
    def pin(self) -> str:
        return self._driver.state.pincode.decode() if self._driver else ""

    @property
    def setup_payload(self) -> str:
        return self._bridge.xhm_uri() if self._bridge else ""