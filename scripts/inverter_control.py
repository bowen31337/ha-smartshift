#!/usr/bin/env python3
"""
ha-smartshift: Battery charge/discharge automation using spot prices.

Inverter: AISWEI ASW12kH-T3 (Solplanet)
API: https://<INVERTER_IP> (self-signed cert)
Price source: Amber Electric API (or AEMO nemweb fallback)

Usage:
    uv run python scripts/inverter_control.py [--dry-run] [--mode {auto,charge,discharge,self_consumption}]
"""
import argparse
import json
import logging
import os
import sys
import io
import zipfile
import re
import urllib.request
import urllib.error
import ssl
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

_WFL_IMPORT_ERROR = "not loaded"
try:
    import window_floor as wfl
except Exception as _wfl_err:  # keep the controller (and the watchdog failsafe) running
    wfl = None
    _WFL_IMPORT_ERROR = repr(_wfl_err)

# Load .env file if present (host dev environment — Docker uses run_smartshift.sh env vars)
_env_file = Path(__file__).parent.parent / ".env"
if _env_file.exists():
    for _line in _env_file.read_text().splitlines():
        _line = _line.strip()
        if _line and not _line.startswith("#") and "=" in _line:
            _k, _v = _line.split("=", 1)
            os.environ.setdefault(_k.strip(), _v.strip())

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)],
)
log = logging.getLogger(__name__)

# ─── Config ───────────────────────────────────────────────────────────────────
INVERTER_URL = os.environ.get("INVERTER_URL", "https://10.0.0.10")
INVERTER_SN = os.environ.get("INVERTER_SN", "")
AMBER_API_KEY = os.environ.get("AMBER_API_KEY", "")
AMBER_SITE_ID = os.environ.get("AMBER_SITE_ID", "")
HA_URL = os.environ.get("HA_URL", "http://localhost:8123")
HA_TOKEN_FILE = os.environ.get("HA_TOKEN_FILE", "/ha-smartshift/.ha_token")

# Decision thresholds (cents/kWh)
CHARGE_THRESHOLD = float(os.environ.get("CHARGE_THRESHOLD", "12"))   # Force-charge from grid if below this
PEAK_THRESHOLD = float(os.environ.get("PEAK_THRESHOLD", "28"))       # Peak pricing — discharge hard
SOLAR_PRESERVE_LOW = float(os.environ.get("SOLAR_PRESERVE_LOW", "15"))  # Solar window start — preserve battery
SOLAR_PRESERVE_HIGH = float(os.environ.get("SOLAR_PRESERVE_HIGH", "20")) # Solar window end — start releasing

# Safety limits
SOC_MIN = float(os.environ.get("SOC_MIN", "5"))    # Never discharge below (raised to the inverter's own min SoC at run time)
SOC_MIN_ENV = SOC_MIN
SOC_MAX = float(os.environ.get("SOC_MAX", "95"))   # Never charge above

# ─── Clock-driven export window ───────────────────────────────────────────────
# Retail plans with a fixed peak feed-in tariff (e.g. Origin Battery Starter:
# 29c/kWh 17:00-21:00, uncapped) pay by the clock, not by the wholesale price.
# Under those plans the battery should run flat out for the whole window and
# stop at a floor that still covers the overnight house load — chasing a price
# threshold just leaves the pack half full when the window closes.
#
#   EXPORT_WINDOW      "HH:MM-HH:MM" local time. Empty string = feature off,
#                      dispatch falls back to the price-threshold logic.
#   WINDOW_FLOOR_SOC   stop discharging at this SoC to reserve overnight load.
#   WINDOW_MIN_EARN    never export below this c/kWh (guards against paying to
#                      export if still on a wholesale plan). Ignored when
#                      FIXED_FIT_CKWH is set, since that rate is contractual.
#   FIXED_FIT_CKWH     the fixed c/kWh the retailer pays inside the window.
#                      Set this once switched to a fixed peak-FiT plan.
EXPORT_WINDOW = os.environ.get("EXPORT_WINDOW", "").strip()
WINDOW_FLOOR_SOC = float(os.environ.get("WINDOW_FLOOR_SOC", "30"))
WINDOW_MIN_EARN = float(os.environ.get("WINDOW_MIN_EARN", "0"))
FIXED_FIT_CKWH = os.environ.get("FIXED_FIT_CKWH", "").strip()

# ─── Dynamic window floor (see scripts/window_floor.py) ───────────────────────
# Instead of a fixed WINDOW_FLOOR_SOC, keep the reserve the house needs until
# solar is forecast to refill the battery (72 h look-ahead). WINDOW_FLOOR_SOC
# becomes the lowest the floor may go.
#   WINDOW_DYNAMIC_FLOOR     0/false/off/no = static WINDOW_FLOOR_SOC (kill switch)
#   WINDOW_FLOOR_MAX         if the needed reserve reaches this, export nothing
#   WINDOW_FLOOR_FALLBACK    floor when no forecast is available (fresh or cached)
#   PV_KWH_PER_RAD           PV kWh per kWh/m2 of forecast radiation (calibrated)
#   WINDOW_PV_DERATE         forecast pessimism (0.5 = assume half the forecast)
#   WINDOW_LOAD_MARGIN       multiplier on the measured overnight load
#   WINDOW_FALLBACK_LOAD_KW  flat load when HA history is unavailable
#   INVERTER_MIN_SOC         the inverter's own discharge stop (SoC min)
#   LOAD_PROFILE_FILE        daily cache of the overnight load profile
#   RADIATION_CACHE_FILE     last good solar forecast (reused for 24 h if a fetch fails)


def _env_flag(name: str, default: bool) -> bool:
    """Boolean env var: 0/false/off/no (any case) are False; unset or empty -> default."""
    value = os.environ.get(name, "").strip().lower()
    if not value:
        return default
    return value not in ("0", "false", "off", "no")


WINDOW_DYNAMIC_FLOOR = _env_flag("WINDOW_DYNAMIC_FLOOR", True)
WINDOW_FLOOR_MAX = float(os.environ.get("WINDOW_FLOOR_MAX", "80"))
WINDOW_FLOOR_FALLBACK = float(os.environ.get("WINDOW_FLOOR_FALLBACK", "40"))
PV_KWH_PER_RAD = float(os.environ.get("PV_KWH_PER_RAD", "17.5"))
WINDOW_PV_DERATE = float(os.environ.get("WINDOW_PV_DERATE", "0.5"))
WINDOW_LOAD_MARGIN = float(os.environ.get("WINDOW_LOAD_MARGIN", "1.15"))
WINDOW_FALLBACK_LOAD_KW = float(os.environ.get("WINDOW_FALLBACK_LOAD_KW", "0.9"))
# Hot-evening AC reserve: each of the WINDOW_AC_HOURS hours after the window
# forecast above WINDOW_AC_TEMP_C adds WINDOW_AC_KW to the overnight need.
WINDOW_AC_TEMP_C = float(os.environ.get("WINDOW_AC_TEMP_C", "25"))
WINDOW_AC_KW = float(os.environ.get("WINDOW_AC_KW", "5.3"))     # measured 2026-12-03; 0 = off
WINDOW_AC_HOURS = float(os.environ.get("WINDOW_AC_HOURS", "2"))   # fractions OK, e.g. 1.5
INVERTER_MIN_SOC = float(os.environ.get("INVERTER_MIN_SOC", "10"))
LOAD_PROFILE_FILE = os.environ.get("LOAD_PROFILE_FILE", "/ha-smartshift/.load_profile.json")
LOAD_PROFILE_MAX_AGE_S = 86400
RADIATION_CACHE_FILE = os.environ.get("RADIATION_CACHE_FILE", "/ha-smartshift/.radiation_cache.json")
RADIATION_CACHE_MAX_AGE_S = 86400

# State file path (must be defined BEFORE referencing)
STATE_FILE = os.environ.get("STATE_FILE", "/ha-smartshift/.current_state.json")

# Inverter discharge floor. The inverter stops discharging at its configured
# minimum SoC, which getdev.cgi?device=4 reports as `discharge_max` (the
# firmware's name for it; HA's Solplanet integration shows the same field as
# number.*_soc_min). SOC_MIN follows it, never below the env value, so the
# controller doesn't plan discharge the inverter won't deliver. Each run is a
# fresh process, so the value is cached on disk; when the inverter can't be
# read, a stale cache still beats the env default.
# (Replaces an empirical detector that never ran: both callers passed
# current_mode="check", which its discharge-mode guard could not match.)
BMS_FLOOR_FILE = os.environ.get("BMS_FLOOR_FILE", STATE_FILE.replace("current_state", "bms_floor"))
BMS_FLOOR_MAX_AGE_S = int(os.environ.get("BMS_FLOOR_MAX_AGE_S", str(6 * 3600)))


def read_inverter_soc_min() -> tuple[float | None, str]:
    """The inverter's configured min SoC (%) and where it came from.

    Fresh cache -> live read (refreshes the cache) -> stale cache -> (None, why).
    """
    now_ts = time.time()
    cached = None
    try:
        with open(BMS_FLOOR_FILE) as f:
            c = json.load(f)
        if c.get("source") == "inverter_config":
            cached = (float(c["soc_min"]), float(c["read_at_ts"]))
    except (OSError, ValueError, KeyError, TypeError):
        pass
    if cached and now_ts - cached[1] < BMS_FLOOR_MAX_AGE_S:
        return cached[0], "inverter, cached"

    url = f"{INVERTER_URL}/getdev.cgi?device=4&sn={INVERTER_SN}"
    try:
        req = urllib.request.Request(url, headers={"Accept": "application/json"})
        with urllib.request.urlopen(req, context=_ssl_ctx, timeout=5) as resp:
            value = float(json.loads(resp.read())["discharge_max"])
        if not 0 < value < 100:
            raise ValueError(f"discharge_max={value} out of range")
    except Exception as e:
        if cached:
            return cached[0], f"inverter, stale cache (read failed: {e})"
        return None, f"inverter read failed: {e}"

    try:
        with open(BMS_FLOOR_FILE, "w") as f:
            json.dump({"soc_min": value, "source": "inverter_config", "read_at_ts": now_ts,
                       "read_at": datetime.now(timezone.utc).isoformat()}, f, indent=2)
    except OSError as e:
        log.warning(f"Could not cache inverter min SoC: {e}")
    return value, "inverter"


def apply_inverter_soc_min() -> str:
    """Set SOC_MIN = max(env SOC_MIN, inverter min SoC); return a log description."""
    global SOC_MIN
    value, source = read_inverter_soc_min()
    if value is None:
        SOC_MIN = SOC_MIN_ENV
        return f"{SOC_MIN:g}% (env; {source})"
    SOC_MIN = max(SOC_MIN_ENV, value)
    return f"{SOC_MIN:g}% (env={SOC_MIN_ENV:g}%, inverter min SoC={value:g}% [{source}])"

SOC_PEAK_RESERVE = float(os.environ.get("SOC_PEAK_RESERVE", "80"))  # Target SoC to have at peak start

# Battery config (read from inverter, these are fallback defaults)
BATTERY_MUF = 5
BATTERY_MOD = 9
BATTERY_NUM = 3
CHARGE_MAX = 100
DISCHARGE_MAX = 10
INVERTER_MAX_W = 12000  # AISWEI ASW12kH-T3 max AC power

# ─── SSL context (skip verify for self-signed cert) ───────────────────────────
_ssl_ctx = ssl.create_default_context()
_ssl_ctx.check_hostname = False
_ssl_ctx.verify_mode = ssl.CERT_NONE


# ─── Spot price functions ──────────────────────────────────────────────────────

def get_amber_prices() -> tuple[float, float] | None:
    """
    Fetch current buy + feed-in prices from Amber Electric API.
    Returns (buy_price, feedin_price) in c/kWh, or None on failure.

    buy_price:    general channel perKwh — what you pay to import (includes all fees)
    feedin_price: feedIn channel perKwh — Amber convention: NEGATIVE = Amber pays you
                  e.g. -14.0 means you earn 14c/kWh when exporting

    Falls back to site discovery if AMBER_SITE_ID not set.
    """
    if not AMBER_API_KEY:
        return None

    site_id = AMBER_SITE_ID
    if not site_id:
        try:
            req = urllib.request.Request(
                "https://api.amber.com.au/v1/sites",
                headers={"Authorization": f"Bearer {AMBER_API_KEY}", "Accept": "application/json"},
            )
            with urllib.request.urlopen(req, timeout=10) as resp:
                sites = json.loads(resp.read())
                if sites:
                    site_id = sites[0]["id"]
                    log.info(f"Amber: auto-discovered site {site_id}")
        except Exception as e:
            log.warning(f"Amber site discovery failed: {e}")
            return None

    url = f"https://api.amber.com.au/v1/sites/{site_id}/prices/current?next=0&previous=0"
    req = urllib.request.Request(
        url,
        headers={"Authorization": f"Bearer {AMBER_API_KEY}", "Accept": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read())
            buy = None
            feedin = None
            for item in data:
                if item.get("type") == "CurrentInterval":
                    if item.get("channelType") == "general":
                        buy = float(item["perKwh"])
                        earn = -buy  # just for display
                        log.info(
                            f"Amber buy: {buy:.2f} c/kWh "
                            f"(spot: {item.get('spotPerKwh','?')} c/kWh, {item.get('descriptor','?')})"
                        )
                    elif item.get("channelType") == "feedIn":
                        feedin = float(item["perKwh"])
                        earn = -feedin
                        log.info(f"Amber feed-in: {feedin:.2f} c/kWh (you earn {earn:.2f}c/kWh on export)")
            if buy is not None and feedin is not None:
                return buy, feedin
            if buy is not None:
                return buy, 0.0  # no feed-in channel
    except Exception as e:
        log.warning(f"Amber API error: {e}")
    return None


def get_spot_price_amber() -> float | None:
    """Compatibility wrapper — returns buy price only."""
    result = get_amber_prices()
    return result[0] if result else None


def get_spot_price_aemo_nemweb() -> float | None:
    """
    Fetch NSW spot price from AEMO nemweb public TradingIS CSV.
    Returns price in c/kWh (converted from $/MWh by dividing by 10) or None on error.

    File format: D,TRADING,PRICE,3,<date>,<runno>,<regionid>,<periodid>,<rrp>,...
    Example: D,TRADING,PRICE,3,"2026/03/31 05:45:00",1,NSW1,69,86.89,...
    """
    try:
        index_url = "https://nemweb.com.au/Reports/Current/TradingIS_Reports/"
        req = urllib.request.Request(
            index_url,
            headers={"User-Agent": "Mozilla/5.0 ha-smartshift/1.0"},
        )
        with urllib.request.urlopen(req, timeout=15) as resp:
            html = resp.read().decode("utf-8", errors="replace")

        # Find most recent PUBLIC_TRADINGIS zip file
        matches = re.findall(r'PUBLIC_TRADINGIS_(\d+)_\d+\.zip', html)
        if not matches:
            log.warning("AEMO: No PUBLIC_TRADINGIS files found in listing")
            return None

        latest_ts = sorted(matches)[-1]
        # Get full filename including unique ID
        full_match = re.findall(rf'(PUBLIC_TRADINGIS_{latest_ts}_\d+\.zip)', html)
        if not full_match:
            return None
        filename = full_match[-1]
        zip_url = f"https://nemweb.com.au/Reports/Current/TradingIS_Reports/{filename}"

        log.info(f"AEMO: fetching {filename}")
        zip_req = urllib.request.Request(
            zip_url,
            headers={"User-Agent": "Mozilla/5.0 ha-smartshift/1.0"},
        )
        with urllib.request.urlopen(zip_req, timeout=15) as resp:
            zip_data = resp.read()

        with zipfile.ZipFile(io.BytesIO(zip_data)) as zf:
            csv_name = zf.namelist()[0]
            csv_content = zf.read(csv_name).decode("utf-8", errors="replace")

        # Parse TradingIS PRICE rows for NSW1
        # Format: D,TRADING,PRICE,3,<date>,<runno>,<regionid>,<periodid>,<rrp>,...
        # The RRP (Regional Reference Price) is in column index 8 (0-based)
        price_mwh = None
        for line in csv_content.splitlines():
            parts = [p.strip().strip('"') for p in line.split(",")]
            if (
                len(parts) >= 9
                and parts[0] == "D"
                and parts[1] == "TRADING"
                and parts[2] == "PRICE"
                and parts[6].upper() == "NSW1"
            ):
                try:
                    price_mwh = float(parts[8])  # RRP column
                except (ValueError, IndexError):
                    pass

        if price_mwh is not None:
            # Convert $/MWh to c/kWh: $/MWh ÷ 10 = c/kWh
            # Add ~18c network/fee adder to approximate real Amber price
            AEMO_NETWORK_ADDER_CKWH = float(os.environ.get("AEMO_NETWORK_ADDER", "18.0"))
            price_ckwh = (price_mwh / 10.0) + AEMO_NETWORK_ADDER_CKWH
            log.info(f"AEMO NSW1 spot: {price_mwh:.2f} $/MWh + {AEMO_NETWORK_ADDER_CKWH:.1f}c network = {price_ckwh:.2f} c/kWh")
            return price_ckwh

        log.warning("AEMO: Could not parse NSW1 price from CSV")
        return None

    except Exception as e:
        log.warning(f"AEMO nemweb error: {e}")
        return None


def get_prices() -> tuple[float, float]:
    """
    Get current (buy_price, feed_in_price) in c/kWh.
    Priority: Amber API → AEMO nemweb fallback (feed_in=0 when using AEMO).
    Raises RuntimeError if all sources fail.
    """
    # 1. Try Amber (returns both buy + feed-in)
    result = get_amber_prices()
    if result is not None:
        return result

    # 2. Try AEMO nemweb (buy price only, no feed-in data)
    price = get_spot_price_aemo_nemweb()
    if price is not None:
        return price, 0.0

    raise RuntimeError(
        "Could not fetch spot price from any source. "
        "Set AMBER_API_KEY env var for Amber Electric API access."
    )


def get_spot_price() -> float:
    """Compatibility wrapper — returns buy price only."""
    return get_prices()[0]


# ─── Battery state ────────────────────────────────────────────────────────────

def get_battery_state() -> dict:
    """
    Query inverter for battery state.
    Returns dict with: soc (%), power (W, positive=charging), grid (W)
    """
    url = f"{INVERTER_URL}/getdevdata.cgi?device=4&sn={INVERTER_SN}"
    req = urllib.request.Request(
        url,
        headers={"Accept": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, context=_ssl_ctx, timeout=5) as resp:
            data = json.loads(resp.read())
            soc = int(data.get("soc", 0))
            pb = int(data.get("pb", 0))  # Battery power in W (negative=charging, positive=discharging)
            log.info(f"Battery: SoC={soc}%, Power={pb}W")
            return {"soc": soc, "power": pb, "raw": data}
    except Exception as e:
        log.warning(f"Failed to get battery state: {e} — using last known SoC")
        # Fall back to last known SoC from state file
        state_file = os.environ.get("STATE_FILE", "/ha-smartshift/.current_state.json")
        try:
            with open(state_file) as f:
                last = json.load(f)
                soc = last.get("soc_pct", 50)
                log.info(f"Using last known SoC={soc}% from state file")
                return {"soc": soc, "power": 0, "raw": {}, "error": str(e)}
        except Exception:
            log.error("No fallback SoC available — using 50%")
            return {"soc": 50, "power": 0, "raw": {}, "error": str(e)}


def get_grid_meter() -> dict:
    """
    Query smart meter (device=3) for grid import/export and house load.
    Returns dict with: grid_w (negative=exporting), phases, export_today_kwh, import_today_kwh
    """
    url = f"{INVERTER_URL}/getdevdata.cgi?device=3&sn={INVERTER_SN}"
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, context=_ssl_ctx, timeout=5) as resp:
            data = json.loads(resp.read())
            grid_w = int(data.get("pac", 0))  # negative = exporting to grid
            phases = data.get("pac_phs", [0, 0, 0])
            export_today = round(data.get("otd", 0) / 100, 2)  # convert to kWh
            import_today = round(data.get("itd", 0) / 100, 2)
            log.info(f"Grid: {grid_w}W (export_today={export_today}kWh, import_today={import_today}kWh)")
            return {
                "grid_w": grid_w,
                "phases_w": phases,
                "export_today_kwh": export_today,
                "import_today_kwh": import_today,
                "raw": data,
            }
    except Exception as e:
        log.warning(f"Failed to get grid meter: {e}")
        return {"grid_w": 0, "phases_w": [0, 0, 0], "export_today_kwh": 0, "import_today_kwh": 0, "error": str(e)}


def get_inverter_ac() -> dict:
    """
    Query inverter AC side (device=2) for total inverter throughput.
    Returns dict with: inverter_w, temp_c
    """
    url = f"{INVERTER_URL}/getdevdata.cgi?device=2&sn={INVERTER_SN}"
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, context=_ssl_ctx, timeout=5) as resp:
            data = json.loads(resp.read())
            pac = int(data.get("pac", 0))  # negative = generating
            tmp = round(data.get("tmp", 0) / 10, 1)  # temp in 0.1°C
            log.info(f"Inverter AC: {pac}W, temp={tmp}°C")
            return {"inverter_w": pac, "temp_c": tmp, "raw": data}
    except Exception as e:
        log.warning(f"Failed to get inverter AC data: {e}")
        return {"inverter_w": 0, "temp_c": 0, "error": str(e)}


def calc_adaptive_power(battery_data: dict) -> dict:
    """
    Calculate adaptive charge/discharge power limits based on real-time battery state.

    Uses BMS-reported current limits (cli/clo), voltage, SoC, and temperature
    to determine safe power levels. No LLM needed — pure physics.

    Returns dict with: pin_w (charge limit), pout_w (discharge limit), reason
    """
    raw = battery_data.get("raw", {})
    soc = battery_data.get("soc", 50)
    vb = raw.get("vb", 32000) / 100       # Battery voltage (V)
    tb = raw.get("tb", 250) / 10           # Temperature (°C)
    cli = raw.get("cli", 600) / 10         # BMS charge current limit (A)
    clo = raw.get("clo", 600) / 10         # BMS discharge current limit (A)

    # Start with BMS-reported limits converted to watts
    bms_charge_w = int(cli * vb)
    bms_discharge_w = int(clo * vb)

    # Cap at inverter hardware max
    pin_w = min(bms_charge_w, INVERTER_MAX_W)
    pout_w = min(bms_discharge_w, INVERTER_MAX_W)

    reasons = []

    # Temperature derating: reduce power if battery too hot or cold
    if tb >= 45:
        pin_w = min(pin_w, 5000)
        pout_w = min(pout_w, 5000)
        reasons.append(f"temp_derate({tb}°C)")
    elif tb >= 40:
        pin_w = int(pin_w * 0.7)
        pout_w = int(pout_w * 0.7)
        reasons.append(f"temp_reduce({tb}°C)")
    elif tb <= 5:
        pin_w = min(pin_w, 3000)
        reasons.append(f"cold_charge_limit({tb}°C)")

    # SoC-based tapering (protect battery longevity)
    # Discharge: taper below 15% SoC
    if soc <= 10:
        pout_w = min(pout_w, 3000)
        reasons.append(f"low_soc_taper({soc}%)")
    elif soc <= 15:
        pout_w = min(pout_w, int(INVERTER_MAX_W * 0.5))
        reasons.append(f"soc_taper({soc}%)")

    # Charge: taper above 90% (CV phase)
    if soc >= 95:
        pin_w = min(pin_w, 3000)
        reasons.append(f"high_soc_taper({soc}%)")
    elif soc >= 90:
        pin_w = min(pin_w, int(INVERTER_MAX_W * 0.5))
        reasons.append(f"soc_cv_phase({soc}%)")

    # POU cap: read max export power from advisor config
    try:
        _advice_path = os.environ.get("SMARTSHIFT_DIR", "/ha-smartshift") + "/.ai_advice.json"
        _advice = json.loads(Path(_advice_path).read_text())
        pou_max_kw = float(_advice.get("pou_max_kw", 10))
        pou_cap_w = int(pou_max_kw * 1000)
        if pout_w > pou_cap_w:
            pout_w = pou_cap_w
            reasons.append(f"pou_cap({pou_max_kw}kW)")
    except Exception:
        pass  # advice file not available — skip cap

    # Round to nearest 500W for clean API values
    pin_w = max(1000, (pin_w // 500) * 500)
    pout_w = max(1000, (pout_w // 500) * 500)

    reason = ", ".join(reasons) if reasons else "nominal"
    log.info(f"Adaptive power: Pin={pin_w}W, Pout={pout_w}W ({reason})")

    return {"pin_w": pin_w, "pout_w": pout_w, "reason": reason,
            "bms_charge_limit_a": cli, "bms_discharge_limit_a": clo}


def get_battery_config() -> dict:
    """
    Query inverter for battery configuration (work mode, muf, mod, num, etc.)
    """
    url = f"{INVERTER_URL}/getdefine.cgi"
    req = urllib.request.Request(url)
    try:
        with urllib.request.urlopen(req, context=_ssl_ctx, timeout=10) as resp:
            data = json.loads(resp.read())
            return data
    except Exception as e:
        log.warning(f"Failed to get battery config: {e}")
        return {}


# ─── Work mode control ────────────────────────────────────────────────────────

# Work mode codes based on Solplanet client.py analysis:
# mod_r: 2 = Self-consumption
#         4 = Custom/manual
#         5 = Time-of-use / TOU
# For direct charge/discharge we use Time-of-use with appropriate schedule
# or rely on mod_r=2 (self-consumption) as base

WORK_MODE_MAP = {
    "self_consumption": 2,  # PV → home → battery → grid (inverter default, covers home load only)
    "discharge": 4,         # Custom mode — FORCE discharge to grid via setdefine schedule
    "charge": 4,            # Custom mode — FORCE charge via setdefine schedule
    # NOTE: TOU (mod_r=5) does NOT work on AISWEI ASW12kH-T3 firmware V610-90002-12.
    # Custom mode (mod_r=4) + setdefine schedule = force grid export. 5045W confirmed.
    # Credit: https://github.com/ilikedata/amber-solplanet
}


def _new_ssl_ctx():
    """Create a fresh SSL context (avoids ESP32 connection reuse issues)."""
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    return ctx


def _post_inverter(payload: dict) -> dict:
    """POST JSON payload to /setting.cgi. Returns response dict."""
    url = f"{INVERTER_URL}/setting.cgi"
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        headers={
            "Content-Type": "application/json",
            "Connection": "close",   # ESP32 has very limited concurrent connections
        },
        method="POST",
    )
    # Use a fresh SSL context per write — ESP32 TLS sessions are single-use
    with urllib.request.urlopen(req, context=_new_ssl_ctx(), timeout=15) as resp:
        return json.loads(resp.read())


def _setbattery(mod_r: int) -> dict:
    """Send a single setbattery command with the given mod_r. Returns response."""
    payload = {
        "action": "setbattery",
        "device": 4,
        "value": {
            "type": 1,
            "mod_r": mod_r,
            "sn": INVERTER_SN,
            "discharge_max": DISCHARGE_MAX,
            "charge_max": CHARGE_MAX,
            "muf": BATTERY_MUF,
            "mod": BATTERY_MOD,
            "num": BATTERY_NUM,
        },
    }
    return _post_inverter(payload)


def get_current_mod_r() -> int:
    """Read the current mod_r from the inverter. Returns -1 on error."""
    url = f"{INVERTER_URL}/getdev.cgi?device=4"
    try:
        req = urllib.request.Request(url, method="GET")
        with urllib.request.urlopen(req, context=_ssl_ctx, timeout=10) as resp:
            data = json.loads(resp.read())
            return int(data.get("mod_r", -1))
    except Exception as e:
        log.warning(f"Could not read current mod_r: {e}")
        return -1


def set_work_mode(mode: str, dry_run: bool = False, battery: dict = None) -> bool:
    """
    Set inverter battery work mode.
    mode: 'self_consumption' | 'charge' | 'discharge'

    Key behaviour: the AISWEI inverter requires a mode CYCLE to re-activate TOU.
    Simply writing mod_r=5 saves the setting but the TOU engine only re-triggers
    when it sees a transition from a different mode. So we always cycle:
      - For TOU (discharge/charge): write mod_r=2, wait, write mod_r=5
      - For self_consumption: write mod_r=2 directly

    Returns True on success.
    """
    if mode not in WORK_MODE_MAP:
        raise ValueError(f"Unknown mode: {mode}. Valid: {list(WORK_MODE_MAP)}")

    mod_r = WORK_MODE_MAP[mode]

    if dry_run:
        log.info(f"[DRY RUN] Would set mode={mode} (mod_r={mod_r}, with cycle if TOU)")
        return True

    log.info(f"Setting battery mode: {mode} (mod_r={mod_r})")
    try:
        if mod_r == 4:
            # Custom mode: write a short discharge/charge schedule slot, then set mod_r=4.
            # The slot is backdated by 30min so it naturally expires if automation fails.
            # Credit: https://github.com/ilikedata/amber-solplanet
            from datetime import datetime as _dt
            now = _dt.now()
            DAYS = ["Mon", "Tus", "Wen", "Thu", "Fri", "Sat", "Sun"]
            day = DAYS[now.weekday()]

            # Backdate slot start by 30 min for safety
            slot_hour = now.hour
            slot_min = 0 if now.minute < 30 else 30
            if slot_min == 30:
                slot_min = 0
            elif slot_hour > 0:
                slot_hour -= 1
                slot_min = 30
            else:
                slot_min = 0  # midnight edge case

            # Encode slot
            BASE = 0x3C02
            HOUR_MULT = 0x1000000
            HALF_MULT = 0x1E0000
            DUR_MULT = 0x3C00
            discharge_flag = 1 if mode == "discharge" else 0
            slot_raw = BASE + slot_hour * HOUR_MULT + (slot_min // 30) * HALF_MULT + 0 * DUR_MULT + discharge_flag

            # Build schedule: empty except for this one slot
            # Adaptive power limits based on real-time battery state
            _bat = battery if battery else get_battery_state()
            adaptive = calc_adaptive_power(_bat)
            if mode == "discharge":
                schedule = {"Pin": 0, "Pout": adaptive["pout_w"]}
            else:  # charge
                schedule = {"Pin": adaptive["pin_w"], "Pout": 0}
            for d in DAYS:
                schedule[d] = [0, 0, 0, 0, 0, 0]
            schedule[day] = [slot_raw, 0, 0, 0, 0, 0]

            log.info(f"Custom mode schedule: {day} {slot_hour:02d}:{slot_min:02d} +1h {mode} (slot=0x{slot_raw:08X})")
            r = _post_inverter({"action": "setdefine", "device": 4, "value": schedule})
            if r.get("dat") != "ok":
                log.error(f"setdefine failed: {r}")
                return False
            import time as _t; _t.sleep(2)

        r = _setbattery(mod_r)
        if r.get("dat") != "ok":
            log.error(f"setbattery failed: {r}")
            return False
        log.info(f"Battery mode set to {mode} (mod_r={mod_r}) ✓")
        return True
    except Exception as e:
        log.error(f"Failed to set work mode: {e}")
        return False


# ─── Decision logic ───────────────────────────────────────────────────────────

# ---------------------------------------------------------------------------
# Solar / Weather Forecast
# ---------------------------------------------------------------------------

SOLAR_CAPACITY_KW = float(os.environ.get("SOLAR_CAPACITY_KW", "20.0"))  # panel max output
BATTERY_CAPACITY_KWH = float(os.environ.get("BATTERY_CAPACITY_KWH", "46.0"))
# Kellyville NSW default coords
LATITUDE = float(os.environ.get("LATITUDE", "-33.7114"))
LONGITUDE = float(os.environ.get("LONGITUDE", "150.9457"))


def get_solar_forecast() -> dict:
    """
    Fetch tomorrow's solar production estimate from Open-Meteo.
    Returns dict with:
      - tomorrow_kwh: estimated kWh production tomorrow (simple model)
      - tomorrow_sunny: True if mostly clear (avg cloud < 40%)
      - tomorrow_peak_hours: number of hours with >400 W/m² radiation
      - confidence: 'sunny' | 'partly_cloudy' | 'cloudy'
    Returns empty dict on failure.
    """
    try:
        url = (
            f"https://api.open-meteo.com/v1/forecast"
            f"?latitude={LATITUDE}&longitude={LONGITUDE}"
            f"&hourly=shortwave_radiation,cloudcover"
            f"&timezone=Australia/Sydney&forecast_days=2"
        )
        req = urllib.request.Request(url)
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read())

        hourly = data["hourly"]
        times = hourly["time"]
        radiation = hourly["shortwave_radiation"]
        cloud = hourly["cloudcover"]

        # Find tomorrow's daylight hours (index 24-47 = tomorrow 00:00-23:00)
        tomorrow_rad = []
        tomorrow_cloud = []
        for i in range(24, min(48, len(times))):
            hour = int(times[i][11:13])
            if 6 <= hour <= 18:  # daylight
                tomorrow_rad.append(radiation[i] or 0)
                tomorrow_cloud.append(cloud[i] or 0)

        if not tomorrow_rad:
            return {}

        # Simple solar estimate: sum(radiation) * panel_efficiency * area_factor
        # radiation is W/m² per hour, for a 20kW system we scale proportionally
        # Peak radiation ~1000 W/m² = 100% of rated capacity
        est_kwh = sum(r / 1000.0 * SOLAR_CAPACITY_KW for r in tomorrow_rad)
        avg_cloud = sum(tomorrow_cloud) / len(tomorrow_cloud)
        peak_hours = sum(1 for r in tomorrow_rad if r > 400)

        if avg_cloud < 30:
            confidence = "sunny"
        elif avg_cloud < 60:
            confidence = "partly_cloudy"
        else:
            confidence = "cloudy"

        result = {
            "tomorrow_kwh": round(est_kwh, 1),
            "tomorrow_sunny": avg_cloud < 40,
            "tomorrow_peak_hours": peak_hours,
            "avg_cloud": round(avg_cloud, 1),
            "confidence": confidence,
        }
        log.info(
            f"Solar forecast: {result['tomorrow_kwh']}kWh tomorrow, "
            f"{result['confidence']} (cloud={result['avg_cloud']}%, "
            f"peak_hours={result['tomorrow_peak_hours']})"
        )
        return result

    except Exception as e:
        log.warning(f"Solar forecast failed: {e}")
        return {}


def get_forecast_earn(lookahead_intervals: int = 6) -> list[float]:
    """
    Fetch next N x 5-min feed-in earn prices from Amber forecast.
    Returns list of earn values (positive = we earn per kWh exported).
    Returns [] on failure.
    """
    if not AMBER_API_KEY:
        return []
    site_id = AMBER_SITE_ID
    if not site_id:
        return []
    try:
        url = (
            f"https://api.amber.com.au/v1/sites/{site_id}/prices/current"
            f"?next={lookahead_intervals}&previous=0"
        )
        req = urllib.request.Request(
            url,
            headers={"Authorization": f"Bearer {AMBER_API_KEY}", "Accept": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read())
        earns = []
        for item in data:
            if item.get("channelType") == "feedIn" and item.get("type") == "ForecastInterval":
                earns.append(-float(item["perKwh"]))
        return earns
    except Exception as e:
        log.warning(f"Forecast fetch failed: {e}")
        return []


ADVICE_FILE = os.environ.get("ADVICE_FILE", "/ha-smartshift/.ai_advice.json")
ADVICE_MAX_AGE_S = 1800  # 30 min — stale advice is ignored
HA_EXPORT_OVERRIDE_ENTITY = "input_number.smartshift_export_price_override"


def _ha_get_entity(entity_id: str) -> dict | None:
    """Read an entity state from HA API. Returns the full state dict or None."""
    try:
        token_path = Path(HA_TOKEN_FILE)
        if not token_path.exists():
            return None
        token = token_path.read_text().strip()
        url = f"{HA_URL}/api/states/{entity_id}"
        req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"})
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        with urllib.request.urlopen(req, timeout=5, context=ctx) as r:
            return json.loads(r.read())
    except Exception as e:
        log.debug(f"HA entity {entity_id} unavailable: {e}")
        return None


def _load_advice() -> dict:
    """Load AI advisor recommendations. Returns {} if missing/stale/invalid.
    Also reads HA export override entity and applies it on top of advice threshold."""
    try:
        if not os.path.exists(ADVICE_FILE):
            advice = {}
        else:
            age = time.time() - os.path.getmtime(ADVICE_FILE)
            if age > ADVICE_MAX_AGE_S:
                log.info(f"AI advice stale ({age:.0f}s old > {ADVICE_MAX_AGE_S}s) — using defaults")
                advice = {}
            else:
                with open(ADVICE_FILE) as f:
                    advice = json.load(f)
                # Clamp safety bounds (belt-and-suspenders, write_advice.py also clamps)
                if "export_threshold" in advice:
                    advice["export_threshold"] = max(3.0, min(30.0, float(advice["export_threshold"])))
                if "discharge_floor" in advice:
                    advice["discharge_floor"] = max(SOC_MIN, min(60.0, float(advice["discharge_floor"])))

        # CRITICAL FIX: Read HA override entity and apply it on top of advice.
        # When Bowen sets the override in HA dashboard, it takes effect immediately
        # even if the advisor hasn't re-run yet.
        ha_entity = _ha_get_entity(HA_EXPORT_OVERRIDE_ENTITY)
        if ha_entity:
            try:
                ha_override = float(ha_entity.get("state", 0))
            except (TypeError, ValueError):
                ha_override = 0.0
            if ha_override > 0:
                old_threshold = advice.get("export_threshold", "(not set)")
                advice["export_threshold"] = max(3.0, min(30.0, ha_override))
                log.info(
                    f"HA export override: {ha_override:.1f}c/kWh "
                    f"(advisor had {old_threshold}c)"
                )

        return advice
    except Exception as e:
        log.warning(f"Could not load AI advice: {e}")
        return {}


def parse_export_window(spec: str) -> tuple[int, int] | None:
    """Parse "HH:MM-HH:MM" into (start_minutes, end_minutes) since midnight.

    Returns None if the spec is empty or malformed. A window that wraps past
    midnight (e.g. "22:00-02:00") is supported by the caller's comparison.
    """
    if not spec:
        return None
    m = re.match(r"^\s*(\d{1,2}):(\d{2})\s*-\s*(\d{1,2}):(\d{2})\s*$", spec)
    if not m:
        log.warning(f"EXPORT_WINDOW={spec!r} is malformed — expected HH:MM-HH:MM. Ignoring.")
        return None
    sh, sm, eh, em = (int(g) for g in m.groups())
    if not (0 <= sh <= 23 and 0 <= sm <= 59 and 0 <= eh <= 24 and 0 <= em <= 59):
        log.warning(f"EXPORT_WINDOW={spec!r} has out-of-range values. Ignoring.")
        return None
    return sh * 60 + sm, eh * 60 + em


def in_export_window(now: datetime = None) -> bool:
    """True if local wall-clock time falls inside EXPORT_WINDOW.

    The container runs on Australia/Sydney (host /etc/localtime is mounted),
    so datetime.now() is already local. End is exclusive.
    """
    parsed = parse_export_window(EXPORT_WINDOW)
    if not parsed:
        return False
    start, end = parsed
    now = now or datetime.now()
    mins = now.hour * 60 + now.minute
    if start <= end:
        return start <= mins < end
    return mins >= start or mins < end      # window wraps past midnight


_window_floor_cache: dict | None = None


def _reset_window_floor_cache() -> None:
    global _window_floor_cache
    _window_floor_cache = None


def _fetch_load_profile() -> dict | None:
    """Build the overnight load profile from HA history; None without a token."""
    token_path = Path(HA_TOKEN_FILE)
    if not token_path.exists():
        return None
    token = token_path.read_text().strip()
    return wfl.build_load_profile(wfl.fetch_load_history(HA_URL, token))


def _window_bounds(now: datetime) -> tuple | None:
    """(start, end) datetimes of the export window in progress, or the next one."""
    parsed = parse_export_window(EXPORT_WINDOW)
    if not parsed:
        return None
    s, e = parsed
    day = now.replace(hour=0, minute=0, second=0, microsecond=0)
    one_day = timedelta(days=1)
    if s <= e:
        start, end = day + timedelta(minutes=s), day + timedelta(minutes=e)
        if now >= end:
            start, end = start + one_day, end + one_day
    elif now < day + timedelta(minutes=e):          # wraps midnight, in its second half
        start, end = day - one_day + timedelta(minutes=s), day + timedelta(minutes=e)
    else:
        start, end = day + timedelta(minutes=s), day + one_day + timedelta(minutes=e)
    return start, end


def get_window_floor(now: datetime = None) -> dict:
    """Export-window floor for this run: {"floor_soc", "source", "reason"}.

    Inside the window the simulation starts now; outside it, at the next
    window's start (so HA shows the floor the coming window will use). Solar
    gets no credit until the window ends, because the battery is being
    exported until then.

    source is "forecast", "forecast-cached" (last good forecast reused after a
    failed fetch), "fallback" (no forecast at all) or "static"
    (WINDOW_DYNAMIC_FLOOR off). Computed once per process (one run).
    """
    global _window_floor_cache
    if _window_floor_cache is not None:
        return _window_floor_cache
    fallback = max(WINDOW_FLOOR_FALLBACK, WINDOW_FLOOR_SOC)
    if not WINDOW_DYNAMIC_FLOOR:
        result = {"floor_soc": WINDOW_FLOOR_SOC, "source": "static",
                  "reason": "dynamic floor disabled (WINDOW_DYNAMIC_FLOOR off)"}
    elif wfl is None:
        result = {"floor_soc": fallback, "source": "fallback",
                  "reason": f"window_floor module unavailable: {_WFL_IMPORT_ERROR}"}
    else:
        try:
            now = now or datetime.now()
            bounds = _window_bounds(now)
            sim_start, pv_from = (max(now, bounds[0]), bounds[1]) if bounds else (now, None)
            forecast, from_cache = wfl.forecast_cached(
                RADIATION_CACHE_FILE, RADIATION_CACHE_MAX_AGE_S,
                lambda: wfl.fetch_forecast(LATITUDE, LONGITUDE))
            profile = wfl.load_profile_cached(LOAD_PROFILE_FILE, LOAD_PROFILE_MAX_AGE_S,
                                              _fetch_load_profile)
            note = " (cached forecast)" if from_cache else ""
            if not profile:
                profile = {h: WINDOW_FALLBACK_LOAD_KW for h in range(24)}
                note += " (flat load fallback)"
            cfg = wfl.FloorConfig(
                capacity_kwh=BATTERY_CAPACITY_KWH, inverter_min_soc=INVERTER_MIN_SOC,
                floor_min=WINDOW_FLOOR_SOC, floor_max=WINDOW_FLOOR_MAX,
                pv_kwh_per_rad=PV_KWH_PER_RAD, pv_derate=WINDOW_PV_DERATE,
                load_margin=WINDOW_LOAD_MARGIN, ac_temp_c=WINDOW_AC_TEMP_C,
                ac_kw=WINDOW_AC_KW, ac_hours=WINDOW_AC_HOURS)
            fr = wfl.compute_window_floor(sim_start, forecast.radiation, profile, cfg,
                                          pv_from=pv_from, temperature=forecast.temperature)
            result = {"floor_soc": fr.floor_soc,
                      "source": fr.source + ("-cached" if from_cache else ""),
                      "reason": fr.reason + note}
        except Exception as e:
            result = {"floor_soc": fallback, "source": "fallback",
                      "reason": f"forecast unavailable: {e}"}
    log.info(f"Window floor {result['floor_soc']:.1f}% ({result['source']}): {result['reason']}")
    _window_floor_cache = result
    return result


def decide_action(spot_price: float, soc: int, feed_in_price: float = 0.0) -> str:
    """
    Decide battery action to maximise profit on 46kWh battery.

    Key facts:
      - Never buy from grid (sell price always > 4c — no arbitrage value)
      - feed_in_price: Amber feed-in perKwh (NEGATIVE = we earn that amount on export)
      - 46kWh >> home evening load → must export to grid to monetise full capacity
      - 20kW solar can refill battery in ~2.5h on a sunny day

    Strategy layers:
      1. Safety floor: SoC ≤ SOC_MIN → self_consumption
      2. Weather-adjusted discharge floor:
         - Sunny tomorrow → can drain to SOC_MIN (solar refills fast)
         - Cloudy tomorrow → keep reserve (SOC_FLOOR_CLOUDY, default 30%)
         - Partly cloudy → keep modest reserve (SOC_FLOOR_PARTLY, default 20%)
      3. Price lookahead: hold if 30% better price coming in 30 min
      4. Export threshold: only discharge when earn ≥ threshold

    Safety:
    - NEVER discharge below SOC_MIN (5%)
    """
    # --- Load AI advisor recommendations (if available) ---
    advice = _load_advice()
    export_threshold = float(os.environ.get("EXPORT_THRESHOLD", "10.0"))
    hold_ratio = float(os.environ.get("HOLD_RATIO", "1.3"))
    soc_floor_cloudy = float(os.environ.get("SOC_FLOOR_CLOUDY", "30"))
    soc_floor_partly = float(os.environ.get("SOC_FLOOR_PARTLY", "20"))

    if advice:
        # Override thresholds with AI recommendations (already clamped by write_advice.py)
        export_threshold = advice.get("export_threshold", export_threshold)
        discharge_floor_override = advice.get("discharge_floor")
        strategy = advice.get("strategy", "")
        log.info(
            f"AI advisor: strategy={strategy}, threshold={export_threshold}c, "
            f"floor={discharge_floor_override}%, confidence={advice.get('confidence', '?')}"
        )

    # --- Clock-driven export window (fixed peak feed-in tariff) ---
    # Outranks the negative-price charge rule: 4 hours at a contracted peak rate
    # is worth far more than the few cents a negative wholesale price pays for
    # soaking energy, and the window is the only time export earns anything on
    # a peak-FiT plan.
    if EXPORT_WINDOW:
        if in_export_window():
            window_floor = max(get_window_floor()["floor_soc"], SOC_MIN)
            if FIXED_FIT_CKWH:
                window_earn = float(FIXED_FIT_CKWH)
                earn_note = f"contracted {window_earn:.2f}c"
            else:
                window_earn = -feed_in_price
                earn_note = f"wholesale {window_earn:.2f}c"
            if soc <= window_floor:
                log.info(
                    f"Export window {EXPORT_WINDOW}: SoC={soc}% <= floor {window_floor}% "
                    f"-> self_consumption (reserving overnight load)"
                )
                return "self_consumption"
            # Only the wholesale case needs a loss guard; a contracted rate is fixed.
            if not FIXED_FIT_CKWH and window_earn < WINDOW_MIN_EARN:
                log.info(
                    f"Export window {EXPORT_WINDOW}: earn {window_earn:.2f}c < "
                    f"{WINDOW_MIN_EARN}c floor -> self_consumption (would pay to export)"
                )
                return "self_consumption"
            log.info(
                f"Export window {EXPORT_WINDOW} ACTIVE ({earn_note}), SoC={soc}% > "
                f"floor {window_floor}% -> discharge at max power"
            )
            return "discharge"
        # Outside the window, exported energy earns the off-peak rate (3c on
        # Origin Battery Starter) while imported energy costs ~28c. Holding the
        # charge for the house always beats dumping it to the grid, so never
        # force-discharge here — but still allow the free-energy charge below.
        log.info(
            f"Outside export window {EXPORT_WINDOW} -> banking charge "
            f"(export worth off-peak rate only)"
        )
        if not (spot_price <= float(os.environ.get("NEG_PRICE_THRESHOLD", "0")) and soc < SOC_MAX):
            return "self_consumption"

    # --- Edge case: negative spot price (grid pays you to consume) ---
    # When spot price is negative or near-zero, grid is literally paying us to take power.
    # Force charge even if battery is high — free energy.
    neg_price_threshold = float(os.environ.get("NEG_PRICE_THRESHOLD", "0"))  # c/kWh
    if spot_price <= neg_price_threshold and soc < SOC_MAX:
        log.info(
            f"⚡ Negative/zero spot price ({spot_price:.2f}c) → force charge from grid (free energy)"
        )
        return "charge"

    # Safety floor — absolute minimum (BMS or env override)
    if soc <= SOC_MIN:
        log.info(f"🔋 Battery critical: SoC={soc}% ≤ {SOC_MIN}% → self_consumption (grid covers load)")
        return "self_consumption"

    earn_now = -feed_in_price

    if earn_now < export_threshold:
        # Below threshold — advisor hold veto applies
        if advice and advice.get("strategy") == "hold":
            log.info(f"AI advisor says HOLD (earn={earn_now:.2f}c < {export_threshold}c) — respecting hold")
        return "self_consumption"

    # earn_now >= export_threshold — export is profitable, advisor hold veto does NOT override
    if advice and advice.get("strategy") == "hold":
        log.info(f"AI advisor says HOLD but earn={earn_now:.2f}c ≥ {export_threshold}c threshold — overriding hold")

    # --- Weather-adjusted discharge floor ---
    solar = get_solar_forecast()
    discharge_floor = SOC_MIN  # default: drain to minimum (sunny assumption)

    # AI advisor override takes priority over weather heuristic
    if advice and "discharge_floor" in advice:
        discharge_floor = advice["discharge_floor"]
        log.info(f"AI advisor sets discharge floor: {discharge_floor}%")
    elif solar:
        confidence = solar.get("confidence", "sunny")
        if confidence == "cloudy":
            discharge_floor = soc_floor_cloudy
            log.info(
                f"Weather: cloudy tomorrow ({solar.get('tomorrow_kwh', '?')}kWh est) "
                f"→ keeping {discharge_floor}% reserve"
            )
        elif confidence == "partly_cloudy":
            discharge_floor = soc_floor_partly
            log.info(
                f"Weather: partly cloudy tomorrow ({solar.get('tomorrow_kwh', '?')}kWh est) "
                f"→ keeping {discharge_floor}% reserve"
            )
        else:
            log.info(
                f"Weather: sunny tomorrow ({solar.get('tomorrow_kwh', '?')}kWh est) "
                f"→ aggressive discharge OK (floor={discharge_floor}%)"
            )

    if soc <= discharge_floor:
        log.info(
            f"SoC={soc}% ≤ weather floor {discharge_floor}% → hold for tomorrow's load"
        )
        return "self_consumption"

    # --- Price lookahead ---
    forecast = get_forecast_earn(lookahead_intervals=6)
    if forecast:
        best_forecast = max(forecast)
        if best_forecast > earn_now * hold_ratio:
            log.info(
                f"Lookahead: earn_now={earn_now:.2f}c, "
                f"best_forecast={best_forecast:.2f}c in 30min → HOLD for better price"
            )
            return "self_consumption"

    log.info(f"Export decision: earn={earn_now:.2f}c/kWh ≥ {export_threshold}c threshold → discharge")
    return "discharge"


def save_state(action: str, spot_price: float, soc: int, feed_in_price: float = 0.0,
               grid_data: dict = None, battery_power: int = 0, advisor_data: dict = None) -> None:
    """Save current state to a JSON file for HA sensor pickup."""
    state_file = os.environ.get(
        "STATE_FILE",
        "/ha-smartshift/.current_state.json"
    )
    grid = grid_data or {}
    state = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "action": action,
        "spot_price_ckwh": round(spot_price, 3),
        "feed_in_ckwh": round(feed_in_price, 3),
        "export_earn_ckwh": round(-feed_in_price, 3),
        "soc_pct": soc,
        "battery_w": battery_power,
        "grid_w": grid.get("grid_w", 0),
        "grid_export_today_kwh": grid.get("export_today_kwh", 0),
        "grid_import_today_kwh": grid.get("import_today_kwh", 0),
        "thresholds": {
            "charge_below": CHARGE_THRESHOLD,
            "discharge_above": PEAK_THRESHOLD,
            "soc_min": SOC_MIN,
            "soc_max": SOC_MAX,
        },
        "solar_forecast": get_solar_forecast(),
    }
    # Clock-driven export window status (for the HA dashboard card)
    if EXPORT_WINDOW:
        floor = get_window_floor()
        state["export_window"] = {
            "spec": EXPORT_WINDOW,
            "active": in_export_window(),
            "floor_soc": floor["floor_soc"],
            "floor_source": floor["source"],
            "floor_reason": floor["reason"],
            "fixed_fit_ckwh": float(FIXED_FIT_CKWH) if FIXED_FIT_CKWH else None,
        }
    # Include AI advisor data if available
    if advisor_data:
        state["advisor"] = {
            "strategy": advisor_data.get("strategy", "unknown"),
            "export_threshold": advisor_data.get("export_threshold", 10.0),
            "discharge_floor": advisor_data.get("discharge_floor", 5.0),
            "hold_until": advisor_data.get("hold_until", ""),
            "confidence": advisor_data.get("confidence", 0.0),
            "reasoning": advisor_data.get("reasoning", ""),
            "alerts": advisor_data.get("alerts", []),
        }
        # Also copy to .ai_advice.json for HA sensors
        advice_file = os.environ.get("ADVICE_FILE", "/ha-smartshift/.ai_advice.json")
        try:
            advice_host_path = state_file.replace(".current_state.json", ".ai_advice.json")
            with open(advice_host_path, "w") as f:
                json.dump(advisor_data, f, indent=2)
            log.info(f"AI advice copied to {advice_host_path}")
        except Exception as e:
            log.warning(f"Could not copy AI advice: {e}")
    try:
        with open(state_file, "w") as f:
            json.dump(state, f, indent=2)
        log.info(f"State saved to {state_file}")
    except Exception as e:
        log.warning(f"Could not save state: {e}")


# ─── Main ─────────────────────────────────────────────────────────────────────

def run(args) -> int:
    """Main control loop. Returns exit code."""
    log.info("=" * 60)
    log.info("ha-smartshift inverter control")
    log.info("=" * 60)

    # Get battery state — if inverter unreachable, fail safe
    battery = get_battery_state()
    if not battery or battery.get("soc") is None:
        log.error("⚠️ Inverter unreachable — cannot read battery state. No action taken.")
        log.error("Inverter may be offline, rebooting, or network issue to 10.0.0.10")
        return 1
    soc = battery["soc"]
    power = battery["power"]

    # SOC_MIN follows the inverter's configured min SoC (cached, 6 h)
    log.info(f"Effective SOC_MIN: {apply_inverter_soc_min()}")

    # ESP32 has limited concurrent connections — give it a moment after reads
    import time as _t; _t.sleep(1)

    # Get spot + feed-in prices
    try:
        spot_price, feed_in_price = get_prices()
        earn = -feed_in_price
        log.info(f"Prices: buy={spot_price:.2f}c  export_earn={earn:.2f}c/kWh")
    except RuntimeError as e:
        log.error(str(e))
        return 1

    # Decide action
    if args.mode == "auto":
        action = decide_action(spot_price, soc, feed_in_price)
        export_earn = -feed_in_price
        log.info(
            f"Decision: buy={spot_price:.2f}c  earn={export_earn:.2f}c/kWh  SoC={soc}% → {action}"
        )
    else:
        action = args.mode
        # Safety check even for manual overrides
        if action == "discharge" and soc <= SOC_MIN:
            log.warning(
                f"Manual discharge requested but SoC={soc}% <= {SOC_MIN}% minimum. "
                "Switching to self_consumption."
            )
            action = "self_consumption"
        elif action == "charge" and soc >= SOC_MAX:
            log.warning(
                f"Manual charge requested but SoC={soc}% >= {SOC_MAX}% maximum. "
                "Switching to self_consumption."
            )
            action = "self_consumption"
        log.info(f"Manual mode: {action}")

    # Query grid meter for full power flow picture
    grid = get_grid_meter()

    # Calculate adaptive power limits for logging
    adaptive = calc_adaptive_power(battery)

    # Load AI advisor data for state file
    advisor_data = _load_advice()
    if advisor_data:
        log.info(f"AI advisor included in state: strategy={advisor_data.get('strategy', 'unknown')}")

    # Save state for HA sensors (now includes grid + battery power + advisor data)
    save_state(action, spot_price, soc, feed_in_price,
               grid_data=grid, battery_power=power, advisor_data=advisor_data)

    # Apply the mode
    success = set_work_mode(action, dry_run=args.dry_run, battery=battery)

    if success:
        log.info(f"✓ Battery mode: {action} | Spot: {spot_price:.2f}c/kWh | SoC: {soc}%")
        return 0
    else:
        log.error("✗ Failed to set battery mode")
        return 1


def main():
    parser = argparse.ArgumentParser(description="ha-smartshift battery controller")
    parser.add_argument(
        "--mode",
        choices=["auto", "charge", "discharge", "self_consumption"],
        default="auto",
        help="Control mode (default: auto)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print what would be done, don't actually change inverter",
    )
    parser.add_argument(
        "--status",
        action="store_true",
        help="Print battery status and spot price only, don't change anything",
    )
    args = parser.parse_args()

    if args.status:
        battery = get_battery_state()
        grid = get_grid_meter()
        grid_w = grid.get("grid_w", 0)
        bat_w = battery.get("power", 0)
        try:
            spot, feed_in = get_prices()
            earn = -feed_in
            action = decide_action(spot, battery["soc"], feed_in)
            print(json.dumps({
                "soc": battery["soc"],
                "battery_w": bat_w,
                "grid_w": grid_w,
                "grid_export_today_kwh": grid.get("export_today_kwh", 0),
                "grid_import_today_kwh": grid.get("import_today_kwh", 0),
                "spot_price_ckwh": round(spot, 3),
                "earn_ckwh": round(earn, 3),
                "recommended_action": action,
            }, indent=2))
        except Exception as e:
            print(json.dumps({
                "error": str(e),
                "soc": battery["soc"],
                "battery_w": bat_w,
                "grid_w": grid_w,
            }, indent=2))
        return

    sys.exit(run(args))


if __name__ == "__main__":
    main()
