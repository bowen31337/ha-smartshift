"""
Tests for scripts/window_floor.py — the dynamic export-window floor.
No network and no live files: HTTP is mocked, caches live in temp dirs.
"""
import datetime as dt
import json
import os
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))

import window_floor as wf


class TestRequiredFloor(unittest.TestCase):
    """required_floor(): smallest starting SoC that survives until solar refill."""

    def test_overnight_then_sun(self):
        # 10 h x 1 kW = 10 kWh deficit on a 50 kWh pack = 20 %, plus the 10 % minimum
        f = wf.required_floor([1.0] * 10 + [1.0] * 10, [0.0] * 10 + [5.0] * 10, 50.0, 10.0)
        self.assertAlmostEqual(f, 30.0, delta=0.2)

    def test_multi_day_deficit(self):
        # per day: 10 h x 1.0 + 14 h x 0.5 = 17 kWh; 3 days = 51 kWh on 100 kWh -> 10 + 51
        load, pv = [], []
        for _ in range(3):
            load += [1.0] * 24
            pv += [0.0] * 10 + [0.5] * 14
        self.assertAlmostEqual(wf.required_floor(load, pv, 100.0, 10.0), 61.0, delta=0.2)

    def test_refill_stops_accounting(self):
        # 5 kWh deficit (10 % of 50), then a huge surplus refills the pack;
        # the 50 h deficit afterwards must not count
        load = [1.0] * 5 + [0.0] + [1.0] * 50
        pv = [0.0] * 5 + [200.0] + [0.0] * 50
        self.assertAlmostEqual(wf.required_floor(load, pv, 50.0, 10.0), 20.0, delta=0.2)

    def test_charge_efficiency(self):
        # 10 kWh surplus stores 9.5; then 19.5 kWh deficit -> 10 kWh must be there at the start
        load = [0.0, 19.5]
        pv = [10.0, 0.0]
        self.assertAlmostEqual(wf.required_floor(load, pv, 100.0, 10.0), 20.0, delta=0.2)

    def test_infeasible_returns_none(self):
        self.assertIsNone(wf.required_floor([10.0] * 24, [0.0] * 24, 46.0, 10.0))

    def test_slow_drain_is_not_a_refill(self):
        # 0.5 kWh/h for 200 h with no sun = 100 kWh on a 100 kWh pack: infeasible.
        # A full pack sitting above 90 % while draining must not count as "refilled".
        self.assertIsNone(wf.required_floor([0.5] * 200, [0.0] * 200, 100.0, 10.0))

    def test_no_deficit_returns_min(self):
        self.assertEqual(wf.required_floor([0.5] * 24, [5.0] * 24, 46.0, 10.0), 10.0)


class TestComputeWindowFloor(unittest.TestCase):
    """compute_window_floor(): forecast + load profile -> clamped floor with a reason."""

    @staticmethod
    def _rad(start, hours, day_kwh_m2):
        """Hourly radiation: sun 07:00-16:59, day_kwh_m2 spread evenly, 0 otherwise."""
        out = {}
        for i in range(hours):
            t = start + dt.timedelta(hours=i)
            out[t] = day_kwh_m2 / 10 if 7 <= t.hour < 17 else 0.0
        return out

    def test_sunny_clamps_to_min(self):
        now = dt.datetime(2026, 11, 23, 19, 10)
        r = wf.compute_window_floor(now, self._rad(now.replace(minute=0), 96, 7.0),
                                    {h: 0.5 for h in range(24)}, wf.FloorConfig())
        self.assertEqual(r.floor_soc, 30.0)
        self.assertEqual(r.source, "forecast")

    def test_rainy_run_holds(self):
        # battery can't bridge the forecast deficit at all -> no export tonight
        now = dt.datetime(2026, 11, 23, 19, 10)
        r = wf.compute_window_floor(now, self._rad(now.replace(minute=0), 96, 0.3),
                                    {h: 1.0 for h in range(24)}, wf.FloorConfig())
        self.assertEqual(r.floor_soc, 100.0)
        self.assertIn("hold", r.reason)

    def test_need_above_cap_holds(self):
        # 2.875 kW x 12 h (19:00-07:00) = 34.5 kWh = 75 % of 46 -> needs 85 % >= 80 % cap -> hold
        now = dt.datetime(2026, 11, 23, 19, 0)
        r = wf.compute_window_floor(now, self._rad(now, 96, 50.0), {h: 2.875 for h in range(24)},
                                    wf.FloorConfig(load_margin=1.0))
        self.assertEqual(r.floor_soc, 100.0)

    def test_pv_before_pv_from_ignored(self):
        # evening sun 17:00-18:59 must not count while the battery is exporting (window ends 21:00)
        now = dt.datetime(2026, 11, 23, 17, 5)
        start = now.replace(minute=0)
        base = self._rad(start, 96, 0.0)
        for i in range(96):
            t = start + dt.timedelta(hours=i)
            if 7 <= t.hour < 17 and t.date() > start.date():
                base[t] = 0.5
        sunny_evening = dict(base)
        sunny_evening[start] = 2.0
        sunny_evening[start + dt.timedelta(hours=1)] = 2.0
        prof = {h: 1.5 for h in range(24)}
        cfg = wf.FloorConfig(floor_min=10.0)
        pv_from = dt.datetime(2026, 11, 23, 21, 0)
        with_sun = wf.compute_window_floor(now, sunny_evening, prof, cfg, pv_from=pv_from)
        without = wf.compute_window_floor(now, base, prof, cfg, pv_from=pv_from)
        self.assertEqual(with_sun.floor_soc, without.floor_soc)
        credited = wf.compute_window_floor(now, sunny_evening, prof, cfg)
        self.assertLess(credited.floor_soc, without.floor_soc)

    def test_early_window_floor_not_lower_than_later(self):
        # evening sun until 19:00, 1.5 kW load, window ends 21:00
        start = dt.datetime(2026, 11, 23, 0, 0)
        rad = {start + dt.timedelta(hours=i): 0.0 for i in range(120)}
        for i in range(120):
            t = start + dt.timedelta(hours=i)
            if 6 <= t.hour < 19:
                rad[t] = 0.5
        prof = {h: 1.5 for h in range(24)}
        cfg = wf.FloorConfig(floor_min=10.0)
        pv_from = dt.datetime(2026, 11, 23, 21, 0)
        early = wf.compute_window_floor(dt.datetime(2026, 11, 23, 17, 5), rad, prof, cfg, pv_from=pv_from)
        late = wf.compute_window_floor(dt.datetime(2026, 11, 23, 19, 5), rad, prof, cfg, pv_from=pv_from)
        self.assertGreaterEqual(early.floor_soc, late.floor_soc)

    def test_moderate_deficit_between_bounds(self):
        # 1.0 kW x 1.15 margin from 19:00 to 07:00 = 13.8 kWh = 30 % of 46 -> raw 40 %;
        # 5 kWh/m2 x 17.5 x 0.5 = 43.75 kWh/day of sun refills the pack the next day
        now = dt.datetime(2026, 11, 23, 19, 0)
        r = wf.compute_window_floor(now, self._rad(now, 96, 5.0),
                                    {h: 1.0 for h in range(24)}, wf.FloorConfig())
        self.assertAlmostEqual(r.floor_soc, 40.0, delta=0.3)

    def test_same_hour_same_floor(self):
        base = dt.datetime(2026, 11, 23, 19, 0)
        rad = self._rad(base, 96, 2.0)
        prof = {h: 0.9 for h in range(24)}
        a = wf.compute_window_floor(base.replace(minute=5), rad, prof, wf.FloorConfig())
        b = wf.compute_window_floor(base.replace(minute=55), rad, prof, wf.FloorConfig())
        self.assertEqual(a.floor_soc, b.floor_soc)

    def test_short_forecast_raises(self):
        now = dt.datetime(2026, 11, 23, 19, 0)
        with self.assertRaises(ValueError):
            wf.compute_window_floor(now, self._rad(now, 11, 5.0),
                                    {h: 0.9 for h in range(24)}, wf.FloorConfig())

    def test_reason_lists_daily_pv(self):
        now = dt.datetime(2026, 11, 23, 19, 0)
        r = wf.compute_window_floor(now, self._rad(now, 96, 4.0),
                                    {h: 0.9 for h in range(24)}, wf.FloorConfig())
        self.assertIn("Tue", r.reason)  # 2026-11-24 is a Tuesday

    # ── hot-evening AC reserve ──
    AC_NOW = dt.datetime(2026, 11, 23, 19, 0)
    AC_END = dt.datetime(2026, 11, 23, 21, 0)  # window end (pv_from); AC hours start here
    HOT = {AC_END: 29.8, AC_END + dt.timedelta(hours=1): 28.5}

    def _ac(self, temperature=None, pv_from=AC_END, **cfg):
        """Flat 1 kW, no margin, sunny next day; only the AC inputs vary."""
        config = wf.FloorConfig(**{"load_margin": 1.0, "floor_min": 10.0, **cfg})
        return wf.compute_window_floor(self.AC_NOW, self._rad(self.AC_NOW, 96, 5.0),
                                       {h: 1.0 for h in range(24)}, config,
                                       pv_from=pv_from, temperature=temperature)

    def test_hot_evening_adds_two_hours_of_ac(self):
        # 2 h x 5.3 kW = 10.6 kWh = 23.04 % of 46 kWh; no load margin on the AC
        base, ac = self._ac(), self._ac(self.HOT)
        self.assertAlmostEqual(ac.floor_soc - base.floor_soc, 23.0, delta=0.2)
        self.assertIn("AC +5.3 kW at 21h, 22h (29.8/28.5°C)", ac.reason)
        self.assertIn("load 1.00 kW", ac.reason)  # load_desc excludes the AC

    def test_ac_only_counts_hot_hours_in_span(self):
        # 22h cool; 23h hot but outside the 2-hour span -> only 21h counts: 5.3/46 = +11.5 %
        temps = {self.AC_END: 26.0, self.AC_END + dt.timedelta(hours=1): 24.0,
                 self.AC_END + dt.timedelta(hours=2): 30.0}
        base, ac = self._ac(), self._ac(temps)
        self.assertAlmostEqual(ac.floor_soc - base.floor_soc, 11.5, delta=0.2)
        self.assertIn("AC +5.3 kW at 21h (26.0°C)", ac.reason)

    def test_exactly_threshold_is_not_hot(self):
        # "over 25" -> exactly 25.0 does not trigger
        r = self._ac({self.AC_END: 25.0, self.AC_END + dt.timedelta(hours=1): 25.0})
        self.assertEqual(r.floor_soc, self._ac().floor_soc)
        self.assertNotIn("AC", r.reason)

    def test_no_window_no_ac(self):
        self.assertEqual(self._ac(self.HOT, pv_from=None).floor_soc, self._ac(pv_from=None).floor_soc)

    def test_ac_kw_zero_disables(self):
        r = self._ac(self.HOT, ac_kw=0)
        self.assertEqual(r.floor_soc, self._ac().floor_soc)
        self.assertNotIn("AC", r.reason)

    def test_hot_afternoon_cool_evening_no_ac(self):
        # spec example 2026-12-04: hot while exporting, 24.3°C at 21h/22h -> no AC reserve
        r = self._ac({dt.datetime(2026, 11, 23, 19, 0): 34.8, dt.datetime(2026, 11, 23, 20, 0): 33.0,
                      self.AC_END: 24.3, self.AC_END + dt.timedelta(hours=1): 24.3})
        self.assertEqual(r.floor_soc, self._ac().floor_soc)
        self.assertNotIn("AC", r.reason)

    def test_fractional_ac_hours_prorates_last_hour(self):
        # 1.5 h x 5.3 kW = 7.95 kWh = 17.3 % of 46 kWh: 21h in full, half of 22h
        base, ac = self._ac(), self._ac(self.HOT, ac_hours=1.5)
        self.assertAlmostEqual(ac.floor_soc - base.floor_soc, 17.3, delta=0.2)
        self.assertIn("AC +5.3 kW at 21h, 22h", ac.reason)

    def test_missing_temperature_no_ac(self):
        # no temperature at all (None) or none for these hours ({}) -> plain floor, no error
        plain, empty = self._ac(None), self._ac({})
        self.assertEqual(plain.floor_soc, empty.floor_soc)
        self.assertNotIn("AC", plain.reason)
        self.assertNotIn("AC", empty.reason)


AEDT = dt.timezone(dt.timedelta(hours=11))


def _hist(entity, samples):
    """HA /api/history/period minimal_response list for one entity.
    samples: [(utc_iso, state), ...]; the first item carries entity_id, like the real API."""
    t0, s0 = samples[0]
    first = {"entity_id": entity, "state": s0, "attributes": {},
             "last_changed": t0, "last_updated": t0}
    return [first] + [{"state": s, "last_changed": t} for t, s in samples[1:]]


def _night_samples(first_evening, nights, value, hours=(21, 22, 23, 0, 1, 2, 3, 4)):
    """One sample per night hour, as UTC ISO strings, for nights starting on first_evening."""
    out = []
    for n in range(nights):
        evening = first_evening + dt.timedelta(days=n)
        for h in hours:
            day = evening if h >= 12 else evening + dt.timedelta(days=1)
            local = dt.datetime(day.year, day.month, day.day, h, 10, tzinfo=AEDT)
            out.append((local.astimezone(dt.timezone.utc).isoformat(), str(value)))
    return out


class TestParseAndFetchRadiation(unittest.TestCase):

    def test_parse_radiation_units_and_none(self):
        # open-meteo shortwave_radiation is the mean of the PRECEDING hour:
        # the 12:00 value belongs to the 11:00-12:00 hour
        payload = {"hourly": {"time": ["2026-11-24T12:00", "2026-11-24T13:00"],
                              "shortwave_radiation": [800, None]}}
        self.assertEqual(wf.parse_radiation(payload),
                         {dt.datetime(2026, 11, 24, 11): 0.8, dt.datetime(2026, 11, 24, 12): 0.0})

    def test_parse_temperature_no_shift_and_none(self):
        # temperature_2m is the value AT the stamped time: 21:00 belongs to the 21:00 hour
        payload = {"hourly": {"time": ["2026-12-03T21:00", "2026-12-03T22:00"],
                              "temperature_2m": [29.8, None]}}
        self.assertEqual(wf.parse_temperature(payload), {dt.datetime(2026, 12, 3, 21): 29.8})
        self.assertEqual(wf.parse_temperature({"hourly": {"time": []}}), {})

    def test_parse_temperature_tolerates_bad_values(self):
        # bad temperature data must never cost the radiation forecast (spec anti-goal)
        times = ["2026-12-03T21:00", "2026-12-03T22:00"]
        self.assertEqual(wf.parse_temperature({"hourly": {"time": times, "temperature_2m": None}}), {})
        self.assertEqual(wf.parse_temperature({"hourly": {"time": times, "temperature_2m": ["n/a", 28.5]}}),
                         {dt.datetime(2026, 12, 3, 22): 28.5})

    def test_fetch_forecast_url(self):
        body = json.dumps({"hourly": {"time": ["2026-11-24T12:00"],
                                      "shortwave_radiation": [500],
                                      "temperature_2m": [27.5]}}).encode()
        resp = MagicMock()
        resp.read.return_value = body
        resp.__enter__ = lambda self: self
        resp.__exit__ = MagicMock(return_value=False)
        with patch("urllib.request.urlopen", return_value=resp) as m:
            out = wf.fetch_forecast(-33.7114, 150.9457)
        self.assertEqual(m.call_count, 1)  # one request for both variables
        arg = m.call_args[0][0]
        url = getattr(arg, "full_url", arg)
        for part in ("forecast_days=5", "hourly=shortwave_radiation,temperature_2m",
                     "timezone=Australia/Sydney", "latitude=-33.7114", "longitude=150.9457"):
            self.assertIn(part, url)
        self.assertEqual(out, wf.Forecast({dt.datetime(2026, 11, 24, 11): 0.5},
                                          {dt.datetime(2026, 11, 24, 12): 27.5}))


class TestForecastCached(unittest.TestCase):
    """forecast_cached(): fresh forecast when possible, last good one (< max age) when not."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, "rad.json")
        self.data = wf.Forecast({dt.datetime(2026, 11, 24, 11): 0.8})

    def tearDown(self):
        self.tmp.cleanup()

    def test_fetch_ok_returns_fresh_and_writes_cache(self):
        out, cached = wf.forecast_cached(self.path, 86400, MagicMock(return_value=self.data), now_ts=1000)
        self.assertEqual((out, cached), (self.data, False))
        with open(self.path) as f:
            self.assertEqual(json.load(f), {"fetched_at": 1000, "radiation": {"2026-11-24T11:00:00": 0.8},
                                            "temperature": {}})

    def test_fetch_fails_uses_fresh_cache(self):
        wf.forecast_cached(self.path, 86400, MagicMock(return_value=self.data), now_ts=1000)
        out, cached = wf.forecast_cached(self.path, 86400, MagicMock(side_effect=OSError("reset")),
                                         now_ts=1000 + 3600)
        self.assertEqual((out, cached), (self.data, True))

    def test_fetch_fails_stale_cache_raises(self):
        wf.forecast_cached(self.path, 86400, MagicMock(return_value=self.data), now_ts=1000)
        with self.assertRaises(OSError):
            wf.forecast_cached(self.path, 86400, MagicMock(side_effect=OSError("reset")),
                               now_ts=1000 + 86400 + 1)

    def test_fetch_fails_no_cache_raises(self):
        with self.assertRaises(OSError):
            wf.forecast_cached(self.path, 86400, MagicMock(side_effect=OSError("reset")), now_ts=1000)

    def test_cache_round_trips_temperature(self):
        fc = wf.Forecast({dt.datetime(2026, 11, 24, 11): 0.8}, {dt.datetime(2026, 12, 3, 21): 29.8})
        wf.forecast_cached(self.path, 86400, MagicMock(return_value=fc), now_ts=1000)
        out, cached = wf.forecast_cached(self.path, 86400, MagicMock(side_effect=OSError("x")), now_ts=2000)
        self.assertEqual((out, cached), (fc, True))

    def test_old_cache_without_temperature(self):
        # a cache written before temperature was added must still load (no AC adjustment)
        with open(self.path, "w") as f:
            json.dump({"fetched_at": 1000, "radiation": {"2026-11-24T11:00:00": 0.8}}, f)
        out, cached = wf.forecast_cached(self.path, 86400, MagicMock(side_effect=OSError("x")), now_ts=2000)
        self.assertEqual((out.radiation, out.temperature, cached),
                         ({dt.datetime(2026, 11, 24, 11): 0.8}, {}, True))


class TestBuildLoadProfile(unittest.TestCase):

    def test_build_profile_night_and_day(self):
        hist = [_hist("sensor.battery_power_raw", _night_samples(dt.date(2026, 11, 17), 3, 900)),
                _hist("sensor.grid_power_raw", _night_samples(dt.date(2026, 11, 17), 3, 100))]
        prof = wf.build_load_profile(hist, tz=AEDT)
        self.assertEqual(sorted(prof), list(range(24)))
        for h in range(24):
            self.assertAlmostEqual(prof[h], 1.0)

    def test_build_profile_too_few_nights(self):
        hist = [_hist("sensor.battery_power_raw", _night_samples(dt.date(2026, 11, 17), 2, 900)),
                _hist("sensor.grid_power_raw", _night_samples(dt.date(2026, 11, 17), 2, 100))]
        self.assertIsNone(wf.build_load_profile(hist, tz=AEDT))

    def test_utc_history_bucketed_local(self):
        bat = _night_samples(dt.date(2026, 11, 17), 3, 1000, hours=(22,))
        grid = _night_samples(dt.date(2026, 11, 17), 3, 0, hours=(22,))
        # 10:00Z on 20 Nov is 21:00 AEDT: a night hour, not hour 10
        bat.append(("2026-11-20T10:00:05+00:00", "2000"))
        grid.append(("2026-11-20T10:00:06+00:00", "0"))
        prof = wf.build_load_profile([_hist("sensor.battery_power_raw", bat),
                                      _hist("sensor.grid_power_raw", grid)], tz=AEDT)
        self.assertAlmostEqual(prof[21], 2.0)
        self.assertAlmostEqual(prof[22], 1.0)

    def test_build_profile_skips_unavailable(self):
        bat = _night_samples(dt.date(2026, 11, 17), 3, 900)
        bat.append((bat[0][0], "unavailable"))
        hist = [_hist("sensor.battery_power_raw", bat),
                _hist("sensor.grid_power_raw", _night_samples(dt.date(2026, 11, 17), 3, 100))]
        self.assertAlmostEqual(wf.build_load_profile(hist, tz=AEDT)[21], 1.0)

    def test_night_export_clamped_to_zero(self):
        # battery idle while grid shows export at night (e.g. a forced discharge) -> load not negative
        hist = [_hist("sensor.battery_power_raw", _night_samples(dt.date(2026, 11, 17), 3, 0)),
                _hist("sensor.grid_power_raw", _night_samples(dt.date(2026, 11, 17), 3, -500))]
        self.assertEqual(wf.build_load_profile(hist, tz=AEDT)[23], 0.0)


class TestFetchLoadHistory(unittest.TestCase):

    def test_request_shape(self):
        resp = MagicMock()
        resp.read.return_value = b"[[], []]"
        resp.__enter__ = lambda self: self
        resp.__exit__ = MagicMock(return_value=False)
        with patch("urllib.request.urlopen", return_value=resp) as m:
            out = wf.fetch_load_history("http://ha:8123", "tok", days=7)
        req = m.call_args[0][0]
        self.assertIn("http://ha:8123/api/history/period/", req.full_url)
        self.assertIn("filter_entity_id=sensor.battery_power_raw,sensor.grid_power_raw", req.full_url)
        self.assertIn("minimal_response", req.full_url)
        self.assertEqual(req.get_header("Authorization"), "Bearer tok")
        self.assertEqual(out, [[], []])


class TestLoadProfileCached(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, "lp.json")

    def tearDown(self):
        self.tmp.cleanup()

    def _write(self, built_at, profile):
        with open(self.path, "w") as f:
            json.dump({"built_at": built_at, "profile": profile}, f)

    def test_cache_fresh_skips_fetch(self):
        self._write(1000, {"21": 1.5})
        fetch = MagicMock()
        self.assertEqual(wf.load_profile_cached(self.path, 86400, fetch, now_ts=1100), {21: 1.5})
        fetch.assert_not_called()

    def test_cache_stale_refetches_and_writes(self):
        self._write(0, {"21": 1.5})
        fetch = MagicMock(return_value={21: 2.0})
        self.assertEqual(wf.load_profile_cached(self.path, 86400, fetch, now_ts=100000), {21: 2.0})
        with open(self.path) as f:
            saved = json.load(f)
        self.assertEqual(saved, {"built_at": 100000, "profile": {"21": 2.0}})

    def test_fetch_fails_returns_stale_cache(self):
        self._write(0, {"21": 1.5})
        fetch = MagicMock(side_effect=OSError("HA down"))
        self.assertEqual(wf.load_profile_cached(self.path, 86400, fetch, now_ts=100000), {21: 1.5})

    def test_no_cache_and_fetch_fails_returns_none(self):
        self.assertIsNone(wf.load_profile_cached(self.path, 86400, MagicMock(return_value=None),
                                                 now_ts=100000))
        self.assertIsNone(wf.load_profile_cached(self.path, 86400,
                                                 MagicMock(side_effect=OSError("x")), now_ts=100000))


if __name__ == "__main__":
    unittest.main()
