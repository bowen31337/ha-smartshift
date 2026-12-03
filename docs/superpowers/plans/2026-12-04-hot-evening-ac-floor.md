# Hot-evening AC reserve Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** on evenings forecast above 25°C, the export-window floor keeps enough extra charge for 2 hours of 5.3 kW AC after the window ends.

**Architecture:** one open-meteo request now returns hourly `temperature_2m` alongside `shortwave_radiation`. Both are cached in `.radiation_cache.json` and passed into the existing hour-by-hour simulation in `compute_window_floor`. That function adds the AC load to the hot hours just after the window, and the existing binary search turns it into a higher floor.

**Tech Stack:** Python 3.11+ stdlib only (the code runs on the HA container's Python), unittest via pytest, uv.

**Spec:** `docs/superpowers/specs/2026-12-04-hot-evening-ac-floor-design.md`

**Working setup:** the live checkout `/home/bowen/ha-smartshift` on host `bowen` is production (cron runs it every 5 min), so don't edit it directly.
- Clone it into the scratchpad: `git clone bowen:/home/bowen/ha-smartshift repo`.
- Branch `feat/hot-evening-ac` off `feat/clock-driven-export-window`.
- Run tests locally with `uv run --no-project --with pytest python -m pytest -q tests/`.
- Deploy in Task 3 by fast-forward merge on bowen.
- In the clone, `origin` is the bowen checkout, not GitHub. The live repo's own `origin` is the public GitHub repo: never push there.

## Global Constraints
- Trigger: forecast temperature strictly **above** `WINDOW_AC_TEMP_C` (default `25`).
- AC load: `WINDOW_AC_KW` (default `5.3`) kW for each of the `WINDOW_AC_HOURS` (default `2`) hour-starts `t` with `pv_from <= t < pv_from + WINDOW_AC_HOURS h`. `pv_from` is the window end, 21:00.
- `WINDOW_LOAD_MARGIN` is **not** applied to the AC load.
- `temperature_2m` is keyed to its stamped hour (no shift). Radiation keeps its −1 h shift.
- Missing temperature (absent key, `None`, or a pre-change cache) → no AC for that hour. It never raises and never triggers the 40% fallback.
- Reason suffix, exact format: `; AC +5.3 kW at 21h, 22h (29.8/28.5°C)`. Hours are `%Hh` joined by `, `; temperatures are `.1f` joined by `/`; kW uses `:g`.
- `WINDOW_AC_KW=0` disables the feature (identical floor, no AC text).
- No new API call; clamp and hold rules are unchanged.

## Review Focus
- An old `.radiation_cache.json` without a `temperature` key is read during a fetch failure → the floor still computes, with no AC. Test in Task 1.
- open-meteo returns `null` for some `temperature_2m` hours → those hours are skipped, no crash. Test in Task 1.
- Forecast exactly 25.0°C → no AC (strictly above). Test in Task 2.
- No export window configured (`pv_from=None`) → no AC even when hot. Test in Task 2.
- The floor computed outside the window (HA's preview for the next window) applies the AC from that window's 21h/22h forecast. Test in Task 2.

---

### Task 1: Forecast carries temperature (no behaviour change)

**Files:**
- Modify: `scripts/window_floor.py`. Replace `fetch_radiation` (lines 157-162) and `radiation_cached` (165-192); add `parse_temperature` after `parse_radiation`.
- Modify: `scripts/inverter_control.py:995-997` (`get_window_floor`).
- Test: `tests/test_window_floor.py` (`TestParseAndFetchRadiation`, `TestRadiationCached`), `tests/test_inverter_control.py` (`TestGetWindowFloor`, 10 `fetch_radiation` patches).

**Interfaces:**
- Produces, in `window_floor.py`:
  - `@dataclass class Forecast: radiation: dict[datetime, float]; temperature: dict[datetime, float] = field(default_factory=dict)`
  - `parse_temperature(payload: dict) -> dict[datetime, float]`: naive local hour → °C, with no shift. `None` values are dropped; a missing `temperature_2m` key gives `{}`.
  - `fetch_forecast(lat: float, lon: float, days: int = 5, timeout: int = 10) -> Forecast`: one request with `hourly=shortwave_radiation,temperature_2m`. `fetch_radiation` is deleted.
  - `forecast_cached(cache_path: str, max_age_s: int, fetch: Callable[[], Forecast], now_ts: float | None = None) -> tuple[Forecast, bool]`: same fallback rules as before. The cache JSON is `{"fetched_at", "radiation": {iso: v}, "temperature": {iso: v}}`. A cache without `temperature` loads as `{}`. `radiation_cached` is deleted.
- In `get_window_floor`: `forecast, from_cache = wfl.forecast_cached(RADIATION_CACHE_FILE, RADIATION_CACHE_MAX_AGE_S, lambda: wfl.fetch_forecast(LATITUDE, LONGITUDE))`, then `compute_window_floor(sim_start, forecast.radiation, ...)` as today.

- [ ] **Step 1: Write the failing tests** in `tests/test_window_floor.py`. Rename `test_fetch_radiation_url` → `test_fetch_forecast_url` and port the four `TestRadiationCached` tests (rename the class `TestForecastCached`) to `forecast_cached` with `Forecast(...)` data, plus:

```python
def test_parse_temperature_no_shift_and_none(self):
    payload = {"hourly": {"time": ["2026-12-03T21:00", "2026-12-03T22:00"],
                          "temperature_2m": [29.8, None]}}
    self.assertEqual(wf.parse_temperature(payload), {dt.datetime(2026, 12, 3, 21): 29.8})
    self.assertEqual(wf.parse_temperature({"hourly": {"time": []}}), {})

# test_fetch_forecast_url: URL contains "hourly=shortwave_radiation,temperature_2m";
# body {"time": ["2026-11-24T12:00"], "shortwave_radiation": [500], "temperature_2m": [27.5]}
# -> Forecast({dt(2026,11,24,11): 0.5}, {dt(2026,11,24,12): 27.5})

def test_cache_round_trips_temperature(self):   # in TestForecastCached
    fc = wf.Forecast({dt.datetime(2026, 11, 24, 11): 0.8}, {dt.datetime(2026, 12, 3, 21): 29.8})
    wf.forecast_cached(self.path, 86400, MagicMock(return_value=fc), now_ts=1000)
    out, cached = wf.forecast_cached(self.path, 86400, MagicMock(side_effect=OSError("x")), now_ts=2000)
    self.assertEqual((out, cached), (fc, True))

def test_old_cache_without_temperature(self):
    with open(self.path, "w") as f:
        json.dump({"fetched_at": 1000, "radiation": {"2026-11-24T11:00:00": 0.8}}, f)
    out, cached = wf.forecast_cached(self.path, 86400, MagicMock(side_effect=OSError("x")), now_ts=2000)
    self.assertEqual((out.radiation, out.temperature, cached), ({dt.datetime(2026, 11, 24, 11): 0.8}, {}, True))
```

- [ ] **Step 2: Run the tests and confirm they fail.** Run `uv run --no-project --with pytest python -m pytest -q tests/test_window_floor.py`. Expected: FAIL with `AttributeError: ... 'parse_temperature'` / `'Forecast'`.
- [ ] **Step 3: Implement** the four Produces items in `scripts/window_floor.py`. Write the cache atomically with the existing tmp + `os.replace`.
- [ ] **Step 4: Switch the caller.** Point `get_window_floor` at `forecast_cached`/`fetch_forecast`. In `TestGetWindowFloor`, replace every `patch.object(ic.wfl, "fetch_radiation", return_value=X)` with `patch.object(ic.wfl, "fetch_forecast", return_value=ic.wfl.Forecast(X))`; keep `side_effect` patches as they are, under the new name. Give `_floor()` an extra `temp=None` parameter that goes into `Forecast(rad or self.rad, temp or {})`.
- [ ] **Step 5: Run the full suite.** Run `uv run --no-project --with pytest python -m pytest -q tests/`. Expected: all pass (175 before, plus 3 new), with no expected values changed.
- [ ] **Step 6: Commit** `feat: fetch hourly temperature with the radiation forecast`.

### Task 2: AC load on hot evenings

**Files:**
- Modify: `scripts/window_floor.py`: `FloorConfig` (lines 79-88) and `compute_window_floor` (98-141).
- Modify: `scripts/inverter_control.py`: constants after line 119; `FloorConfig(...)` and the `compute_window_floor(...)` call in `get_window_floor`.
- Modify: `.env.example` (after line 40).
- Test: `tests/test_window_floor.py` (`TestComputeWindowFloor`), `tests/test_inverter_control.py` (`TestGetWindowFloor`).

**Interfaces:**
- Consumes: `Forecast`, `forecast_cached` and `_floor(..., temp=...)` from Task 1.
- Produces:
  - `FloorConfig` gains `ac_temp_c: float = 25.0`, `ac_kw: float = 5.3`, `ac_hours: int = 2`.
  - `compute_window_floor(now, radiation, load_profile_kw, cfg, pv_from=None, temperature: dict[datetime, float] | None = None) -> FloorResult`.
  - `inverter_control.WINDOW_AC_TEMP_C` (float, env, `"25"`), `WINDOW_AC_KW` (float, `"5.3"`), `WINDOW_AC_HOURS` (int, `"2"`).
- Behaviour: after building `load`, add `cfg.ac_kw` to each hour `t` that meets all of: `pv_from <= t < pv_from + timedelta(hours=cfg.ac_hours)`, `temperature.get(t)` is not None and is `> cfg.ac_temp_c`, and `cfg.ac_kw > 0`. Compute `load_desc` from the load **before** the AC is added. Append the AC suffix to the reason in both the hold and normal branches.

- [ ] **Step 1: Write the failing tests** in `TestComputeWindowFloor`. Shared setup: `now = dt.datetime(2026, 11, 23, 19, 0)`, `rad = self._rad(now, 96, 5.0)`, `prof = {h: 1.0 for h in range(24)}`, `cfg = wf.FloorConfig(load_margin=1.0, floor_min=10.0)`, `pv_from = dt.datetime(2026, 11, 23, 21, 0)`, `hot = {pv_from: 29.8, pv_from + dt.timedelta(hours=1): 28.5}`.

```python
def test_hot_evening_adds_two_hours_of_ac(self):
    # 2 h x 5.3 kW = 10.6 kWh = 23.04 % of 46 kWh, no margin on AC
    base = wf.compute_window_floor(now, rad, prof, cfg, pv_from=pv_from)
    ac = wf.compute_window_floor(now, rad, prof, cfg, pv_from=pv_from, temperature=hot)
    self.assertAlmostEqual(ac.floor_soc - base.floor_soc, 23.0, delta=0.2)
    self.assertIn("AC +5.3 kW at 21h, 22h (29.8/28.5°C)", ac.reason)
    self.assertIn("load 1.00 kW", ac.reason)          # load_desc excludes the AC

def test_ac_only_counts_hot_hours_in_span(self):
    # 22h cool, 23h hot but outside the 2-hour span -> only 21h counts: +11.5 %
    temps = {pv_from: 26.0, pv_from + dt.timedelta(hours=1): 24.0, pv_from + dt.timedelta(hours=2): 30.0}
    # assert difference vs base ≈ 11.5 (delta 0.2) and "AC +5.3 kW at 21h (26.0°C)" in reason

def test_exactly_threshold_is_not_hot(self):          # {21h: 25.0, 22h: 25.0} -> floor == base, "AC" not in reason
def test_no_window_no_ac(self):                       # pv_from=None, temperature=hot -> == base without pv_from
def test_ac_kw_zero_disables(self):                   # FloorConfig(..., ac_kw=0) + hot -> == base, "AC" not in reason
def test_missing_temperature_no_ac(self):             # temperature={} and temperature=None -> == base
```

In `TestGetWindowFloor`:

```python
def test_hot_evening_raises_floor_with_reason(self):
    hot = {_dt(2026, 11, 23, 21, 0): 29.8, _dt(2026, 11, 23, 22, 0): 28.5}
    base, ac = self._floor(self.now), self._floor(self.now, temp=hot)
    self.assertAlmostEqual(ac["floor_soc"] - base["floor_soc"], 23.0, delta=0.3)
    self.assertIn("AC +5.3 kW", ac["reason"])

def test_preview_uses_next_windows_evening(self):
    # at 10:00 the preview for the 17:00 window uses that evening's 21h/22h
    hot = {_dt(2026, 11, 23, 21, 0): 29.8, _dt(2026, 11, 23, 22, 0): 28.5}
    self.assertEqual(self._floor(_dt(2026, 11, 23, 10, 0), temp=hot)["floor_soc"],
                     self._floor(_dt(2026, 11, 23, 17, 0), temp=hot)["floor_soc"])
    self.assertIn("AC +5.3 kW", self._floor(_dt(2026, 11, 23, 10, 0), temp=hot)["reason"])

def test_ac_kw_env_zero_disables(self):               # patch.object(ic, "WINDOW_AC_KW", 0.0) + hot -> == base
```

- [ ] **Step 2: Run the tests and confirm they fail.** Run the full suite. Expected: the new tests FAIL (`unexpected keyword argument 'temperature'`; reason missing `AC`).
- [ ] **Step 3: Implement** the Produces items. In `get_window_floor`, pass `ac_temp_c=WINDOW_AC_TEMP_C, ac_kw=WINDOW_AC_KW, ac_hours=WINDOW_AC_HOURS` to `FloorConfig` and `temperature=forecast.temperature` to `compute_window_floor`. Add to `.env.example` after line 40:
  ```
  #WINDOW_AC_TEMP_C=25        # evening hour forecast above this -> AC reserve for that hour
  #WINDOW_AC_KW=5.3           # AC draw (measured 2026-12-03); 0 = no AC reserve
  #WINDOW_AC_HOURS=2          # hours after the window end the AC may run
  ```
- [ ] **Step 4: Run the full suite.** Expected: all pass.
- [ ] **Step 5: Commit** `feat: reserve charge for AC on hot evenings in the window floor`.

### Task 3: Deploy and verify live

**Files:** none new. This task merges the branch into the live checkout on bowen.

- [ ] **Step 1: Pre-flight on bowen.** Check that `git -C /home/bowen/ha-smartshift status --short` shows no changes to `scripts/window_floor.py`, `scripts/inverter_control.py`, the tests or `.env.example`. The other people's edits (`advisor_v2.py`, `run_smartshift.sh`, json files) must be left alone.
- [ ] **Step 2: Bring the branch over.** From the clone, run `git push origin feat/hot-evening-ac`. That `origin` is `bowen:/home/bowen/ha-smartshift`, and this adds a branch there rather than touching the checked-out one. Then on bowen run `git merge --ff-only feat/hot-evening-ac`. Expected: fast-forward, and only the files listed above change.
- [ ] **Step 3: Run the suite on bowen.** Run `ssh bowen 'cd /home/bowen/ha-smartshift && uv run pytest -q'`. Expected: all pass.
- [ ] **Step 4: Check the next 5-minute cycle.** Grep `smartshift.log` for that cycle's `Window floor` line and look for any `Traceback|ERROR`. Expected: a forecast-source floor with no traceback, and `.radiation_cache.json` now has a `temperature` key. Today (2026-12-04) has 24.3°C at 21h and 22h, so the reason should have **no** AC text. Print the cached 21h/22h temperatures to show why.
- [ ] **Step 5: Exercise the hot path against live data**, read-only. Inside the container, call `get_window_floor` with `WINDOW_AC_TEMP_C` patched to 20 in-process only, and confirm the reason gains `AC +5.3 kW at 21h, 22h (...)` with a floor about 23 points higher. Don't write state files: use a temp `RADIATION_CACHE_FILE`.
- [ ] **Step 6: Record it.** Add a line to the HA SmartShift memory: what the AC reserve does, the three settings, and the 5.3 kW source.
