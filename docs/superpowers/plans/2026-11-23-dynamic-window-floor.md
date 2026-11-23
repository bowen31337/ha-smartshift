# Dynamic Export-Window Floor Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Replace the static `WINDOW_FLOOR_SOC=30` export-window floor with a floor computed each run from a 72 h solar forecast and the measured overnight load, so the battery keeps enough reserve to reach the next solar refill.

**Architecture:** A new stdlib-only module `scripts/window_floor.py` holds the pure battery simulation plus its two data inputs (open-meteo radiation, HA-history load profile). `inverter_control.py` gains one memoised `get_window_floor()` that uses those, falls back safely, and is called by `decide_action` (inside the window) and `save_state` (for the HA sensor). A new HA command_line sensor shows the floor and its reason.

**Tech Stack:** Python stdlib only (runs on the HA container's Python 3.14 and the host venv's 3.11), unittest/pytest, Home Assistant YAML.

**Spec:** `docs/superpowers/specs/2026-11-23-dynamic-window-floor-design.md`

## Global Constraints

- No third-party imports in `scripts/`. Code must run on Python 3.11 and 3.14.
- Build in a git worktree. The live controller runs `~/ha-smartshift/scripts/*.py` every 5 min, so nothing touches the live checkout until Task 5.
- **Do not commit.** Replace every "commit" step with "leave uncommitted". The owner decides on commits.
- Defaults (env-overridable): `WINDOW_DYNAMIC_FLOOR=1`, `WINDOW_FLOOR_SOC=30` (now the minimum), `WINDOW_FLOOR_MAX=80`, `WINDOW_FLOOR_FALLBACK=40`, `PV_KWH_PER_RAD=17.5`, `WINDOW_PV_DERATE=0.5`, `WINDOW_LOAD_MARGIN=1.15`, `WINDOW_FALLBACK_LOAD_KW=0.9`, `INVERTER_MIN_SOC=10`, horizon 72 h, refill 90%, max 95%, charge efficiency 0.95, `LOAD_PROFILE_FILE=/ha-smartshift/.load_profile.json`, profile cache max age 86400 s, history window 7 days, night hours 21:00–04:59.
- New tests must not read live files (`/ha-smartshift/*`, `~/ha-smartshift/.ai_advice.json`) or the network.
- 11 tests in `tests/test_inverter_control.py` already fail because they read the live `.ai_advice.json`. Leave them alone; the bar is no new failures.

## Review Focus

1. **Forecast API down or slow:** the floor must be `max(WINDOW_FLOOR_FALLBACK, WINDOW_FLOOR_SOC)` = 40%, never the 30% minimum. Test: `test_fetch_error_uses_fallback` (Task 3).
2. **HA history unreachable or token missing:** use a flat 0.9 kW load, still forecast-based, and say so in the reason. Test: `test_no_profile_uses_flat_load` (Task 3).
3. **Floor jitter between 5-min runs** toggling the inverter mode: the floor must be identical for any minute within the same hour. Test: `test_same_hour_same_floor` (Task 1).
4. **Forecast shorter than 72 h** (a partial payload): simulate the hours available. Fewer than 12 hours → `ValueError`, which the caller turns into the fallback. Test: `test_short_forecast_raises` (Task 1).
5. **UTC timestamps in HA history:** bucket by local hour. A 10:00Z sample is 21:00 AEDT, a night hour. Test: `test_utc_history_bucketed_local` (Task 2).

---

### Task 1: Battery reserve simulation (pure core)

**Files:**
- Create: `scripts/window_floor.py`
- Test: `tests/test_window_floor.py`

**Interfaces:**
- Produces:
  - `required_floor(load_kwh: Sequence[float], pv_kwh: Sequence[float], capacity_kwh: float, min_soc: float, refill_soc: float = 90.0, max_soc: float = 95.0, charge_eff: float = 0.95) -> float | None`: the smallest starting SoC % (≥ `min_soc`) such that the hourly simulation never drops below `min_soc` before SoC first reaches `refill_soc` or the sequence ends. Returns `None` if even a start at `max_soc` fails.
  - `@dataclass FloorConfig(capacity_kwh=46.0, inverter_min_soc=10.0, floor_min=30.0, floor_max=80.0, pv_kwh_per_rad=17.5, pv_derate=0.5, load_margin=1.15, horizon_h=72)`
  - `@dataclass FloorResult(floor_soc: float, source: str, reason: str)`
  - `compute_window_floor(now: datetime, radiation: dict[datetime, float], load_profile_kw: dict[int, float], cfg: FloorConfig) -> FloorResult`. `radiation` maps naive local hour-start → kWh/m² for that hour; `source="forecast"`.

- [ ] **Step 1: Write the failing tests**

```python
# tests/test_window_floor.py
import sys, os, datetime as dt, unittest
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))
import window_floor as wf

class TestRequiredFloor(unittest.TestCase):
    def test_overnight_then_sun(self):      # 10 kWh deficit on 50 kWh pack -> 10% + 20%
        f = wf.required_floor([1.0]*10 + [1.0]*10, [0.0]*10 + [5.0]*10, 50.0, 10.0)
        self.assertAlmostEqual(f, 30.0, delta=0.2)
    def test_multi_day_deficit(self):       # 3 x (10*1.0 + 14*0.5) = 51 kWh on 100 kWh -> 61%
        load, pv = [], []
        for _ in range(3):
            load += [1.0]*24; pv += [0.0]*10 + [0.5]*14
        self.assertAlmostEqual(wf.required_floor(load, pv, 100.0, 10.0), 61.0, delta=0.2)
    def test_refill_stops_accounting(self): # deficit after refill is ignored
        load = [1.0]*5 + [0.0] + [1.0]*50
        pv = [0.0]*5 + [200.0] + [0.0]*50
        self.assertAlmostEqual(wf.required_floor(load, pv, 50.0, 10.0), 20.0, delta=0.2)
    def test_charge_efficiency(self):       # 10 kWh surplus stores 9.5; then 19.5 kWh deficit -> needs 10 kWh start reserve
        load = [0.0] + [19.5]; pv = [10.0] + [0.0]
        self.assertAlmostEqual(wf.required_floor(load, pv, 100.0, 10.0), 20.0, delta=0.2)
    def test_infeasible_returns_none(self):
        self.assertIsNone(wf.required_floor([10.0]*24, [0.0]*24, 46.0, 10.0))
    def test_no_deficit_returns_min(self):
        self.assertAlmostEqual(wf.required_floor([0.5]*24, [5.0]*24, 46.0, 10.0), 10.0, delta=0.2)

class TestComputeWindowFloor(unittest.TestCase):
    def _rad(self, start, hours, day_kwh_m2):  # sun 07:00-16:59, flat per hour
        return {start + dt.timedelta(hours=i): (day_kwh_m2/10 if 7 <= (start + dt.timedelta(hours=i)).hour < 17 else 0.0)
                for i in range(hours)}
    def test_sunny_clamps_to_min(self):
        now = dt.datetime(2026, 11, 23, 19, 10)
        r = wf.compute_window_floor(now, self._rad(now.replace(minute=0), 96, 7.0), {h: 0.5 for h in range(24)}, wf.FloorConfig())
        self.assertEqual(r.floor_soc, 30.0); self.assertEqual(r.source, "forecast")
    def test_rainy_run_hits_max(self):
        now = dt.datetime(2026, 11, 23, 19, 10)
        r = wf.compute_window_floor(now, self._rad(now.replace(minute=0), 96, 0.3), {h: 1.0 for h in range(24)}, wf.FloorConfig())
        self.assertEqual(r.floor_soc, 80.0); self.assertIn("80", r.reason)
    def test_same_hour_same_floor(self):
        base = dt.datetime(2026, 11, 23, 19, 0)
        rad = self._rad(base, 96, 2.0); prof = {h: 0.9 for h in range(24)}
        a = wf.compute_window_floor(base.replace(minute=5), rad, prof, wf.FloorConfig())
        b = wf.compute_window_floor(base.replace(minute=55), rad, prof, wf.FloorConfig())
        self.assertEqual(a.floor_soc, b.floor_soc)
    def test_short_forecast_raises(self):
        now = dt.datetime(2026, 11, 23, 19, 0)
        with self.assertRaises(ValueError):
            wf.compute_window_floor(now, self._rad(now, 11, 5.0), {h: 0.9 for h in range(24)}, wf.FloorConfig())
    def test_reason_lists_daily_pv(self):
        now = dt.datetime(2026, 11, 23, 19, 0)
        r = wf.compute_window_floor(now, self._rad(now, 96, 4.0), {h: 0.9 for h in range(24)}, wf.FloorConfig())
        self.assertIn("Tue", r.reason)       # 2026-11-24 is a Tuesday
```

- [ ] **Step 2: Run and confirm failure.** `.venv/bin/python -m pytest tests/test_window_floor.py -q` → FAIL (`ModuleNotFoundError: window_floor`).

- [ ] **Step 3: Implement `required_floor`, `FloorConfig`, `FloorResult`, `compute_window_floor` in `scripts/window_floor.py`.**
  - `required_floor`: simulate per hour with `net = load - pv`. A positive net drains the battery; a negative net adds `-net*charge_eff`, capped at `max_soc`. Fail below `min_soc` (1e-9 tolerance); succeed once `e >= refill_soc`. If a start at `min_soc` already succeeds, return `min_soc`. Otherwise binary-search the start SoC between `min_soc` and `max_soc` for 40 iterations and return the upper bound rounded **up** to 0.1 (`math.ceil(hi * 10 - 1e-6) / 10`).
  - `compute_window_floor`: take hour starts from `now` truncated to the hour, for up to `horizon_h` consecutive hours present in `radiation`; stop at the first missing hour. Fewer than 12 hours → `ValueError("forecast covers only N h")`. For each hour, `load = profile[hour] * load_margin` and `pv = rad * pv_kwh_per_rad * pv_derate`. Floor = `floor_max` if the result is `None`, else `min(max(raw, floor_min), floor_max)`.
  - Reason: the raw need in %, plus the derated PV per calendar day after today (`"Tue 49 / Wed 33 / Thu 41 kWh"`, using `%a`), plus the mean load × margin. When infeasible: `"forecast deficit exceeds battery over 72h -> hold at 80%"`.

- [ ] **Step 4: Run tests.** `.venv/bin/python -m pytest tests/test_window_floor.py -q` → all pass.

- [ ] **Step 5: Leave uncommitted.**

---

### Task 2: Forecast and load-profile inputs

**Files:**
- Modify: `scripts/window_floor.py`
- Test: `tests/test_window_floor.py`

**Interfaces:**
- Consumes: nothing from Task 1.
- Produces:
  - `parse_radiation(payload: dict) -> dict[datetime, float]`: from open-meteo `hourly.time` (naive local ISO) and `hourly.shortwave_radiation` (W/m², `None` → 0), returns kWh/m² = W/1000.
  - `fetch_radiation(lat: float, lon: float, days: int = 4, timeout: int = 10) -> dict[datetime, float]`: GET `https://api.open-meteo.com/v1/forecast?latitude={lat}&longitude={lon}&hourly=shortwave_radiation&timezone=Australia/Sydney&forecast_days={days}` → `parse_radiation`. Raises on any error.
  - `build_load_profile(history: list[list[dict]], tz=None, night_hours=(21, 22, 23, 0, 1, 2, 3, 4), min_nights: int = 3) -> dict[int, float] | None`: HA `/api/history/period` minimal-response format. Each inner list is one entity; its first item carries `entity_id`. Items carry `state` and `last_changed` (UTC ISO). Use `sensor.battery_power_raw` + `sensor.grid_power_raw`; non-numeric states are skipped. Mean per (local date, hour) for each entity; net kW = (bat + grid)/1000, clamped ≥ 0. Profile = per-hour-of-day mean over night hours; the other 16 hours get the mean of the night-hour values. Return `None` when fewer than `min_nights` distinct dates have a 22:00 bucket with both entities. `tz=None` means the system local zone (`.astimezone()`).
  - `fetch_load_history(ha_url: str, token: str, days: int = 7, timeout: int = 30) -> list`: GET `{ha_url}/api/history/period/{start}?filter_entity_id=sensor.battery_power_raw,sensor.grid_power_raw&end_time={end}&minimal_response&no_attributes`, with timestamps as UTC ISO run through `urllib.parse.quote` and `Authorization: Bearer`. Raises on error.
  - `load_profile_cached(cache_path: str, max_age_s: int, fetch: Callable[[], dict[int, float] | None], now_ts: float | None = None) -> dict[int, float] | None`: if the cache (`{"built_at": ts, "profile": {"21": kw, ...}}`) is fresh, return it. Otherwise call `fetch`; on success, write the cache and return. If `fetch` raises or returns `None`, return the stale cache if one exists, else `None`. Never raises.

- [ ] **Step 1: Write the failing tests** in `tests/test_window_floor.py`:
  - `test_parse_radiation_units_and_none`: payload with times `["2026-11-24T12:00","2026-11-24T13:00"]` and radiation `[800, None]` → `{datetime(2026,11,24,12): 0.8, datetime(2026,11,24,13): 0.0}`.
  - `test_fetch_radiation_url` (patch `urllib.request.urlopen`): the URL contains `forecast_days=4`, `hourly=shortwave_radiation` and `timezone=Australia/Sydney`.
  - `test_build_profile_night_and_day`: 3 nights; at each local 21:00–04:00 hour, bat=900 and grid=100 → profile[h]=1.0 for night hours and 1.0 for day hours.
  - `test_build_profile_too_few_nights`: 2 nights → `None`.
  - `test_utc_history_bucketed_local`: `last_changed` `"2026-11-20T10:00:05+00:00"` with `tz=timezone(timedelta(hours=11))` lands in local hour 21.
  - `test_build_profile_skips_unavailable`: states `"unavailable"` are ignored, not raised on.
  - `test_cache_fresh_skips_fetch`, `test_cache_stale_refetches_and_writes`, `test_fetch_fails_returns_stale_cache`, `test_no_cache_and_fetch_fails_returns_none`: use `tempfile.TemporaryDirectory()` and a `MagicMock` fetch; assert the call count and the returned dict (keys are ints).

- [ ] **Step 2: Run and confirm the new tests fail** (`AttributeError`).
- [ ] **Step 3: Implement the five functions** with the signatures above (stdlib `urllib`, `json`, `ssl` with no verification for HA, matching `_ha_get_entity`).
- [ ] **Step 4: Run** `.venv/bin/python -m pytest tests/test_window_floor.py -q` → all pass.
- [ ] **Step 5: Leave uncommitted.**

---

### Task 3: Wire into inverter_control

**Files:**
- Modify: `scripts/inverter_control.py` (config block after `FIXED_FIT_CKWH` ~line 79; `decide_action` window branch ~lines 923–949; `save_state` export_window block ~lines 1067–1074)
- Modify: `.env.example` (document the new vars)
- Test: `tests/test_inverter_control.py` (new classes at the end)

**Interfaces:**
- Consumes: from `window_floor`: `FloorConfig`, `compute_window_floor`, `fetch_radiation`, `build_load_profile`, `fetch_load_history`, `load_profile_cached` (exact signatures in Tasks 1–2).
- Produces: `get_window_floor(now: datetime | None = None) -> dict` with keys `floor_soc: float`, `source: "forecast" | "fallback" | "static"` and `reason: str`, memoised in module global `_window_floor_cache` and reset by `_reset_window_floor_cache()`.

- [ ] **Step 1: Write the failing tests** (add a `setUp` that calls `ic._reset_window_floor_cache()`):
  - `TestGetWindowFloor.test_disabled_returns_static`: `patch.object(ic, "WINDOW_DYNAMIC_FLOOR", False)` → `{"floor_soc": 30.0, "source": "static", ...}`.
  - `test_fetch_error_uses_fallback`: `fetch_radiation` raises `OSError` → `floor_soc == 40.0` and `source == "fallback"`; the reason contains `"forecast unavailable"`.
  - `test_forecast_path`: patch `fetch_radiation` → 96 h sunny dict, `load_profile_cached` → `{h: 0.5}` → `source == "forecast"`, `floor_soc == 30.0`.
  - `test_no_profile_uses_flat_load`: `load_profile_cached` → `None` → `source == "forecast"`; the reason contains `"flat"`.
  - `test_memoised_one_fetch_per_run`: call twice → `fetch_radiation.call_count == 1`.
  - `TestDecideActionDynamicFloor` (patch `EXPORT_WINDOW="17:00-21:00"`, `in_export_window` → True, `get_window_floor` → `{"floor_soc": 45.0, "source": "forecast", "reason": "x"}`, `_load_advice` → `{}`): `decide_action(10.0, 40, -10.0) == "self_consumption"`; `decide_action(10.0, 50, -10.0) == "discharge"`.
  - `TestSaveStateWindowFloor`: with `EXPORT_WINDOW` set and `get_window_floor` patched to the dict above, the written JSON `export_window` has `floor_soc == 45.0`, `floor_source == "forecast"` and `floor_reason == "x"`.

- [ ] **Step 2: Run and confirm the new tests fail.**
- [ ] **Step 3: Implement.**
  - Add the config constants from Global Constraints; `WINDOW_DYNAMIC_FLOOR = os.environ.get("WINDOW_DYNAMIC_FLOOR", "1") != "0"`. Import with `import window_floor as wfl`.
  - `get_window_floor`:
    - Static when disabled.
    - Otherwise call `wfl.fetch_radiation(LATITUDE, LONGITUDE)`. Build the profile via `wfl.load_profile_cached(LOAD_PROFILE_FILE, 86400, fetch=lambda: wfl.build_load_profile(wfl.fetch_load_history(HA_URL, token)))`, with the token read from `HA_TOKEN_FILE`; a missing token makes the fetch return `None`.
    - Profile `None` → `{h: WINDOW_FALLBACK_LOAD_KW}`, with `" (flat load fallback)"` appended to the reason.
    - `compute_window_floor` with `FloorConfig(capacity_kwh=BATTERY_CAPACITY_KWH, inverter_min_soc=INVERTER_MIN_SOC, floor_min=WINDOW_FLOOR_SOC, floor_max=WINDOW_FLOOR_MAX, pv_kwh_per_rad=PV_KWH_PER_RAD, pv_derate=WINDOW_PV_DERATE, load_margin=WINDOW_LOAD_MARGIN)`.
    - Any exception → fallback `max(WINDOW_FLOOR_FALLBACK, WINDOW_FLOOR_SOC)` with reason `f"forecast unavailable: {e}"`.
    - Log one INFO line: `Window floor {floor:.1f}% ({source}): {reason}`.
  - `decide_action`: compute `window_floor = max(get_window_floor()["floor_soc"], SOC_MIN)` **inside** the `if in_export_window():` branch, replacing `max(WINDOW_FLOOR_SOC, SOC_MIN)`; the log messages keep their wording.
  - `save_state`: in the `export_window` dict, `floor_soc`, `floor_source` and `floor_reason` come from `get_window_floor()`.
  - `.env.example`: add each new var with a one-line comment.
- [ ] **Step 4: Run** `.venv/bin/python -m pytest -q` → the new tests pass, and the failures are exactly the 11 pre-existing ones (same names as the baseline).
- [ ] **Step 5: Leave uncommitted.**

---

### Task 4: HA sensor for the floor

**Files:**
- Modify: `~/homeassistant/config/configuration.yaml` (root-owned; edit via `docker exec homeassistant`, backup first to `configuration.yaml.bak-20261123-windowfloor`)

- [ ] **Step 1:** Append under `command_line:` next to the other SmartShift sensors:

```yaml
  - sensor:
      name: "SmartShift Window Floor"
      unique_id: "smartshift_window_floor"
      command: "cat /ha-smartshift/.current_state.json 2>/dev/null | python3 -c \"import json,sys; d=json.load(sys.stdin).get('export_window',{}); print(json.dumps({'floor_soc': d.get('floor_soc'), 'source': d.get('floor_source'), 'reason': d.get('floor_reason')}))\" 2>/dev/null || echo '{}'"
      value_template: "{{ value_json.floor_soc | float(0) | round(1) }}"
      json_attributes: [source, reason]
      unit_of_measurement: "%"
      scan_interval: 300
      icon: mdi:battery-lock
```

- [ ] **Step 2:** `POST /api/config/core/check_config` → `{"result":"valid"}`.
- [ ] **Step 3:** `POST /api/services/command_line/reload`. After the first live run (Task 5), `GET /api/states/sensor.smartshift_window_floor` shows a number and a `reason` attribute.

---

### Task 5: Dry run on live data, then deploy

- [ ] **Step 1: Dry run from the worktree on the host.** Source `~/ha-smartshift/.env`, then set `STATE_FILE=<scratch>/state.json`, `LOAD_PROFILE_FILE=<scratch>/lp.json` and `HA_TOKEN_FILE=~/ha-smartshift/.ha_token`. Run `.venv/bin/python scripts/inverter_control.py --dry-run`. Expected: a `Window floor …% (forecast): …` line, with a profile built from about 7 nights (overnight ≈ 0.7–1.25 kW) and a floor in the 30–40% range for this week's forecast. No inverter writes.
- [ ] **Step 2: Deploy.** Copy `scripts/window_floor.py`, `scripts/inverter_control.py`, `tests/test_window_floor.py`, `tests/test_inverter_control.py`, `.env.example` and the spec and plan docs into `~/ha-smartshift`. Leave them uncommitted.
- [ ] **Step 3: Verify the live run.** After the next 5-min cycle, `smartshift.log` shows the `Window floor` line and no traceback. `.current_state.json` has `export_window.floor_source`, and the HA sensor has a value.
- [ ] **Rollback:** set `WINDOW_DYNAMIC_FLOOR=0` in `~/ha-smartshift/.env` (takes effect next cycle), or `git checkout scripts/inverter_control.py` in the live tree.
