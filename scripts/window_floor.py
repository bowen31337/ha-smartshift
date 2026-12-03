"""
Dynamic export-window floor.

During the clock-driven export window the battery is force-discharged to the
grid until SoC reaches a floor. Instead of a fixed floor, this module works out
the reserve the house needs until solar is forecast to refill the battery:
an hourly simulation over the next 72 h of forecast PV and measured load.

Stdlib only: runs on the HA container's Python and the host venv.
"""
from __future__ import annotations

import json
import math
import os
import time
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Callable, Sequence

MIN_FORECAST_HOURS = 12
OPEN_METEO_URL = "https://api.open-meteo.com/v1/forecast"
LOAD_ENTITIES = ("sensor.battery_power_raw", "sensor.grid_power_raw")
NIGHT_HOURS = (21, 22, 23, 0, 1, 2, 3, 4)


# ─── Core simulation ──────────────────────────────────────────────────────────

def _survives(start_soc: float, load_kwh: Sequence[float], pv_kwh: Sequence[float],
              capacity_kwh: float, min_soc: float, refill_soc: float,
              max_soc: float, charge_eff: float) -> bool:
    """True if a battery starting at start_soc % never drops below min_soc %
    before it is recharged to refill_soc % (or the sequence ends)."""
    e = start_soc / 100.0 * capacity_kwh
    floor = min_soc / 100.0 * capacity_kwh - 1e-9
    full = refill_soc / 100.0 * capacity_kwh
    top = max_soc / 100.0 * capacity_kwh
    for load, pv in zip(load_kwh, pv_kwh):
        net = load - pv
        if net > 0:
            e -= net
            if e < floor:
                return False
        else:
            e = min(top, e - net * charge_eff)
            # Refill only counts once solar has actually charged the pack back up.
            if e >= full:
                return True
    return True


def required_floor(load_kwh: Sequence[float], pv_kwh: Sequence[float], capacity_kwh: float,
                   min_soc: float, refill_soc: float = 90.0, max_soc: float = 95.0,
                   charge_eff: float = 0.95) -> float | None:
    """Smallest starting SoC % (>= min_soc) that keeps the battery at or above
    min_soc until solar refills it to refill_soc. None if even max_soc fails."""
    args = (load_kwh, pv_kwh, capacity_kwh, min_soc, refill_soc, max_soc, charge_eff)
    if _survives(min_soc, *args):
        return float(min_soc)
    if not _survives(max_soc, *args):
        return None
    lo, hi = float(min_soc), float(max_soc)
    for _ in range(40):
        mid = (lo + hi) / 2
        if _survives(mid, *args):
            hi = mid
        else:
            lo = mid
    return math.ceil(hi * 10 - 1e-6) / 10


# ─── Floor from forecast + load profile ───────────────────────────────────────

HOLD_SOC = 100.0   # floor that blocks export entirely


@dataclass
class FloorConfig:
    capacity_kwh: float = 46.0
    inverter_min_soc: float = 10.0
    floor_min: float = 30.0
    floor_max: float = 80.0        # need at/above this -> hold (no export at all)
    pv_kwh_per_rad: float = 17.5   # PV kWh per kWh/m2 of forecast radiation (calibrated Sep-Nov 2026)
    pv_derate: float = 0.5         # forecast pessimism
    load_margin: float = 1.15
    horizon_h: int = 72
    ac_temp_c: float = 25.0        # hour after the window forecast above this -> AC runs then
    ac_kw: float = 5.3             # AC draw on top of the profile (measured 2026-12-03); 0 = off
    ac_hours: float = 2.0          # hours from the window end the AC may run (fractions OK)


@dataclass
class FloorResult:
    floor_soc: float
    source: str
    reason: str


def compute_window_floor(now: datetime, radiation: dict[datetime, float],
                         load_profile_kw: dict[int, float], cfg: FloorConfig,
                         pv_from: datetime | None = None,
                         temperature: dict[datetime, float] | None = None) -> FloorResult:
    """Floor SoC % for the export window.

    radiation maps naive local hour-start -> forecast kWh/m2 for that hour.
    load_profile_kw maps hour-of-day (0-23) -> average house load in kW.
    pv_from: the window end. Hours starting before it get no PV credit (the
    battery is being force-exported until then, so solar can't refill it).
    temperature maps naive local hour-start -> forecast deg C. Each of the
    cfg.ac_hours hours from pv_from forecast above cfg.ac_temp_c gets
    cfg.ac_kw of AC load on top of the profile (no load margin); hours with
    no forecast get none.
    If the need reaches cfg.floor_max (or can't be met at all) the floor is
    HOLD_SOC: no export.
    Raises ValueError if the forecast covers fewer than MIN_FORECAST_HOURS.
    """
    start = now.replace(minute=0, second=0, microsecond=0)
    hours = []
    for i in range(cfg.horizon_h):
        t = start + timedelta(hours=i)
        if t not in radiation:
            break
        hours.append(t)
    if len(hours) < MIN_FORECAST_HOURS:
        raise ValueError(f"forecast covers only {len(hours)} h")

    load = [load_profile_kw[t.hour] * cfg.load_margin for t in hours]
    load_desc = f"load {sum(load) / len(load):.2f} kW incl x{cfg.load_margin} margin"

    ac_hours = []
    if cfg.ac_kw > 0 and pv_from is not None and temperature:
        ac_end = pv_from + timedelta(hours=cfg.ac_hours)
        ac_hours = [(i, t) for i, t in enumerate(hours)
                    if pv_from <= t < ac_end and temperature.get(t) is not None
                    and temperature[t] > cfg.ac_temp_c]
    for i, t in ac_hours:
        # a fractional span (e.g. 1.5 h) counts only part of its last hour
        load[i] += cfg.ac_kw * min(1.0, (ac_end - t) / timedelta(hours=1))
    ac_desc = ""
    if ac_hours:
        hours_txt = ", ".join(f"{t:%H}h" for _, t in ac_hours)
        temps_txt = "/".join(f"{temperature[t]:.1f}" for _, t in ac_hours)
        ac_desc = f"; AC +{cfg.ac_kw:g} kW at {hours_txt} ({temps_txt}°C)"

    pv = [0.0 if pv_from is not None and t < pv_from
          else radiation[t] * cfg.pv_kwh_per_rad * cfg.pv_derate for t in hours]
    raw = required_floor(load, pv, cfg.capacity_kwh, cfg.inverter_min_soc)

    daily: dict = {}
    for t, p in zip(hours, pv):
        if t.date() > start.date():
            daily[t.date()] = daily.get(t.date(), 0.0) + p
    pv_desc = " / ".join(f"{d:%a} {v:.0f}" for d, v in sorted(daily.items())) + " kWh"

    if raw is None or raw >= cfg.floor_max:
        floor = HOLD_SOC
        need = "more than the battery holds" if raw is None else f"{raw:.1f}%"
        reason = (f"hold, no export: needs {need} (>= {cfg.floor_max:.0f}% cap) to reach solar refill "
                  f"within {len(hours)}h; derated PV {pv_desc}; {load_desc}{ac_desc}")
    else:
        floor = max(raw, cfg.floor_min)
        reason = f"needs {raw:.1f}% to reach solar refill; derated PV {pv_desc}; {load_desc}{ac_desc}"
    return FloorResult(round(floor, 1), "forecast", reason)


# ─── Inputs: solar + temperature forecast ─────────────────────────────────────

@dataclass
class Forecast:
    """One open-meteo request: naive local hour-start -> value."""
    radiation: dict[datetime, float]                                    # kWh/m2
    temperature: dict[datetime, float] = field(default_factory=dict)   # deg C


def parse_radiation(payload: dict) -> dict[datetime, float]:
    """open-meteo hourly payload -> {naive local hour-start: kWh/m2}.

    open-meteo's shortwave_radiation is the mean of the PRECEDING hour, so the
    value stamped 12:00 belongs to the hour starting 11:00.
    """
    hourly = payload["hourly"]
    return {datetime.fromisoformat(t) - timedelta(hours=1): (r or 0) / 1000.0
            for t, r in zip(hourly["time"], hourly["shortwave_radiation"])}


def parse_temperature(payload: dict) -> dict[datetime, float]:
    """open-meteo hourly payload -> {naive local hour-start: deg C}.

    temperature_2m is the value AT the stamped time (not a preceding-hour mean
    like radiation), so 21:00 belongs to the hour starting 21:00. Missing or
    unusable values are dropped and a payload without temperature_2m gives {}:
    bad temperature data must never cost the radiation forecast.
    """
    hourly = payload["hourly"]
    out = {}
    for t, v in zip(hourly["time"], hourly.get("temperature_2m") or []):
        try:
            out[datetime.fromisoformat(t)] = float(v)
        except (TypeError, ValueError):
            continue
    return out


def fetch_forecast(lat: float, lon: float, days: int = 5, timeout: int = 10) -> Forecast:
    """Hourly radiation + temperature forecast (local time), one request. Raises on any error."""
    url = (f"{OPEN_METEO_URL}?latitude={lat}&longitude={lon}"
           f"&hourly=shortwave_radiation,temperature_2m"
           f"&timezone=Australia/Sydney&forecast_days={days}")
    with urllib.request.urlopen(url, timeout=timeout) as resp:
        payload = json.loads(resp.read())
    return Forecast(parse_radiation(payload), parse_temperature(payload))


def _decode_hours(d: dict) -> dict[datetime, float]:
    return {datetime.fromisoformat(k): float(v) for k, v in d.items()}


def forecast_cached(cache_path: str, max_age_s: int, fetch: Callable[[], Forecast],
                    now_ts: float | None = None) -> tuple[Forecast, bool]:
    """(forecast, from_cache). Fetches fresh every time and saves it; if the
    fetch fails, returns the last good forecast when it is younger than
    max_age_s. Re-raises the fetch error when there is no usable cache.
    A cache written before temperature was added loads with temperature {}."""
    now_ts = time.time() if now_ts is None else now_ts
    try:
        data = fetch()
    except Exception as err:
        try:
            with open(cache_path) as f:
                cache = json.load(f)
            if now_ts - float(cache["fetched_at"]) < max_age_s:
                return Forecast(_decode_hours(cache["radiation"]),
                                _decode_hours(cache.get("temperature", {}))), True
        except Exception:
            pass
        raise err
    try:
        tmp = f"{cache_path}.tmp"
        with open(tmp, "w") as f:
            json.dump({"fetched_at": now_ts,
                       "radiation": {k.isoformat(): v for k, v in data.radiation.items()},
                       "temperature": {k.isoformat(): v for k, v in data.temperature.items()}}, f)
        os.replace(tmp, cache_path)
    except OSError:
        pass
    return data, False


# ─── Inputs: overnight load profile from HA history ──────────────────────────

def _hourly_means(items: list, tz) -> dict:
    """{(local date, hour): mean numeric state} for one entity's history list."""
    buckets: dict = {}
    for item in items:
        try:
            value = float(item["state"])
            changed = datetime.fromisoformat(item["last_changed"])
        except (KeyError, TypeError, ValueError):
            continue
        local = changed.astimezone(tz) if tz else changed.astimezone()
        buckets.setdefault((local.date(), local.hour), []).append(value)
    return {k: sum(v) / len(v) for k, v in buckets.items()}


def build_load_profile(history: list, tz=None, night_hours=NIGHT_HOURS,
                       min_nights: int = 3) -> dict[int, float] | None:
    """Hour-of-day -> kW house load, from HA history of battery + grid power.

    At night there is no solar, so battery + grid (discharge +, import +) is the
    house load. Day hours get the mean of the night hours. None if fewer than
    min_nights nights have data.
    """
    series = {}
    for items in history:
        if items and "entity_id" in items[0]:
            series[items[0]["entity_id"]] = _hourly_means(items, tz)
    bat, grid = series.get(LOAD_ENTITIES[0]), series.get(LOAD_ENTITIES[1])
    if not bat or not grid:
        return None
    per_hour: dict = {h: [] for h in night_hours}
    nights = set()
    for key in bat.keys() & grid.keys():
        day, hour = key
        if hour not in per_hour:
            continue
        per_hour[hour].append(max(0.0, (bat[key] + grid[key]) / 1000.0))
        if hour == 22:
            nights.add(day)
    if len(nights) < min_nights:
        return None
    means = {h: sum(v) / len(v) for h, v in per_hour.items() if v}
    fill = sum(means.values()) / len(means)
    return {h: means.get(h, fill) for h in range(24)}


def fetch_load_history(ha_url: str, token: str, days: int = 7, timeout: int = 30) -> list:
    """Raw HA history (minimal_response) for battery + grid power. Raises on error."""
    end = datetime.now(timezone.utc).replace(microsecond=0)
    start = end - timedelta(days=days)

    def quote(t: datetime) -> str:
        return urllib.parse.quote(t.isoformat(), safe="")

    url = (f"{ha_url}/api/history/period/{quote(start)}"
           f"?filter_entity_id={','.join(LOAD_ENTITIES)}"
           f"&end_time={quote(end)}&minimal_response&no_attributes")
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read())


def load_profile_cached(cache_path: str, max_age_s: int,
                        fetch: Callable[[], dict[int, float] | None],
                        now_ts: float | None = None) -> dict[int, float] | None:
    """Fresh cache -> cached profile. Else fetch and rewrite the cache.
    If fetching fails, a stale cache beats nothing. Never raises."""
    now_ts = time.time() if now_ts is None else now_ts
    cached = None
    try:
        with open(cache_path) as f:
            data = json.load(f)
        cached = {int(h): float(v) for h, v in data["profile"].items()}
        if now_ts - float(data["built_at"]) < max_age_s:
            return cached
    except Exception:
        pass
    try:
        fresh = fetch()
    except Exception:
        fresh = None
    if not fresh:
        return cached
    try:
        tmp = f"{cache_path}.tmp"
        with open(tmp, "w") as f:
            json.dump({"built_at": now_ts, "profile": {str(h): v for h, v in fresh.items()}}, f)
        os.replace(tmp, cache_path)
    except OSError:
        pass
    return fresh
