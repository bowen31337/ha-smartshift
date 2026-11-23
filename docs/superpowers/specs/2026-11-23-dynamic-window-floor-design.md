# Dynamic export-window floor: design (short)

Date: 2026-11-23. Status: approved by the owner in conversation.

## Why
During the 17:00–21:00 export window, `inverter_control.py` force-discharges the battery to the grid until SoC reaches a fixed floor (`WINDOW_FLOOR_SOC=30`). The owner does not want a fixed floor: after a run of rainy days, a fixed 30% can leave the house buying from the grid before solar refills the battery.

The history (HA long-term stats, Apr–Nov 2026) shows:
- Overnight need, 21:00 until solar takes over: median 7.9 kWh in spring, 90th percentile about 14 kWh in winter.
- 30% leaves about 9.2 kWh above the inverter's own 10% minimum. In spring that ran short on about 1 night in 6; in winter on about 45% of nights.
- Overcast spring days still produced 18–75 kWh. Multi-day rain only drains the battery when daily PV falls below daily load (about 18–22 kWh).

## Goal / non-goals / anti-goals
- **Goal:** each run inside the export window, compute the floor as the reserve the house needs until solar is forecast to refill the battery, looking 72 h ahead.
- **Non-goals:** no changes to the advisor (`advisor_v2.py`), to charging logic, or to behaviour outside the window. No grid-charging ahead of rain.
- **Anti-goals:** the floor must not drop below today's 30%. A forecast outage must not cause an aggressive dump.

## Approaches considered
1. **Forecast energy budget (chosen).** Hourly PV forecast and hourly load profile; simulate the battery forward; the floor is the smallest starting reserve that never breaches 10% before the battery is back to 90%. It scales with season and with how bad the rain is.
2. **Step table on Met.no condition (rejected).** "rainy" covered 18–75 kWh days here, so steps keyed on the label are too crude.
3. **Put it in advisor_v2 (rejected for now).** The advisor currently assumes a 10 kWh battery and zero solar. Too much to fix first.

## Design
- **PV forecast:** open-meteo hourly `shortwave_radiation`, `forecast_days=4`, fetched by a separate function and memoised once per run. Builder's call: this leaves `get_solar_forecast` and its tests untouched, at the cost of one extra API call per 5-min run. PV kWh per hour = radiation kWh/m² × `PV_KWH_PER_RAD` (default 17.5, calibrated on 77 days Sep–Nov 2026) × `WINDOW_PV_DERATE` (default 0.5; on 2026-11-23 the forecast was ~70 kWh against ~30 actual).
- **Load profile:** per-hour-of-day mean of `battery_power_raw + grid_power_raw` (= load − PV) over night hours 21:00–04:59, from the HA history API, last 7 days. Daytime hours use the mean of the night hours. Cached daily in `.load_profile.json`. Multiplied by `WINDOW_LOAD_MARGIN` (default 1.15). Fallback when unavailable: flat `WINDOW_FALLBACK_LOAD_KW` (default 0.9).
- **Simulation (pure function):** start now. Each hour: shortfall drains the battery, surplus charges it at 95% efficiency, capped at 95% SoC. Stop when SoC reaches 90% (refilled) or after 72 h. Binary-search the smallest reserve that keeps SoC ≥ `INVERTER_MIN_SOC` (default 10%).
- **Bounds:** floor = clamp(10% + reserve, `WINDOW_FLOOR_SOC` (30, now the minimum), `WINDOW_FLOOR_MAX` (default 80)). Forecast unavailable → `WINDOW_FLOOR_FALLBACK` (default 40).
- **Kill switch:** `WINDOW_DYNAMIC_FLOOR=0` restores the static floor.
- **Visibility:** `.current_state.json` `export_window` gets `floor_soc` (the dynamic value), `floor_reason` and `floor_source` (`forecast` / `fallback` / `static`). Each run also logs one line.
- **Tests:** pure-function tests (sunny days → 30%; three low-PV days → capped; deficit-sized reserve; no forecast → fallback), plus decide_action wiring. All isolated from live files and network.

## Changes after the final review (2026-11-23)
- open-meteo radiation is the mean of the *preceding* hour, so it is now keyed to hour-start (t − 1 h).
- No PV credit before the export window ends; the battery is being exported until then. Outside the window the floor is computed as of the next window's start, so HA shows the floor the coming window will use.
- **Cap semantics:** if the needed reserve reaches `WINDOW_FLOOR_MAX` (or can't be met at all), the floor becomes 100% and the window exports nothing. This matches what was approved ("reaching the cap just means no export that evening"); clamping to 80 would still have exported 95→80% before a multi-day deficit.
- The last good forecast is cached for 24 h and reused when a fetch fails (`source: forecast-cached`). The 40% fallback applies only when there is no forecast at all.
- Guarded import (a broken module falls back to 40%, so the watchdog failsafe still runs). The kill switch accepts 0/false/off/no.
- Tests pin `EXPORT_WINDOW=""` and temp cache paths before import, because `inverter_control` loads `../.env` itself.

## Left to the builder
Exact function names; how to cache within one run; history-API parsing details.
