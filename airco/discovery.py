"""mDNS discovery of WF-RAC WiFi modules (service ``_beaver._tcp``).

The instance name is the module MAC address without colons; the module
listens on port 51443 (http or https depending on firmware branch).

These modules have a half-compliant mDNS stack: they answer *targeted*
instance-name queries reliably but ignore general PTR browsing, and only
occasionally send unsolicited announcements (e.g. around their hourly WiFi
re-association). Discovery therefore combines:

* :class:`KnownModules` — an append-only registry of every MAC ever seen,
  resolved directly with :func:`resolve` (the reliable path), and
* :class:`PassiveWatcher` — a lifetime mDNS listener that records MACs from
  announcements, so brand-new modules get learned without browsing.
"""

from __future__ import annotations

import asyncio
import json
import logging
import threading
from pathlib import Path

from zeroconf import ServiceStateChange
from zeroconf.asyncio import AsyncServiceBrowser, AsyncZeroconf

LOGGER = logging.getLogger(__name__)

SERVICE_TYPE = "_beaver._tcp.local."
DATA_DIR = Path(__file__).resolve().parent.parent / "data"


class KnownModules:
    """Thread-safe, append-only registry of observed module MACs.

    Backed by ``data/known_macs.json`` (a JSON list, lowercase MACs without
    colons). MACs are added whenever we learn one — from a browse hit, a
    targeted resolve, a probe, or a configured unit — so later scans can
    resolve them directly instead of relying on browsing.
    """

    def __init__(self, path: Path | None = None) -> None:
        self._path = Path(path) if path else DATA_DIR / "known_macs.json"
        self._lock = threading.Lock()
        self._macs: set[str] = set()
        self._load()

    def _load(self) -> None:
        try:
            if self._path.exists():
                data = json.loads(self._path.read_text(encoding="utf-8"))
                self._macs = {str(m).strip().lower() for m in data if str(m).strip()}
        except (OSError, ValueError) as exc:
            LOGGER.warning("known-module registry unreadable (%s); starting empty", exc)

    def _save(self) -> None:
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._path.with_suffix(".tmp")
            tmp.write_text(json.dumps(sorted(self._macs), indent=2) + "\n", encoding="utf-8")
            tmp.replace(self._path)
        except OSError as exc:
            LOGGER.warning("could not save known-module registry: %s", exc)

    def add(self, mac: str) -> bool:
        """Record a MAC; returns ``True`` when it was newly observed."""
        mac = str(mac).strip().lower()
        if not mac:
            return False
        with self._lock:
            if mac in self._macs:
                return False
            self._macs.add(mac)
            self._save()
        LOGGER.info("discovery: learned new module MAC %s", mac)
        return True

    def all(self) -> list[str]:
        with self._lock:
            return sorted(self._macs)

    def __len__(self) -> int:
        with self._lock:
            return len(self._macs)


class _AnnounceListener:
    """Records every ``_beaver._tcp`` instance the modules announce.

    The instance name *is* the MAC, so no service-info lookup is needed —
    callbacks fire from zeroconf's network thread, hence the lock in
    :class:`KnownModules`.
    """

    def __init__(self, known: KnownModules) -> None:
        self._known = known

    def _handle(self, type_: str, name: str) -> None:
        mac = name[: -len(type_)].rstrip(".") if name.endswith(type_) else name
        if mac:
            self._known.add(mac)

    def add_service(self, zc, type_: str, name: str) -> None:
        self._handle(type_, name)

    def update_service(self, zc, type_: str, name: str) -> None:
        self._handle(type_, name)

    def remove_service(self, zc, type_: str, name: str) -> None:
        pass  # a module going quiet does not mean it is gone


class PassiveWatcher:
    """Lifetime mDNS listener that learns module MACs from announcements.

    The modules re-associate their WiFi roughly hourly and announce on mDNS
    while doing so; catching those announcements discovers new modules even
    though they ignore browsing queries.
    """

    def __init__(self, known: KnownModules) -> None:
        self._known = known
        self._zc: AsyncZeroconf | None = None
        self._browser: AsyncServiceBrowser | None = None

    async def start(self) -> None:
        if self._zc is not None:
            return
        self._zc = AsyncZeroconf()
        self._browser = AsyncServiceBrowser(
            self._zc.zeroconf, SERVICE_TYPE, listener=_AnnounceListener(self._known)
        )
        LOGGER.info("passive discovery watcher started (%d known MAC(s))", len(self._known))

    async def stop(self) -> None:
        if self._browser is not None:
            await self._browser.async_cancel()
            self._browser = None
        if self._zc is not None:
            await self._zc.async_close()
            self._zc = None


class _Listener:
    """Plain sync listener: zeroconf fires callbacks from its own network thread."""

    def __init__(self) -> None:
        self.found: dict[str, dict] = {}

    def _handle(self, zc, type_: str, name: str) -> None:
        try:
            info = zc.get_service_info(type_, name)
        except Exception as exc:  # pragma: no cover - defensive
            LOGGER.debug("discovery: failed to resolve %s: %s", name, exc)
            return
        if info is None:
            return
        self.found[name] = {
            "name": name[: -len(type_)].rstrip(".") if name.endswith(type_) else name,
            "addresses": info.parsed_addresses() or [],
            "port": info.port,
        }

    def add_service(self, zc, type_: str, name: str) -> None:
        self._handle(zc, type_, name)

    def update_service(self, zc, type_: str, name: str) -> None:
        self._handle(zc, type_, name)

    def remove_service(self, zc, type_: str, name: str) -> None:
        self.found.pop(name, None)


async def resolve(name: str, timeout: float = 5.0) -> dict | None:
    """Directly query one module by instance name (MAC without colons).

    These modules answer targeted instance queries reliably but often ignore
    general PTR browsing, so prefer this when the MAC is known (e.g. from a
    previous scan or the router's DHCP list).
    """
    zc = AsyncZeroconf()
    try:
        full = name if name.endswith(SERVICE_TYPE) else f"{name}.{SERVICE_TYPE}"
        info = await zc.async_get_service_info(SERVICE_TYPE, full, timeout=int(timeout * 1000))
        if info is None:
            return None
        return {
            "name": full[: -len(SERVICE_TYPE)].rstrip("."),
            "addresses": info.parsed_addresses() or [],
            "port": info.port,
        }
    finally:
        await zc.async_close()


async def resolve_many(names: list[str], timeout: float = 5.0) -> dict[str, dict | None]:
    """Resolve several instance names concurrently with one shared mDNS instance.

    Returns ``{name: result-or-None}`` where ``result`` has the same shape as
    :func:`resolve`. Using a single :class:`AsyncZeroconf` keeps this fast
    (all queries run in parallel) without spawning a socket per MAC.
    """
    if not names:
        return {}
    zc = AsyncZeroconf()
    out: dict[str, dict | None] = {}
    try:

        async def one(name: str) -> None:
            full = name if name.endswith(SERVICE_TYPE) else f"{name}.{SERVICE_TYPE}"
            try:
                info = await zc.async_get_service_info(
                    SERVICE_TYPE, full, timeout=int(timeout * 1000)
                )
            except Exception as exc:  # pragma: no cover - defensive
                LOGGER.debug("discovery: resolve of %s failed: %s", name, exc)
                info = None
            out[name] = None if info is None else {
                "name": full[: -len(SERVICE_TYPE)].rstrip("."),
                "addresses": info.parsed_addresses() or [],
                "port": info.port,
            }

        await asyncio.gather(*(one(n) for n in names))
    finally:
        await zc.async_close()
    return out


async def scan(timeout: float = 8.0) -> list[dict]:
    """Scan the LAN for WF-RAC modules.

    Returns a sorted list of ``{"name", "addresses", "port"}`` dicts;
    ``name`` is the module MAC without colons.
    """
    listener = _Listener()
    zc = AsyncZeroconf()
    browser = AsyncServiceBrowser(zc.zeroconf, SERVICE_TYPE, listener=listener)
    try:
        await asyncio.sleep(timeout)
    finally:
        await browser.async_cancel()
        await zc.async_close()
    results = sorted(listener.found.values(), key=lambda r: r["name"])
    LOGGER.info("discovery: found %d module(s)", len(results))
    return results