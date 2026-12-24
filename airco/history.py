"""Statistics history store (SQLite) — the backbone of the Stats tab.

Records one sample per successful poll per unit: on/off, mode, fan,
compressor, temperatures and the unit-reported energy counter
(``Aircon.Electric`` — 0.25 kWh steps, clears at power-on, holds its last
value while off).

Derived tables keep queries cheap:

* ``hourly``        — per-unit rollups of complete hours (on/mode/compressor
  seconds, positive energy deltas),
* ``hourly_group``  — energy deduplicated per outdoor-unit group, computed
  at rollup time with the grouping in effect then. On a multi-split every
  running indoor unit's counter reports the WHOLE outdoor consumption, so
  group energy per time cell = the MAX of its members' deltas (counting it
  once), summed over cells.

Retention: raw samples ``RAW_RETENTION_DAYS``, hourly rollups
``HOURLY_RETENTION_DAYS``. The raw window always aggregates with the
*current* grouping (exact after re-linking units); beyond it, rollups keep
the grouping they were computed with.

Energy semantics (hardware limits, shown as a UI footnote):
* only completed 0.25 kWh steps are reported → each run under-counts by up
  to 0.25 kWh (~0.125 average); runs below 0.25 kWh read 0,
* the counter resets at every power-on → lifetime totals are accumulated
  here as the sum of positive deltas,
* while all indoor units of an outdoor unit are off, standby/defrost draw
  is not counted (the counters freeze).
"""

from __future__ import annotations

import json
import logging
import math
import sqlite3
import tempfile
import threading
import time
from collections.abc import Mapping, Sequence
from pathlib import Path

LOGGER = logging.getLogger(__name__)

RAW_RETENTION_DAYS = 31      # raw 20 s samples
HOURLY_RETENTION_DAYS = 800  # ~26 months, covers the 12-month view twice
MAX_GAP = 150.0              # seconds; longer poll gaps = unknown state

# Chart bucket sizes (seconds); these are also the manual granularity choices
# the UI offers. AUTO = _bucket_seconds() below.
BUCKETS = (600, 3600, 10800, 86400, 604800, 2592000)
WEEK = 604800
MONTH = 30 * 86400  # fixed 30-day step for monthly buckets (calendar months vary)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS samples (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    unit TEXT NOT NULL,
    ts REAL NOT NULL,
    operation INTEGER,
    mode TEXT,
    fan TEXT,
    compressor INTEGER,
    indoor_temp REAL,
    target_temp REAL,
    electric REAL
);
CREATE INDEX IF NOT EXISTS idx_samples_unit_ts ON samples(unit, ts);
CREATE INDEX IF NOT EXISTS idx_samples_ts ON samples(ts);

CREATE TABLE IF NOT EXISTS hourly (
    unit TEXT NOT NULL,
    hour INTEGER NOT NULL,
    on_seconds REAL DEFAULT 0,
    mode_seconds TEXT DEFAULT '{}',
    compressor_seconds REAL DEFAULT 0,
    electric_delta REAL DEFAULT 0,
    n_samples INTEGER DEFAULT 0,
    PRIMARY KEY (unit, hour)
);

CREATE TABLE IF NOT EXISTS hourly_group (
    hour INTEGER NOT NULL,
    grp TEXT NOT NULL,
    energy REAL DEFAULT 0,
    modes TEXT DEFAULT '{}',
    PRIMARY KEY (hour, grp)
);

CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT
);
"""


class HistoryStore:
    """Thread-safe SQLite time series of polled unit states."""

    def _open(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(str(path), check_same_thread=False)
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("PRAGMA synchronous=NORMAL")
        self._db.executescript(_SCHEMA)
        self._db.commit()
        self._reported = {
            row[0].split(":", 1)[1]
            for row in self._db.execute("SELECT key FROM meta WHERE key LIKE 'reported:%'")
        }

    def __init__(self, db_path: Path) -> None:
        db_path = Path(db_path)
        self.db_path = db_path
        self.degraded = False  # True when the requested path was unusable
        self._lock = threading.RLock()
        self._last_ts: dict[str, float] = {}  # per-unit dedup of stale snapshots
        try:
            self._open(db_path)
            return
        except (sqlite3.Error, OSError) as exc:
            LOGGER.warning(
                "history DB %s unusable (%s) — statistics fall back to a temp file",
                db_path, exc,
            )
        # Never crash-loop the controller over statistics: temp dir first,
        # memory as the last resort. Both are lost on restart/rebuild.
        fallback = Path(tempfile.gettempdir()) / "airco-history.db"
        try:
            self._open(fallback)
            self.db_path = fallback
            self.degraded = True
            return
        except (sqlite3.Error, OSError) as exc:
            LOGGER.warning("fallback %s unusable (%s) — memory-only history", fallback, exc)
        self._open(Path(":memory:"))
        self.db_path = Path(":memory:")
        self.degraded = True

    # ------------------------------------------------------------- writing

    def record(self, unit: str, snap: Mapping) -> None:
        """Store one sample from a unit snapshot. Never raises."""
        aircon = snap.get("aircon")
        ts = snap.get("updated_at")
        if not snap.get("online") or not aircon or not ts:
            return
        try:
            ts = float(ts)
        except (TypeError, ValueError):
            return
        with self._lock:
            last = self._last_ts.get(unit)
            if last is not None and ts <= last:
                return  # stale/cached snapshot, not a fresh poll
            self._last_ts[unit] = ts
            try:
                self._db.execute(
                    "INSERT INTO samples (unit, ts, operation, mode, fan, compressor,"
                    " indoor_temp, target_temp, electric) VALUES (?,?,?,?,?,?,?,?,?)",
                    (
                        unit, ts,
                        int(bool(aircon.get("operation"))),
                        aircon.get("mode"),
                        aircon.get("fan"),
                        int(bool(aircon.get("compressor_running"))),
                        aircon.get("indoor_temp"),
                        aircon.get("target_temp"),
                        aircon.get("electric"),
                    ),
                )
                self._db.commit()
            except sqlite3.Error:
                LOGGER.exception("history record failed for %r", unit)
                return
            if aircon.get("electric") is not None and unit not in self._reported:
                self._reported.add(unit)
                self._set_meta(f"reported:{unit}", "1")
                self._db.commit()

    def rename_unit(self, old: str, new: str) -> None:
        """Carry history across a unit rename (raw samples + rollups)."""
        with self._lock:
            try:
                self._db.execute("UPDATE samples SET unit=? WHERE unit=?", (new, old))
                self._db.execute("UPDATE hourly SET unit=? WHERE unit=?", (new, old))
                # a solo unit's group is labelled with its own name
                self._db.execute("UPDATE hourly_group SET grp=? WHERE grp=?", (new, old))
                self._db.commit()
                self._last_ts.pop(old, None)
            except sqlite3.Error:
                LOGGER.exception("history rename %r -> %r failed", old, new)

    def close(self) -> None:
        with self._lock:
            self._db.close()

    # ------------------------------------------------------ rollups / prune

    def _meta(self, key: str, default: str = "") -> str:
        row = self._db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return row[0] if row else default

    def _set_meta(self, key: str, value: str) -> None:
        self._db.execute(
            "INSERT INTO meta(key, value) VALUES(?, ?)"
            " ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, value),
        )

    def rollup(self, group_of: Mapping[str, str], grid: float = 20.0) -> int:
        """Roll up all complete hours since the last rollup; returns count.

        The current (still running) hour stays raw until it completes.
        """
        grid = max(5.0, float(grid))
        now_hour = int(time.time() // 3600)
        with self._lock:
            last = int(self._meta("last_rollup", str(now_hour - 1)))
            if last >= now_hour:
                return 0
            count = 0
            for h in range(last + 1, now_hour):
                self._rollup_hour(h, group_of, grid)
                count += 1
            self._set_meta("last_rollup", str(now_hour - 1))
            self._db.commit()
            return count

    def _rollup_hour(self, h: int, group_of: Mapping[str, str], grid: float) -> None:
        start, end = h * 3600, (h + 1) * 3600
        rows = self._db.execute(
            "SELECT unit, ts, operation, mode, compressor, electric FROM samples"
            " WHERE ts >= ? AND ts < ? ORDER BY unit, ts",
            (start, end),
        ).fetchall()
        per_unit: dict[str, list] = {}
        for row in rows:
            per_unit.setdefault(row[0], []).append(row)

        # per-unit aggregates + epoch-aligned energy cells (cells line up
        # across units, which is what makes the group dedup possible)
        cell_delta: dict[str, dict[int, float]] = {}
        for unit, samples in per_unit.items():
            on_s = comp_s = delta = 0.0
            modes: dict[str, float] = {}
            cells: dict[int, float] = {}
            for i in range(len(samples) - 1):
                _u1, ts1, op1, mode1, comp1, el1 = samples[i]
                ts2, el2 = samples[i + 1][1], samples[i + 1][5]
                dt = ts2 - ts1
                if dt <= 0 or dt > MAX_GAP:
                    continue
                dur = min(dt, end - ts1)  # clip to the hour's end
                if dur > 0 and op1:
                    on_s += dur
                    if mode1:
                        modes[mode1] = modes.get(mode1, 0.0) + dur
                    if comp1:
                        comp_s += dur
                if el1 is not None and el2 is not None:
                    d = el2 - el1
                    if d > 0:
                        delta += d
                        cell = int(ts1 // grid)
                        ent = cells.setdefault(cell, [0.0, mode1])
                        ent[0] += d
                        ent[1] = mode1  # mode of the latest rising interval
            if samples:
                self._db.execute(
                    "INSERT OR REPLACE INTO hourly (unit, hour, on_seconds, mode_seconds,"
                    " compressor_seconds, electric_delta, n_samples) VALUES (?,?,?,?,?,?,?)",
                    (unit, h, on_s, json.dumps(modes), comp_s, delta, len(samples)),
                )
            if cells:
                cell_delta[unit] = cells

        # group energy per cell: MAX of member deltas (dedup multi-split),
        # then summed over the hour's cells. The winning member's mode is
        # recorded per cell so kWh can be split by mode downstream.
        by_cell: dict[int, dict[str, float]] = {}
        by_cell_mode: dict[tuple[int, str], str | None] = {}
        for unit, cells in cell_delta.items():
            grp = (group_of.get(unit) or "").strip() or unit
            for cell, (d, mode) in cells.items():
                if d > by_cell.setdefault(cell, {}).get(grp, 0.0):
                    by_cell[cell][grp] = d
                    by_cell_mode[(cell, grp)] = mode
        per_grp: dict[str, float] = {}
        per_grp_modes: dict[str, dict[str, float]] = {}
        for grps in by_cell.values():
            for grp, d in grps.items():
                per_grp[grp] = per_grp.get(grp, 0.0) + d
        for (cell, grp), mode in by_cell_mode.items():
            m = mode or "unknown"
            slot = per_grp_modes.setdefault(grp, {})
            slot[m] = slot.get(m, 0.0) + by_cell[cell][grp]
        for grp, energy in per_grp.items():
            self._db.execute(
                "INSERT OR REPLACE INTO hourly_group (hour, grp, energy, modes)"
                " VALUES (?,?,?,?)",
                (h, grp, energy, json.dumps(per_grp_modes.get(grp, {}))),
            )

    def prune(self) -> None:
        now = time.time()
        cutoff = int((now - HOURLY_RETENTION_DAYS * 86400) // 3600)
        with self._lock:
            try:
                self._db.execute(
                    "DELETE FROM samples WHERE ts < ?",
                    (now - RAW_RETENTION_DAYS * 86400,),
                )
                self._db.execute("DELETE FROM hourly WHERE hour < ?", (cutoff,))
                self._db.execute("DELETE FROM hourly_group WHERE hour < ?", (cutoff,))
                self._db.commit()
            except sqlite3.Error:
                LOGGER.exception("history prune failed")

    def maintenance(self, group_of: Mapping[str, str], grid: float = 20.0) -> None:
        """Roll up complete hours, then drop expired data. Never raises."""
        try:
            n = self.rollup(group_of, grid)
            self.prune()
            if n:
                LOGGER.info("history: rolled up %d hour(s)", n)
        except Exception:  # pragma: no cover - must never break the app
            LOGGER.exception("history maintenance failed")

    # ------------------------------------------------------------- querying

    def invalidate_group_rollups(self) -> None:
        """Forget group-level rollups inside the raw retention window so the
        next maintenance rebuilds them from raw samples with the CURRENT
        grouping. Call after a unit's outdoor_group changed."""
        cutoff = int((time.time() - RAW_RETENTION_DAYS * 86400) // 3600)
        with self._lock:
            self._db.execute("DELETE FROM hourly_group WHERE hour >= ?", (cutoff,))
            self._set_meta("last_rollup", str(max(0, cutoff - 1)))
            self._db.commit()

    def has_history(self) -> bool:
        """True when any energy-relevant data is stored (used to decide
        whether re-pricing old data is a meaningful question)."""
        with self._lock:
            try:
                if self._db.execute("SELECT 1 FROM hourly_group LIMIT 1").fetchone():
                    return True
                return self._db.execute("SELECT 1 FROM samples LIMIT 1").fetchone() is not None
            except sqlite3.Error:
                return False

    def cost_totals(
        self,
        group_of: Mapping[str, str],
        grid: float = 20.0,
        rate_fn=None,
    ) -> dict[str, dict[str, float]]:
        """Total energy AND cost per outdoor-unit group over ALL retained
        history, deduplicated exactly like ``stats()``: hourly rollups before
        the raw window, epoch-aligned cell-MAX dedup for the raw tail.

        ``rate_fn(ts) -> float | None`` prices each increment; None marks an
        unpriced period (counts toward ``kwh`` but not ``cost``/``priced_kwh``).
        Returns {group: {"kwh", "cost", "priced_kwh"}}.
        """
        cutoff_h = int((time.time() - RAW_RETENTION_DAYS * 86400) // 3600)
        out: dict[str, dict[str, float]] = {}

        def entry(g: str) -> dict[str, float]:
            return out.setdefault(g, {"kwh": 0.0, "cost": 0.0, "priced_kwh": 0.0})

        with self._lock:
            # rolled-up hours before the raw window (no overlap with the tail)
            for hour, grp, e in self._db.execute(
                "SELECT hour, grp, energy FROM hourly_group WHERE hour < ?", (cutoff_h,)
            ):
                e = e or 0.0
                ent = entry(grp)
                ent["kwh"] += e
                r = rate_fn(hour * 3600) if rate_fn else None
                if r is not None:
                    ent["cost"] += e * r
                    ent["priced_kwh"] += e
            # raw tail: consecutive-sample deltas, per-group MAX per cell
            per_unit: dict[str, list] = {}
            for unit, ts, el in self._db.execute(
                "SELECT unit, ts, electric FROM samples WHERE ts >= ? ORDER BY unit, ts",
                (cutoff_h * 3600,),
            ):
                per_unit.setdefault(unit, []).append((ts, el))
            cells: dict[int, dict[str, float]] = {}
            for unit, pairs in per_unit.items():
                grp = (group_of.get(unit) or "").strip() or unit
                for i in range(len(pairs) - 1):
                    ts1, el1 = pairs[i]
                    ts2, el2 = pairs[i + 1]
                    dt = ts2 - ts1
                    if dt <= 0 or dt > MAX_GAP or el1 is None or el2 is None:
                        continue
                    d = el2 - el1
                    if d > 0:
                        cell = int(ts1 // grid)
                        cur = cells.setdefault(cell, {})
                        if d > cur.get(grp, 0.0):
                            cur[grp] = d
            for cell, grps in cells.items():
                ts = cell * grid
                r = rate_fn(ts) if rate_fn else None
                for grp, d in grps.items():
                    ent = entry(grp)
                    ent["kwh"] += d
                    if r is not None:
                        ent["cost"] += d * r
                        ent["priced_kwh"] += d
        return out

    def stats(
        self,
        names: Sequence[str] | None,
        t0: float,
        t1: float,
        group_of: Mapping[str, str],
        grid: float = 20.0,
        bucket: int | None = None,
        align: bool = True,
    ) -> dict:
        """Aggregated statistics for an explicit ``[t0, t1]`` epoch-seconds
        range.

        ``names``: units to include (None = all known); ``t1`` is clamped to
        now and ``t0`` to the oldest retained rollup (``clamped_from`` in the
        result says when that happened); ``group_of``: unit -> outdoor_group
        mapping (CURRENT config); ``bucket``: None = AUTO, or one of
        BUCKETS; ``align``: floor ``t0`` onto a bucket boundary so the grid
        stays stable while time advances (presets) — custom ranges keep their
        exact start and get a partial first bucket instead, so no data
        outside the requested window sneaks in. Sub-hour buckets aggregate
        from raw samples (live, current grouping); 1 h and coarser from the
        hourly rollups.
        """
        now = time.time()
        t1 = min(t1, now)
        oldest = now - HOURLY_RETENTION_DAYS * 86400
        clamped_from = t0 < oldest
        t0 = min(max(t0, oldest), t1)
        bs = _pick_bucket(t1 - t0, bucket)
        if align:
            t0 = _align_start(t0, bs)
        nb = max(1, int(math.ceil((t1 - t0) / bs)))
        names = list(names) if names else list(group_of)
        groups: dict[str, list[str]] = {}
        for n in names:
            groups.setdefault((group_of.get(n) or "").strip() or n, []).append(n)
        reported = sorted(u for u in names if u in self._reported)

        if not names:
            act: dict[tuple[str, int], dict] = {}
            energy: dict[tuple[str, int], float] = {}
            emodes: dict[tuple[str, int], dict[str, float]] = {}
            runs: dict[str, int] = {}
        elif bs < 3600:
            act, energy, runs, emodes = self._stats_raw(
                names, groups, t0, nb, bs, group_of, grid
            )
        else:
            act, energy, runs, emodes = self._stats_hourly(
                names, groups, t0, nb, bs, int(t0 // 3600)
            )

        totals_on = {n: 0.0 for n in names}
        totals_modes = {n: {} for n in names}
        for (n, _b), cell in act.items():
            totals_on[n] += cell["on"]
            for m, s in cell["modes"].items():
                totals_modes[n][m] = totals_modes[n].get(m, 0.0) + s
        totals_kwh = {g: 0.0 for g in groups}
        for (g, _b), e in energy.items():
            totals_kwh[g] += e
        avg_per_run: dict[str, float | None] = {}
        for g, members in groups.items():
            r = sum(runs.get(m, 0) for m in members)
            avg_per_run[g] = round(totals_kwh[g] / r, 3) if r else None

        return {
            "from": t0,
            "to": t1,
            "clamped_from": clamped_from,
            "bucket_seconds": bs,
            "units": names,
            "groups": groups,
            "activity": [
                {"t": t0 + b * bs, "unit": n, **act[(n, b)]}
                for n in names
                for b in range(nb)
            ],
            "energy": [
                {
                    "t": t0 + b * bs,
                    "group": g,
                    "kwh": round(energy[(g, b)], 4),
                    "modes": {m: round(v, 4) for m, v in emodes.get((g, b), {}).items()},
                }
                for g in groups
                for b in range(nb)
            ],
            "totals": {
                "on_seconds": totals_on,
                "mode_seconds": totals_modes,
                "kwh": totals_kwh,
                "runs": runs,
                "avg_kwh_per_run": avg_per_run,
                "energy_reported": reported,
            },
        }

    def _stats_raw(
        self,
        names: list[str],
        groups: Mapping[str, list[str]],
        t0: float,
        nb: int,
        bs: int,
        group_of: Mapping[str, str],
        grid: float,
    ) -> tuple[dict, dict, dict]:
        """Aggregate from raw samples (short ranges): interval attribution
        for activity, epoch-aligned cells + per-group MAX for energy dedup."""
        act: dict[tuple[str, int], dict] = {
            (n, b): {"on": 0.0, "modes": {}, "compressor": 0.0}
            for n in names
            for b in range(nb)
        }
        energy: dict[tuple[str, int], float] = {
            (g, b): 0.0 for g in groups for b in range(nb)
        }
        runs: dict[str, int] = {n: 0 for n in names}
        ph = ",".join("?" * len(names))
        rows = self._db.execute(
            f"SELECT unit, ts, operation, mode, compressor, electric FROM samples"
            f" WHERE ts >= ? AND unit IN ({ph}) ORDER BY unit, ts",
            (t0, *names),
        ).fetchall()
        per_unit: dict[str, list] = {}
        for r in rows:
            per_unit.setdefault(r[0], []).append(r)
        cell_by_grp: dict[int, dict[str, float]] = {}
        cell_mode_by_grp: dict[tuple[int, str], str | None] = {}
        for unit, srows in per_unit.items():
            grp = (group_of.get(unit) or "").strip() or unit
            for i in range(len(srows) - 1):
                _u, ts1, op1, mode1, comp1, el1 = srows[i]
                ts2, el2 = srows[i + 1][1], srows[i + 1][5]
                dt = ts2 - ts1
                if dt <= 0 or dt > MAX_GAP:
                    continue
                b = int((ts1 - t0) // bs)
                if 0 <= b < nb and op1 and (unit, b) in act:
                    cell = act[(unit, b)]
                    cell["on"] += dt
                    if mode1:
                        cell["modes"][mode1] = cell["modes"].get(mode1, 0.0) + dt
                    if comp1:
                        cell["compressor"] += dt
                if el1 is not None and el2 is not None:
                    d = el2 - el1
                    if d < 0:
                        if unit in runs:
                            runs[unit] += 1  # counter reset => a new run began
                    elif d > 0 and grp in groups:
                        ci = int(ts1 // grid)
                        cur = cell_by_grp.setdefault(ci, {})
                        if d > cur.get(grp, 0.0):
                            cur[grp] = d
                            cell_mode_by_grp[(ci, grp)] = mode1
        emodes: dict[tuple[str, int], dict[str, float]] = {}
        for ci, grps in cell_by_grp.items():
            b = int((ci * grid - t0) // bs)
            if 0 <= b < nb:
                for grp, d in grps.items():
                    energy[(grp, b)] += d
        for (ci, grp), mode in cell_mode_by_grp.items():
            b = int((ci * grid - t0) // bs)
            if 0 <= b < nb and (grp, b) in energy:
                slot = emodes.setdefault((grp, b), {})
                m = mode or "unknown"
                slot[m] = slot.get(m, 0.0) + cell_by_grp[ci][grp]
        return act, energy, runs, emodes

    def _stats_hourly(
        self,
        names: list[str],
        groups: Mapping[str, list[str]],
        t0: float,
        nb: int,
        bs: int,
        hour_from: int,
    ) -> tuple[dict, dict, dict]:
        """Aggregate from the hourly rollups (long ranges)."""
        act: dict[tuple[str, int], dict] = {
            (n, b): {"on": 0.0, "modes": {}, "compressor": 0.0}
            for n in names
            for b in range(nb)
        }
        energy: dict[tuple[str, int], float] = {
            (g, b): 0.0 for g in groups for b in range(nb)
        }
        ph = ",".join("?" * len(names))
        for unit, hour, on_s, mode_json, comp_s in self._db.execute(
            "SELECT unit, hour, on_seconds, mode_seconds, compressor_seconds FROM hourly"
            f" WHERE hour >= ? AND unit IN ({ph})",
            (hour_from, *names),
        ):
            b = int((hour * 3600 - t0) // bs)
            if not (0 <= b < nb) or (unit, b) not in act:
                continue
            cell = act[(unit, b)]
            cell["on"] += on_s or 0.0
            cell["compressor"] += comp_s or 0.0
            try:
                for m, s in json.loads(mode_json or "{}").items():
                    cell["modes"][m] = cell["modes"].get(m, 0.0) + s
            except ValueError:
                pass
        emodes: dict[tuple[str, int], dict[str, float]] = {}
        for hour, grp, e, modes_json in self._db.execute(
            "SELECT hour, grp, energy, modes FROM hourly_group WHERE hour >= ?", (hour_from,)
        ):
            b = int((hour * 3600 - t0) // bs)
            if 0 <= b < nb and (grp, b) in energy:
                energy[(grp, b)] += e or 0.0
                try:
                    for m, v in json.loads(modes_json or "{}").items():
                        slot = emodes.setdefault((grp, b), {})
                        slot[m] = slot.get(m, 0.0) + v
                except ValueError:
                    pass
        return act, energy, {n: 0 for n in names}, emodes


def _bucket_seconds(hours: float) -> int:
    """AUTO chart bucket for a range length: 10 min / 1 h / 1 day / 1 month.

    3 h stays available as a manual choice; auto skips it. The ladder keeps
    bar counts readable: up to half a day gets 10 min (<= 72 bars), up to a
    day gets 1 h (the 24 h preset -> 24 bars), up to ~2 months gets 1 day
    (the 7 d preset -> 7 bars, 30 d -> 30), and longer ranges like the
    12-month preset roll up to monthly buckets (~12 bars).
    """
    if hours <= 12:
        return 600
    if hours <= 26:
        return 3600
    if hours <= 24 * 62:
        return 24 * 3600
    return MONTH


def _align_start(t0: float, bs: int) -> float:
    """Floor a range start onto a bucket boundary, so bucket edges (and the
    x-axis labels) stay stable while time advances.

    Weekly buckets align to Monday 00:00 UTC instead of the raw epoch grid:
    epoch day 0 was a Thursday, so a plain floor would start "weeks" on a
    Thursday. For whole-hour buckets in whole-hour time zones this lands on
    local midnight; half-hour zones are off by their offset, exactly like the
    daily buckets already are. Monthly buckets are a fixed 30-day step on the
    raw epoch grid, so their starts drift a day or two across the year (the
    odd-length months) — inherent to fixed-step buckets; labels show the
    month of the bucket start.
    """
    if bs == WEEK:
        monday = 4 * 86400  # epoch Monday 00:00 UTC (Jan 5 1970)
        return ((t0 - monday) // WEEK) * WEEK + monday
    return math.floor(t0 / bs) * bs


def _pick_bucket(span: float, requested: int | None) -> int:
    """Resolution for a [t0, t1] range of ``span`` seconds.

    ``requested`` None = AUTO (_bucket_seconds). A manual pick is clamped to
    what the data sources can back it with: sub-hour buckets aggregate from
    the raw samples, which only cover RAW_RETENTION_DAYS — so they need the
    WHOLE range inside that window (coarser buckets come from the hourly
    rollups and reach back HOURLY_RETENTION_DAYS).
    """
    if requested is None or requested not in BUCKETS:
        return _bucket_seconds(span / 3600)
    if requested < 3600 and span > RAW_RETENTION_DAYS * 86400:
        return 3600
    return requested
