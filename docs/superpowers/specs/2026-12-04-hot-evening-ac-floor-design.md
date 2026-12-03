# Hot-evening AC reserve in the export-window floor: design (short)

Date: 2026-12-04. Status: approach chosen by the owner in conversation; design awaiting approval.

## Why
On hot evenings (above 25°C) the owner runs the air conditioning for 1–2 hours. The dynamic window floor (2026-11-23 design) sizes the overnight reserve from a 7-day average night load of about 1.1 kW, so it doesn't plan for the AC. On 2026-12-03 the window stopped at 32.5%. Then at 21:48 the house load went from 1.1 kW to 6.3–6.5 kW, so the AC adds about **5.3 kW**, using about 1% of the battery every 5 minutes. Two hours of AC is about 10.6 kWh, or 23% of the 46 kWh battery.

## Goal / non-goals / anti-goals
- **Goal:** on evenings forecast above 25°C, the window keeps enough extra charge for up to 2 hours of AC after it ends.
- **Non-goals:** learning AC use from history, an HA switch, detecting whether the AC is actually on, changes to the advisor, behaviour outside the window, and any other use of temperature.
- **Anti-goals:** the AC rule must never lower the floor. A missing temperature forecast must never break the floor or trigger the 40% fallback; the floor just has no AC adjustment that run.

## Approaches considered
1. **Forecast trigger with a fixed AC size (chosen).** Add a fixed AC load to the floor's hour-by-hour simulation for hot hours right after the window.
2. **Learn from history (rejected for now).** There is only one observed AC night (2026-12-03), so it would start near zero, and it needs much more code.
3. **HA "AC tonight" switch (rejected).** The floor matters from 17:00, before the AC goes on, so someone would have to remember to set it in advance.

## Design
- **Temperature:** add open-meteo `temperature_2m` to the request the floor already makes for `shortwave_radiation`, so no extra API call. Cache it in `.radiation_cache.json` next to the radiation. Builder's call: `temperature_2m` is the value at the stamped time, not a preceding-hour mean, so the hour starting 21:00 uses the 21:00 value. Radiation keeps its −1 h shift. If an older cache has no temperature, it still works and the floor gets no AC adjustment.
- **AC hours:** the `WINDOW_AC_HOURS` (default **2**) hours starting when the window ends (21:00 and 22:00). Each of those hours forecast **above** `WINDOW_AC_TEMP_C` (default **25**) gets `WINDOW_AC_KW` (default **5.3**) added to the simulated load. My call: "over 25" is read as strictly above.
  - Example: 2026-12-03 had 29.8°C and 28.5°C, so both hours count.
  - Example: 2026-12-04 has 24.3°C at both hours, so neither counts, even though 17:00 is 34.8°C. The AC load is timed for after the window, when it was actually used.
- **No load margin on the AC:** `WINDOW_LOAD_MARGIN` (1.15) applies to the measured profile only. 5.3 kW for 2 hours is already the top of the owner's 1–2 hour estimate.
- **Where:** in the same simulation, so it applies both inside the window and to the preview HA shows for the next window. Clamping and hold rules are unchanged: 30% minimum, and 80% or more means no export. Expected effect: about +23% on hot evenings (2026-12-03: 32.5% → about 55.5%).
- **Kill switch:** `WINDOW_AC_KW=0`. The three settings are documented in `.env.example`; the code defaults apply without `.env` entries.
- **Visibility:** when AC hours apply, the floor's reason text (log line and `.current_state.json` → HA) adds e.g. `AC +5.3 kW at 21h, 22h (29.8/28.5°C)`.
- **Tests:** a hot hour adds load and raises the floor by the expected amount; cool hours, or hours outside the 2-hour span, add nothing; a missing temperature gives no change; the margin isn't applied to AC; the reason text; temperature parsing (no shift); a cache round trip with temperature; an old cache without temperature. All isolated from live files and the network, as the existing tests are.

## Left to the builder
Function and parameter names, the exact cache layout, and how temperature is passed into `compute_window_floor`.
