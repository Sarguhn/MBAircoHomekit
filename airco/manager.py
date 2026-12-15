"""Central state manager: owns the units, polls them, applies commands.

A single owner of every module connection keeps the WF-RAC write lock and
the 1-requests/second limit consistent no matter whether a command arrives
from the web UI or the HomeKit bridge. Rapid changes (e.g. several HomeKit
characteristic writes) are coalesced into one device write.

Units can be added/removed/renamed at runtime (management UI).
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Callable

import aiohttp
from pywfrac import WfRacError

from .config import Config, UnitConfig, load_identity
from .history import HistoryStore
from .unit import AirconUnit

LOGGER = logging.getLogger(__name__)

COALESCE_SECONDS = 0.4  # debounce window for coalescing rapid changes


class AircoManager:
    def __init__(self, config: Config, history: HistoryStore | None = None) -> None:
        self.config = config
        self.history = history
        self.units: dict[str, AirconUnit] = {}
        self._session: aiohttp.ClientSession | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._operator_id: str = ""
        self._poll_tasks: dict[str, asyncio.Task] = {}
        self._listeners: list[Callable[[dict], None]] = []
        self._ws_queues: set[asyncio.Queue] = set()
        self._pending: dict[str, dict[str, Any]] = {}
        self._flush_tasks: dict[str, asyncio.Task] = {}
        self._history_task: asyncio.Task | None = None

    @property
    def session(self) -> aiohttp.ClientSession:
        assert self._session is not None, "manager not started"
        return self._session

    # ------------------------------------------------------------------ setup

    async def start(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop
        self._operator_id, device_id = load_identity()
        self._device_id = device_id
        self._session = aiohttp.ClientSession()
        for ucfg in self.config.units:
            self._add_unit_internal(ucfg)
        if self.history is not None:
            self._history_task = asyncio.create_task(self._history_loop())
        LOGGER.info("manager started with %d unit(s)", len(self.units))

    async def stop(self) -> None:
        for task in list(self._poll_tasks.values()) + list(self._flush_tasks.values()):
            task.cancel()
        if self._history_task is not None:
            self._history_task.cancel()
        await asyncio.gather(
            *list(self._poll_tasks.values()), *list(self._flush_tasks.values()),
            *( [self._history_task] if self._history_task else [] ),
            return_exceptions=True,
        )
        self._poll_tasks.clear()
        self._flush_tasks.clear()
        if self.history is not None:
            self.history.close()
        if self._session is not None:
            await self._session.close()
            self._session = None

    # ------------------------------------------------------- unit management

    def _add_unit_internal(self, ucfg: UnitConfig) -> AirconUnit:
        unit = AirconUnit(
            ucfg, self._session, self._operator_id, self._device_id, self.config.time_zone
        )
        self.units[ucfg.name] = unit
        self._poll_tasks[ucfg.name] = asyncio.create_task(self._poll_loop(unit))
        return unit

    def add_unit(self, ucfg: UnitConfig) -> AirconUnit:
        """Hot-add a unit; the poll loop connects (and registers) it lazily."""
        if ucfg.name in self.units:
            raise ValueError(f"unit {ucfg.name!r} already exists")
        unit = self._add_unit_internal(ucfg)
        LOGGER.info("[%s] added (%s)", unit.name, unit.host)
        self._broadcast()
        return unit

    def remove_unit(self, name: str) -> None:
        """Hot-remove a unit and stop its tasks."""
        unit = self.units.pop(name, None)
        if unit is None:
            raise KeyError(f"unknown unit {name!r}")
        for tasks in (self._poll_tasks, self._flush_tasks):
            task = tasks.pop(name, None)
            if task is not None:
                task.cancel()
        self._pending.pop(name, None)
        self.config.units = [u for u in self.config.units if u.name != name]
        LOGGER.info("[%s] removed", name)
        self._broadcast()

    def rename_unit(self, old_name: str, new_name: str) -> AirconUnit:
        unit = self.units.pop(old_name)
        unit.set_name(new_name)
        self.units[new_name] = unit
        # re-key per-unit bookkeeping
        if old_name in self._poll_tasks:
            self._poll_tasks[new_name] = self._poll_tasks.pop(old_name)
        if old_name in self._flush_tasks:
            self._flush_tasks[new_name] = self._flush_tasks.pop(old_name)
        if old_name in self._pending:
            self._pending[new_name] = self._pending.pop(old_name)
        for ucfg in self.config.units:
            if ucfg.name == old_name:
                ucfg.name = new_name
        if self.history is not None:
            self.history.rename_unit(old_name, new_name)
        LOGGER.info("[%s] renamed to [%s]", old_name, new_name)
        self._broadcast()
        return unit

    # ------------------------------------------------------------------- state

    def state(self) -> dict:
        return {
            "home_name": self.config.home_name,
            "units": [unit.snapshot() for unit in self.units.values()],
        }

    def is_online(self, unit_name: str) -> bool:
        unit = self.units.get(unit_name)
        return bool(unit and unit.online)

    def add_listener(self, callback: Callable[[dict], None]) -> None:
        """Register a sync callback invoked with the full state on every change."""
        self._listeners.append(callback)

    def add_ws_client(self) -> asyncio.Queue:
        queue: asyncio.Queue = asyncio.Queue(maxsize=8)
        self._ws_queues.add(queue)
        return queue

    def remove_ws_client(self, queue: asyncio.Queue) -> None:
        self._ws_queues.discard(queue)

    def _broadcast(self) -> None:
        snap = self.state()
        for cb in list(self._listeners):
            try:
                cb(snap)
            except Exception:  # pragma: no cover - listener bugs must not break polling
                LOGGER.exception("state listener failed")
        for queue in list(self._ws_queues):
            try:
                queue.put_nowait(snap)
            except asyncio.QueueFull:
                pass  # slow client; drop the intermediate update

    # ------------------------------------------------------------------- polling

    async def _poll_loop(self, unit: AirconUnit) -> None:
        while True:
            try:
                if unit.airco_id is None:
                    # not connected yet (fresh add or reset): try a full connect
                    try:
                        await unit.connect()
                        LOGGER.info("[%s] connected (%s)", unit.name, unit.host)
                    except (WfRacError, OSError) as exc:
                        unit.error = f"connect failed: {exc}"
                        LOGGER.debug("[%s] connect failed: %s", unit.name, exc)
                else:
                    prev_ts = unit.updated_at
                    snap = await unit.poll()
                    if snap.get("updated_at") != prev_ts:
                        self._record_history(unit.name, snap)
                self._broadcast()
            except asyncio.CancelledError:
                raise
            except Exception:  # pragma: no cover - poll() should not raise
                LOGGER.exception("[%s] poll loop error", unit.name)
            await asyncio.sleep(self.config.poll_interval)

    # ---------------------------------------------------------------- history

    def _group_map(self) -> dict[str, str]:
        """unit name -> outdoor_group of the CURRENT config."""
        return {u.name: u.outdoor_group for u in self.config.units}

    def _record_history(self, unit_name: str, snap: dict) -> None:
        if self.history is not None:
            self.history.record(unit_name, snap)

    async def _history_loop(self) -> None:
        """Periodic rollup + prune; runs once immediately at startup."""
        assert self.history is not None
        while True:
            self.history.maintenance(self._group_map(), self.config.poll_interval)
            await asyncio.sleep(900)

    # ----------------------------------------------------------------- commands

    def request_command(self, unit_name: str, changes: dict[str, Any]) -> None:
        """Thread-safe sync entry point (HomeKit setters run on our loop)."""
        if unit_name not in self.units:
            raise KeyError(f"unknown unit {unit_name!r}")
        loop = self._loop
        if loop is None:
            raise RuntimeError("manager not started")
        loop.call_soon_threadsafe(self._queue_command, unit_name, dict(changes))

    async def apply_now(self, unit_name: str, changes: dict[str, Any]) -> dict:
        """Apply changes immediately (scripts / tests); returns the snapshot."""
        unit = self.units[unit_name]
        snap = await unit.apply(changes)
        self._broadcast()
        return snap

    def _queue_command(self, unit_name: str, changes: dict[str, Any]) -> None:
        merged = self._pending.setdefault(unit_name, {})
        merged.update(changes)
        task = self._flush_tasks.get(unit_name)
        if task is None or task.done():
            self._flush_tasks[unit_name] = self._loop.create_task(self._flush(unit_name))

    async def _flush(self, unit_name: str) -> None:
        await asyncio.sleep(COALESCE_SECONDS)
        while True:
            changes = self._pending.pop(unit_name, None)
            if not changes:
                return
            unit = self.units.get(unit_name)
            if unit is None:
                return  # unit removed while a command was in flight
            try:
                snap = await unit.apply(changes)
                self._record_history(unit_name, snap)
            except WfRacError as exc:
                unit.error = f"command failed: {exc}"
                LOGGER.warning("[%s] command %s failed: %s", unit_name, changes, exc)
            except ValueError as exc:
                unit.error = f"bad command: {exc}"
                LOGGER.warning("[%s] bad command %s: %s", unit_name, changes, exc)
            except asyncio.CancelledError:
                raise
            except Exception:  # pragma: no cover
                LOGGER.exception("[%s] command failed", unit_name)
            self._broadcast()