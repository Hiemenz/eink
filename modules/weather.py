import time
import json
import requests
import io
from typing import Any, Dict, List, Optional, Tuple
import numpy as np
from PIL import Image, ImageDraw, ImageFont, ImageFilter
import qrcode
from modules.fronts import FRONT_STYLES, draw_front, draw_key, fetch_fronts
from modules.state_facts import STATE_FACTS
from modules.special_weather import ALERT_LEVELS, alert_headline, get_local_alert
from modules.sitrep import fetch_severe_map
from eink_generator import load_config
from modules.forecast import get_detailed_forecast, generate_forecast_image
from modules.moon_phase import _moon_age, _phase_fraction, _phase_name, _illumination
from modules.river_height import _get_river_data, _resolve_thresholds, _stage_color_and_label, river_summary
from modules.air_quality import _get_aqi_data, _aqi_color, _aqi_category
from modules.election_common import _load_shapes
from datetime import datetime as _dt, date as _date, timedelta as _td
from zoneinfo import ZoneInfo
from astral import LocationInfo
from astral.sun import sun as _astral_sun
from concurrent.futures import ThreadPoolExecutor
import hashlib
import math
import platform
import os

from utils import get_font, get_logger

logger = get_logger("weather")

# ---------------------------------------------------------------------------
# Current-conditions cache (5-minute TTL to avoid repeated API calls)
# ---------------------------------------------------------------------------
_conditions_cache = {"data": None, "ts": 0}
_CONDITIONS_TTL = 300  # seconds

# Last-known-good conditions (survives TTL expiry; used as stale fallback)
_last_good_conditions: Dict[str, Any] = {"data": None, "ts": 0}

# On-disk mirror of _last_good_conditions. Each 5-min refresh cycle runs as its
# own process (main.py has no daemon loop), so the in-memory dict above is
# always empty on startup — without this, a single transient API hiccup shows
# "No data" instead of falling back to the last successful fetch.
_CONDITIONS_DISK_CACHE = os.path.join("data", "conditions_cache.json")

_RETRY_WAIT = 60  # seconds to wait before a retry on failure

# Past this age a saved reading is more misleading than helpful (the hourly
# forecast and sunrise/sunset are stale too), so the panel shows "No data".
_CONDITIONS_MAX_STALE = 3 * 3600  # seconds


def _load_last_good_conditions_from_disk() -> Tuple[Optional[Dict[str, Any]], float]:
    """Read the persisted last-good conditions. Returns (data, ts); (None, 0) if absent/corrupt."""
    try:
        with open(_CONDITIONS_DISK_CACHE) as f:
            saved = json.load(f)
        return saved.get("data"), saved.get("ts", 0)
    except (OSError, ValueError):
        return None, 0


def _save_last_good_conditions_to_disk(data: Dict[str, Any], ts: float) -> None:
    try:
        os.makedirs(os.path.dirname(_CONDITIONS_DISK_CACHE) or ".", exist_ok=True)
        with open(_CONDITIONS_DISK_CACHE, "w") as f:
            json.dump({"data": data, "ts": ts}, f)
    except OSError:
        pass


def _deg_to_compass(deg: float) -> str:
    """Convert wind direction degrees (0-360) to 16-point compass string."""
    directions = ["N", "NNE", "NE", "ENE", "E", "ESE", "SE", "SSE",
                  "S", "SSW", "SW", "WSW", "W", "WNW", "NW", "NNW"]
    return directions[round(deg / 22.5) % 16]


def _wmo_description(code: int) -> str:
    """WMO weather code → short human label."""
    table = {
        0: "Clear", 1: "Mainly Clear", 2: "Partly Cloudy", 3: "Overcast",
        45: "Fog", 48: "Icy Fog",
        51: "Light Drizzle", 53: "Drizzle", 55: "Heavy Drizzle",
        61: "Light Rain", 63: "Rain", 65: "Heavy Rain",
        71: "Light Snow", 73: "Snow", 75: "Heavy Snow",
        77: "Snow Grains",
        80: "Showers", 81: "Showers", 82: "Heavy Showers",
        85: "Snow Showers", 86: "Heavy Snow Showers",
        95: "Thunderstorm", 96: "Severe T-Storm", 99: "Severe T-Storm",
    }
    return table.get(code, f"Code {code}")


def _parse_time(iso_str):
    """Parse ISO 8601 datetime string to '6:42 AM' display format."""
    try:
        dt = _dt.fromisoformat(iso_str)
        return dt.strftime("%-I:%M %p")
    except Exception:
        return iso_str


def _do_fetch_conditions(url: str, lat: float, lon: float, headers: dict) -> Optional[Dict[str, Any]]:
    """Single HTTP attempt: fetch *url*, parse the JSON, return the conditions dict or None."""
    try:
        resp = requests.get(url, headers=headers, timeout=10)
        resp.raise_for_status()
        data = resp.json()
    except Exception as e:
        logger.error("Failed to fetch current conditions: %s", e)
        return None

    try:
        current = data["current"]
        daily = data["daily"]
        hourly = data["hourly"]

        # Find the hourly index that corresponds to the current hour
        cur_time_prefix = current.get("time", "")[:13]  # e.g. "2026-02-25T23"
        hourly_times = hourly.get("time", [])
        cur_idx = next((i for i, t in enumerate(hourly_times) if t[:13] == cur_time_prefix), -1)

        # Visibility: current hour in meters → miles
        visibility_list = hourly.get("visibility") or []
        visibility_m = (visibility_list[cur_idx] if cur_idx >= 0 and visibility_list else 0) or 0
        visibility_mi = round(visibility_m / 1609.34, 1)

        # Rain: today = last daily entry; 7-day = sum of all entries
        # The request asks for past_days=7 + forecast_days=2, so the arrays end with
        # tomorrow; locate today by date rather than trusting [-1].
        daily_times = daily.get("time", [])
        today_idx = next((i for i, t in enumerate(daily_times) if t == cur_time_prefix[:10]), -1)
        precip_list = daily.get("precipitation_sum", [])
        rain_today = (precip_list[today_idx] if precip_list else 0.0) or 0.0
        rain_7day = sum(p for p in precip_list[max(0, today_idx - 6):today_idx + 1 or None] if p is not None)

        # Sunrise / Sunset — astral gives second-precision local times and exact delta
        sunrise_list = daily.get("sunrise", [])
        sunset_list  = daily.get("sunset", [])
        tz_name      = data.get("timezone", "UTC")
        # Fallback to Open-Meteo minute-precision if astral fails
        sunrise = _parse_time(sunrise_list[today_idx]) if sunrise_list else "N/A"
        sunset  = _parse_time(sunset_list[today_idx])  if sunset_list  else "N/A"
        sunrise_delta = ""
        sunset_delta  = ""
        try:
            _tz  = ZoneInfo(tz_name)
            _loc = LocationInfo(latitude=lat, longitude=lon)
            _today = _date.today()
            _s_td  = _astral_sun(_loc.observer, date=_today,            tzinfo=_tz)
            _s_yd  = _astral_sun(_loc.observer, date=_today - _td(days=1), tzinfo=_tz)
            sunrise = _s_td["sunrise"].strftime("%-I:%M %p")
            sunset  = _s_td["sunset"].strftime("%-I:%M %p")
            def _delta_str(a, b):
                # Compare time-of-day only — a/b are datetimes on different dates
                a_s = a.hour * 3600 + a.minute * 60 + a.second
                b_s = b.hour * 3600 + b.minute * 60 + b.second
                d   = a_s - b_s
                sign = "+" if d >= 0 else "-"
                s = abs(d)
                return f"{sign}{s // 60}:{s % 60:02d}"
            sunrise_delta = _delta_str(_s_td["sunrise"], _s_yd["sunrise"])
            sunset_delta  = _delta_str(_s_td["sunset"],  _s_yd["sunset"])
        except Exception as e:
            logger.warning("astral sunrise/sunset error: %s", e)

        # High / Low today
        high_today = int(round(daily.get("temperature_2m_max", [0])[today_idx] or 0))
        low_today = int(round(daily.get("temperature_2m_min", [0])[today_idx] or 0))

        # Moon phase (pure math, no network)
        age = _moon_age()
        fraction = _phase_fraction(age)
        moon_name = _phase_name(fraction)
        moon_illum = _illumination(fraction)

        # Pressure: hPa → inHg + trend from last 3 hourly values
        pressure_hpa = current.get("surface_pressure", 1013.25)
        pressure_inhg = round(pressure_hpa * 0.02953, 2)
        pressure_hourly = hourly.get("surface_pressure", [])
        if cur_idx >= 3 and pressure_hourly and pressure_hourly[cur_idx] and pressure_hourly[cur_idx - 3]:
            pdiff = pressure_hourly[cur_idx] - pressure_hourly[cur_idx - 3]
            pressure_trend = "↑" if pdiff > 0.8 else ("↓" if pdiff < -0.8 else "→")
        else:
            pressure_trend = ""

        # Humidity trend from last 3 hourly values
        humidity_hourly = hourly.get("relative_humidity_2m", [])
        if cur_idx >= 3 and humidity_hourly and humidity_hourly[cur_idx] is not None and humidity_hourly[cur_idx - 3] is not None:
            hdiff = humidity_hourly[cur_idx] - humidity_hourly[cur_idx - 3]
            humidity_trend = "↑" if hdiff > 2 else ("↓" if hdiff < -2 else "→")
        else:
            humidity_trend = ""

        # Wind direction
        wind_dir = _deg_to_compass(current.get("wind_direction_10m", 0))

        # Weather description
        weather_code = current.get("weather_code", 0)
        weather_desc = _wmo_description(weather_code)

        # Precip type (rain/snow/mix) — radar reflectivity alone can't distinguish these,
        # so estimate from the freezing level height above ground during active precip.
        freezing_hourly = hourly.get("freezing_level_height", [])
        elevation_m = data.get("elevation", 0) or 0
        precip_type = None
        if (50 <= weather_code < 100 and cur_idx >= 0 and freezing_hourly
                and cur_idx < len(freezing_hourly) and freezing_hourly[cur_idx] is not None):
            agl = freezing_hourly[cur_idx] - elevation_m
            if agl < 300:
                precip_type = "Snow"
            elif agl < 1000:
                precip_type = "Wintry Mix"

        # Next 5 hourly slots after current hour
        hourly_temps  = hourly.get("temperature_2m", [])
        hourly_codes  = hourly.get("weather_code", [])
        hourly_precip = hourly.get("precipitation_probability", [])
        hourly_uv     = hourly.get("uv_index", [])
        hourly_forecast = []
        for i in range(1, 6):
            idx = cur_idx + i
            if 0 <= idx < len(hourly_times):
                try:
                    slot_dt = _dt.fromisoformat(hourly_times[idx])
                    label = slot_dt.strftime("%-I %p")
                except Exception:
                    label = hourly_times[idx][-5:]
                temp_h   = int(round(hourly_temps[idx]))  if idx < len(hourly_temps)  else None
                code_h   = hourly_codes[idx]               if idx < len(hourly_codes)  else 0
                precip_h = hourly_precip[idx]              if idx < len(hourly_precip) else 0
                uv_h     = hourly_uv[idx]                  if idx < len(hourly_uv)     else 0
                hourly_forecast.append({
                    "time":   label,
                    "temp":   temp_h,
                    "desc":   _wmo_description(code_h),
                    "precip": int(precip_h) if precip_h is not None else 0,
                    "uv":     round(float(uv_h), 1) if uv_h is not None else 0.0,
                })

        return {
            "temp":         int(round(current.get("temperature_2m", 0))),
            "feels_like":   int(round(current.get("apparent_temperature", 0))),
            "humidity":     int(current.get("relative_humidity_2m", 0)),
            "weather_code": weather_code,
            "weather_desc": weather_desc,
            "precip_type":  precip_type,
            "is_day":       bool(current.get("is_day", 1)),
            "pressure":        pressure_inhg,
            "pressure_trend":  pressure_trend,
            "humidity_trend":  humidity_trend,
            "wind_speed":   int(round(current.get("wind_speed_10m", 0))),
            "wind_dir":     wind_dir,
            "wind_gust":    int(round(current.get("wind_gusts_10m", 0))),
            "uv_index":     round(current.get("uv_index", 0), 1),
            "visibility":   visibility_mi,
            "rain_today":   round(rain_today, 2) if rain_today else 0.0,
            "rain_7day":    round(rain_7day, 2),
            "sunrise":       sunrise,
            "sunset":        sunset,
            "sunrise_delta": sunrise_delta,
            "sunset_delta":  sunset_delta,
            "high_today":   high_today,
            "low_today":    low_today,
            "moon_name":    moon_name,
            "moon_illum":   moon_illum,
            "hourly_forecast": hourly_forecast,
        }

    except Exception as e:
        logger.exception("Error parsing conditions response")
        return None


def fetch_current_conditions(lat: float, lon: float, headers: dict) -> Optional[Dict[str, Any]]:
    """
    Fetch current weather conditions from Open-Meteo (no API key required).
    Results are cached for _CONDITIONS_TTL seconds.

    On failure: immediately returns the last known-good result (stale) so that
    a transient conditions outage never delays the radar image.  The radar and
    conditions data can legitimately be different ages — that is fine.
    """
    global _conditions_cache, _last_good_conditions
    now = time.time()
    if _conditions_cache["data"] is not None and now - _conditions_cache["ts"] < _CONDITIONS_TTL:
        return _conditions_cache["data"]

    url = (
        f"https://api.open-meteo.com/v1/forecast"
        f"?latitude={lat}&longitude={lon}"
        f"&current=temperature_2m,relative_humidity_2m,apparent_temperature,"
        f"weather_code,surface_pressure,"
        f"wind_speed_10m,wind_direction_10m,wind_gusts_10m,uv_index,is_day"
        f"&hourly=visibility,surface_pressure,relative_humidity_2m,temperature_2m,weather_code,precipitation_probability,uv_index,freezing_level_height"
        f"&daily=sunrise,sunset,precipitation_sum,temperature_2m_max,temperature_2m_min"
        f"&wind_speed_unit=mph"
        f"&temperature_unit=fahrenheit"
        f"&precipitation_unit=inch"
        f"&timezone=auto"
        f"&past_days=7"
        f"&forecast_days=2"
    )

    result = _do_fetch_conditions(url, lat, lon, headers)

    if result is None:
        logger.warning("Conditions fetch failed — retrying once...")
        result = _do_fetch_conditions(url, lat, lon, headers)

    if result is None:
        stale = _last_good_conditions.get("data")
        stale_ts = _last_good_conditions.get("ts", 0)
        if stale is None:
            # In-memory fallback is empty on a fresh process — each 5-min cycle
            # is its own process, so this is the common case, not just cold start.
            stale, stale_ts = _load_last_good_conditions_from_disk()
        if stale is not None and (not stale_ts or now - stale_ts > _CONDITIONS_MAX_STALE):
            logger.error("Last known-good conditions are too old (%s) — showing no data.",
                         _dt.fromtimestamp(stale_ts).isoformat() if stale_ts else "unknown age")
            stale = None
        elif stale is not None:
            when = _dt.fromtimestamp(stale_ts)
            fmt = "%-I:%M %p" if when.date() == _dt.now().date() else "%a %-I:%M %p"
            stale_label = when.strftime(fmt)
            logger.warning(
                "Conditions still unavailable — displaying last known-good data from %s.", stale_label
            )
            stale = dict(stale)
            stale["stale_as_of"] = stale_label
        else:
            logger.error("Conditions unavailable and no cached data to fall back on.")
        return stale

    # Success — update the in-memory TTL cache and last-good store, and mirror
    # the last-good store to disk so it survives the next process's cold start.
    _conditions_cache["data"] = result
    _conditions_cache["ts"] = now
    _last_good_conditions["data"] = result
    _last_good_conditions["ts"] = now
    _save_last_good_conditions_to_disk(result, now)
    logger.info("Conditions fetched: %d°F, %s", result["temp"], result["weather_desc"])
    return result


def _draw_panel_moon(draw, cx, cy, r, fraction, shadow=(0, 0, 0), rim=(0, 0, 0)):
    """Draw a simple e-ink-friendly moon phase disc on a PIL ImageDraw.

    fraction: 0.0 = new moon, 0.5 = full moon.
    Waxing phases illuminate the right side; waning illuminate the left.
    The lit part is always white. `shadow` and `rim` color the rest, so an alert
    panel can use its own field color. A new moon is all shadow.
    """
    B = shadow
    W = (255, 255, 255)
    bb = [cx - r, cy - r, cx + r, cy + r]

    if fraction < 0.0625 or fraction > 0.9375:
        # New moon: all shadow
        draw.ellipse(bb, fill=B, outline=rim)
        return
    if 0.4375 < fraction < 0.5625:
        # Full moon: solid white disc
        draw.ellipse(bb, fill=W, outline=rim)
        return

    # Terminator x-radius; 0 = straight vertical (quarter), r = full (crescent)
    tx = int(r * abs(math.cos(fraction * 2 * math.pi)))

    if fraction < 0.5:
        # Waxing: right side lit (white), left side shadow (black)
        draw.ellipse(bb, fill=B)                  # full disc black
        draw.chord(bb, -90, 90, fill=W)           # right half-disc white (chord stays within circle)
        if tx > 0:
            if fraction <= 0.25:
                # Crescent: black terminator narrows the lit crescent on the right
                draw.ellipse([cx - tx, cy - r, cx + tx, cy + r], fill=B)
            else:
                # Gibbous: white terminator extends lit area into left, leaving thin shadow sliver
                draw.ellipse([cx - tx, cy - r, cx + tx, cy + r], fill=W)
    else:
        # Waning: left side lit (white), right side shadow (black)
        draw.ellipse(bb, fill=B)                  # full disc black
        draw.chord(bb, 90, 270, fill=W)           # left half-disc white (chord stays within circle)
        if tx > 0:
            if fraction < 0.75:
                # Gibbous: white terminator extends lit area into right, leaving thin shadow sliver
                draw.ellipse([cx - tx, cy - r, cx + tx, cy + r], fill=W)
            else:
                # Crescent: black terminator narrows the lit crescent on the left
                draw.ellipse([cx - tx, cy - r, cx + tx, cy + r], fill=B)

    draw.ellipse(bb, outline=rim)


# The panel's QR code, normal or alert: room for 3 px modules on a station radar link.
_PLAIN_QR_SIDE = 99


def _crisp_qr(url: str, max_side: int, plain: bool = False, margin: bool = None) -> Image.Image:
    """A QR code no larger than max_side (unless 1px modules exceed it).

    White on black, or with `plain`, black on white. `margin` (default: not plain)
    gives it a 2-module quiet zone of its own; leave it off where the code sits on
    a field of its own background color (the white panel, or the alert-colored one).

    Every module is the same whole number of pixels: resampling to an arbitrary
    size gives uneven, grey-edged modules that are hard to scan off e-ink.
    """
    code = qrcode.QRCode(error_correction=qrcode.constants.ERROR_CORRECT_L,
                         box_size=1, border=2 if (not plain if margin is None else margin) else 0)
    code.add_data(url)
    code.make(fit=True)
    code.box_size = max(1, max_side // (code.modules_count + 2 * code.border))
    ink, field = ("black", "white") if plain else ("white", "black")
    return code.make_image(fill_color=ink, back_color=field).convert("RGB")


def _tint_qr(canvas: Image.Image, box: Tuple[int, int, int, int], color) -> None:
    """Swap the black field of a pasted (white-on-black) QR code for `color`.

    Done after the panel's B/W snap, which would turn a light color like green
    white and erase the code.
    """
    arr = np.array(canvas.crop(box).convert("RGB"))
    arr[(arr == 0).all(axis=-1)] = color
    canvas.paste(Image.fromarray(arr, "RGB"), box[:2])


def _river_for_panel(config: dict) -> Optional[dict]:
    """river_summary() for the configured gauge, or None (off, or the data is down)."""
    river_cfg = config.get("river_height") or {}
    if not str(river_cfg.get("site_number", "")).strip():
        return None
    try:
        return river_summary(river_cfg)
    except Exception as e:
        logger.warning("River row unavailable: %s", e)
        return None


_RIVER_BAR_H = 15      # the ruler's bar
_RIVER_GAUGE_H = 6 + _RIVER_BAR_H + 22  # pointer, bar, then the tick marks and their labels
_RIVER_KNEE = 0.72   # share of the scale's width given to its stretched low end


def _river_trend(river: dict) -> str:
    """'rising', 'falling' or 'steady' over the recent history; '' without any."""
    hist = river.get("history") or []
    if len(hist) < 2:
        return ""
    change = hist[-1][1] - hist[0][1]
    return "rising" if change >= 0.1 else "falling" if change <= -0.1 else "steady"


def _river_scale(river: dict):
    """(position, broken): where a stage lands along the scale bar, 0 to 1.

    The scale runs to major flood, which leaves a normal range of a few feet a few
    pixels wide. So its low end is stretched: up to a knee (1.6 times the higher of the
    current and normal levels) gets 72% of the width, the rest of the scale the other
    28%, with a break mark at the join. A river already near flood stage gets a true,
    unbroken scale.
    """
    cur, high = river["current"], river.get("normal_high") or river.get("normal") or 0.0
    flood = river.get("flood")
    top = river.get("major") or (flood * 1.27 if flood else max(cur * 2, 10.0))
    knee = max(cur, high) * 1.6
    stop = river.get("action") or flood or top
    if knee >= stop - 1:
        return (lambda ft: max(0.0, min(ft, top)) / top), False

    def position(ft):
        ft = max(0.0, min(ft, top))
        if ft <= knee:
            return _RIVER_KNEE * ft / knee
        return _RIVER_KNEE + (1 - _RIVER_KNEE) * (ft - knee) / (top - knee)
    position.knee = knee
    return position, True


def _draw_river_gauge(canvas: Image.Image, river: dict, box: Tuple[int, int, int, int],
                      config: Optional[dict] = None) -> None:
    """The river as a ruler in `box`: a blue bar, orange from action stage and red from
    flood stage. The current level is a white triangle pointing down at the bar; the
    normal level is the same triangle pointing up. Under the bar are 5 ft ticks and
    labels at normal, action and flood. Call AFTER the panel's B/W snap so the colors
    survive; the box is kept from the alert recolor, so its white ground sets it clear
    of every field."""
    draw = ImageDraw.Draw(canvas)
    x0, y0, x1, y1 = box[0], box[1], box[2] - 1, box[3] - 1
    BLACK, WHITE = (0, 0, 0), (255, 255, 255)
    cur, flood, action = river["current"], river.get("flood"), river.get("action")
    low, high = river.get("normal_low"), river.get("normal_high")
    position, broken = _river_scale(river)
    top = river.get("major") or (flood * 1.27 if flood else max(cur * 2, 10.0))
    inner0, inner_w = x0 + 1, x1 - x0 - 2
    font = get_font(13, bold=True, config=config or {})

    def at(ft):
        return inner0 + round(inner_w * position(ft))

    draw.rectangle([(x0 - 1, y0), (x1 + 1, y1)], fill=WHITE)
    by0, by1 = y0 + 6, y0 + 6 + _RIVER_BAR_H
    draw.rectangle([(x0, by0), (x1, by1)], fill=WHITE, outline=BLACK, width=2)
    draw.rectangle([(x0 + 2, by0 + 2), (x1 - 2, by1 - 2)], fill=(0, 0, 255))  # the whole bar is blue
    if action and flood:
        draw.rectangle([(at(action), by0 + 2), (at(flood), by1 - 2)], fill=(255, 128, 0))
    if flood:
        draw.rectangle([(at(flood), by0 + 2), (x1 - 2, by1 - 2)], fill=(255, 0, 0))
    if broken:  # a break in the scale: a white gap with a slash on each side
        kx = at(position.knee)
        draw.rectangle([(kx - 2, by0 + 2), (kx + 2, by1 - 2)], fill=WHITE)
        draw.line([(kx - 4, by1), (kx - 1, by0)], fill=BLACK, width=2)
        draw.line([(kx + 1, by1), (kx + 4, by0)], fill=BLACK, width=2)
    def marker(cx, up):
        """A white triangle with a black rim, as tall as the bar and pointer row together;
        the up-pointing one sits 3px lower."""
        base, tip = (by1 + 3, y0 + 3) if up else (y0, by1)
        step = -1 if up else 1
        draw.polygon([(cx - 11, base), (cx + 11, base), (cx, tip)], fill=BLACK)
        draw.polygon([(cx - 7, base + 2 * step), (cx + 7, base + 2 * step), (cx, tip + 6 * -step)], fill=WHITE)

    px = at(cur)  # current level: pointing down at the bar
    marker(px, up=False)

    # Ruler ticks every 5 ft, and labels where it matters: the normal range, the
    # action stage and the flood stage.
    label_y = by1 + 6
    labels = []  # (centre x, text), most important first
    if flood:
        labels.append((at(flood), f"{flood:g} flood"))
    if action:
        labels.append((at(action), f"{action:g}"))
    if low is not None and high is not None:
        bl, bh = at(low), at(high)
        if bh - bl < 6:
            bl, bh = bl - 3, bh + 3
        nx = (bl + bh) // 2  # normal level: the same triangle, pointing up
        marker(nx, up=True)
        labels.append((nx, "normal"))
    for ft in range(0, int(top) + 1, 5):
        tx = min(max(at(ft), x0 + 1), x1 - 1)
        draw.line([(tx, by1 + 1), (tx, by1 + 4)], fill=BLACK, width=1)
    taken = []
    for cx, text in labels:
        w = draw.textlength(text, font=font)
        lx = min(max(cx - w / 2, x0), x1 - w)
        if any(lx - 3 < b and lx + w + 3 > a for a, b in taken):
            continue
        draw.text((lx, label_y), text, fill=BLACK, font=font)
        taken.append((lx, lx + w))
        _snap_region_2color(canvas, (int(lx) - 1, label_y, int(lx + w) + 2, y1 + 1), WHITE, BLACK)


def _draw_sun_icon(draw, cx: int, base_y: int, up: bool) -> None:
    """A sunrise (arrow up) or sunset (arrow down) icon, about 24 x 20 px: a half sun on
    a horizon line with two slanted rays, and a bold arrow above it. (cx, base_y) is the
    horizon's middle."""
    BLACK = (0, 0, 0)
    draw.line([(cx - 12, base_y), (cx + 12, base_y)], fill=BLACK, width=2)
    r, sy = 5, base_y - 2
    draw.pieslice([(cx - r, sy - r), (cx + r, sy + r)], 180, 360, fill=BLACK)
    for sign in (-1, 1):  # a slanted ray on each side
        draw.line([(cx + sign * 9, sy - 2), (cx + sign * 12, sy - 5)], fill=BLACK, width=2)
    # the arrow: a solid head on a 3px stem, 10 px tall and 10 wide
    top, bot = base_y - 20, base_y - 9
    stem_a, stem_b = (top + 5, bot) if up else (top, bot - 5)
    draw.rectangle([(cx - 1, stem_a), (cx + 1, stem_b)], fill=BLACK)
    if up:
        draw.polygon([(cx - 5, top + 5), (cx + 5, top + 5), (cx, top)], fill=BLACK)
    else:
        draw.polygon([(cx - 5, bot - 5), (cx + 5, bot - 5), (cx, bot)], fill=BLACK)


def draw_conditions_panel(canvas, conditions, config, panel_x, panel_w, header_h=30, qr_url=None, qr_box_out=None,
                          moon_out=None, qr_plain=False, river=None, gauge_out=None):
    """
    Draw the current-conditions data panel on an existing PIL Image.
    panel_x:  left edge of the panel in canvas pixels
    panel_w:  width of the panel in pixels
    header_h: vertical offset where content starts (header drawn externally)
    qr_box_out: optional list; the pasted QR's (x0, y0, x1, y1) is appended to it
    moon_out: optional list; the moon's (cx, cy, r, fraction) is appended to it
    river: optional river_summary() dict; its ruler gauge goes between the rain and sunrise rows
    gauge_out: optional list; where the river gauge goes, (x0, y0, x1, y1), for _draw_river_gauge
    """
    draw = ImageDraw.Draw(canvas)
    height = canvas.size[1]
    margin = 8
    text_x = panel_x + margin
    right_x = panel_x + panel_w - margin
    text_w = right_x - text_x
    font_path = config.get("font_path", "")
    BLACK = (0, 0, 0)
    WHITE = (255, 255, 255)

    def _font(size):
        """Load bold font, falling back through a platform-safe chain."""
        for path in [
            config.get("bold_font_path", ""),
            "/System/Library/Fonts/Supplemental/DIN Alternate Bold.ttf",  # macOS
            "/System/Library/Fonts/Supplemental/Arial Bold.ttf",           # macOS fallback
            "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",# Pi
            "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",        # Pi fallback
            font_path,
        ]:
            if path:
                try:
                    return ImageFont.truetype(path, size)
                except Exception:
                    continue
        return ImageFont.load_default()

    def _separator(y):
        draw.line([(text_x, y), (right_x, y)], fill=BLACK, width=1)
        return y + 5

    def _trend_shape(x, y, trend, row_h):
        """Draw a small filled trend triangle using PIL primitives (no unicode needed)."""
        r = max(5, row_h // 4)
        cy = y + row_h // 2
        if trend == "up":
            draw.polygon([(x + r, cy - r), (x, cy + r), (x + 2*r, cy + r)], fill=BLACK)
        elif trend == "down":
            draw.polygon([(x + r, cy + r), (x, cy - r), (x + 2*r, cy - r)], fill=BLACK)
        else:  # steady
            draw.rectangle([x, cy - 2, x + 2*r, cy + 2], fill=BLACK)
        return 2*r + 4  # pixel width consumed

    if conditions is None:
        draw.text((panel_x + panel_w // 2, height // 2), "No data",
                  fill=BLACK, font=_font(18), anchor="mm")
        return

    y = header_h + 6
    temp_str = f"{conditions['temp']}°F"
    feels_desc = f"Feels like {conditions['feels_like']}°F  \u2022  {conditions['weather_desc']}"

    if qr_url:
        # Pass 1: measure both rows at full text_w to get total height for QR size
        for size in range(72, 55, -2):
            f_temp = _font(size)
            if draw.textbbox((0, 0), temp_str, font=f_temp)[2] <= text_w:
                break
        for size in range(15, 8, -1):
            f_feels = _font(size)
            if draw.textbbox((0, 0), feels_desc, font=f_feels)[2] <= text_w:
                break
        t_h = draw.textbbox((0, 0), temp_str, font=f_temp)[3]
        f_h = draw.textbbox((0, 0), feels_desc, font=f_feels)[3]
        # fixed override, else the same size on normal and alert screens
        qr_size = config.get('panel_qr_size', 0) or _PLAIN_QR_SIDE
        top_text_w = text_w - qr_size - 4

        # Pass 2: refit both rows into the narrower width
        for size in range(72, 55, -2):
            f_temp = _font(size)
            if draw.textbbox((0, 0), temp_str, font=f_temp)[2] <= top_text_w:
                break
        for size in range(15, 8, -1):
            f_feels = _font(size)
            if draw.textbbox((0, 0), feels_desc, font=f_feels)[2] <= top_text_w:
                break
    else:
        qr_size = 0
        top_text_w = text_w
        for size in range(72, 55, -2):
            f_temp = _font(size)
            if draw.textbbox((0, 0), temp_str, font=f_temp)[2] <= text_w:
                break
        for size in range(15, 8, -1):
            f_feels = _font(size)
            if draw.textbbox((0, 0), feels_desc, font=f_feels)[2] <= text_w:
                break

    # Temperature
    draw.text((text_x, y), temp_str, fill=BLACK, font=f_temp)
    temp_h = draw.textbbox((0, 0), temp_str, font=f_temp)[3]
    y += temp_h + 4

    # Paste QR filling temperature + feels-like height
    qr_bottom = 0
    if qr_url:
        try:
            # No margin: the panel around it, white or alert-colored, is the quiet zone.
            qr_img = _crisp_qr(qr_url, qr_size, plain=qr_plain, margin=False)
            side = qr_img.width
            qr_x = right_x - side - config.get('panel_qr_x_offset', 0)
            # Centered on the temperature + feels-like block it sits beside
            qr_y = header_h + 6 + max(0, qr_size - side) // 2 + config.get('panel_qr_y_offset', 0)
            canvas.paste(qr_img, (qr_x, qr_y))
            qr_bottom = qr_y + side
            if qr_box_out is not None:
                qr_box_out.append((qr_x, qr_y, qr_x + side, qr_y + side))
        except Exception as e:
            logger.error("QR code error: %s", e)

    # Feels like / description
    draw.text((text_x, y), feels_desc, fill=BLACK, font=f_feels)
    y += draw.textbbox((0, 0), feels_desc, font=f_feels)[3] + 4
    # Today's high and low sit under it, beside the QR code's empty corner.
    hl_str = f"Today  H{conditions['high_today']}\u00b0 / L{conditions['low_today']}\u00b0"
    hl_font = _font(15)
    draw.text((text_x, y), hl_str, fill=BLACK, font=hl_font)
    y += draw.textbbox((0, 0), hl_str, font=hl_font)[3] + 3
    y = max(y, qr_bottom + 4)  # the code needs a clear field below it too

    # Stale data notice — a solid black bar with white text so an old reading
    # can't be mistaken for a live one (black survives the panel's B/W snap).
    stale_as_of = conditions.get("stale_as_of")
    if stale_as_of:
        stale_str = f"STALE DATA - as of {stale_as_of}"
        stale_font = _font(13)
        sb = draw.textbbox((0, 0), stale_str, font=stale_font)
        bar_h = sb[3] - sb[1] + 6
        draw.rectangle([(text_x, y), (right_x, y + bar_h)], fill=BLACK)
        draw.text((text_x + 4, y + 3 - sb[1]), stale_str, fill=WHITE, font=stale_font)
        y += bar_h + 3

    # Separator
    y = _separator(y)

    # Two-column data rows — pressure row gets a drawn trend arrow
    label_font = _font(17)
    value_font = _font(20)
    # The bigger code pushes the panel down; tighter rows win the space back,
    # or the parking row below no longer fits.
    row_h = 22 if qr_bottom else 24
    def _trend_dir(arrow):
        return "up" if arrow == "↑" else ("down" if arrow == "↓" else ("steady" if arrow == "→" else ""))

    rows = [
        ("UV Index",   f"{conditions['uv_index']}",                                               ""),
        ("Wind",       f"{conditions['wind_dir']} {conditions['wind_speed']} / G{conditions['wind_gust']} mph", ""),
        ("Rain", (f"{conditions['rain_today']}\"", f"{conditions['rain_7day']}\""), ""),
    ]
    if conditions.get("precip_type"):
        rows.append(("Precip Type", conditions["precip_type"], ""))

    # Humidity / pressure / visibility share one row of three small-label cells.
    cells = [
        ("Humidity",   f"{conditions['humidity']}%",     _trend_dir(conditions.get("humidity_trend", ""))),
        ("Pressure",   f"{conditions['pressure']}",      _trend_dir(conditions.get("pressure_trend", ""))),
        ("Visibility", f"{conditions['visibility']} mi", ""),
    ]
    cell_w = text_w // len(cells)
    cell_label_font = _font(12)
    cell_label_h = draw.textbbox((0, 0), "Ag", font=cell_label_font)[3] + 1
    for i, (label, value, cell_trend) in enumerate(cells):
        cx = text_x + i * cell_w
        shape_w = (2 * max(5, row_h // 4) + 4) if cell_trend else 0
        for vsize in range(20, 11, -1):
            cell_font = _font(vsize)
            if draw.textbbox((0, 0), value, font=cell_font)[2] + shape_w <= cell_w - 4:
                break
        draw.text((cx, y), label, fill=BLACK, font=cell_label_font)
        draw.text((cx, y + cell_label_h), value, fill=BLACK, font=cell_font)
        if cell_trend:
            vw = draw.textbbox((0, 0), value, font=cell_font)[2]
            _trend_shape(cx + vw + 4, y + cell_label_h, cell_trend, row_h)
    y += cell_label_h + row_h
    y = _separator(y)

    for label, value, row_trend in rows:
        draw.text((text_x, y + 2), label, fill=BLACK, font=label_font)
        if isinstance(value, tuple):  # rain: today and the 7-day total share the row
            small_font = _font(13)
            x = right_x
            for tag, amount in reversed(list(zip(("today", "7-day"), value))):
                x -= draw.textlength(amount, font=value_font)
                draw.text((x, y), amount, fill=BLACK, font=value_font)
                x -= draw.textlength(tag, font=small_font) + 4
                draw.text((x, y + 6), tag, fill=BLACK, font=small_font)
                x -= 12
            y += row_h
            continue
        val_bbox = draw.textbbox((0, 0), value, font=value_font)
        val_w = val_bbox[2] - val_bbox[0]
        if row_trend:
            r = max(5, row_h // 4)
            shape_w = 2*r + 4
            shape_x = right_x - shape_w
            draw.text((shape_x - val_w - 4, y), value, fill=BLACK, font=value_font)
            _trend_shape(shape_x, y, row_trend, row_h)
        else:
            draw.text((right_x - val_w, y), value, fill=BLACK, font=value_font)
        y += row_h

    # Separator
    y = _separator(y)

    # With river data the river takes the Sunrise / Sunset rows' place: a title, then
    # the gauge itself, which is drawn after the B/W snap (see _draw_river_gauge).
    if river:
        trend = _river_trend(river)
        flood_txt = f"floods at {river['flood']:g} ft" if river.get("flood") else ""
        for size in range(16, 12, -1):
            title_font = _font(size)
            title = f"Harpeth {river['current']:.1f} ft {trend}"
            small = _font(12)
            if (draw.textlength(title, font=title_font) + draw.textlength(flood_txt, font=small) + 10
                    <= text_w):
                break
        draw.text((text_x, y - 1), title, fill=BLACK, font=title_font)
        draw.text((right_x - draw.textlength(flood_txt, font=small), y + 2), flood_txt,
                  fill=BLACK, font=small)
        y += 19
        if gauge_out is not None:
            gauge_out.append((text_x, y, right_x + 1, y + _RIVER_GAUGE_H))
        y += _RIVER_GAUGE_H
        y = _separator(y)
    # Sunrise over sunset on the left; then the moon disc, as large as it always was,
    # with the phase name over its % lit on the right.
    sun_font  = _font(17)
    two_row_h = 2 * row_h
    moon_r    = max(8, (two_row_h - 6) // 2)
    lines = (conditions["moon_name"], f"{conditions['moon_illum']}% lit")
    sun_w = 30 + max(draw.textlength(t, font=sun_font) for t in (conditions["sunrise"], conditions["sunset"]))
    for msize in range(16, 11, -1):  # the largest phase text that fits between the sun times and the panel edge
        moon_font = _font(msize)
        block_w = max(draw.textlength(line, font=moon_font) for line in lines)
        if sun_w + 5 + 2 * moon_r + 5 + block_w <= text_w:
            break
    line_h = draw.textbbox((0, 0), "Ag", font=moon_font)[3] + 3
    moon_cx = int(right_x - block_w - 5 - moon_r)
    moon_cy = y + two_row_h // 2 - 3
    for i, value in enumerate((conditions["sunrise"], conditions["sunset"])):
        ry = y + i * row_h
        _draw_sun_icon(draw, text_x + 13, ry + row_h - 3, up=(i == 0))
        draw.text((text_x + 30, ry), value, fill=BLACK, font=sun_font)
    top = moon_cy - len(lines) * line_h // 2 + 3  # the glyphs sit a little high in their box
    for i, line in enumerate(lines):
        # centered on each other, so the % lit sits under the middle of the phase name
        draw.text((right_x - block_w / 2 - draw.textlength(line, font=moon_font) / 2, top + i * line_h),
                  line, fill=BLACK, font=moon_font)
    y += two_row_h + 4

    age_val  = _moon_age()
    frac_val = _phase_fraction(age_val)
    _draw_panel_moon(draw, moon_cx, moon_cy, moon_r, frac_val)
    if moon_out is not None:
        moon_out.append((moon_cx, moon_cy, moon_r, frac_val))

    return y


def _uv_color(uv: float):
    """Return e-ink-safe RGB color for UV index level. None = no indicator (UV=0)."""
    if uv <= 0:
        return None
    elif uv <= 2:
        return (0, 200, 0)    # Green - Low
    elif uv <= 5:
        return (255, 220, 0)  # Yellow - Moderate
    elif uv <= 7:
        return (255, 128, 0)  # Orange - High
    else:
        return (220, 0, 0)    # Red - Very High/Extreme


# Shorter words for a forecast description that is too wide for its box, tried in order.
_DESC_SHORT = [("Mainly ", "Mostly "), ("Mostly ", "Mst "), ("Partly ", "Pt "), ("Light ", "Lt "),
               ("Heavy ", "Hvy "), ("Moderate ", "Mod "), ("Thunderstorm", "T-storm"),
               ("Freezing ", "Frzg "), ("Cloudy", "Cldy"), ("Drizzle", "Drzl")]
_HOURLY_BOX_MAX_H = 70  # px; the boxes' height before the garage and river rows were reshaped


def _draw_hourly_uv_boxes(canvas, conditions, config, panel_x, panel_w, start_y):
    """Draw 5-hour forecast boxes with UV color coding. Call AFTER the B/W panel snap."""
    draw = ImageDraw.Draw(canvas)
    height = canvas.size[1]
    margin = 8
    text_x = panel_x + margin
    right_x = panel_x + panel_w - margin
    text_w = right_x - text_x
    BLACK = (0, 0, 0)

    def _font(size):
        font_path = config.get("font_path", "")
        for path in [
            config.get("bold_font_path", ""),
            "/System/Library/Fonts/Supplemental/DIN Alternate Bold.ttf",
            "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
            "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
            "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
            font_path,
        ]:
            if path:
                try:
                    return ImageFont.truetype(path, size)
                except Exception:
                    continue
        return ImageFont.load_default()

    hourly = conditions.get("hourly_forecast", [])
    if not hourly:
        return

    # The boxes take what room is left, but never grow past their usual height: spare
    # room above them stays spare, and they sit on the bottom edge.
    box_h = min(height - (start_y + 5) - 2, _HOURLY_BOX_MAX_H)
    start_y = height - 2 - box_h - 5

    # Separator line
    draw.line([(text_x, start_y), (right_x, start_y)], fill=BLACK, width=1)
    y = start_y + 5

    box_count = min(5, len(hourly))
    if box_count <= 0 or y >= height - 20:
        return

    UV_STRIPE_H = 4
    box_w = text_w // box_count
    inner_w = box_w - 8
    inner_h = box_h - 6

    actual_times = [s["time"] for s in hourly[:box_count]]
    actual_descs = [s["desc"] for s in hourly[:box_count]]
    longest_time = max(actual_times, key=len) if actual_times else "12 AM"
    longest_desc = max(actual_descs, key=len) if actual_descs else ""

    best_base = 8
    for base_sz in range(24, 7, -1):
        temp_sz = max(base_sz, int(base_sz * 1.8))
        bf = _font(base_sz)
        tf = _font(temp_sz)
        lh_base = draw.textbbox((0, 0), "Ag", font=bf)[3]
        lh_temp = draw.textbbox((0, 0), "Ag", font=tf)[3]
        total_h = lh_temp + 2 * lh_base + 8 + UV_STRIPE_H
        max_w = max(
            draw.textbbox((0, 0), "100°", font=tf)[2],
            draw.textbbox((0, 0), longest_desc, font=bf)[2],
        )
        if total_h <= inner_h and max_w <= inner_w:
            best_base = base_sz
            break

    bf = _font(best_base)
    lh_base = draw.textbbox((0, 0), "Ag", font=bf)[3]
    # The time (left) and chance of rain (right) share a line: shrink them until the
    # widest pair clears each other instead of running together.
    head_sz = best_base
    while head_sz > 7:
        hf = _font(head_sz)
        if all(draw.textlength(sl["time"], font=hf) + (draw.textlength(f"{sl['precip']}%", font=hf)
                                                       if sl["precip"] else 0) + 6 <= box_w - 4
               for sl in hourly[:box_count]):
            break
        head_sz -= 1
    head_font = _font(head_sz)

    # The temperature is what gets read from a distance, so it is sized on its own:
    # the largest that fits these five values between the time and description rows.
    gap_top = 2 + lh_base                            # below the time, within a box
    gap_bottom = box_h - lh_base - UV_STRIPE_H - 3   # above the description
    temps = [f"{s['temp']}°" for s in hourly[:box_count]]
    for temp_sz in range(40, 7, -1):
        tf = _font(temp_sz)
        inks = [draw.textbbox((0, 0), t, font=tf) for t in temps]
        if (max(r - l for l, _, r, _ in inks) <= box_w - 9
                and max(b - t for _, t, _, b in inks) <= gap_bottom - gap_top - 4):
            break
    _, ink_top, _, ink_bottom = draw.textbbox((0, 0), "0°", font=tf)
    temp_y = (gap_top + gap_bottom - ink_top - ink_bottom) // 2

    for i, slot in enumerate(hourly[:box_count]):
        bx = text_x + i * box_w
        by = y
        uv_val = slot.get("uv", 0) or 0
        uv_col = _uv_color(uv_val)

        draw.rectangle([(bx, by), (bx + box_w - 2, by + box_h - 1)], outline=BLACK, width=1)

        def _center_text(text, font, top_y, bx=bx):
            w = draw.textbbox((0, 0), text, font=font)[2]
            draw.text((bx + (box_w - w) // 2, top_y), text, fill=BLACK, font=font)

        # Temp centered between the time and the description
        _center_text(f"{slot['temp']}°", tf, by + temp_y)

        # Time top-left
        draw.text((bx + 3, by + 2), slot["time"], fill=BLACK, font=head_font)

        # Precip % top-right
        if slot["precip"]:
            prec_str = f"{slot['precip']}%"
            prec_w = draw.textbbox((0, 0), prec_str, font=head_font)[2]
            draw.text((bx + box_w - 2 - prec_w - 2, by + 2), prec_str, fill=BLACK, font=head_font)

        # Description pinned to bottom (above UV stripe)
        desc = slot["desc"]
        for word, short in _DESC_SHORT:
            if draw.textbbox((0, 0), desc, font=bf)[2] <= inner_w:
                break
            desc = desc.replace(word, short)
        while desc and draw.textbbox((0, 0), desc, font=bf)[2] > inner_w:
            desc = desc[:-1]
        _center_text(desc, bf, by + box_h - lh_base - UV_STRIPE_H - 3)

        # UV color stripe at very bottom of box
        if uv_col:
            stripe_y = by + box_h - UV_STRIPE_H
            draw.rectangle(
                [(bx + 1, stripe_y), (bx + box_w - 2, by + box_h - 1)],
                fill=uv_col,
            )


_BADGE_H = 20
# Exact RGB values river_height.py/air_quality.py already use for their
# "attention" severity tiers — dark enough that badge text needs to be white,
# not black, to stay readable. (Their lighter tiers — yellow, green, blue — use
# black text, which is also this function's default.)
_BADGE_WHITE_TEXT_BGS = {(255, 128, 0), (220, 0, 0), (255, 0, 0), (150, 0, 150), (0, 0, 0)}


def _draw_status_badges(canvas, config, panel_x, panel_w, start_y) -> int:
    """
    Draw at most one merged colored status badge — river flood stage and/or air
    quality — below the panel content. Call AFTER the panel's B/W snap so the
    badge's severity color survives the final quantize pass. Cross-links the
    already-configured modules.river_height / modules.air_quality data sources;
    each badge is independently gated on its own module having usable data.

    Returns the y position after the badge (== start_y if nothing triggered).
    """
    height = canvas.size[1]
    # Hard budget guard: never let a badge squeeze the always-present hourly
    # forecast strip below a usable height. Badges are rare-event extras — if
    # there isn't enough headroom left, they simply don't render.
    if start_y > height - 110:
        return start_y

    draw = ImageDraw.Draw(canvas)
    margin = 8
    text_x = panel_x + margin
    right_x = panel_x + panel_w - margin
    max_w = right_x - text_x - 6
    font = get_font(13, bold=True, config=config)

    parts = []  # (text, color), river first then AQI

    river_cfg = config.get("river_height", {}) or {}
    site = str(river_cfg.get("site_number", "")).strip()
    if site:
        try:
            river_data = _get_river_data(river_cfg, river_cfg.get("cache_dir", "data/"))
            if river_data:
                thresholds = _resolve_thresholds(river_cfg)
                color, label = _stage_color_and_label(river_data["current_ft"], thresholds)
                if label != "Normal":
                    parts.append((f"River {river_data['current_ft']:.1f}ft {label}", color))
        except Exception as e:
            logger.warning("River badge error: %s", e)

    aqi_cfg = config.get("air_quality", {}) or {}
    api_key = aqi_cfg.get("api_key", "")
    if api_key:
        try:
            aqi_data = _get_aqi_data(aqi_cfg.get("zip_code", ""), api_key, aqi_cfg.get("cache_dir", "data/"))
            if aqi_data and aqi_data.get("aqi", 0) > 50:
                cat = aqi_data.get("category") or _aqi_category(aqi_data["aqi"])
                parts.append((f"AQI {aqi_data['aqi']} {cat}", _aqi_color(aqi_data["aqi"])))
        except Exception as e:
            logger.warning("AQI badge error: %s", e)

    if not parts:
        return start_y

    text = "  |  ".join(t for t, _ in parts)
    color = tuple(parts[0][1])  # single-color background even when merged; first badge wins
    while text and draw.textbbox((0, 0), text, font=font)[2] > max_w:
        text = text[:-1]

    y = start_y
    draw.rectangle([(text_x, y), (right_x, y + _BADGE_H)], fill=color)
    tcolor = (255, 255, 255) if color in _BADGE_WHITE_TEXT_BGS else (0, 0, 0)
    tb = draw.textbbox((0, 0), text, font=font)
    text_pos = (text_x + 4, y + (_BADGE_H - (tb[3] - tb[1])) // 2 - tb[1])
    draw.text(text_pos, text, fill=tcolor, font=font)
    _snap_region_2color(
        canvas,
        (text_pos[0] + tb[0], text_pos[1] + tb[1], text_pos[0] + tb[2] + 1, text_pos[1] + tb[3] + 1),
        color, tcolor,
    )
    return y + _BADGE_H + 3


_PARKING_CACHE = os.path.join("data", "parking_inset_cache.json")
_PARKING_CACHE_MAX_AGE = 1800  # seconds; a stale reading is better than a blank corner
_PARK_GREEN, _PARK_ORANGE, _PARK_RED = (0, 255, 0), (255, 128, 0), (255, 0, 0)


def _get_parking_garages(config) -> List[Dict[str, Any]]:
    """Garage occupancy via modules.parking_garage, mirrored to disk.

    Every cycle is a fresh process, so the last-good copy has to live on disk
    for a transient API failure to degrade to a slightly old bar, not a gap.
    """
    from modules.parking_garage import _fetch_data, _parse_garages, API_URL
    url = (config.get("parking_garage", {}) or {}).get("api_url", API_URL)
    data = _fetch_data(url)
    garages = _parse_garages(data) if data else []
    if garages:
        try:
            os.makedirs(os.path.dirname(_PARKING_CACHE), exist_ok=True)
            with open(_PARKING_CACHE, "w") as f:
                json.dump({"ts": time.time(), "garages": garages}, f)
        except OSError as e:
            logger.warning("Parking cache write failed: %s", e)
        return garages
    try:
        with open(_PARKING_CACHE) as f:
            cached = json.load(f)
        if time.time() - cached["ts"] <= _PARKING_CACHE_MAX_AGE:
            return cached["garages"]
    except (OSError, ValueError, KeyError):
        pass
    return []


def _draw_parking_bars(canvas, config, panel_x, panel_w, start_y, gauge_boxes=None, alert=False,
                       reserve_below=110, rounded=False) -> int:
    """Right-panel parking row: one fullness bar per downtown Franklin garage.

    Two side-by-side cells: a large count of open spots with the name and "open"
    beside it and the percent full at the right, over a thick bar showing how full
    the garage is, with ticks where its color turns orange (50%) and red (75%).
    Call AFTER the panel's B/W snap. Text is drawn first and its region snapped
    to pure black/white, THEN the colored bars go on as plain rectangles — no
    anti-aliased pixel ever reaches the quantizer. Returns the y after the row
    (== start_y if nothing was drawn).

    gauge_boxes: optional list; each bar's (x0, y0, x1, y1), outline included, is
    appended, so the alert recolor keeps the gauges black on white while the
    labels take its colors.

    alert: fill the bars black inside a thick white frame. Green, orange and red
    each match one of the alert fields, and the panel's red and green inks are so
    dark that black touching them is hard to see.
    """
    height = canvas.size[1]
    if start_y > height - reserve_below:  # never squeeze the hourly strip below usable height
        return start_y
    try:
        garages = _get_parking_garages(config)
    except Exception as e:
        logger.warning("Parking bars error: %s", e)
        return start_y
    garages = [g for g in garages if g.get("total", 0) > 0][:2]
    if not garages:
        return start_y

    WHITE, BLACK = (255, 255, 255), (0, 0, 0)
    margin = 8
    text_x = panel_x + margin
    text_w = panel_w - 2 * margin
    cell_w = text_w // len(garages)
    # Two lines of the small font fit within the height of the count's digits.
    font = get_font(11, bold=True, config=config)
    count_font = get_font(26, bold=True, config=config)
    probe = ImageDraw.Draw(canvas)
    # Digits are placed by their ink so the big font adds no blank space above.
    _, digit_top, _, digit_bottom = probe.textbbox((0, 0), "888", font=count_font)
    label_h = digit_bottom - digit_top + 3
    # Two small lines beside the count: the first's caps top on the digits' top,
    # the second's baseline on the digits' baseline.
    cap_top, cap_bottom = probe.textbbox((0, 0), "A", font=font)[1::2]
    top_y = start_y - cap_top
    low_y = start_y + (digit_bottom - digit_top) - cap_bottom
    bar_h = 16
    row_h = label_h + bar_h + 2

    draw = ImageDraw.Draw(canvas)
    bars = []
    for i, g in enumerate(garages):
        cx = text_x + i * cell_w
        right = cx + cell_w - 8
        pct = min(1.0, g["occupied"] / g["total"])
        name = g["name"].replace("Second", "2nd").replace("Fourth", "4th").replace("Avenue", "Ave")
        count = str(max(0, g["total"] - g["occupied"]))
        # The open count leads; the garage's name and "open" stack beside it, and
        # how full it is sits at the right end, over the bar it describes.
        draw.text((cx, start_y - digit_top), count, fill=BLACK, font=count_font)
        word_x = cx + draw.textbbox((0, 0), count, font=count_font)[2] + 6
        draw.text((word_x, top_y), name, fill=BLACK, font=font)
        draw.text((word_x, low_y), "open", fill=BLACK, font=font)
        draw.text((right, top_y), "full", fill=BLACK, font=font, anchor="ra")
        draw.text((right, low_y), f"{round(pct * 100)}%", fill=BLACK, font=font, anchor="ra")
        bars.append((cx, right, pct))
    _snap_region_2color(canvas, (text_x, start_y, text_x + text_w, start_y + label_h), WHITE, BLACK)

    by = start_y + label_h
    for x0, x1, pct in bars:
        draw.rounded_rectangle([(x0, by), (x1, by + bar_h)], radius=9 if rounded else 0,
                               fill=WHITE, outline=WHITE if alert else BLACK, width=2)
        if gauge_boxes is not None:
            gauge_boxes.append((x0, by, x1 + 1, by + bar_h + 1))
        inset = 4 if alert else 2
        inner_w = x1 - x0 + 1 - 2 * inset
        fill_w = int(inner_w * pct)
        if fill_w > 0:
            color = (BLACK if alert else _PARK_GREEN if pct < 0.5
                     else _PARK_ORANGE if pct < 0.75 else _PARK_RED)
            draw.rectangle([(x0 + inset, by + inset),
                            (x0 + inset - 1 + fill_w, by + bar_h - inset)], fill=color)
        # Ticks where the fill turns orange and red: white over the fill, black past it.
        for mark in (0.5, 0.75):
            tx = x0 + inset + int(inner_w * mark)
            draw.line([(tx, by + inset), (tx, by + bar_h - inset)],
                      fill=WHITE if tx < x0 + inset + fill_w else BLACK, width=1)
    return start_y + row_h + 3


def _snap_panel_bw(canvas, box, alert_bg=None, keep_boxes=(), alert_fg=(255, 255, 255)) -> None:
    """Resolve neutral (grey) pixels in box to pure black/white.

    The colored hourly boxes are drawn after the panel's B/W snap, so their
    anti-aliased text arrives here as greys that the quantizer would scatter
    onto colored inks. Neutral pixels are thresholded on luminance; saturated
    pixels (UV stripes, badge backgrounds) pass through untouched, so nothing
    leaves the exact palette.

    alert_bg (an RGB tuple) is the alert look: the white field becomes alert_bg
    and the black text becomes alert_fg. keep_boxes are restored untouched — the
    QR code (scanners want dark-on-light), the colored badge, whose own colors and
    black text would otherwise be lost on the new field, and the parking gauges,
    which stay black on white so their fill stands out from every field.
    """
    arr = np.array(canvas.crop(box).convert("RGB"))
    spread = arr.max(axis=-1).astype(np.int16) - arr.min(axis=-1)
    neutral = spread < 40
    light = arr.mean(axis=-1) > 128
    out = arr.copy()
    out[neutral & light] = alert_bg if alert_bg is not None else 255
    out[neutral & ~light] = alert_fg if alert_bg is not None else 0
    for kb in keep_boxes:
        x0, y0, x1, y1 = (kb[0] - box[0], kb[1] - box[1], kb[2] - box[0], kb[3] - box[1])
        out[max(y0, 0):y1, max(x0, 0):x1] = arr[max(y0, 0):y1, max(x0, 0):x1]
    canvas.paste(Image.fromarray(out, "RGB"), box[:2])


if platform.system() == "Linux":
    from display import display_color_image


STATE_FILE = os.path.join("radar", "radar_state.json")


def load_state(state_file):
    if os.path.exists(state_file):
        with open(state_file, "r") as f:
            return json.load(f)
    return None


def save_state(state_file, state):
    with open(state_file, "w") as f:
        json.dump(state, f)


def images_are_equal(img1, img2):
    if img1.mode != img2.mode or img1.size != img2.size:
        return False
    return np.array_equal(np.asarray(img1), np.asarray(img2))


def distance(c1, c2):
    return math.sqrt((c1[0] - c2[0])**2 + (c1[1] - c2[1])**2 + (c1[2] - c2[2])**2)


def quantize_to_seven_colors(input_path, output_path, more_colors, threshold=0):
    white = (255, 255, 255)

    if more_colors:
        palette_5 = [
            (255, 204, 204), (255, 102, 102), (255, 0, 0), (153, 0, 0), (102, 0, 0),
            (204, 255, 204), (102, 255, 102), (0, 255, 0), (0, 153, 0), (0, 102, 0),
            (204, 204, 255), (102, 102, 255), (0, 0, 255), (0, 0, 153), (0, 0, 102),
            (255, 255, 204), (255, 255, 102), (255, 255, 0), (204, 204, 0), (153, 153, 0),
            (255, 224, 192), (255, 178, 102), (255, 128, 0), (204, 102, 0), (153, 76, 0),
            (0, 0, 0),
        ]
    else:
        palette_5 = [
            (255, 0, 0),
            (0, 255, 0),
            (0, 0, 255),
            (255, 255, 0),
            (255, 128, 0),
            (0, 0, 0),
        ]

    original = Image.open(input_path).convert("RGB")
    arr = np.asarray(original, dtype=np.int32)
    pal = np.asarray(palette_5, dtype=np.int32)

    # Nearest palette color per pixel. Accumulating the running minimum one
    # palette entry at a time keeps peak memory at a couple of H×W arrays
    # instead of the H×W×P array a fully broadcast distance matrix would need.
    # Strict `<` preserves the first-wins tie-breaking of the original min().
    best_d2 = np.full(arr.shape[:2], np.iinfo(np.int32).max, dtype=np.int32)
    best_idx = np.zeros(arr.shape[:2], dtype=np.intp)
    for i, color in enumerate(pal):
        d2 = ((arr - color) ** 2).sum(axis=-1)
        closer = d2 < best_d2
        best_d2 = np.where(closer, d2, best_d2)
        best_idx = np.where(closer, i, best_idx)
    out = pal[best_idx]

    # Near-white pixels snap to white regardless of the palette (white is not a
    # palette entry, so without this they would land on an arbitrary ink).
    d_white2 = ((arr - np.asarray(white, dtype=np.int32)) ** 2).sum(axis=-1)
    out = np.where((d_white2 <= threshold * threshold)[..., None], np.int32(255), out)

    Image.fromarray(out.astype(np.uint8), "RGB").save(output_path, format="bmp")
    logger.info("Quantized image saved to %s", output_path)


_RV_TILE_SIZE  = 512

# On-disk radar tile cache. RainViewer frame paths embed the frame timestamp, so
# a cached tile is immutable for its key and never needs a TTL — the previous
# frame fetched for storm motion was the current frame one cycle ago, so it is
# already on disk. Bounded by count and pruned oldest-first.
_TILE_CACHE_DIR = os.path.join("data", "rv_tiles")
_TILE_CACHE_MAX = 240
_TILE_WORKERS   = 4


def _merc_xy(lat: float, lon: float, scale: float) -> Tuple[float, float]:
    """Web-Mercator world pixel coordinates, where `scale` = 2**zoom * tile_size."""
    x = (lon + 180.0) / 360.0 * scale
    lat_rad = math.radians(lat)
    y = (1.0 - math.log(math.tan(lat_rad) + 1.0 / math.cos(lat_rad)) / math.pi) / 2.0 * scale
    return x, y


def _merc_latlon(x: float, y: float, scale: float) -> Tuple[float, float]:
    """Inverse of `_merc_xy`: world pixel coordinates back to (lat, lon)."""
    lon = x / scale * 360.0 - 180.0
    n = math.pi - 2.0 * math.pi * y / scale
    lat = math.degrees(math.atan(math.sinh(n)))
    return lat, lon


def _view_bounds(
    lat: float, lon: float, zoom: int, width: int, height: int,
    tile_size: int = _RV_TILE_SIZE,
) -> Tuple[float, float, float, float]:
    """(lat_min, lon_min, lat_max, lon_max) covered by a width×height view."""
    scale = (2 ** zoom) * tile_size
    cx, cy = _merc_xy(lat, lon, scale)
    lat_max, lon_min = _merc_latlon(cx - width / 2.0, cy - height / 2.0, scale)
    lat_min, lon_max = _merc_latlon(cx + width / 2.0, cy + height / 2.0, scale)
    return lat_min, lon_min, lat_max, lon_max


def _rv_tile_geometry(
    lat: float, lon: float, zoom: int, width: int, height: int, tile_size: int
) -> Tuple[int, int, int, int, int, int]:
    """Return (tx_min, ty_min, tx_max, ty_max, crop_x, crop_y) for a lat/lon-centered view."""
    n = 2 ** zoom
    cx_px = (lon + 180.0) / 360.0 * n * tile_size
    lat_rad = math.radians(lat)
    cy_px = (1.0 - math.log(math.tan(lat_rad) + 1.0 / math.cos(lat_rad)) / math.pi) / 2.0 * n * tile_size
    left_px = cx_px - width / 2.0
    top_px  = cy_px - height / 2.0
    tx_min = int(left_px // tile_size)
    ty_min = int(top_px  // tile_size)
    tx_max = int((left_px + width  - 1) // tile_size)
    ty_max = int((top_px  + height - 1) // tile_size)
    crop_x = int(left_px - tx_min * tile_size)
    crop_y = int(top_px  - ty_min * tile_size)
    return tx_min, ty_min, tx_max, ty_max, crop_x, crop_y


def _tile_cache_path(
    path: str, tile_size: int, zoom: int, tx: int, ty: int, color_scheme: int
) -> str:
    key = f"{path}|{tile_size}|{zoom}|{tx}|{ty}|{color_scheme}"
    return os.path.join(_TILE_CACHE_DIR, hashlib.sha1(key.encode()).hexdigest()[:20] + ".png")


def _prune_tile_cache(max_files: int = _TILE_CACHE_MAX) -> None:
    """Keep the tile cache bounded, dropping the least recently written first."""
    try:
        entries = [os.path.join(_TILE_CACHE_DIR, f) for f in os.listdir(_TILE_CACHE_DIR)]
    except OSError:
        return
    if len(entries) <= max_files:
        return
    try:
        entries.sort(key=os.path.getmtime)
        for stale in entries[:len(entries) - max_files]:
            os.remove(stale)
    except OSError:
        pass


_RV_TILE_RETRIES = 2        # extra attempts per tile on the current frame
_RV_TILE_RETRY_DELAY = 2.0  # seconds, multiplied by attempt number


class _RVTileError(Exception):
    """A RainViewer frame had tiles that could not be fetched (strict mode)."""


def _fetch_rv_frame(
    path: str, tx_min: int, ty_min: int, tx_max: int, ty_max: int,
    zoom: int, tile_size: int, color_scheme: int, headers: dict,
    crop_x: int, crop_y: int, width: int, height: int,
    use_cache: bool = True, strict: bool = False,
) -> Image.Image:
    """Fetch RainViewer radar tiles for one frame, stitch, and crop to display size (RGBA).

    A failed tile is left transparent, which is indistinguishable from "no rain".
    With strict=True, any failed tile raises _RVTileError instead so the caller
    can fall back to another frame rather than render a blank radar.

    Tiles are fetched in parallel and cached on disk — a frame needs up to 4 tiles
    and a render needs several frames, which is a long serial stall on a Pi.
    """
    cw = (tx_max - tx_min + 1) * tile_size
    ch = (ty_max - ty_min + 1) * tile_size
    canvas = Image.new("RGBA", (cw, ch), (0, 0, 0, 0))
    coords = [(tx, ty) for tx in range(tx_min, tx_max + 1) for ty in range(ty_min, ty_max + 1)]

    def _one(coord):
        tx, ty = coord
        cache_file = _tile_cache_path(path, tile_size, zoom, tx, ty, color_scheme)
        if use_cache and os.path.exists(cache_file):
            try:
                with Image.open(cache_file) as cached:
                    return coord, cached.convert("RGBA")
            except Exception:
                pass  # corrupt cache entry — refetch below
        url = (f"https://tilecache.rainviewer.com{path}"
               f"/{tile_size}/{zoom}/{tx}/{ty}/{color_scheme}/1_1.png")
        try:
            # Strict (current-frame) fetches retry: a just-published frame's tiles
            # often appear seconds later, and a transient error shouldn't blank the radar.
            for attempt in range(_RV_TILE_RETRIES + 1 if strict else 1):
                if attempt:
                    time.sleep(_RV_TILE_RETRY_DELAY * attempt)
                resp = requests.get(url, headers=headers, timeout=10)
                if resp.status_code == 200:
                    break
                logger.warning("RainViewer tile %d/%d HTTP %d (attempt %d)",
                               tx, ty, resp.status_code, attempt + 1)
            else:
                return coord, None
            tile = Image.open(io.BytesIO(resp.content)).convert("RGBA")
            if use_cache:
                try:
                    os.makedirs(_TILE_CACHE_DIR, exist_ok=True)
                    with open(cache_file, "wb") as fh:
                        fh.write(resp.content)
                except OSError:
                    pass
            return coord, tile
        except Exception as e:
            logger.warning("RainViewer tile %d/%d failed: %s", tx, ty, e)
            return coord, None

    if coords:
        with ThreadPoolExecutor(max_workers=min(_TILE_WORKERS, len(coords))) as pool:
            results = list(pool.map(_one, coords))
        if strict and any(tile is None for _, tile in results):
            raise _RVTileError(path)
        for (tx, ty), tile in results:
            if tile is not None:
                canvas.paste(tile, ((tx - tx_min) * tile_size, (ty - ty_min) * tile_size), tile)
        _prune_tile_cache()

    return canvas.crop((crop_x, crop_y, crop_x + width, crop_y + height))


_ROAD_CANON_W, _ROAD_CANON_H = 800, 480  # viewport every road fetch covers at minimum
_OVERPASS_ENDPOINTS = (  # tried in order; the main instance is often overloaded
    "https://overpass.kumi.systems/api/interpreter",
    "https://overpass-api.de/api/interpreter",
)
_ROAD_TTL_S = 30 * 86400  # roads barely change, and a cold fetch can take minutes
_OVERPASS_QUERY_TIMEOUT_S = 25   # server-side budget in the query
_OVERPASS_HTTP_TIMEOUT_S = 30    # client-side read timeout
_ROAD_RETRY_S = 900     # back off this long after a failed Overpass fetch
_ROAD_MIN_QUERY_ZOOM = 6  # widest viewport queried in one Overpass call; wider ones are tiled
_ROAD_CACHE_KEYS = 4    # distinct viewports kept in data/osm_roads_cache.json


def _stale_road_ways(
    cache: dict, entry: Optional[dict], lat: float, lon: float, zoom: Optional[int] = None,
) -> Optional[list]:
    """Best road geometry on hand when Overpass is down: an expired entry for this
    exact viewport, else a cached viewport for the same centre (roads don't move).
    With `zoom` given, only entries at that zoom or wider qualify: a tighter zoom's
    ways project correctly but cover just the middle of the view, which drew a box
    of roads floating in an empty map. Without this the roads vanished for good once
    a 24h entry expired during an Overpass outage."""
    if entry and entry.get("ways"):
        logger.warning("OSM roads: Overpass unavailable, using expired cache")
        return entry["ways"]
    prefix = f"{lat:.4f},{lon:.4f},"
    near = [
        e for k, e in cache["entries"].items()
        if k.startswith(prefix) and e.get("ways")
        and (zoom is None or int(k[len(prefix):].split(",")[0]) <= zoom)
    ]
    if near:
        logger.warning("OSM roads: Overpass unavailable, using cache from another zoom")
        return max(near, key=lambda e: e.get("ts", 0))["ways"]
    return None


def _overpass_road_ways(bbox: Tuple[float, float, float, float], road_classes: str) -> list:
    """Road ways inside one (lat_min, lon_min, lat_max, lon_max) box, trying each mirror."""
    lat_min, lon_min, lat_max, lon_max = bbox
    query = (
        f"[out:json][timeout:{_OVERPASS_QUERY_TIMEOUT_S}];"
        f"way[highway~\"^({road_classes})$\"]"
        f"({lat_min:.4f},{lon_min:.4f},{lat_max:.4f},{lon_max:.4f});"
        f"out geom;"
    )
    data = None
    last_err: Optional[Exception] = None
    for endpoint in _OVERPASS_ENDPOINTS:
        try:
            resp = requests.get(endpoint, params={"data": query},
                                headers={"User-Agent": "eink-display/1.0"},
                                timeout=_OVERPASS_HTTP_TIMEOUT_S)
            resp.raise_for_status()
            data = resp.json()
            break
        except Exception as e:  # try the next mirror
            last_err = e
            logger.info("Overpass %s failed: %s", endpoint, e)
    if data is None:
        raise last_err or RuntimeError("no Overpass endpoint configured")
    # Store only what drawing needs; full OSM way dicts are ~3x larger.
    return [
        {"m": int(e.get("tags", {}).get("highway") == "motorway"),
         "p": [[round(n["lat"], 4), round(n["lon"], 4)] for n in e["geometry"]]}
        for e in data.get("elements", [])
        if e.get("type") == "way" and e.get("geometry")
    ]


def _roads_ready(lat: float, lon: float, zoom: int) -> bool:
    """True when road geometry covering a `zoom` view is cached (fresh for that exact
    viewport, or any same-centre entry at that zoom or wider). Lets adaptive zoom
    stay put instead of zooming out onto a map with no roads."""
    import json, time
    road_classes = "motorway|trunk" if zoom >= 7 else "motorway"
    try:
        with open(os.path.join("data", "osm_roads_cache.json")) as _f:
            entries = json.load(_f).get("entries", {})
    except Exception:
        return False
    key = f"{lat:.4f},{lon:.4f},{zoom},{road_classes},v2"
    e = entries.get(key)
    if e and e.get("ways") and time.time() - e.get("ts", 0) < _ROAD_TTL_S:
        return True
    return _stale_road_ways({"entries": entries}, None, lat, lon, zoom) is not None


def _fetch_osm_roads(
    lat: float, lon: float, zoom: int, tile_size: int, width: int, height: int,
) -> Image.Image:
    """Render interstate highways from OSM Overpass onto a transparent layer.

    Uses actual road geometry (not raster tiles), so lines are crisp and correctly
    sized at any zoom level.  Results are cached for 24 hours to avoid re-fetching.
    Falls back to a fully transparent layer on network failure.

    Drawn NWS-style, to sit on top of the radar: interstates only, as 1px black
    lines, thin enough to orient by without covering the precipitation.
    `_widen_roads_where_clear` makes them 2px where the map is blank.
    """
    import json, time

    scale = 2 ** zoom * tile_size

    def _lpx(la: float, lo: float) -> Tuple[float, float]:
        return _merc_xy(la, lo, scale)

    cx, cy = _lpx(lat, lon)
    x0, y0 = cx - width / 2, cy - height / 2

    # Fetch one canonical viewport (at least the full-screen size) so the panel and
    # full-screen layouts share a cache entry instead of evicting each other.
    cw, ch = max(width, _ROAD_CANON_W), max(height, _ROAD_CANON_H)
    lat_min, lon_min, lat_max, lon_max = _view_bounds(lat, lon, zoom, cw, ch, tile_size)

    # At wide zooms a trunk-road query is tens of thousands of ways; interstates
    # alone keep the Overpass response and the on-disk cache small.
    road_classes = "motorway|trunk" if zoom >= 7 else "motorway"
    cache_path = os.path.join("data", "osm_roads_cache.json")
    cache_key = f"{lat:.4f},{lon:.4f},{zoom},{road_classes},v2"
    now = time.time()

    cache: dict = {"entries": {}, "failed": {}, "pieces": {}}
    try:
        with open(cache_path) as _f:
            loaded = json.load(_f)
        if isinstance(loaded.get("entries"), dict):
            cache = {"entries": loaded["entries"], "failed": loaded.get("failed", {}),
                     "pieces": loaded.get("pieces", {})}
    except Exception:
        pass

    def _save_cache() -> None:
        try:
            os.makedirs("data", exist_ok=True)
            with open(cache_path, "w") as _f:
                json.dump(cache, _f)
        except OSError:
            pass

    entry = cache["entries"].get(cache_key)
    ways: Optional[list] = None
    if entry and now - entry.get("ts", 0) < _ROAD_TTL_S:
        ways = entry["ways"]
        logger.info("OSM roads: %d ways from cache", len(ways))
    elif now - cache["failed"].get(cache_key, 0) < _ROAD_RETRY_S:
        # Overpass is flaky; a failed fetch blocks for its full timeout, so don't
        # pay that again on every 5-minute cycle.
        ways = _stale_road_ways(cache, entry, lat, lon, zoom)
        if ways is None:
            return Image.new("RGBA", (width, height), (0, 0, 0, 0))

    if ways is None:
        try:
            # A viewport wider than the zoom-6 one is a continent-sized query that
            # times out, and even zoom-6-sized pieces timed out on a loaded Overpass,
            # so tile wide views 3x3 (6x6 a zoom lower) and stitch the result.
            n = 1 if zoom >= _ROAD_MIN_QUERY_ZOOM else 3 * 2 ** (_ROAD_MIN_QUERY_ZOOM - zoom - 1)
            # Each piece is saved the moment it arrives, so a retry after an Overpass
            # failure resumes instead of re-downloading the pieces already in hand.
            ways = []
            for i in range(n):
                for j in range(n):
                    pkey = f"{cache_key}|{i},{j}"
                    piece = cache["pieces"].get(pkey)
                    if piece and now - piece.get("ts", 0) < _ROAD_TTL_S:
                        ways += piece["ways"]
                        continue
                    piece_ways = _overpass_road_ways((
                        lat_min + (lat_max - lat_min) * i / n,
                        lon_min + (lon_max - lon_min) * j / n,
                        lat_min + (lat_max - lat_min) * (i + 1) / n,
                        lon_min + (lon_max - lon_min) * (j + 1) / n,
                    ), road_classes)
                    ways += piece_ways
                    if n > 1:
                        cache["pieces"][pkey] = {"ts": now, "ways": piece_ways}
                        _save_cache()
            logger.info("OSM roads: fetched %d ways from Overpass", len(ways))
            cache["entries"][cache_key] = {"ts": now, "ways": ways}
            cache["failed"].pop(cache_key, None)
            cache["pieces"] = {k: v for k, v in cache["pieces"].items()
                               if not k.startswith(cache_key + "|")}
            # Keep only the newest few viewports (zoom/adaptive changes add keys).
            newest = sorted(cache["entries"], key=lambda k: cache["entries"][k]["ts"])[-_ROAD_CACHE_KEYS:]
            cache["entries"] = {k: cache["entries"][k] for k in newest}
        except Exception as e:
            logger.warning("OSM road fetch failed: %s", e)
            cache["failed"][cache_key] = now
            ways = _stale_road_ways(cache, entry, lat, lon, zoom)
        _save_cache()
        if ways is None:
            return Image.new("RGBA", (width, height), (0, 0, 0, 0))

    img  = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    for way in ways:
        if not way["m"]:  # trunk roads are cached too, but they crowd the radar
            continue
        pts = []
        for la, lo in way["p"]:
            wx, wy = _lpx(la, lo)
            pts.append((wx - x0, wy - y0))
        if len(pts) >= 2:
            draw.line(pts, fill=(0, 0, 0, 255), width=1)
    return img


def _widen_roads_where_clear(roads: Image.Image, under: Image.Image) -> Image.Image:
    """Thicken the 1px road layer to 2px wherever there's no echo.

    Over echo the roads stay thin so the rain shows. "No echo" is judged on the
    colors the radar will have after the e-ink remap.
    """
    inked = np.array(_remap_radar_seven_color(under.convert("RGB")))
    clear = (inked == (255, 255, 255)).all(axis=-1)
    out = np.array(roads)
    road = out[:, :, 3] > 0
    grown = road.copy()
    grown[1:, :] |= road[:-1, :]  # one pixel down
    grown[:, 1:] |= road[:, :-1]  # and one right
    extra = clear & grown & ~road
    out[extra] = (0, 0, 0, 255)
    return Image.fromarray(out, "RGBA")


def _contrast_lines(lines: Image.Image, under: Image.Image) -> Image.Image:
    """Turn map linework white where it will sit on blue or black echo.

    The panel's blue ink is close to navy, and black lines vanish into it. The
    test uses the colors the radar will have after the e-ink remap.
    """
    inked = np.array(_remap_radar_seven_color(under.convert("RGB")))
    dark = (inked == _EINK_BLUE).all(axis=-1) | (inked == _EINK_BLACK).all(axis=-1)
    out = np.array(lines)
    out[dark & (out[:, :, 3] > 0), :3] = 255
    return Image.fromarray(out, "RGBA")


def _draw_state_borders(img: Image.Image, lat: float, lon: float, zoom: int) -> None:
    """Dashed state borders on a local radar view, so none of them reads as a road."""
    from modules.election_common import _load_shapes

    scale = 2 ** zoom * _RV_TILE_SIZE
    cx, cy = _merc_xy(lat, lon, scale)
    left, top = cx - img.width / 2.0, cy - img.height / 2.0
    draw = ImageDraw.Draw(img)
    # Neighbours share their border points. Drawing a shared stretch twice would
    # let one pass's dashes fill the other's gaps, so each edge is drawn once.
    seen: set = set()
    for postal, rings in _load_shapes().items():
        if postal in ("AK", "HI"):  # drawn as insets, not at their real positions
            continue
        for ring in rings:
            run: List[Tuple[float, float]] = []
            for a, b in zip(ring, ring[1:] + ring[:1]):
                edge = frozenset((tuple(a), tuple(b)))
                if edge in seen:
                    _draw_dashed_polyline(draw, run, fill=(0, 0, 0, 255), width=1)
                    run = []
                    continue
                seen.add(edge)
                ends = []
                for point in (a, b):
                    wx, wy = _merc_xy(*_albers_to_latlon(*point), scale)
                    ends.append((wx - left, wy - top))
                run = run + ends[1:] if run else ends
            _draw_dashed_polyline(draw, run, fill=(0, 0, 0, 255), width=1)


def _draw_city_labels(
    img: Image.Image, lat: float, lon: float, zoom: int, cities: list,
) -> None:
    """Dot and name for each `[name, lat, lon]` city that fits in the view.

    The list is in priority order: a label that would overlap an earlier one is
    skipped, which thins them out by itself when the radar zooms out.
    """
    scale = 2 ** zoom * _RV_TILE_SIZE
    cx, cy = _merc_xy(lat, lon, scale)
    draw = ImageDraw.Draw(img)
    draw.fontmode = "1"  # no anti-aliasing: grey fringes would quantize to color
    font = get_font(12, bold=True)
    placed: List[Tuple[float, float, float, float]] = []
    for name, city_lat, city_lon in cities:
        wx, wy = _merc_xy(city_lat, city_lon, scale)
        x, y = wx - cx + img.width / 2.0, wy - cy + img.height / 2.0
        half = draw.textlength(name, font=font) / 2 + 2
        box = (x - half, y - 3, x + half, y + 19)
        if box[0] < 0 or box[1] < 0 or box[2] > img.width or box[3] > img.height:
            continue
        if any(box[0] < r and l < box[2] and box[1] < b and t < box[3]
               for l, t, r, b in placed):
            continue
        placed.append(box)
        draw.ellipse([x - 2, y - 2, x + 2, y + 2], fill=(0, 0, 0, 255),
                     outline=(255, 255, 255, 255))
        tx, ty = x - half + 2, y + 3
        # White edge made from offset copies: PIL anti-aliases `stroke_width`
        # even with fontmode "1".
        for dx in range(-2, 3):
            for dy in range(-2, 3):
                draw.text((tx + dx, ty + dy), name, font=font, fill=(255, 255, 255, 255))
        draw.text((tx, ty), name, font=font, fill=(0, 0, 0, 255))


def _draw_dashed_polyline(
    draw: ImageDraw.ImageDraw, pts: List[Tuple[float, float]],
    fill, width: int, dash: float = 6.0, gap: float = 4.0,
) -> None:
    """Draw a polyline with on/off dashing — plain PIL has no dashed-line primitive.

    Walks each segment in ~2px steps rather than computing exact dash-boundary
    intersections; at e-ink scale the difference is not visible and this stays
    simple. Dash phase carries across segments (`dist_accum`) so a multi-point
    boundary way dashes continuously instead of restarting at each vertex.
    """
    period = dash + gap
    dist_accum = 0.0
    for (x0, y0), (x1, y1) in zip(pts, pts[1:]):
        seg_len = math.hypot(x1 - x0, y1 - y0)
        if seg_len < 1e-6:
            continue
        steps = max(1, int(seg_len // 2))
        for i in range(steps):
            t0, t1 = i / steps, (i + 1) / steps
            if (dist_accum + t0 * seg_len) % period < dash:
                draw.line(
                    [(x0 + (x1 - x0) * t0, y0 + (y1 - y0) * t0),
                     (x0 + (x1 - x0) * t1, y0 + (y1 - y0) * t1)],
                    fill=fill, width=width,
                )
        dist_accum += seg_len


def _fetch_admin_boundaries(
    lat: float, lon: float, zoom: int, tile_size: int, width: int, height: int,
) -> Image.Image:
    """Render county and state boundary lines from OSM Overpass, dashed.

    Same approach as `_fetch_osm_roads` (real geometry over raster tiles, 24h
    disk cache keyed on viewport), but dashed rather than solid so a boundary
    reads as an administrative line, not another road, at a glance. State lines
    (admin_level=4) draw wider/longer-dashed than county lines (admin_level=6)
    so the two remain visually distinct from each other too.
    """
    import json, time

    scale = 2 ** zoom * tile_size

    def _lpx(la: float, lo: float) -> Tuple[float, float]:
        return _merc_xy(la, lo, scale)

    cx, cy = _lpx(lat, lon)
    x0, y0 = cx - width / 2, cy - height / 2

    lat_min, lon_min, lat_max, lon_max = _view_bounds(lat, lon, zoom, width, height, tile_size)

    cache_path = os.path.join("data", "osm_boundaries_cache.json")
    cache_key  = f"{lat:.4f},{lon:.4f},{zoom},{width}x{height},{'m' if zoom < 7 else 'mt'}"
    ways: Optional[list] = None

    try:
        if os.path.exists(cache_path):
            with open(cache_path) as _f:
                _c = json.load(_f)
            if _c.get("key") == cache_key and time.time() - _c.get("ts", 0) < 86400:
                ways = _c["ways"]
                logger.info("Admin boundaries: %d ways from cache", len(ways))
    except Exception:
        pass

    if ways is None:
        query = (
            f"[out:json][timeout:30];"
            f"way[\"boundary\"=\"administrative\"][\"admin_level\"~\"^(4|6)$\"]"
            f"({lat_min:.4f},{lon_min:.4f},{lat_max:.4f},{lon_max:.4f});"
            f"out geom;"
        )
        try:
            resp = requests.get(
                "https://overpass-api.de/api/interpreter",
                params={"data": query},
                headers={"User-Agent": "eink-display/1.0"},
                timeout=45,
            )
            resp.raise_for_status()
            data = resp.json()
            ways = [e for e in data.get("elements", []) if e.get("type") == "way"]
            logger.info("Admin boundaries: fetched %d ways from Overpass", len(ways))
            os.makedirs("data", exist_ok=True)
            with open(cache_path, "w") as _f:
                json.dump({"key": cache_key, "ts": time.time(), "ways": ways}, _f)
        except Exception as e:
            logger.warning("Admin boundary fetch failed: %s", e)
            return Image.new("RGBA", (width, height), (0, 0, 0, 0))

    img  = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    polylines = []  # (pts, width, dash, gap)
    for way in ways:
        if "geometry" not in way:
            continue
        pts = []
        for node in way["geometry"]:
            wx, wy = _lpx(node["lat"], node["lon"])
            pts.append((wx - x0, wy - y0))
        if len(pts) < 2:
            continue
        is_state = way.get("tags", {}).get("admin_level") == "4"
        polylines.append((pts, 2 if is_state else 1, 10 if is_state else 5, 5 if is_state else 4))

    # White casing dashes first (all boundaries), then black core dashes, so a
    # casing never erases an already-drawn core at a shared border segment.
    for pts, lw, dash, gap in polylines:
        _draw_dashed_polyline(draw, pts, (255, 255, 255, 255), lw + 2, dash, gap)
    for pts, lw, dash, gap in polylines:
        _draw_dashed_polyline(draw, pts, (0, 0, 0, 255), lw, dash, gap)
    return img


# Peak must exceed the correlation surface's mean by this many standard
# deviations to count as a real match. A phase-correlation surface has a mean of
# essentially zero (it is the DC term spread over rH*rW pixels), so the old
# `peak < mean * 3` test was a no-op — uncorrelated noise patches passed it 100%
# of the time and fed junk vectors into the median.
#
# Calibrated by measurement: on pairs of independent 5%-density noise frames,
# 4 sigma still let 11-21 spurious vectors through per pair, while 6 sigma let
# none. A genuine 10px translation yields all 20 of its vectors and the exact
# right answer anywhere from 5 through 12 sigma, with or without 5% background
# noise, so 6 sits comfortably inside that plateau rather than on its edge.
_PEAK_SIGMA = 6.0

# Grouping tracked patches into storm cells. The patch grid steps by
# CELL_SZ//2 = 20 px, so the radius links each patch to its immediate and
# next-nearest grid neighbours. Proximity alone is not enough: two cells whose
# precipitation shields touch would chain into one blob, which is precisely the
# splitting-supercell case per-cell arrows exist to resolve. Patches must also
# agree on velocity to within _CLUSTER_VEL_TOL px/frame (~18 km/h at zoom 7 on a
# 10-minute frame interval).
_CLUSTER_RADIUS  = 45.0
_CLUSTER_VEL_TOL = 6.0


def _patch_motion_vectors(
    prev_rgba: Image.Image, curr_rgba: Image.Image
) -> List[Tuple[float, float, float, float]]:
    """
    Track individual precipitation patches between two radar frames.

    Divides the image into overlapping 40×40 px patches and, for each patch with
    meaningful precipitation in the current frame, searches the previous frame
    for the best-matching position via phase cross-correlation.

    Returns a list of (cx, cy, dx, dy): the patch centre in current-frame pixels
    and its displacement, where positive dx = eastward and negative dy =
    northward (i.e. forward travel direction, not origin). Returns [] if the
    frames hold too little precipitation to track.
    """
    prev_a = np.array(prev_rgba.getchannel("A"), dtype=np.float32)
    curr_a = np.array(curr_rgba.getchannel("A"), dtype=np.float32)
    if prev_a.sum() < 500 or curr_a.sum() < 500:
        return []

    H, W = curr_a.shape
    CELL_SZ  = 40
    SEARCH_R = 25
    MIN_SUM  = 1500  # alpha sum threshold for a patch to be tracked

    vectors: List[Tuple[float, float, float, float]] = []

    for gy in range(0, H - CELL_SZ + 1, CELL_SZ // 2):
        for gx in range(0, W - CELL_SZ + 1, CELL_SZ // 2):
            curr_patch = curr_a[gy:gy + CELL_SZ, gx:gx + CELL_SZ]
            if curr_patch.sum() < MIN_SUM:
                continue

            py1 = max(0, gy - SEARCH_R)
            py2 = min(H, gy + CELL_SZ + SEARCH_R)
            px1 = max(0, gx - SEARCH_R)
            px2 = min(W, gx + CELL_SZ + SEARCH_R)
            prev_region = prev_a[py1:py2, px1:px2]
            rH, rW = prev_region.shape

            if rH < CELL_SZ or rW < CELL_SZ:
                continue

            # Phase cross-correlation: F_prev * conj(F_curr_padded).
            # Peak at (peak_y, peak_x) means the curr patch best matches
            # the prev region starting at that offset.
            curr_pad = np.zeros((rH, rW), dtype=np.float32)
            curr_pad[:CELL_SZ, :CELL_SZ] = curr_patch
            F_prev = np.fft.rfft2(prev_region)
            F_curr = np.fft.rfft2(curr_pad)
            cross = F_prev * np.conj(F_curr)
            nrm = np.abs(cross); nrm[nrm == 0] = 1
            corr = np.real(np.fft.irfft2(cross / nrm, s=(rH, rW)))

            peak_y, peak_x = np.unravel_index(np.argmax(corr), corr.shape)
            corr_std = corr.std()
            if corr_std <= 0:
                continue
            if corr[peak_y, peak_x] < corr.mean() + _PEAK_SIGMA * corr_std:
                continue  # weak peak → skip

            # Unwrap circular shift: treat peaks near the right/bottom edge as
            # large negative shifts (the correlation wrapped around).
            if peak_y > rH // 2:
                peak_y -= rH
            if peak_x > rW // 2:
                peak_x -= rW

            dy_vec = gy - (py1 + peak_y)
            dx_vec = gx - (px1 + peak_x)

            # Discard vectors that hit the search boundary (likely under-estimated).
            if abs(dy_vec) > SEARCH_R - 2 or abs(dx_vec) > SEARCH_R - 2:
                continue

            vectors.append((gx + CELL_SZ / 2.0, gy + CELL_SZ / 2.0,
                            float(dx_vec), float(dy_vec)))

    return vectors


def _compute_storm_motion(
    prev_rgba: Image.Image, curr_rgba: Image.Image
) -> Optional[Tuple[float, float]]:
    """
    Estimate bulk storm motion (dx, dy) in pixels via patch cross-correlation.

    The median displacement across all tracked patches, where positive dx =
    eastward and negative dy = northward (forward travel direction, not origin).

    Patch tracking correctly handles MCS systems where the bulk-precipitation
    centroid drifts opposite to individual cell motion (new cells fire on the
    trailing side while existing cells translate in the actual travel direction).
    """
    try:
        vectors = _patch_motion_vectors(prev_rgba, curr_rgba)
        if len(vectors) < 3:
            return None

        vx = float(np.median([v[2] for v in vectors]))
        vy = float(np.median([v[3] for v in vectors]))

        if math.sqrt(vx ** 2 + vy ** 2) < 1.0:
            return None

        return (vx, vy)
    except Exception as e:
        logger.warning("Storm motion computation failed: %s", e)
        return None


def _cluster_motion_vectors(
    vectors: List[Tuple[float, float, float, float]],
    max_clusters: int = 5,
    min_members: int = 3,
) -> List[Tuple[float, float, float, float]]:
    """
    Group per-patch motion vectors into spatially coherent cells.

    Patches are clustered by proximity (single-link, `_CLUSTER_RADIUS` px) so a
    bow echo or a splitting supercell yields one arrow per limb instead of a
    single averaged direction that is wrong for both. Each cluster is reduced to
    (cx, cy, dx, dy) using the member centroid and median displacement — median
    so one mistracked patch cannot swing the arrow.

    Returns the largest `max_clusters` clusters, biggest first. Clusters with
    fewer than `min_members` patches are dropped as unreliable.
    """
    if not vectors:
        return []

    pts = np.array([(v[0], v[1]) for v in vectors], dtype=np.float32)
    vel = np.array([(v[2], v[3]) for v in vectors], dtype=np.float32)
    n = len(vectors)
    taken = np.zeros(n, dtype=bool)
    clusters: List[List[int]] = []
    r2 = _CLUSTER_RADIUS ** 2
    v2 = _CLUSTER_VEL_TOL ** 2

    for seed in range(n):
        if taken[seed]:
            continue
        taken[seed] = True
        members = [seed]
        frontier = [seed]
        while frontier:
            i = frontier.pop()
            close = ((pts - pts[i]) ** 2).sum(axis=1) <= r2
            alike = ((vel - vel[i]) ** 2).sum(axis=1) <= v2
            near = np.flatnonzero(close & alike & ~taken)
            taken[near] = True
            members.extend(near.tolist())
            frontier.extend(near.tolist())
        clusters.append(members)

    out = []
    for members in sorted(clusters, key=len, reverse=True):
        if len(members) < min_members:
            continue
        cx = float(np.mean([vectors[i][0] for i in members]))
        cy = float(np.mean([vectors[i][1] for i in members]))
        dx = float(np.median([vectors[i][2] for i in members]))
        dy = float(np.median([vectors[i][3] for i in members]))
        if math.hypot(dx, dy) < 1.0:
            continue  # stationary cluster — no meaningful direction to draw
        out.append((cx, cy, dx, dy))
        if len(out) >= max_clusters:
            break
    return out


def _draw_emoji_arrow(
    draw: ImageDraw.ImageDraw,
    cx: float, cy: float,
    ux: float, uy: float,
    color,
    size: int = 18,
) -> None:
    """Draw a ➡️-style arrow centered at (cx, cy) pointing in unit direction (ux, uy).
    Has a narrow rectangular shaft (45% of length) and a wider filled triangle head (55%)."""
    px, py = -uy, ux  # perpendicular unit vector

    half      = size / 2.0
    shaft_len = size * 0.45
    shaft_hw  = size * 0.12
    head_hw   = size * 0.40

    # Tail (base)
    bx, by = cx - ux * half, cy - uy * half
    # Shaft/head junction
    jx, jy = bx + ux * shaft_len, by + uy * shaft_len
    # Tip
    tx, ty = bx + ux * size, by + uy * size

    shaft = [
        (bx + px * shaft_hw, by + py * shaft_hw),
        (bx - px * shaft_hw, by - py * shaft_hw),
        (jx - px * shaft_hw, jy - py * shaft_hw),
        (jx + px * shaft_hw, jy + py * shaft_hw),
    ]
    head = [
        (jx + px * head_hw, jy + py * head_hw),
        (jx - px * head_hw, jy - py * head_hw),
        (tx, ty),
    ]
    draw.polygon(shaft, fill=color)
    draw.polygon(head, fill=color)


def _bearing_from_vector(ux: float, uy: float) -> float:
    """Compass bearing (degrees, 0=N) that screen vector (ux, uy) travels toward.

    Screen y grows downward, so north is -y. This is the direction of travel,
    not the meteorological "from" convention used for wind.
    """
    return math.degrees(math.atan2(ux, -uy)) % 360.0


def _storm_speed_kmh(mag_px: float, km_per_px: float, interval_min: float) -> float:
    """Convert a per-frame pixel displacement to ground speed in km/h."""
    if interval_min <= 0 or km_per_px <= 0:
        return 0.0
    return mag_px * km_per_px / (interval_min / 60.0)


# Relative change (endpoint vs. 3-frame average) required to call a trend, not
# noise, from a single frame's coverage flickering at a cell's ragged edge.
_TREND_CHANGE_THRESHOLD = 0.15


def _classify_trend(masses: List[float]) -> Optional[str]:
    """Classify a 3-frame reflectivity-mass trend as Intensifying/Steady/Weakening.

    `masses` is total alpha-channel coverage (pixel count × opacity) for the
    oldest, middle, and newest of 3 consecutive frames — cheap to compute since
    those frames are already fetched for storm motion. Compares the oldest and
    newest endpoints against the 3-frame average rather than requiring strict
    monotonicity, so one noisy middle frame doesn't flip the call.
    """
    if len(masses) != 3:
        return None
    oldest, _mid, newest = masses
    ref = max(sum(masses) / 3.0, 1.0)
    delta = newest - oldest
    if delta > ref * _TREND_CHANGE_THRESHOLD:
        return "Intensifying"
    if delta < -ref * _TREND_CHANGE_THRESHOLD:
        return "Weakening"
    return "Steady"


def _precip_arrival_minutes(
    precip_mask: Image.Image,
    ux: float, uy: float,
    speed_kmh: float,
    km_per_px: float,
    home_xy: Tuple[float, float],
    corridor_px: float = 40.0,
) -> Optional[float]:
    """
    Minutes until the nearest upwind precipitation reaches home, by extrapolation.

    Transforms every precipitation pixel into (along, cross) coordinates relative
    to home, where `along` runs along the direction of travel. Pixels with
    `along < 0` are upwind (they have yet to pass home); those within
    `corridor_px` of the motion axis are on track to hit it. The closest such
    pixel sets the arrival time.

    Returns 0.0 if it is already precipitating at home, or None if nothing is
    heading that way. This is a straight-line extrapolation of current motion —
    `_nowcast_arrival_minutes` is preferred when the nowcast frames are available,
    since those account for growth and decay.
    """
    if speed_kmh <= 0 or km_per_px <= 0:
        return None

    alpha = np.array(precip_mask.getchannel("A"))
    ys, xs = np.where(alpha > 30)
    if len(xs) == 0:
        return None

    hx, hy = home_xy
    H, W = alpha.shape
    # Already raining here? Check a small neighbourhood around home.
    y0, y1 = max(0, int(hy) - 3), min(H, int(hy) + 4)
    x0, x1 = max(0, int(hx) - 3), min(W, int(hx) + 4)
    if y1 > y0 and x1 > x0 and (alpha[y0:y1, x0:x1] > 30).any():
        return 0.0

    rx = xs.astype(np.float32) - hx
    ry = ys.astype(np.float32) - hy
    along = rx * ux + ry * uy
    cross = rx * (-uy) + ry * ux

    upwind = (along < 0) & (np.abs(cross) <= corridor_px)
    if not upwind.any():
        return None

    dist_px = float(-along[upwind].max())  # nearest upwind pixel
    if dist_px <= 0:
        return None
    return dist_px * km_per_px / speed_kmh * 60.0


# Storms are carried mostly by the wind a few km up; 700 hPa (about 3 km) is a
# common guide. Radar tracking that disagrees by more than this is distrusted.
_WIND_AGREE_DEG = 60
_WIND_MIN_KMH = 15  # lighter winds don't steer storms in any clear direction


def _fetch_steering_winds(points: List[Tuple[float, float]],
                          headers: dict) -> List[Optional[Tuple[float, float, float]]]:
    """700 hPa wind at each (lat, lon), as (unit_x, unit_y, km/h) in screen
    coordinates, pointing where the air is going. None where unknown. Never raises.
    """
    unknown = [None] * len(points)
    if not points:
        return unknown
    try:
        resp = requests.get(
            "https://api.open-meteo.com/v1/forecast",
            params={"latitude": ",".join(f"{lat:.2f}" for lat, _ in points),
                    "longitude": ",".join(f"{lon:.2f}" for _, lon in points),
                    "current": "wind_speed_700hPa,wind_direction_700hPa"},
            headers=headers, timeout=10)
        resp.raise_for_status()
        data = resp.json()
        data = data if isinstance(data, list) else [data]  # one point isn't wrapped
        if len(data) != len(points):
            return unknown
    except Exception as e:
        logger.warning("Steering wind fetch failed: %s", e)
        return unknown
    winds = []
    for item in data:
        try:
            current = item["current"]
            toward = math.radians(current["wind_direction_700hPa"] + 180)  # reported as "from"
            winds.append((math.sin(toward), -math.cos(toward),
                          float(current["wind_speed_700hPa"])))
        except (KeyError, TypeError, ValueError):
            winds.append(None)
    return winds


def _steer(radar: Optional[Tuple[float, float]],
           wind: Optional[Tuple[float, float, float]]) -> Tuple[Optional[Tuple[float, float]], bool]:
    """Combine a radar-tracked unit direction with the steering wind.

    Returns (direction, overruled). Where the two roughly agree they are averaged;
    where radar disagrees, or tracked nothing, the wind is used and `overruled`
    is True. Without a usable wind the radar direction stands.
    """
    if wind is None or wind[2] < _WIND_MIN_KMH:
        return radar, False
    wx, wy = wind[0], wind[1]
    if radar and radar[0] * wx + radar[1] * wy >= math.cos(math.radians(_WIND_AGREE_DEG)):
        x, y = radar[0] + wx, radar[1] + wy
        mag = math.hypot(x, y)
        return (x / mag, y / mag), False
    return (wx, wy), True


def _winds_for_pixels(points: List[Tuple[float, float]], size: Tuple[int, int],
                      lat: float, lon: float, zoom: int,
                      headers: dict) -> List[Optional[Tuple[float, float, float]]]:
    """Steering winds at pixel positions on a radar map centered on (lat, lon)."""
    scale = (2 ** zoom) * _RV_TILE_SIZE
    cx, cy = _merc_xy(lat, lon, scale)
    return _fetch_steering_winds(
        [_merc_latlon(cx + x - size[0] / 2.0, cy + y - size[1] / 2.0, scale) for x, y in points],
        headers)


def _arrows_needed(config: dict, echo: Image.Image, lat: float, zoom: int) -> bool:
    """Whether storm arrows are worth the clutter: an alert, or rain near home."""
    if not config.get("radar_arrows_only_when_needed", True) or config.get("_alert_active"):
        return True
    return _echo_area_km2(echo, lat, zoom, config.get("dynamic_radius_km", 100)) >= \
        config.get("dynamic_min_area_km2", 100)


def _draw_storm_motion_overlay(
    img: Image.Image,
    motion: Tuple[float, float],
    precip_mask: Image.Image,
    config: dict,
    km_per_px: float,
    frame_interval_min: float,
    vectors: Optional[List[Tuple[float, float, float, float]]] = None,
    wind_lookup=None,
    show_arrows: bool = True,
) -> Optional[List[str]]:
    """Overlay storm motion arrows on img (in-place) and return label lines.

    When per-patch `vectors` are supplied, they are clustered into storm cells and
    each cell gets an arrow pointing in *its own* direction — a splitting
    supercell or a bow echo renders as diverging arrows rather than one averaged
    heading that is wrong for every limb. Without them (or when clustering finds
    nothing reliable), it falls back to placing arrows for the bulk direction at
    the leading edge of each cross-track slice of precipitation.

    Returns the caption lines for the bottom-left stack (speed/direction, and an
    extrapolated arrival estimate), or None if motion is too weak to report.

    `wind_lookup` maps a list of (x, y) arrow positions to steering winds, which
    correct each arrow (see `_steer`) and the caption along with it.
    """
    dx, dy = motion
    mag = math.sqrt(dx ** 2 + dy ** 2)
    if mag < 1:
        return None

    # (dx, dy) is already the forward travel direction (prev→curr displacement).
    ux, uy = dx / mag, dy / mag
    draw = ImageDraw.Draw(img)
    W, H  = img.size

    CELL_ARROW_COLOR = (0, 0, 0)
    MAX_ARROWS       = 5
    ARROW_SIZE = 20
    MARGIN = ARROW_SIZE // 2  # gap between cell edge and arrow tail

    # (centre_x, centre_y, unit_x, unit_y) per arrow
    arrows: List[Tuple[float, float, float, float]] = []

    # Clusters come back largest-first, so clusters[0] is the dominant cell.
    clusters = _cluster_motion_vectors(vectors or [], max_clusters=MAX_ARROWS)
    for cx, cy, cdx, cdy in clusters:
        cmag = math.hypot(cdx, cdy)
        if cmag < 1:
            continue
        cux, cuy = cdx / cmag, cdy / cmag
        ax = float(np.clip(cx + cux * MARGIN, ARROW_SIZE, W - ARROW_SIZE))
        ay = float(np.clip(cy + cuy * MARGIN, ARROW_SIZE, H - ARROW_SIZE))
        arrows.append((ax, ay, cux, cuy))

    if not arrows:
        # --- fallback: bulk direction at the leading edge of each slice --------
        # "Leading edge" = the precipitation pixel with the highest projection onto
        # the motion direction, so the arrow sits just ahead of the cell rather than
        # covering it.
        alpha = np.array(precip_mask.getchannel("A"))
        ys, xs = np.where(alpha > 30)
        if len(ys) >= 20:
            pts = np.stack([xs, ys], axis=1).astype(np.float32)
            # Split into spatial buckets along the axis perpendicular to motion
            # (cross-track), so we sample distinct cells rather than all bunching up.
            px2, py2 = -uy, ux  # perpendicular to motion
            cross_proj = pts[:, 0] * px2 + pts[:, 1] * py2
            order  = np.argsort(cross_proj)
            pts    = pts[order]
            chunks = np.array_split(pts, min(MAX_ARROWS, len(pts)))
            SAFE = ARROW_SIZE + MARGIN  # clearance from image edge for a leading-edge arrow
            for chunk in chunks:
                if len(chunk) == 0:
                    continue
                # Prefer the leading-edge pixel that still has room ahead for an arrow.
                # Filter to pixels that keep the arrow fully within the image after MARGIN offset.
                inner = chunk[
                    (chunk[:, 0] >= SAFE) & (chunk[:, 0] <= W - SAFE) &
                    (chunk[:, 1] >= SAFE) & (chunk[:, 1] <= H - SAFE)
                ]
                if len(inner) > 0:
                    fwd_proj = inner[:, 0] * ux + inner[:, 1] * uy
                    lx, ly   = inner[int(np.argmax(fwd_proj))]
                    ax = lx + ux * MARGIN
                    ay = ly + uy * MARGIN
                else:
                    # No leading pixel far enough from the edge: fall back to centroid.
                    ax = float(chunk[:, 0].mean())
                    ay = float(chunk[:, 1].mean())
                ax = float(np.clip(ax, ARROW_SIZE, W - ARROW_SIZE))
                ay = float(np.clip(ay, ARROW_SIZE, H - ARROW_SIZE))
                arrows.append((ax, ay, ux, uy))

    winds = wind_lookup([(a[0], a[1]) for a in arrows]) if wind_lookup and arrows else []
    overruled = []
    for i, wind in enumerate(winds):
        ax, ay, aux, auy = arrows[i]
        (aux, auy), wind_won = _steer((aux, auy), wind)
        arrows[i] = (ax, ay, aux, auy)
        overruled.append(wind_won)

    for ax, ay, aux, auy in arrows if show_arrows else []:  # the caption stays either way
        # White halo behind the arrow for visibility over any background
        _draw_emoji_arrow(draw, ax, ay, aux, auy, (255, 255, 255), size=ARROW_SIZE + 6)
        _draw_emoji_arrow(draw, ax, ay, aux, auy, CELL_ARROW_COLOR, size=ARROW_SIZE)

    # --- caption lines -------------------------------------------------------
    # Describe the dominant cell rather than the median across all of them: when
    # cells diverge, the median heading is one no individual storm is taking.
    if clusters:
        _, _, cdx, cdy = clusters[0]
        cap_mag = math.hypot(cdx, cdy)
        cap_ux, cap_uy = cdx / cap_mag, cdy / cap_mag
    else:
        cap_mag, cap_ux, cap_uy = mag, ux, uy

    speed_kmh = _storm_speed_kmh(cap_mag, km_per_px, frame_interval_min)
    if winds:  # the first arrow is the dominant cell's
        cap_ux, cap_uy = arrows[0][2], arrows[0][3]
        if overruled[0]:  # a wrong radar track has a wrong speed too
            speed_kmh = winds[0][2]
    if speed_kmh <= 0:
        return None

    use_metric = (config or {}).get("radar_speed_units", "mph").lower() in ("kmh", "km/h", "kph")
    speed_val = speed_kmh if use_metric else speed_kmh * 0.621371
    speed_unit = "km/h" if use_metric else "mph"
    heading = _deg_to_compass(_bearing_from_vector(cap_ux, cap_uy))

    label = "Storms" if len(clusters) > 1 else "Storm"
    lines = [f"{label} {heading} {speed_val:.0f} {speed_unit}"]

    eta = _precip_arrival_minutes(
        precip_mask, cap_ux, cap_uy, speed_kmh, km_per_px, (W / 2.0, H / 2.0)
    )
    if eta is not None and eta <= 180:
        lines.append("Rain here now" if eta < 2 else f"Rain here in ~{eta:.0f} min")

    return lines



# RainViewer publishes model-projected "nowcast" frames alongside the observed
# past frames, typically 3 at 10-minute steps. Capped so a render never fans out
# into an unbounded number of tile fetches.
_NOWCAST_MAX_FRAMES = 3

# RainViewer's composite mosaic normally advances every ~10 min; past this age the
# feed itself (not just our fetch cadence) is considered stale and gets flagged.
_STALE_RADAR_MIN = 20
_STALE_COLOR = (255, 0, 0)


def _nowcast_arrival_minutes(
    frames: List[Dict[str, Any]],
    lat: float, lon: float, zoom: int, tile_size: int,
    color_scheme: int, headers: dict, now_ts: float,
) -> Optional[float]:
    """
    Minutes until precipitation reaches the map centre, per RainViewer's nowcast.

    Walks the nowcast frames in time order and returns the offset of the first one
    showing precipitation over home. Only a 32×32 px probe window around the centre
    is fetched (usually a single tile), so this costs one small request per frame
    rather than a full frame each.

    Preferred over `_precip_arrival_minutes`: the nowcast model accounts for growth
    and decay, whereas extrapolation assumes the current echo persists unchanged.
    """
    if not frames:
        return None

    probe = 32
    tx_min, ty_min, tx_max, ty_max, crop_x, crop_y = _rv_tile_geometry(
        lat, lon, zoom, probe, probe, tile_size
    )
    c = probe // 2
    for frame in frames:
        path = frame.get("path")
        ftime = frame.get("time")
        if not path or ftime is None:
            continue
        try:
            window = _fetch_rv_frame(path, tx_min, ty_min, tx_max, ty_max, zoom,
                                     tile_size, color_scheme, headers,
                                     crop_x, crop_y, probe, probe, strict=True)
            alpha = np.array(window.getchannel("A"))
        except Exception as e:
            logger.warning("Nowcast probe failed: %s", e)
            return None
        if (alpha[c - 3:c + 4, c - 3:c + 4] > 30).any():
            return max(0.0, (ftime - now_ts) / 60.0)
    return None


def _draw_nowcast_outline(img: Image.Image, nowcast_rgba: Image.Image) -> bool:
    """
    Trace the projected precipitation edge as a dashed black line (in-place).

    Drawn as the boundary of the nowcast frame's precipitation mask, stippled so it
    reads as "projected" rather than observed. Roads carry a white casing and
    observed precipitation is filled, so a bare dashed line is unambiguous on the
    quantized 7-color output.

    Returns True if anything was drawn.
    """
    mask = np.array(nowcast_rgba.getchannel("A")) > 30
    if not mask.any():
        return False

    # 4-neighbour erosion, then boundary = mask minus its interior.
    # Edge-pad so rain touching the frame edge isn't treated as a boundary there.
    pm = np.pad(mask, 1, mode="edge")
    up, down = pm[:-2, 1:-1], pm[2:, 1:-1]
    left, right = pm[1:-1, :-2], pm[1:-1, 2:]
    boundary = mask & ~(up & down & left & right)

    # Thicken by one pixel so the dashes survive on a 7-color e-ink panel.
    thick = boundary.copy()
    thick[1:, :] |= boundary[:-1, :]
    thick[:, 1:] |= boundary[:, :-1]

    yy, xx = np.mgrid[0:thick.shape[0], 0:thick.shape[1]]
    dashed = thick & (((xx + yy) % 6) < 3)
    if not dashed.any():
        return False

    arr = np.array(img.convert("RGB"))
    arr[dashed] = _EINK_BLACK
    img.paste(Image.fromarray(arr, "RGB"), (0, 0))
    return True


def _draw_corner_labels(
    img: Image.Image, lines: List, config: dict, margin: int = 6
) -> None:
    """
    Draw a stacked white caption box in the bottom-left of the radar canvas.

    One owner for that corner keeps the radar timestamp, storm motion and nowcast
    captions from overlapping, and lets a single luminance snap cover all of them.
    The snap is required: anti-aliased glyph edges must not reach
    `_remap_radar_seven_color`, whose black cutoff is tuned for reflectivity and
    erodes small text into unreadable speckle.

    Each entry in `lines` is either a plain string (drawn black) or an
    `(text, rgb_color)` tuple for a line that needs a non-black color (e.g. a red
    staleness warning). Non-black lines bypass the box-wide luminance snap — which
    assumes only black/white are present — and are re-snapped individually against
    white with `_snap_region_2color` per the exact-palette-in/out rule.
    """
    if not lines:
        return

    entries = [line if isinstance(line, tuple) else (line, (0, 0, 0)) for line in lines]

    draw = ImageDraw.Draw(img)
    font = get_font(11, config=config)

    widths, heights = [], []
    for text, _color in entries:
        bb = draw.textbbox((0, 0), text, font=font)
        widths.append(bb[2] - bb[0])
        heights.append(bb[3] - bb[1])

    line_h = max(heights) + 4
    box_w  = max(widths) + 8
    box_h  = line_h * len(entries) + 4

    x0 = margin
    y0 = img.height - box_h - margin
    draw.rectangle([(x0, y0), (x0 + box_w, y0 + box_h)],
                   fill=(255, 255, 255), outline=(0, 0, 0))

    y = y0 + 3
    color_rows = []  # (bbox, color) for lines needing a post-snap re-snap
    for text, color in entries:
        draw.text((x0 + 4, y), text, fill=color, font=font)
        if color != (0, 0, 0):
            bb = draw.textbbox((x0 + 4, y), text, font=font)
            color_rows.append((bb, color))
        y += line_h

    box = (max(0, x0 - 1), max(0, y0 - 1),
           min(img.width, x0 + box_w + 2), min(img.height, y0 + box_h + 2))
    snapped = img.crop(box).convert("L").point(
        lambda px: 255 if px > 128 else 0
    ).convert("RGB")
    img.paste(snapped, box[:2])

    for bb, color in color_rows:
        _snap_region_2color(
            img, (bb[0] - 1, bb[1] - 1, bb[2] + 1, bb[3] + 1),
            (255, 255, 255), color,
        )


_RANGE_RING_KM = (25, 50, 100)


def _draw_range_rings(img: Image.Image, km_per_px: float, config: dict) -> None:
    """Draw a home crosshair and 25/50/100 km range rings centered on the canvas.

    At zoom 7 the canvas spans roughly ±130 km with no other way to judge how
    far a cell is from home — this is a pure orientation aid, drawn before any
    weather-derived overlay so storm arrows and captions stay legible on top.

    White-cased black lines, the same trick as the OSM road overlay: without
    the casing a thin black ring is indistinguishable from the black ">60 dBZ"
    reflectivity tier once quantized to the 7-color palette.
    """
    if not config.get("rainviewer_range_rings", True) or km_per_px <= 0:
        return

    W, H = img.size
    cx, cy = W / 2.0, H / 2.0
    draw = ImageDraw.Draw(img)

    # Drop rings that would fall entirely off-canvas at this zoom.
    rings = [(km, km / km_per_px) for km in _RANGE_RING_KM]
    rings = [(km, r) for km, r in rings if r < min(W, H) / 2.0]
    if not rings:
        return

    arm = 8
    # Casing first (all rings + crosshair), then cores, so a casing never
    # erases an already-drawn core where two elements cross.
    for _, r in rings:
        draw.ellipse([cx - r, cy - r, cx + r, cy + r], outline=(255, 255, 255), width=3)
    draw.line([(cx - arm, cy), (cx + arm, cy)], fill=(255, 255, 255), width=3)
    draw.line([(cx, cy - arm), (cx, cy + arm)], fill=(255, 255, 255), width=3)

    for _, r in rings:
        draw.ellipse([cx - r, cy - r, cx + r, cy + r], outline=(0, 0, 0), width=1)
    draw.line([(cx - arm, cy), (cx + arm, cy)], fill=(0, 0, 0), width=1)
    draw.line([(cx, cy - arm), (cx, cy + arm)], fill=(0, 0, 0), width=1)

    # Distance labels along the NE diagonal, clamped on-canvas — keeps them
    # clear of the bottom-left caption stack regardless of ring size.
    diag = math.cos(math.pi / 4)
    font = get_font(10, config=config)
    for km, r in rings:
        label = f"{km}km"
        bb = draw.textbbox((0, 0), label, font=font)
        tw, th = bb[2] - bb[0], bb[3] - bb[1]
        lx = max(2, min(cx + r * diag - tw / 2.0, W - tw - 2))
        ly = max(2, min(cy - r * diag - th / 2.0, H - th - 2))
        box = (int(lx) - 1, int(ly) - 1, int(lx + tw + 1), int(ly + th + 1))
        draw.rectangle(box, fill=(255, 255, 255))
        draw.text((lx, ly), label, fill=(0, 0, 0), font=font)
        # Anti-aliased glyph edges must be resolved before quantize_to_seven_
        # colors() scatters them across unrelated palette inks.
        _snap_region_2color(img, box, (255, 255, 255), (0, 0, 0))


# Bounds a single adaptive-zoom step so a rain-free night can't creep the view
# out indefinitely. The upper bound is not a stylistic choice: RainViewer's
# free tier hard-caps zoom at 7 (config.yml documents "8+ returns 'zoom not
# supported'"), so at the default rainviewer_zoom: 7 the zoom-in half of this
# is inert — it only has headroom to act if the configured default is < 7.
_ADAPTIVE_ZOOM_MIN = 5
_ADAPTIVE_ZOOM_MAX = 7
_ADAPTIVE_ZOOM_NEAR_KM = 25.0


def _pick_adaptive_zoom(
    curr_radar_rgba: Image.Image, base_zoom: int, km_per_px: float, config: dict,
) -> Optional[int]:
    """One-step RainViewer zoom adjustment based on this frame's precip content.

    A blank frame gives no context at all, so pull back a level for a wider
    view. A cell already within `_ADAPTIVE_ZOOM_NEAR_KM` of home benefits from
    more detail than the configured default zoom gives it, so push in a level.
    Returns None (the common case: no change) when neither condition holds, or
    when the relevant bound is already at its limit.
    """
    if not config.get("rainviewer_adaptive_zoom", True):
        return None

    alpha = np.array(curr_radar_rgba.split()[-1])
    if not alpha.any():
        return base_zoom - 1 if base_zoom > _ADAPTIVE_ZOOM_MIN else None

    if base_zoom >= _ADAPTIVE_ZOOM_MAX:
        return None
    h, w = alpha.shape
    ys, xs = np.nonzero(alpha)
    nearest_km = np.hypot(xs - w / 2.0, ys - h / 2.0).min() * km_per_px
    if nearest_km < _ADAPTIVE_ZOOM_NEAR_KM:
        return base_zoom + 1
    return None


_NEAREST_CELL_PX = 4  # block size used to ignore single-pixel radar clutter


def _nearest_rain_label(frame: Image.Image, km_per_px: float, config: dict) -> str:
    """"Nearest rain 42 mi W": distance and direction from home (the frame centre)."""
    wet = np.array(frame.split()[-1]) > 0
    n = _NEAREST_CELL_PX
    h, w = (wet.shape[0] // n) * n, (wet.shape[1] // n) * n
    blocks = wet[:h, :w].reshape(h // n, n, w // n, n).sum(axis=(1, 3)) >= n * n // 2
    ys, xs = np.nonzero(blocks)
    if not len(xs):
        return "No rain on radar"
    dx = (xs + 0.5) * n - wet.shape[1] / 2.0
    dy = (ys + 0.5) * n - wet.shape[0] / 2.0
    i = int(np.argmin(np.hypot(dx, dy)))
    dist_km = math.hypot(dx[i], dy[i]) * km_per_px
    if dist_km < 5:
        return "Rain overhead"
    metric = config.get("radar_speed_units", "mph").lower() in ("kmh", "km/h", "kph")
    dist = f"{dist_km:.0f} km" if metric else f"{dist_km * 0.621371:.0f} mi"
    return f"Nearest rain {dist} {_deg_to_compass(_bearing_from_vector(dx[i], dy[i]))}"


def _weather_info_items(config: dict, headers: dict) -> List[str]:
    """Current conditions for the bottom strip of layouts with no side panel."""
    loc = config.get("forecast_location", {})
    lat, lon = loc.get("latitude"), loc.get("longitude")
    c = fetch_current_conditions(lat, lon, headers) if lat is not None and lon is not None else None
    if not c:
        return []
    return [
        f"Now {c['temp']}° {c['weather_desc']}",
        f"H {c['high_today']}° L {c['low_today']}°",
        f"Wind {c['wind_dir']} {c['wind_speed']} mph",
        f"Rain today {c['rain_today']:.2f}\"",
        f"Sunset {c['sunset']}",
    ]


_RV_FRAME_FALLBACKS = 3  # newest N past frames tried before giving up


def _fetch_rainviewer_image(
    lat: float, lon: float, zoom: int, width: int, height: int,
    color_scheme: int, headers: dict, config: dict = None,
    caption_out: Optional[List] = None,
) -> Tuple[Optional[Image.Image], Optional[int]]:
    """
    Fetch a composite radar image from RainViewer XYZ tiles centered on lat/lon.

    Layers interstates, state borders and city names over the radar for orientation, overlays
    per-cell storm motion arrows computed from consecutive radar frames, traces the
    projected +30 min precipitation edge from the nowcast frames, and captions the
    bottom-left corner with the frame time, storm speed/heading and arrival estimate.

    If `caption_out` is given, the caption lines are appended to it (for the caller
    to show in the bottom key) and nothing is written over the radar.

    Returns (RGB PIL Image sized exactly width×height, frame Unix timestamp), or (None, None).
    """
    data = None
    for attempt in range(3):
        try:
            api_resp = requests.get(
                "https://api.rainviewer.com/public/weather-maps.json",
                headers=headers, timeout=10,
            )
            api_resp.raise_for_status()
            data = api_resp.json()
            break
        except Exception as e:
            logger.warning("RainViewer API request failed (attempt %d): %s", attempt + 1, e)
            if attempt < 2:
                time.sleep(2)
    if data is None:
        logger.error("RainViewer API unavailable")
        return None, None

    radar_frames = data.get("radar", {}).get("past", [])
    if not radar_frames:
        logger.error("No radar frames in RainViewer API response")
        return None, None

    cfg = config or {}

    tx_min, ty_min, tx_max, ty_max, crop_x, crop_y = _rv_tile_geometry(
        lat, lon, zoom, width, height, _RV_TILE_SIZE
    )

    # Current radar frame — fetched first so it can also serve as the adaptive-
    # zoom probe below; the common "no adjustment" case pays nothing beyond this,
    # since the fetch was needed either way.
    # The newest frame is sometimes published before its tiles are served (or a
    # tile request times out); a missing tile renders as transparent, i.e. a blank
    # radar. Walk back to older frames rather than show that.
    latest_frame = curr_radar = None
    for candidate in reversed(radar_frames[-_RV_FRAME_FALLBACKS:]):
        try:
            curr_radar = _fetch_rv_frame(candidate["path"], tx_min, ty_min, tx_max, ty_max,
                                         zoom, _RV_TILE_SIZE, color_scheme, headers,
                                         crop_x, crop_y, width, height, strict=True)
        except _RVTileError:
            logger.warning("RainViewer: frame %s has missing tiles — trying an older frame",
                           candidate["path"])
            continue
        latest_frame = candidate
        break
    if curr_radar is None:
        logger.error("RainViewer: no frame could be fully fetched")
        return None, None
    latest_path = latest_frame["path"]
    frame_ts    = latest_frame.get("time")
    logger.info("RainViewer: using frame %s", latest_path)

    km_per_px = (40075.016686 * math.cos(math.radians(lat))) / (2 ** zoom) / _RV_TILE_SIZE

    # Adaptive zoom: an empty frame gives no context, so pull back a level; a
    # cell already within _ADAPTIVE_ZOOM_NEAR_KM benefits from more detail than
    # the configured default gives it, so push in a level. Only an actual bump
    # re-fetches — geometry, km_per_px and the frame all move with the new zoom.
    new_zoom = _pick_adaptive_zoom(curr_radar, zoom, km_per_px, cfg)
    if (new_zoom is not None and new_zoom < zoom
            and cfg.get("rainviewer_map_overlay", True)
            and not _roads_ready(lat, lon, new_zoom)):
        # Zooming out onto a map with no roads leaves the radar blank on a clear
        # night. Take one step toward caching them (each call saves the pieces it
        # gets) and stay at this zoom until they're all in.
        _fetch_osm_roads(lat, lon, new_zoom, _RV_TILE_SIZE, width, height)
        if not _roads_ready(lat, lon, new_zoom):
            logger.info("Adaptive zoom: staying at %d until zoom-%d roads are cached", zoom, new_zoom)
            new_zoom = None
    if new_zoom is not None and new_zoom != zoom:
        logger.info("Adaptive zoom: %d -> %d", zoom, new_zoom)
        zoom = new_zoom
        tx_min, ty_min, tx_max, ty_max, crop_x, crop_y = _rv_tile_geometry(
            lat, lon, zoom, width, height, _RV_TILE_SIZE
        )
        try:
            curr_radar = _fetch_rv_frame(latest_path, tx_min, ty_min, tx_max, ty_max,
                                         zoom, _RV_TILE_SIZE, color_scheme, headers,
                                         crop_x, crop_y, width, height, strict=True)
        except _RVTileError:
            logger.error("RainViewer: tiles missing at adaptive zoom %d", zoom)
            return None, None
        km_per_px = (40075.016686 * math.cos(math.radians(lat))) / (2 ** zoom) / _RV_TILE_SIZE

    # Road overlay — OSM interstate geometry as black lines
    show_map = cfg.get("rainviewer_map_overlay", True)
    road_img = None
    if show_map:
        road_img = _fetch_osm_roads(lat, lon, zoom, _RV_TILE_SIZE, width, height)

    # County/state boundary overlay — dashed, so it reads as administrative
    # geometry rather than another road.
    show_boundaries = cfg.get("rainviewer_admin_boundaries", False)
    boundary_img = None
    if show_boundaries:
        boundary_img = _fetch_admin_boundaries(lat, lon, zoom, _RV_TILE_SIZE, width, height)

    if config is not None:
        shown_echo = np.array(_visible_echo(curr_radar))[:, :, 3] > 0
        config["_rain_percent"] = 100.0 * float(shown_echo.mean())

    # Layer on white: radar → boundaries → roads → city names. The map goes on top
    # because heavy echo painted over it leaves no way to tell where the rain is;
    # its lines are thin enough to hide very little of it.
    canvas = Image.new("RGBA", (width, height), (255, 255, 255, 255))

    canvas.alpha_composite(curr_radar)
    lines = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    if boundary_img is not None:
        lines.alpha_composite(boundary_img)
    if show_map:
        _draw_state_borders(lines, lat, lon, zoom)
    if road_img is not None:
        lines.alpha_composite(_widen_roads_where_clear(road_img, canvas))
    canvas.alpha_composite(_contrast_lines(lines, canvas))
    if show_map:
        _draw_city_labels(canvas, lat, lon, zoom, cfg.get("radar_cities") or [])

    result = canvas.convert("RGB")
    _draw_range_rings(result, km_per_px, cfg)

    caption_lines: List[str] = []

    # Storm motion: compare against the immediately previous frame (10-min gap).
    # Patch cross-correlation works best on consecutive frames where cell patterns
    # haven't changed substantially; longer gaps cause large growth/dissipation that
    # biases the bulk centroid and corrupts FFT-style methods.
    show_motion = cfg.get("rainviewer_storm_motion", True)
    latest_idx = radar_frames.index(latest_frame)
    if show_motion and latest_idx >= 1:
        prev_frame_meta = radar_frames[latest_idx - 1]
        prev_path  = prev_frame_meta["path"]
        actual_interval_min = (latest_frame["time"] - prev_frame_meta["time"]) / 60.0
        try:
            prev_radar = _fetch_rv_frame(prev_path, tx_min, ty_min, tx_max, ty_max,
                                         zoom, _RV_TILE_SIZE, color_scheme, headers,
                                         crop_x, crop_y, width, height, strict=True)
        except _RVTileError as e:
            # A hole reads as echo appearing/vanishing and fakes a storm vector.
            logger.warning("Storm motion skipped: %s", e)
            prev_radar = None
        # Track patches once and reuse: the bulk median drives the caption, the
        # individual vectors drive the per-cell arrows.
        # Track only echo that gets ink, so no arrow points at blank map.
        before, now = ((_visible_echo(prev_radar), _visible_echo(curr_radar))
                       if prev_radar else (None, None))
        vectors = _patch_motion_vectors(before, now) if prev_radar else []
        motion = _compute_storm_motion(before, now) if prev_radar else None
        if motion:
            motion_lines = _draw_storm_motion_overlay(
                result, motion, now, cfg, km_per_px,
                actual_interval_min, vectors=vectors,
                show_arrows=_arrows_needed(cfg, now, lat, zoom),
                wind_lookup=lambda pts: _winds_for_pixels(
                    pts, result.size, lat, lon, zoom, headers),
            )
            if motion_lines:
                caption_lines.extend(motion_lines)

    # Trend badge: compare total reflectivity mass (summed alpha coverage) across
    # the last 3 frames. The current and immediately-previous frame are usually
    # already on the tile cache from the motion fetch above, so this is cheap.
    if cfg.get("rainviewer_trend_badge", True) and len(radar_frames) >= 3:
        trend_frames = radar_frames[-3:]
        masses = []
        try:
            for fmeta in trend_frames:
                frame_img = curr_radar if fmeta is latest_frame else _fetch_rv_frame(
                    fmeta["path"], tx_min, ty_min, tx_max, ty_max,
                    zoom, _RV_TILE_SIZE, color_scheme, headers,
                    crop_x, crop_y, width, height, strict=True,
                )
                masses.append(float(np.array(frame_img.split()[-1], dtype=np.float64).sum()))
        except _RVTileError as e:
            # A missing tile reads as zero echo and would fake an "Intensifying" trend.
            logger.warning("Trend badge skipped: %s", e)
            masses = []
        trend = _classify_trend(masses) if masses else None
        if trend:
            caption_lines.append(f"Trend: {trend}")

    # Nowcast: dashed projected precipitation edge, plus a model-based arrival
    # estimate that supersedes the straight-line extrapolation above.
    if cfg.get("rainviewer_nowcast", True):
        nowcast_frames = (data.get("radar", {}).get("nowcast") or [])[:_NOWCAST_MAX_FRAMES]
        if nowcast_frames:
            eta = _nowcast_arrival_minutes(
                nowcast_frames, lat, lon, zoom, _RV_TILE_SIZE,
                color_scheme, headers, time.time(),
            )
            if eta is not None:
                caption_lines = [ln for ln in caption_lines if not ln.startswith("Rain here")]
                caption_lines.append(
                    "Rain here now" if eta < 2 else f"Rain here in ~{eta:.0f} min"
                )

            last = nowcast_frames[-1]
            try:
                ghost = _fetch_rv_frame(last["path"], tx_min, ty_min, tx_max, ty_max,
                                        zoom, _RV_TILE_SIZE, color_scheme, headers,
                                        crop_x, crop_y, width, height, strict=True)
                if _draw_nowcast_outline(result, ghost):
                    ahead = max(0, round((last["time"] - time.time()) / 60.0))
                    caption_lines.append(f"Dashes: +{ahead} min")
            except Exception as e:
                logger.warning("Nowcast outline failed: %s", e)

    # Bottom-left caption stack (radar frame time first, then motion/nowcast).
    # A stale RainViewer feed (composite mosaic hasn't advanced) reads as a normal
    # timestamp otherwise — flag it in red past _STALE_RADAR_MIN rather than let
    # the display quietly show old radar as if it were current.
    if frame_ts:
        age_min = (time.time() - frame_ts) / 60.0
        if age_min > _STALE_RADAR_MIN:
            caption_lines.insert(0, (f"Radar: {age_min:.0f} min old", _STALE_COLOR))
        else:
            caption_lines.insert(
                0, _dt.fromtimestamp(frame_ts).strftime("Radar: %-I:%M %p")
            )
    if caption_out is None:
        _draw_corner_labels(result, caption_lines, cfg)
    else:
        caption_lines.insert(1 if frame_ts else 0,
                             _nearest_rain_label(curr_radar, km_per_px, cfg))
        caption_out.extend(caption_lines)

    return result, frame_ts


def _fetch_radar_image(radar_url: str, headers: dict):
    """
    Fetch a radar GIF from *radar_url* with up to 3 quick retries (2 s apart).
    If all quick retries fail, waits _RETRY_WAIT seconds and makes one final attempt.
    Returns the successful requests.Response, or None on total failure.
    """
    def _try_once():
        for attempt in range(3):
            try:
                resp = requests.get(radar_url, headers=headers, timeout=10)
            except Exception as e:
                logger.warning("Radar request error (attempt %d): %s", attempt + 1, e)
                if attempt < 2:
                    time.sleep(2)
                continue
            if resp.status_code == 200:
                return resp
            if resp.status_code == 404 and attempt < 2:
                logger.warning("Radar 404 (attempt %d), retrying in 2s...", attempt + 1)
                time.sleep(2)
            else:
                logger.warning("Radar HTTP %d on attempt %d", resp.status_code, attempt + 1)
                return None  # non-retriable error
        return None

    response = _try_once()
    if response is not None:
        return response

    # First pass failed — wait and try once more before giving up
    logger.warning(
        "Radar fetch failed on all quick retries. Waiting %ds before final attempt...",
        _RETRY_WAIT,
    )
    time.sleep(_RETRY_WAIT)
    response = _try_once()
    if response is not None:
        logger.info("Radar fetch succeeded after %ds wait.", _RETRY_WAIT)
        return response

    logger.error("Radar fetch failed entirely after retry wait.")
    return None


_EINK_WHITE  = [255, 255, 255]
_EINK_BLACK  = [  0,   0,   0]
_EINK_BLUE   = [  0,   0, 255]
_EINK_GREEN  = [  0, 255,   0]
_EINK_YELLOW = [255, 255,   0]
_EINK_ORANGE = [255, 128,   0]
_UB_LIGHT_V = 0.85  # Universal Blue value cutoffs: light rain / moderate / heavy
_UB_MID_V = 0.65
_EINK_RED    = [255,   0,   0]

_SEVEN_COLOR_LEGEND = [
    # (swatch RGB,          label,       text RGB for readability)
    ((255, 255, 255), "None",    (0,   0,   0)),
    ((0,   0,   255), "~5-25",   (255, 255, 255)),
    ((0,   255,   0), "~25-35",  (0,   0,   0)),
    ((255, 255,   0), "~35-45",  (0,   0,   0)),
    ((255, 128,   0), "~45-50",  (255, 255, 255)),
    ((255,   0,   0), "~50-60",  (255, 255, 255)),
    ((0,   0,     0), ">60dBZ",  (255, 255, 255)),
]

_LEGEND_H = 36  # height of the bottom legend strip in pixels
_SCALE_CELL_W = 27  # width of one tier in the strip's color scale
_SCALE_LABELS = ("0", "5", "25", "35", "45", "50", "60+")  # dBZ, per tier; white is no rain


def _remap_radar_seven_color(image: Image.Image) -> Image.Image:
    """
    Remap radar pixels to exactly the 7 Waveshare e-ink display colors via
    HSV-based precipitation-intensity classification.

    dBZ tiers (approximate, using RainViewer NWS Reflectivity scheme):
      White  = background / no precipitation
      Blue   = ~5-25 dBZ  (trace / scattered)
      Green  = ~25-35 dBZ (light rain)
      Yellow = ~35-45 dBZ (moderate rain)
      Orange = ~45-50 dBZ (heavy rain)
      Red    = ~50-60 dBZ (severe)
      Black  = >60 dBZ    (extreme / potential hail)
    """
    arr = np.array(image.convert("RGB")).astype(np.float32)
    r = arr[:, :, 0] / 255.0
    g = arr[:, :, 1] / 255.0
    b = arr[:, :, 2] / 255.0

    cmax = np.maximum(np.maximum(r, g), b)
    cmin = np.minimum(np.minimum(r, g), b)
    delta = cmax - cmin

    v = cmax
    s = np.where(cmax > 1e-6, delta / cmax, 0.0)

    # Hue in [0, 1): 0/1=red, 1/6=yellow, 2/6=green, 3/6=cyan, 4/6=blue, 5/6=magenta
    h = np.zeros_like(r)
    m_r = (cmax == r) & (delta > 1e-6)
    m_g = (cmax == g) & (delta > 1e-6)
    m_b = (cmax == b) & (delta > 1e-6)
    h[m_r] = (((g[m_r] - b[m_r]) / delta[m_r]) % 6) / 6.0
    h[m_g] = ((b[m_g] - r[m_g]) / delta[m_g] + 2.0) / 6.0
    h[m_b] = ((r[m_b] - g[m_b]) / delta[m_b] + 4.0) / 6.0

    # Start all white (background)
    out = np.full(arr.shape, 255, dtype=np.uint8)

    # Band edges are written as deg/360 rather than rounded decimals. Pure yellow
    # (255,255,0) — the canonical "moderate rain" ink, and extremely common in
    # radar imagery — has hue exactly 60°, i.e. 0.16666..., which is *below* a
    # literal 0.167 and was therefore being classified one tier too high, as
    # heavy-rain orange. deg/360 reproduces the same double the hue math produces,
    # so a boundary color lands in the band it names.
    precip = (s > 0.25) & (v > 0.35)

    # Blue: hue 160°-300° — cyans and blues (light precip)
    m = (h >= 160 / 360.0) & (h < 300 / 360.0) & precip
    out[m] = _EINK_BLUE

    # Orange: hue 30°-60° — oranges (heavy)
    m = (h >= 30 / 360.0) & (h < 60 / 360.0) & precip
    out[m] = _EINK_ORANGE

    # Red: hue 0°-30° or 300°-360° — reds and magentas (severe)
    m = ((h < 30 / 360.0) | (h >= 300 / 360.0)) & precip
    out[m] = _EINK_RED

    # RainViewer's public tiles serve one palette ("Universal Blue") whatever
    # color scheme the URL asks for: rain intensity is a cyan->deep-blue ramp that
    # darkens as it gets heavier, with warm colors only for the severe tail. Left
    # to the band above, every rain pixel lands on the lightest tier and a
    # thunderstorm core is indistinguishable from drizzle. Tier the ramp by value.
    ub = (h >= 175 / 360.0) & (h < 215 / 360.0) & (s > 0.4) & (v > 0.3)
    out[ub & (v >= _UB_LIGHT_V)] = _EINK_BLUE
    out[ub & (v < _UB_LIGHT_V) & (v >= _UB_MID_V)] = _EINK_GREEN
    out[ub & (v < _UB_MID_V)] = _EINK_YELLOW

    # Snow / mixed precipitation arrives as a low-saturation tan->grey ramp, which
    # the saturation floor above would drop as background.
    snow = (h >= 35 / 360.0) & (h < 60 / 360.0) & (s > 0.08) & (s <= 0.5) & (v > 0.35)
    out[snow & (v >= 0.7)] = _EINK_BLUE
    out[snow & (v < 0.7)] = _EINK_GREEN

    # Green: hue 80°-160° — greens (light-moderate)
    m = (h >= 80 / 360.0) & (h < 160 / 360.0) & precip
    out[m] = _EINK_GREEN

    # Yellow: hue 60°-80° — yellows (moderate)
    m = (h >= 60 / 360.0) & (h < 80 / 360.0) & precip
    out[m] = _EINK_YELLOW

    # Black: very dark pixels OR dark-but-saturated (extreme / hail markers).
    # Written last so it overrides any prior color assignment for dark pixels.
    m = (v < 0.18) | ((s > 0.20) & (v <= 0.35))
    out[m] = _EINK_BLACK

    return Image.fromarray(out, "RGB")


def _snap_ridge_greys(img: Image.Image, box: Tuple[int, int, int, int]) -> None:
    """Snap the RIDGE image's low-saturation pixels to pure black or white.

    Scaling the GIF anti-aliases thin black lines and grey labels into mid-greys.
    White is not a palette ink, so the quantizer sends a mid-grey to the nearest
    ink, orange, fringing every road and city name. Colored echoes are untouched.
    """
    region = np.array(img.crop(box).convert("RGB"))
    spread = region.max(axis=2).astype(np.int16) - region.min(axis=2)
    grey = spread <= 40
    dark = region.mean(axis=2) < 128
    region[grey & dark] = 0
    region[grey & ~dark] = 255
    img.paste(Image.fromarray(region, "RGB"), box[:2])


# The NWS RIDGE GIF draws highways in dark red (156,15,15), anti-aliased toward
# white through pinks with G == B. Left alone the quantizer inks them red/orange,
# which reads as precipitation; roads are black. Reflectivity reds have G == B == 0,
# so the ramp is distinguishable from echoes.
_RIDGE_ROAD_DARK_G = 120  # road-ramp pixels with green below this are black, else white


def _blacken_ridge_roads(img: Image.Image) -> Image.Image:
    """Recolor the RIDGE GIF's highway ramp to pure black (core) or white (faint edge)."""
    arr = np.array(img.convert("RGB"))
    r, g, b = (arr[..., i].astype(np.int16) for i in range(3))
    road = (np.abs(g - b) <= 6) & (g >= 10) & (r - g >= 15)
    arr[road & (g < _RIDGE_ROAD_DARK_G)] = 0
    arr[road & (g >= _RIDGE_ROAD_DARK_G)] = 255
    return Image.fromarray(arr, "RGB")


def _snap_region_2color(
    canvas: Image.Image, box: Tuple[int, int, int, int], color_a, color_b
) -> None:
    """Flatten a canvas region to exactly {color_a, color_b} by nearest-RGB distance.

    Any text/label drawn directly onto a canvas that will later pass through
    quantize_to_seven_colors()'s naive nearest-palette pass must have its
    anti-aliased edge pixels pre-resolved like this — otherwise those blended
    pixels land on whichever of the 7 palette colors happens to be nearest in
    raw RGB space (often a wrong, unrelated color), not on the two colors
    actually intended. Unlike a fixed luminance threshold, this works for any
    background color, not just white.
    """
    region = np.array(canvas.crop(box).convert("RGB"), dtype=np.float32)
    a = np.array(color_a, dtype=np.float32)
    b = np.array(color_b, dtype=np.float32)
    da = np.sum((region - a) ** 2, axis=-1)
    db = np.sum((region - b) ** 2, axis=-1)
    out = np.where(da[..., None] <= db[..., None], a, b).astype(np.uint8)
    canvas.paste(Image.fromarray(out, "RGB"), box[:2])


_STALE_BANNER_H = 22


def _centered_text_y(draw: ImageDraw.ImageDraw, font, bar_h: int) -> int:
    """Draw-y that centers capital letters in a bar starting at y=0.

    Measured on a capital rather than the string, so descenders don't push the
    line off center and neighbouring bars share a baseline.
    """
    top, bottom = draw.textbbox((0, 0), "H", font=font)[1::2]
    return (bar_h - (bottom - top)) // 2 - top


def _alert_url(config: dict) -> str:
    """Where the alert QR code points: the NWS page for the display's location."""
    location = config.get("forecast_location") or {}
    return config.get("special_url") or (
        "https://forecast.weather.gov/MapClick.php?"
        f"lat={location.get('latitude')}&lon={location.get('longitude')}")


def _draw_stale_banner(img: Image.Image, age_min: float, config: dict) -> Image.Image:
    """Stamp a red 'stale' banner across the top of a cached render before
    re-pushing it to the display after a total fetch failure.

    Operates on a copy — the source (the last known-good quantized image) is
    left untouched on disk so a later successful render still starts clean,
    and so repeated failed cycles keep computing staleness from that same
    original mtime rather than compounding banners on top of banners.
    """
    banner = img.copy()
    draw = ImageDraw.Draw(banner)
    draw.rectangle([(0, 0), (banner.width - 1, _STALE_BANNER_H - 1)], fill=_STALE_COLOR)

    text = f"STALE — radar hasn't updated in {age_min:.0f} min"
    font = get_font(13, bold=True, config=config)
    bb = draw.textbbox((0, 0), text, font=font)
    tw, th = bb[2] - bb[0], bb[3] - bb[1]
    tx = max(4, (banner.width - tw) // 2)
    ty = (_STALE_BANNER_H - th) // 2
    draw.text((tx, ty), text, fill=(255, 255, 255), font=font)

    # Drawn straight onto an already-quantized bmp: the glyph edges are
    # anti-aliased RGB, not exact palette entries, so they must be snapped to
    # {red, white} before saving or a reload elsewhere would scatter them
    # across mismatched palette colors on the next quantize pass.
    _snap_region_2color(banner, (0, 0, banner.width, _STALE_BANNER_H), _STALE_COLOR, (255, 255, 255))
    return banner


def _draw_seven_color_legend(
    canvas: Image.Image,
    frame_ts: Optional[int],
    station: str,
    config: dict,
    x0: int = 0,
    x1: Optional[int] = None,
    show_station_time: bool = True,
    info_lines: Optional[List] = None,
    alert: Optional[Dict[str, Any]] = None,
    divider: bool = True,
    text_drop: int = 0,
) -> None:
    """Draw the bottom strip: info text on the left, compact color scale on the right.

    x0/x1 scope the strip to a sub-range of the canvas width (e.g. just the
    radar side of panel mode); defaults draw across the full canvas.

    `info_lines` (strings or `(text, rgb)` tuples, as for `_draw_corner_labels`)
    are listed most important first and share one line. Without them the
    strip shows the station and frame time, unless `show_station_time` is False.

    With an `alert`, the strip takes the alert level's color and all info text
    its text color. The color scale gets a white grid on every alert level; only
    the normal screen keeps black lines.
    """
    W, H = canvas.size
    if x1 is None:
        x1 = W
    y0 = H - _LEGEND_H

    draw = ImageDraw.Draw(canvas)
    style = ALERT_LEVELS[alert["level"]] if alert else None
    strip_bg = style["color"] if style else (255, 255, 255)
    draw.rectangle([(x0, y0), (x1 - 1, H - 1)], fill=strip_bg)
    if divider:
        draw.line([(x0, y0), (x1 - 1, y0)], fill=(0, 0, 0), width=1)

    def _lfont(size):
        for path in [
            config.get("bold_font_path", ""),
            "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
            "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
            config.get("font_path", ""),
        ]:
            if path:
                try:
                    return ImageFont.truetype(path, size)
                except Exception:
                    continue
        return ImageFont.load_default()

    def _text(x, y, text, font, color, anchor, bg):
        draw.text((x, y), text, fill=color, font=font, anchor=anchor)
        bb = draw.textbbox((x, y), text, font=font, anchor=anchor)
        _snap_region_2color(
            canvas,
            (int(bb[0]), max(y0 + 1, int(bb[1])), min(x1, int(bb[2]) + 1), min(H, int(bb[3]) + 1)),
            bg, color,
        )

    # --- color scale: a swatch per tier with its lower dBZ bound underneath ---
    scale_x = x1 - len(_SCALE_LABELS) * _SCALE_CELL_W - 6
    scale_font = _lfont(14)
    for i, ((swatch_rgb, _, _), label) in enumerate(zip(_SEVEN_COLOR_LEGEND, _SCALE_LABELS)):
        cx = scale_x + i * _SCALE_CELL_W
        draw.rectangle([(cx, y0 + 4), (cx + _SCALE_CELL_W, y0 + 18)], fill=swatch_rgb,
                       outline=(255, 255, 255) if style else (0, 0, 0),
                       width=2 if style else 1)
        # The white cell on an alert, and the black cell on the normal screen,
        # blend into the lines around them. Edge each in the opposite color along
        # the inside of those lines, so it is the same size as the other boxes.
        edge = 2 if style else 1  # grid line width
        if swatch_rgb == ((255, 255, 255) if style else (0, 0, 0)):
            draw.rectangle([(cx + edge, y0 + 4 + edge),
                            (cx + _SCALE_CELL_W - edge, y0 + 18 - edge)],
                           outline=(0, 0, 0) if style else (255, 255, 255))
        _text(cx + _SCALE_CELL_W // 2, y0 + 27, label, scale_font,
              style["text"] if style else (0, 0, 0), "mm", strip_bg)

    # --- info rows --------------------------------------------------------
    entries = [e if isinstance(e, tuple) else (e, (0, 0, 0)) for e in info_lines or []]
    if not entries and show_station_time:
        entries = [(station, (0, 0, 0))]
        if frame_ts:
            age_min = (time.time() - frame_ts) / 60.0
            if age_min > _STALE_RADAR_MIN:
                entries.append((f"{age_min:.0f} min old", _STALE_COLOR))
            else:
                entries.append((_dt.fromtimestamp(int(frame_ts)).strftime("%-I:%M %p"), (0, 0, 0)))
    if not entries:
        return

    left, right, min_gap = x0 + 6, scale_x - 8, 10
    # One line that stays readable: everything at a comfortable size if it fits;
    # otherwise shorter wording, then dropping the least important (last) items,
    # keeping at least three before the type is allowed to shrink further.
    def _short(text):
        return text.replace("Nearest rain ", "Rain ").replace("Radar: ", "")

    sizes = range(15 if style else 14, 10, -1)
    readable = 13

    def _fit(items, smallest):
        for size in sizes:
            font = _lfont(size)
            width = sum(draw.textlength(t, font=font) for t, _ in items) + min_gap * (len(items) - 1)
            if size >= smallest and width <= right - left:
                return items, font
        return None

    short = [(_short(text), color) for text, color in entries]
    choice = _fit(entries, readable) or _fit(short, readable)
    items = list(short)
    while not choice and len(items) > 3:
        items.pop()
        choice = _fit(items, readable)
    while not choice:
        choice = _fit(items, sizes[-1])
        if not choice:
            if len(items) == 1:
                choice = items, _lfont(sizes[-1])
            else:
                items.pop()

    items, font = choice
    x = left
    for text, color in items:
        _text(x, y0 + _LEGEND_H // 2 + text_drop, text, font,
              style["text"] if style else color, "lm", strip_bg)
        x += draw.textlength(text, font=font) + min_gap


_NWS_STATES_CACHE = os.path.join("data", "nws_view_states.json")
_NWS_STATES_TTL   = 30 * 86400  # state geography does not move


def _view_state_codes(
    lat: float, lon: float, zoom: int, width: int, height: int, headers: dict,
) -> List[str]:
    """
    The US state/marine codes covering a radar view, for NWS alert area queries.

    Probes the four corners and the centre of the view via api.weather.gov/points
    and reads the state prefix off each forecast-zone id. Cached to disk for 30
    days — the answer only changes if the configured location or zoom changes.
    Points outside NWS coverage (ocean, across the border) simply 404 and are
    skipped.
    """
    cache_key = f"{lat:.4f},{lon:.4f},{zoom},{width}x{height}"
    try:
        if os.path.exists(_NWS_STATES_CACHE):
            with open(_NWS_STATES_CACHE) as fh:
                cached = json.load(fh)
            if cached.get("key") == cache_key and time.time() - cached.get("ts", 0) < _NWS_STATES_TTL:
                return cached.get("states", [])
    except Exception:
        pass

    lat_min, lon_min, lat_max, lon_max = _view_bounds(lat, lon, zoom, width, height)
    probes = [
        (lat, lon),
        (lat_max, lon_min), (lat_max, lon_max),
        (lat_min, lon_min), (lat_min, lon_max),
    ]

    nws_headers = dict(headers)
    nws_headers["Accept"] = "application/geo+json"
    states: List[str] = []
    probe_failed = False
    for plat, plon in probes:
        try:
            resp = requests.get(
                f"https://api.weather.gov/points/{plat:.4f},{plon:.4f}",
                headers=nws_headers, timeout=10,
            )
            if resp.status_code != 200:
                if resp.status_code != 404:  # 404 = outside NWS coverage, a real answer
                    probe_failed = True
                continue
            zone = (resp.json().get("properties", {}) or {}).get("forecastZone", "") or ""
            code = zone.rstrip("/").split("/")[-1][:2].upper()
            if len(code) == 2 and code.isalpha() and code not in states:
                states.append(code)
        except Exception as e:
            logger.warning("NWS points lookup failed for %.4f,%.4f: %s", plat, plon, e)
            probe_failed = True

    # A transient failure on one probe would otherwise drop that state's alerts for
    # the whole 30-day cache lifetime.
    if states and not probe_failed:
        try:
            os.makedirs(os.path.dirname(_NWS_STATES_CACHE), exist_ok=True)
            with open(_NWS_STATES_CACHE, "w") as fh:
                json.dump({"key": cache_key, "ts": time.time(), "states": states}, fh)
        except OSError:
            pass
        logger.info("NWS alert area: %s", ",".join(states))
    elif probe_failed:
        logger.warning("NWS alert area incomplete (%s); not caching", ",".join(states))
    return states


def _fetch_nws_alerts(
    lat: float, lon: float, headers: dict,
    zoom: Optional[int] = None, width: int = 0, height: int = 0,
) -> List[Dict[str, Any]]:
    """
    Fetch active NWS alerts covering the radar view from api.weather.gov.

    When the view geometry is supplied, alerts are requested for every state the
    view touches; a point query would only return warnings covering the display
    location itself, so a tornado warning 60 km away — plainly visible on screen at
    zoom 7, where the canvas spans roughly ±130 km — would never be drawn. Falls
    back to a point query if the area lookup yields nothing.

    Returns a list of {"event", "severity", "polygon"} dicts, where polygon is a
    list of (lon, lat) vertices (or None if the alert has no storm-based geometry).
    Returns [] on any failure — the overlay is best-effort and never blocks radar.
    """
    url = f"https://api.weather.gov/alerts/active?point={lat:.4f},{lon:.4f}"
    if zoom is not None and width > 0 and height > 0:
        states = _view_state_codes(lat, lon, zoom, width, height, headers)
        if states:
            url = f"https://api.weather.gov/alerts/active?area={','.join(states)}"

    nws_headers = dict(headers)
    nws_headers["Accept"] = "application/geo+json"
    try:
        resp = requests.get(url, headers=nws_headers, timeout=10)
        resp.raise_for_status()
        data = resp.json()
    except Exception as e:
        logger.warning("NWS alerts fetch failed: %s", e)
        return []

    alerts = []
    for feature in data.get("features", []):
        props = feature.get("properties", {}) or {}
        geom = feature.get("geometry") or {}
        polygon = None
        if geom.get("type") == "Polygon":
            rings = geom.get("coordinates") or []
            if rings and rings[0]:
                polygon = [(pt[0], pt[1]) for pt in rings[0]]
        alerts.append({
            "event": props.get("event", "Alert"),
            "severity": props.get("severity", ""),
            "polygon": polygon,
        })
    if alerts:
        logger.info("NWS: %d active alert(s) in view area", len(alerts))
    return alerts


# NWS CAP `severity` maps to visual weight, so a Tornado Warning (Extreme) reads
# as unmistakably more urgent than a Flood Advisory (Minor/Unknown) rather than
# rendering identically. Colors are drawn as exact fills via _snap_region_2color,
# so any 7-color palette entry is safe here — not limited to quantize_to_seven_
# colors()'s nearest-RGB pass.
_ALERT_SEVERITY_STYLE = {
    "Extreme":  {"color": (255, 0, 0),   "width": 4, "text": (255, 255, 255)},
    "Severe":   {"color": (255, 128, 0), "width": 3, "text": (255, 255, 255)},
    "Moderate": {"color": (255, 255, 0), "width": 2, "text": (0, 0, 0)},
}
_ALERT_DEFAULT_STYLE = {"color": (0, 0, 0), "width": 2, "text": (255, 255, 255)}  # Minor/Unknown
_ALERT_SEVERITY_RANK = ["Unknown", "Minor", "Moderate", "Severe", "Extreme"]


def _overlay_severe_alerts(
    canvas: Image.Image, center_lat: float, center_lon: float, zoom: int,
    region_w: int, region_h: int, headers: dict,
    x_off: int = 0, y_off: int = 0, config: Optional[dict] = None,
) -> None:
    """
    Draw active NWS storm-based warning polygons over a RainViewer-projected radar
    region. Uses the same Web-Mercator tile projection as _fetch_rainviewer_image so
    polygons line up with the radar tiles. Best-effort: any failure is swallowed.

    Everything is rendered onto a region-sized layer and pasted back, so a polygon
    that extends past the radar area is clipped instead of being painted across the
    conditions panel next to it.

    Alerts without polygon geometry (zone-based) are skipped here — the existing
    special-weather banner already surfaces those.
    """
    alerts = _fetch_nws_alerts(center_lat, center_lon, headers, zoom, region_w, region_h)
    if not alerts:
        return

    # Draw least-severe first so an Extreme polygon overlapping a Minor one (e.g.
    # a Tornado Warning inside a broader Flood Watch) always wins the z-order.
    alerts = sorted(
        alerts,
        key=lambda a: _ALERT_SEVERITY_RANK.index(a.get("severity"))
        if a.get("severity") in _ALERT_SEVERITY_RANK else 0,
    )

    scale = (2 ** zoom) * _RV_TILE_SIZE
    cx_px, cy_px = _merc_xy(center_lat, center_lon, scale)

    def _to_pixel(lon: float, lat: float):
        wx, wy = _merc_xy(lat, lon, scale)
        return (region_w / 2.0 + (wx - cx_px), region_h / 2.0 + (wy - cy_px))

    # Local coordinates on a region-sized layer — anything off-region is clipped
    # by the paste rather than spilling onto the rest of the canvas.
    layer = canvas.crop((x_off, y_off, x_off + region_w, y_off + region_h)).convert("RGB")
    draw = ImageDraw.Draw(layer)

    try:
        lf = get_font(13, bold=True, config=config)
    except Exception:
        lf = ImageFont.load_default()

    drew_any = False
    for alert in alerts:
        poly = alert.get("polygon")
        if not poly or len(poly) < 3:
            continue
        pts = [_to_pixel(lon, lat) for lon, lat in poly]
        # Skip if the polygon is entirely outside the visible region
        xs = [p[0] for p in pts]
        ys = [p[1] for p in pts]
        if max(xs) < 0 or min(xs) > region_w or max(ys) < 0 or min(ys) > region_h:
            continue
        drew_any = True

        style = _ALERT_SEVERITY_STYLE.get(alert.get("severity"), _ALERT_DEFAULT_STYLE)
        color, width, text_color = style["color"], style["width"], style["text"]

        # Outline weight and color both scale with severity.
        draw.line(pts + [pts[0]], fill=color, width=width)

        # Event label anchored at the polygon's topmost vertex
        label = alert.get("event", "Alert")
        bb = draw.textbbox((0, 0), label, font=lf)
        tw, th = bb[2] - bb[0], bb[3] - bb[1]
        top_i = int(np.argmin(ys))
        lx = max(2, min(xs[top_i], region_w - tw - 8))
        ly = max(2, min(ys[top_i], region_h - th - 6))
        box = (int(lx), int(ly), int(lx + tw + 6), int(ly + th + 4))
        draw.rectangle(list(box), fill=color)
        draw.text((lx + 3, ly + 2), label, fill=text_color, font=lf)
        # Anti-aliased glyph edges must be resolved to exactly the two colors in
        # play before quantize_to_seven_colors() scatters them across unrelated
        # palette inks.
        _snap_region_2color(layer, box, color, text_color)

    if drew_any:
        canvas.paste(layer, (x_off, y_off))


def _redact(text: str, *secrets: str) -> str:
    """Blank out secret values before a string reaches the log."""
    for secret in secrets:
        if secret:
            text = text.replace(secret, "***")
    return text


def _fetch_lightning_strikes(
    lat: float, lon: float, headers: dict, client_id: str, client_secret: str,
) -> List[Dict[str, Any]]:
    """
    Fetch recent lightning strikes near (lat, lon) from the Xweather API.

    Free/standard tier limits: radius <=100km, data window is the past 5 minutes
    only, <=1000 strikes per query. Best-effort: returns [] on missing credentials
    or any failure — lightning is a nice-to-have overlay, never blocks radar.
    """
    if not client_id or not client_secret:
        return []
    # Credentials go in params, and the exception text is scrubbed before logging:
    # requests stringifies the full URL into its errors, which would otherwise
    # write client_secret into eink.log in plaintext.
    url = "https://data.api.xweather.com/lightning/closest"
    params = {
        "p": f"{lat:.4f},{lon:.4f}",
        "radius": "100km",
        "limit": "1000",
        "client_id": client_id,
        "client_secret": client_secret,
    }
    try:
        resp = requests.get(url, params=params, headers=headers, timeout=10)
        resp.raise_for_status()
        data = resp.json()
    except Exception as e:
        logger.warning("Xweather lightning fetch failed: %s", _redact(str(e), client_secret))
        return []

    raw = data.get("response", data if isinstance(data, list) else [])
    if not isinstance(raw, list):  # error shape, e.g. {"response": {}}
        return []
    strikes = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        loc = item.get("loc", {}) or {}
        lat_s, lon_s = loc.get("lat"), loc.get("long")
        if lat_s is not None and lon_s is not None:
            strikes.append({"lat": lat_s, "lon": lon_s})
    if strikes:
        logger.info("Xweather: %d recent lightning strike(s) within 100km", len(strikes))
    return strikes


def _draw_lightning_overlay(
    canvas: Image.Image, strikes: List[Dict[str, Any]],
    center_lat: float, center_lon: float, zoom: int,
    region_w: int, region_h: int, x_off: int = 0, y_off: int = 0,
) -> None:
    """
    Draw recent lightning strikes as small white-haloed black dots over a
    RainViewer-projected radar region. Uses the same Web-Mercator projection as
    _overlay_severe_alerts so strikes line up with the radar tiles. Pure
    exact-palette fills — no anti-aliased content, so no pre-quantize snap needed.
    """
    if not strikes:
        return

    scale = (2 ** zoom) * _RV_TILE_SIZE
    cx_px, cy_px = _merc_xy(center_lat, center_lon, scale)

    def _to_pixel(lon: float, lat: float):
        wx, wy = _merc_xy(lat, lon, scale)
        return (region_w / 2.0 + (wx - cx_px), region_h / 2.0 + (wy - cy_px))

    # Drawn on a region-sized layer so a strike near the edge has its halo clipped
    # to the radar area instead of bleeding onto the conditions panel.
    layer = canvas.crop((x_off, y_off, x_off + region_w, y_off + region_h)).convert("RGB")
    draw = ImageDraw.Draw(layer)
    drew_any = False
    for s in strikes:
        x, y = _to_pixel(s["lon"], s["lat"])
        if not (0 <= x <= region_w and 0 <= y <= region_h):
            continue
        drew_any = True
        draw.ellipse([x - 6, y - 6, x + 6, y + 6], fill=(255, 255, 255))  # white halo
        draw.ellipse([x - 3, y - 3, x + 3, y + 3], fill=(0, 0, 0))        # black core

    if drew_any:
        canvas.paste(layer, (x_off, y_off))


_RADAR_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
}


def _first_set(*values):
    """First value that is not None. Unlike `or`, a valid 0.0 (equator/prime
    meridian latitude or longitude) is not treated as missing."""
    for value in values:
        if value is not None:
            return value
    return None


def _precip_nearby(config: dict, headers: dict) -> Optional[bool]:
    """True if radar echoes cover enough area within `dynamic_radius_km` of home.

    Probes the latest RainViewer frame at the full-screen view's geometry, so its
    tiles are already on the disk cache when that view is then rendered. Returns
    None when the answer is unknown (no coordinates, API or tile failure) so the
    caller can fall back to the default layout rather than guess.
    """
    forecast_loc = config.get("forecast_location", {})
    lat = _first_set(config.get("rainviewer_lat"), forecast_loc.get("latitude"))
    lon = _first_set(config.get("rainviewer_lon"), forecast_loc.get("longitude"))
    if lat is None or lon is None:
        return None
    zoom = config.get("rainviewer_zoom", 7)
    width = config.get("width", 800)
    height = config.get("height", 480) - _LEGEND_H
    try:
        resp = requests.get("https://api.rainviewer.com/public/weather-maps.json",
                            headers=headers, timeout=10)
        resp.raise_for_status()
        past = resp.json().get("radar", {}).get("past", [])
        if not past:
            return None
        tx_min, ty_min, tx_max, ty_max, crop_x, crop_y = _rv_tile_geometry(
            lat, lon, zoom, width, height, _RV_TILE_SIZE)
        frame = _fetch_rv_frame(past[-1]["path"], tx_min, ty_min, tx_max, ty_max, zoom,
                                _RV_TILE_SIZE, config.get("rainviewer_color_scheme", 4),
                                headers, crop_x, crop_y, width, height, strict=True)
    except Exception as e:
        logger.warning("Dynamic radar probe failed: %s", e)
        return None
    return _echo_area_km2(_visible_echo(frame), lat, zoom, config.get("dynamic_radius_km", 100)) >= \
        config.get("dynamic_min_area_km2", 100)


def _visible_echo(frame: Image.Image) -> Image.Image:
    """Keep only echo that gets ink on the panel.

    RainViewer sends wide areas of faint returns that the seven-color remap turns
    white; counting them reads a blank screen as rain.
    """
    flat = Image.new("RGBA", frame.size, (255, 255, 255, 255))
    flat.alpha_composite(frame.convert("RGBA"))
    wet = (np.array(_remap_radar_seven_color(flat.convert("RGB"))) != 255).any(axis=-1)
    shown = Image.new("RGBA", frame.size, (0, 0, 0, 0))
    shown.putalpha(Image.fromarray(wet.astype(np.uint8) * 255))
    return shown


def _echo_area_km2(frame: Image.Image, lat: float, zoom: int, radius_km: float) -> float:
    """Area (km²) of radar echo within `radius_km` of the frame's centre."""
    alpha = np.array(frame.split()[-1])
    km_per_px = (40075.016686 * math.cos(math.radians(lat))) / (2 ** zoom) / _RV_TILE_SIZE
    h, w = alpha.shape
    yy, xx = np.ogrid[:h, :w]
    inside = np.hypot(xx - w / 2.0, yy - h / 2.0) * km_per_px <= radius_km
    return float(((alpha > 0) & inside).sum()) * km_per_px ** 2


def _resolve_radar_mode(config: dict, headers: dict) -> str:
    """Map the user-facing radar_mode onto a concrete layout.

    `full` is the full-screen radar (the `seven_color` layout). `dynamic` shows
    the conditions panel normally and drops it for full-screen radar whenever
    there is precipitation near home.
    """
    mode = str(config.get("radar_mode", "crop")).lower()
    if mode == "full":
        return "seven_color"
    if mode == "dynamic":
        nearby = _precip_nearby(config, headers)
        logger.info("Dynamic radar: precip nearby=%s -> %s", nearby,
                    "full" if nearby else "panel")
        return "seven_color" if nearby else "panel"
    return mode


# Full-country view: the lower 48 fills the full-screen radar canvas at this zoom,
# centered far enough south to take in all of Cuba.
_NATIONAL_LAT, _NATIONAL_LON, _NATIONAL_ZOOM = 36.2, -96.0, 3
_CUBA_FILE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                          "data", "cuba_outline.json")
# Canada's provinces, Mexico, the Bahamas and the Florida Keys (Natural Earth).
_NEIGHBORS_FILE = os.path.join(os.path.dirname(_CUBA_FILE), "neighbor_outlines.json")

# d3 geoAlbersUsa constants that data/us_states_albers.json was projected with
# (lower 48 only; Alaska and Hawaii are separate insets).
_ALBERS_SCALE, _ALBERS_TX, _ALBERS_TY = 1300.0, 487.5, 305.0
_ALBERS_N = (math.sin(math.radians(29.5)) + math.sin(math.radians(45.5))) / 2
_ALBERS_C = 1 + math.sin(math.radians(29.5)) * (2 * _ALBERS_N - math.sin(math.radians(29.5)))
_ALBERS_R0 = math.sqrt(_ALBERS_C) / _ALBERS_N


def _albers_to_latlon(x: float, y: float) -> Tuple[float, float]:
    """Invert the us-atlas Albers projection back to (lat, lon)."""
    # Raw coordinates of the projection centre (-0.6, 38.7), which lands on the translate point.
    rc = math.sqrt(_ALBERS_C - 2 * _ALBERS_N * math.sin(math.radians(38.7))) / _ALBERS_N
    theta_c = _ALBERS_N * math.radians(-0.6)
    px = (x - _ALBERS_TX) / _ALBERS_SCALE + rc * math.sin(theta_c)
    dy = _ALBERS_R0 - (_ALBERS_R0 - rc * math.cos(theta_c) - (y - _ALBERS_TY) / _ALBERS_SCALE)
    lat = math.degrees(math.asin((_ALBERS_C - (px * px + dy * dy) * _ALBERS_N ** 2) / (2 * _ALBERS_N)))
    lon = math.degrees(math.atan2(px, dy) / _ALBERS_N) - 96.0
    return lat, lon


def _national_state_rings(size: Tuple[int, int]) -> Dict[str, list]:
    """Lower-48 state outlines as pixel rings on a national-view canvas (Web Mercator)."""
    scale = (2 ** _NATIONAL_ZOOM) * _RV_TILE_SIZE
    cx, cy = _merc_xy(_NATIONAL_LAT, _NATIONAL_LON, scale)
    left, top = cx - size[0] / 2.0, cy - size[1] / 2.0
    shapes = {}
    for postal, rings in _load_shapes().items():
        if postal in ("AK", "HI"):
            continue
        projected = [[_merc_xy(*_albers_to_latlon(x, y), scale) for x, y in ring] for ring in rings]
        shapes[postal] = [[(x - left, y - top) for x, y in ring] for ring in projected]
    return shapes


def _national_pixels(outline: list, size: Tuple[int, int]) -> list:
    """[lon, lat] points as pixels on a national-view canvas."""
    scale = (2 ** _NATIONAL_ZOOM) * _RV_TILE_SIZE
    cx, cy = _merc_xy(_NATIONAL_LAT, _NATIONAL_LON, scale)
    pixels = [_merc_xy(lat, lon, scale) for lon, lat in outline]
    return [(x - cx + size[0] / 2.0, y - cy + size[1] / 2.0) for x, y in pixels]


def _cuba_ring(size: Tuple[int, int]) -> list:
    """Cuba's main island as a pixel ring on a national-view canvas."""
    with open(_CUBA_FILE) as f:
        return _national_pixels(json.load(f)["outline_lon_lat"], size)


def _neighbor_rings(size: Tuple[int, int]) -> Dict[str, list]:
    with open(_NEIGHBORS_FILE) as f:
        data = json.load(f)
    return {name: [_national_pixels(ring, size) for ring in data[name]]
            for name in ("canada", "mexico", "bahamas", "florida_keys")}


def _draw_state_outlines(img: Image.Image) -> None:
    """Draw the lower 48, Canada, Mexico, Cuba and the islands off Florida (Web Mercator)."""
    draw = ImageDraw.Draw(img)
    rings = [ring for state in _national_state_rings(img.size).values() for ring in state]
    neighbors = _neighbor_rings(img.size)
    outlined = neighbors["canada"] + neighbors["mexico"] + neighbors["bahamas"]
    for pts in rings + [_cuba_ring(img.size)] + outlined:
        draw.line(pts + [pts[0]], fill=(0, 0, 0), width=1)
    for pts in neighbors["florida_keys"]:  # too small to read as outlines
        draw.polygon(pts, fill=(0, 0, 0), outline=(0, 0, 0))


def _draw_national_fronts(base: Image.Image, fronts: list) -> None:
    """Draw analyzed fronts, given in latitude and longitude, on a national-view canvas."""
    scale = (2 ** _NATIONAL_ZOOM) * _RV_TILE_SIZE
    cx, cy = _merc_xy(_NATIONAL_LAT, _NATIONAL_LON, scale)
    left, top = cx - base.width / 2.0, cy - base.height / 2.0
    draw = ImageDraw.Draw(base)
    for kind, points in fronts:
        pixels = [_merc_xy(lat, lon, scale) for lat, lon in points]
        draw_front(draw, kind, [(x - left, y - top) for x, y in pixels])


# The fronts key's usual spot: in the Atlantic, beside New York.
_FRONT_KEY_AT = (692, 156)


def _draw_front_key(canvas: Image.Image, fronts: list, wet: np.ndarray, config: dict,
                    taken: np.ndarray) -> None:
    """List the front types on the map. Like other text, it never covers the US or radar."""
    kinds = [k for k in FRONT_STYLES if any(front[0] == k for front in fronts)]
    if not kinds:
        return
    layer = _overlay_layer(canvas.size)
    draw = ImageDraw.Draw(layer)
    draw.fontmode = "1"
    draw_key(draw, kinds, *_FRONT_KEY_AT, get_font(14, bold=True, config=config),
             get_font(18, bold=True, config=config))
    height, width = wet.shape
    if not _place_overlay(canvas, layer, wet, taken, protected=_us_land((width, height))):
        logger.info("National radar: no clear spot for the fronts key")


# A state is quiet when no more than this share of it has echo on screen.
_QUIET_STATE_MAX_WET = 0.005
# The fun-fact card sits in the Atlantic, in the map's lower right.
_FACT_BOX_W, _FACT_BOX_H = 154, 170


def _quiet_states(wet: np.ndarray) -> List[str]:
    """Postal codes of states with a fact and (almost) no echo, in `wet`'s pixels."""
    height, width = wet.shape
    quiet = []
    for postal, rings in sorted(_national_state_rings((width, height)).items()):
        if postal not in STATE_FACTS:
            continue
        mask = Image.new("1", (width, height), 0)
        for pts in rings:
            ImageDraw.Draw(mask).polygon(pts, fill=1)
        inside = np.array(mask, dtype=bool)
        if inside.any() and wet[inside].mean() <= _QUIET_STATE_MAX_WET:
            quiet.append(postal)
    return quiet


def _wrap_text(draw: ImageDraw.ImageDraw, text: str, font, width: int) -> List[str]:
    lines: List[str] = []
    for word in text.split():
        if lines and draw.textlength(f"{lines[-1]} {word}", font=font) <= width:
            lines[-1] += f" {word}"
        else:
            lines.append(word)
    return lines


def _map_ink(canvas: Image.Image, height: int,
             taken: Optional[np.ndarray] = None) -> np.ndarray:
    """Map pixels already in use, including the white behind placed text (`taken`)."""
    ink = (np.array(canvas)[:height] != 255).any(axis=-1)
    return ink if taken is None else ink | taken


# A text block is drawn on its own layer of this unused color, so that exactly the
# pixels it paints can be measured against the radar before it goes on the map.
_NO_PAINT = (1, 2, 3)
_OVERLAY_MAX_WET = 40     # echo pixels a text block may cover: stray specks only
_OVERLAY_BUSY_INK = 250   # more map linework than this under a block: look for a calmer spot
_OVERLAY_MAX_LAND = 40    # US pixels a block may cover: a touch of the border at most


def _us_land(size: Tuple[int, int]) -> np.ndarray:
    """Mask of the lower 48 on a national-view canvas: text blocks stay off it."""
    mask = Image.new("1", size, 0)
    draw = ImageDraw.Draw(mask)
    for rings in _national_state_rings(size).values():
        for pts in rings:
            draw.polygon(pts, fill=1)
    return np.array(mask, dtype=bool)


def _overlay_layer(size: Tuple[int, int]) -> Image.Image:
    return Image.new("RGB", size, _NO_PAINT)


def _place_overlay(canvas: Image.Image, layer: Image.Image, wet: np.ndarray,
                   taken: np.ndarray, protected: Optional[np.ndarray] = None) -> bool:
    """Put a text block where it covers no radar and no other block.

    Stays where it was drawn if that is clear. Otherwise it searches the whole
    map, favoring spots close to there with little linework underneath. Marks the
    block's pixels in `taken`. False, drawing nothing, if every spot would hide
    radar or cover `protected` pixels. Canada, Mexico and water are fair game.
    """
    height, width = wet.shape
    pixels = np.array(layer)[:height]
    ys, xs = np.nonzero((pixels != _NO_PAINT).any(axis=-1))
    if not len(xs):
        return False
    x0, y0 = int(xs.min()), int(ys.min())
    w, h = int(xs.max()) - x0 + 1, int(ys.max()) - y0 + 1
    lines = (np.array(canvas)[:height] != 255).any(axis=-1) & ~wet
    grid = [(x, y) for y in [*range(2, height - h - 2, 10), height - h - 2]
            for x in [*range(3, width - w - 2, 10), width - w - 2] if x >= 0 and y >= 0]
    grid.sort(key=lambda spot: math.hypot(spot[0] - x0, spot[1] - y0))
    best = None  # (score, rows, cols)
    for x, y in [(x0, y0)] + grid:
        distance = math.hypot(x - x0, y - y0)
        if best and distance * 0.5 >= best[0]:
            break  # everything farther away scores worse
        rows, cols = ys + (y - y0), xs + (x - x0)
        if wet[rows, cols].sum() > _OVERLAY_MAX_WET or taken[rows, cols].any():
            continue
        if protected is not None and protected[rows, cols].sum() > _OVERLAY_MAX_LAND:
            continue
        busy = int(lines[rows, cols].sum())
        at_home = distance == 0 and busy <= _OVERLAY_BUSY_INK
        score = 0 if at_home else busy + distance * 0.5
        if best is None or score < best[0]:
            best = (score, rows, cols)
    if best is None:
        return False
    _, rows, cols = best
    out = np.array(canvas)
    out[rows, cols] = pixels[ys, xs]
    canvas.paste(Image.fromarray(out, "RGB"))
    taken[rows, cols] = True
    return True


def _fill_state(canvas: Image.Image, rings: list, height: int) -> None:
    """Color a state black, leaving radar echo, fronts and other ink on top."""
    mask = Image.new("1", (canvas.width, height), 0)
    for pts in rings:
        ImageDraw.Draw(mask).polygon(pts, fill=1)
    pixels = np.array(canvas)
    blank = (pixels[:height] == 255).all(axis=-1)
    pixels[:height][np.array(mask, dtype=bool) & blank] = 0
    canvas.paste(Image.fromarray(pixels, "RGB"))


def _draw_state_fact(canvas: Image.Image, wet: np.ndarray, config: dict, now: float,
                     taken: Optional[np.ndarray] = None
                     ) -> Optional[Tuple[str, Optional[Tuple[int, int]]]]:
    """Fill in one rain-free state and show a fact about it. Changes every hour.

    The text goes where it hides no radar (see `_place_overlay`); with no such
    spot, neither the fact nor the filled state is drawn. Returns (postal, where
    its temperature fits or None), or None if nothing was drawn.
    """
    if not config.get("national_state_facts", True):
        return None
    quiet = _quiet_states(wet)
    if not quiet:
        return None
    height = wet.shape[0]
    if taken is None:
        taken = np.zeros(wet.shape, dtype=bool)
    shapes = _national_state_rings((wet.shape[1], height))
    ink = _map_ink(canvas, height, taken)
    spots = {p: _temp_spot(shapes[p], ink) for p in quiet}
    # Prefer states big and clear enough to hold their temperature.
    choices = [p for p in quiet if spots[p]] or quiet
    # A stride that shares no factor with likely list lengths hops around the map.
    postal = choices[(int(now // 3600) * 7) % len(choices)]
    name, fact = STATE_FACTS[postal]
    white, black = (255, 255, 255), (0, 0, 0)
    layer = _overlay_layer(canvas.size)
    draw = ImageDraw.Draw(layer)
    draw.fontmode = "1"

    left, top = canvas.width - _FACT_BOX_W - 2, wet.shape[0] - _FACT_BOX_H - 3
    # A centered stack: the state, then the fact.
    text_w = _FACT_BOX_W - 8
    for size in range(21, 11, -1):
        name_font = get_font(size, bold=True, config=config)
        if draw.textlength(name, font=name_font) <= text_w:
            break
    name_top, fact_top = 14, 52  # offsets from the top of the box
    for size in range(16, 9, -1):
        font = get_font(size, bold=True, config=config)
        line_h = size + 4
        # Narrow the wrap while the line count holds, so no word is left on its own.
        lines = _wrap_text(draw, fact, font, text_w)
        for width in range(text_w - 4, text_w // 2, -4):
            narrower = _wrap_text(draw, fact, font, width)
            if len(narrower) > len(lines):
                break
            lines = narrower
        if (len(lines) * line_h <= _FACT_BOX_H - fact_top
                and all(draw.textlength(line, font=font) <= text_w for line in lines)):
            break
    middle = left + _FACT_BOX_W // 2
    stack = [(top + name_top, name, name_font)] + [
        (top + fact_top + i * line_h, line, font) for i, line in enumerate(lines)]
    # White only behind the words, so the islands below them stay on the map.
    for y, text, text_font in stack:
        bb = draw.textbbox((middle, y), text, font=text_font, anchor="ma")
        draw.rectangle((bb[0] - 3, bb[1] - 3, bb[2] + 2, bb[3] + 2), fill=white)
    for y, text, text_font in stack:
        draw.text((middle, y), text, fill=black, font=text_font, anchor="ma")

    state = Image.new("1", (canvas.width, height), 0)
    for pts in shapes[postal]:
        ImageDraw.Draw(state).polygon(pts, fill=1)
    blocked = taken | np.array(state, dtype=bool)  # never over the state it describes
    before = blocked.copy()
    if not _place_overlay(canvas, layer, wet, blocked,
                          protected=_us_land((canvas.width, height))):
        return None
    taken |= blocked & ~before
    _fill_state(canvas, shapes[postal], height)
    # The text may have moved, or the spot may now be under it.
    return postal, _temp_spot(shapes[postal], (wet | taken))


def _temp_spot(rings: list, ink: np.ndarray) -> Optional[Tuple[int, int]]:
    """Where a temperature fits in a state: the clear spot nearest its middle, or None.

    `ink` marks pixels already in use (state lines, echo, arrows, text blocks).
    """
    height, width = ink.shape
    mask = Image.new("1", (width, height), 0)
    ImageDraw.Draw(mask).polygon(max(rings, key=len), fill=1)
    inside = np.array(mask, dtype=bool)
    ys, xs = np.nonzero(inside)
    if not len(xs):
        return None
    cx, cy = xs.mean(), ys.mean()
    distance = (xs - cx) ** 2 + (ys - cy) ** 2
    for i in np.argsort(distance):
        if distance[i] > 24 ** 2:  # farther out it reads as the neighbor's
            return None
        x, y = int(xs[i]), int(ys[i])
        if 13 <= x < width - 13 and 8 <= y < height - 8:
            area = (slice(y - 8, y + 9), slice(x - 13, x + 14))
            if inside[area].all() and not ink[area].any():
                return x, y
    return None


def _draw_state_temps(canvas: Image.Image, wet: np.ndarray, config: dict, headers: dict,
                      featured: Optional[Tuple[str, Optional[Tuple[int, int]]]] = None,
                      taken: Optional[np.ndarray] = None) -> None:
    """Write the current temperature inside each rain-free state with room for it.

    The featured (filled-in) state's temperature is written in white.
    """
    if not config.get("national_state_temps", True):
        return
    height, width = wet.shape
    ink = _map_ink(canvas, height, taken)
    shapes = _national_state_rings((width, height))
    skip = featured[0] if featured else None
    spots = [spot for postal in _quiet_states(wet)
             if postal != skip and (spot := _temp_spot(shapes[postal], ink))]
    filled = featured[1] if featured else None
    if filled:
        spots.append(filled)  # last, so it can be told apart below
    if not spots:
        return
    scale = (2 ** _NATIONAL_ZOOM) * _RV_TILE_SIZE
    cx, cy = _merc_xy(_NATIONAL_LAT, _NATIONAL_LON, scale)
    points = [_merc_latlon(cx + x - width / 2.0, cy + y - height / 2.0, scale) for x, y in spots]
    try:
        resp = requests.get(
            "https://api.open-meteo.com/v1/forecast",
            params={"latitude": ",".join(f"{lat:.2f}" for lat, _ in points),
                    "longitude": ",".join(f"{lon:.2f}" for _, lon in points),
                    "current": "temperature_2m", "temperature_unit": "fahrenheit"},
            headers=headers, timeout=10)
        resp.raise_for_status()
        data = resp.json()
        data = data if isinstance(data, list) else [data]  # one point isn't wrapped
        if len(data) != len(spots):
            return
    except Exception as e:
        logger.warning("State temperatures unavailable: %s", e)
        return
    draw = ImageDraw.Draw(canvas)
    draw.fontmode = "1"
    font = get_font(15, bold=True, config=config)
    for i, (spot, item) in enumerate(zip(spots, data)):
        on_fill = bool(filled) and i == len(spots) - 1
        try:
            text = f"{round(item['current']['temperature_2m'])}°"
        except (KeyError, TypeError):
            continue
        draw.text(spot, text, fill=(255, 255, 255) if on_fill else (0, 0, 0), font=font,
                  anchor="mm")


# Storms barely move between neighboring frames at this zoom, so motion is tracked
# against a frame about an hour older, over blocks big enough to hold a whole system.
_NATIONAL_MOTION_GAP_S = 3600
_NATIONAL_BLOCK = 130        # px; one arrow at most per block
_NATIONAL_MIN_WET = 250      # echo pixels a block needs before it gets an arrow
_NATIONAL_SEARCH = 18        # px; largest shift tried in either direction
_NATIONAL_MIN_MATCH = 0.5    # correlation below this is too weak to trust


def _national_motion(before: np.ndarray, now: np.ndarray) -> List[Tuple[int, int, Optional[tuple]]]:
    """(x, y, direction) for each block with enough echo. `direction` is a unit
    (x, y), or None where the radar movement isn't clear.

    `before` and `now` are 2-D echo masks. Each block of `now` is slid over
    `before` to find the shift that correlates best.
    """
    reach, size = _NATIONAL_SEARCH, _NATIONAL_BLOCK
    padded = np.pad(before.astype(np.float32), reach)
    arrows = []
    for top in range(0, now.shape[0], size):
        for left in range(0, now.shape[1], size):
            block = now[top:top + size, left:left + size].astype(np.float32)
            if block.sum() < _NATIONAL_MIN_WET or block.std() == 0:
                continue
            h, w = block.shape
            a = block - block.mean()
            windows = np.lib.stride_tricks.sliding_window_view(
                padded[top:top + h + 2 * reach, left:left + w + 2 * reach], (h, w))
            scores = np.full(windows.shape[:2], -1.0)
            for row in range(windows.shape[0]):
                shifted = windows[row] - windows[row].mean(axis=(1, 2), keepdims=True)
                norm = np.sqrt((shifted ** 2).sum(axis=(1, 2)) * (a ** 2).sum())
                np.divide((shifted * a).sum(axis=(1, 2)), norm, out=scores[row], where=norm > 0)
            row, col = np.unravel_index(np.argmax(scores), scores.shape)
            # An earlier position found at offset (col, row) means the echo moved the other way.
            dx, dy = float(reach - col), float(reach - row)
            mag = math.hypot(dx, dy)
            clear = (scores[row, col] >= _NATIONAL_MIN_MATCH and mag >= 2
                     and max(abs(dx), abs(dy)) < reach)
            # Sit the arrow on the echo pixel nearest the block's center of mass.
            ys, xs = np.nonzero(block)
            i = np.argmin((ys - ys.mean()) ** 2 + (xs - xs.mean()) ** 2)
            arrows.append((int(left + xs[i]), int(top + ys[i]),
                           (dx / mag, dy / mag) if clear else None))
    return arrows


def _draw_national_arrows(base: Image.Image, echoes: Image.Image, frame: dict, past: list,
                          geometry, config: dict, headers: dict) -> None:
    """Add storm motion arrows to the full-country view. Skipped if motion can't be read."""
    if not config.get("rainviewer_storm_motion", True) or not frame.get("time"):
        return
    older = [f for f in past if f.get("time") and f["time"] < frame["time"]]
    if not older:
        return
    previous = min(older, key=lambda f: abs(frame["time"] - f["time"] - _NATIONAL_MOTION_GAP_S))
    try:
        tx_min, ty_min, tx_max, ty_max, crop_x, crop_y = geometry
        before = _fetch_rv_frame(
            previous["path"], tx_min, ty_min, tx_max, ty_max, _NATIONAL_ZOOM,
            _RV_TILE_SIZE, config.get("rainviewer_color_scheme", 4), headers,
            crop_x, crop_y, base.width, base.height, strict=True)
        # Track only echo that gets ink, so no arrow points at blank map.
        masks = [np.array(_visible_echo(f).getchannel("A")) > 0 for f in (before, echoes)]
        draw = ImageDraw.Draw(base)
        blocks = _national_motion(*masks)
        winds = _winds_for_pixels([(x, y) for x, y, _ in blocks], base.size,
                                  _NATIONAL_LAT, _NATIONAL_LON, _NATIONAL_ZOOM, headers)
        for (x, y, radar), wind in zip(blocks, winds):
            direction, _ = _steer(radar, wind)
            if direction is None:
                continue
            ux, uy = direction
            x = min(max(x, 14), base.width - 15)
            y = min(max(y, 14), base.height - 15)
            _draw_emoji_arrow(draw, x, y, ux, uy, (255, 255, 255), size=28)
            _draw_emoji_arrow(draw, x, y, ux, uy, (0, 0, 0), size=22)
    except Exception as e:  # arrows are an extra; never lose the map over them
        logger.warning("National radar: storm arrows skipped: %s", e)


# The card sits in the map's bottom-left corner, which is Pacific and Mexico.
_NATIONAL_CARD_W, _NATIONAL_CARD_H = 280, 125
# The block reaches this far into the bottom strip, whose text sits lower to make room.
_NATIONAL_DIP, _NATIONAL_STRIP_TEXT_DROP = 13, 5


def _draw_national_card(canvas: Image.Image, conditions: Optional[Dict[str, Any]],
                        config: dict, map_bottom: int) -> None:
    """Home temperature and garage status, large enough to read on the US view."""
    white, black = (255, 255, 255), (0, 0, 0)
    top = map_bottom - _NATIONAL_CARD_H - 3 + _NATIONAL_DIP
    box = (3, top, 3 + _NATIONAL_CARD_W, top + _NATIONAL_CARD_H)
    garages = config.get("parking_inset", True)
    if not conditions and not garages:
        return
    draw = ImageDraw.Draw(canvas)
    draw.fontmode = "1"  # hard-edged text: nothing grey ever reaches the panel

    def clear(area):  # white only behind what is drawn, so state lines stay whole
        draw.rectangle(area, fill=white)

    if conditions:
        # Says whose weather this is; it sits just above the block, over open ocean.
        label_font = get_font(21, bold=True, config=config)
        label_at = (box[0] + 8, top + 1)  # high enough that a comma's tail clears the temperature
        place = (config.get("forecast_location") or {}).get("name") or "Home"
        bb = draw.textbbox(label_at, place, font=label_font, anchor="ls")
        clear((box[0], bb[1] - 3, bb[2] + 4, max(bb[3], top + 6)))  # no gap above the temperature
        draw.text(label_at, place, fill=black, font=label_font, anchor="ls")
        temp = f"{conditions['temp']}°"
        temp_font = get_font(74, bold=True, config=config)
        ink = draw.textbbox((0, 0), temp, font=temp_font)
        temp_right = box[0] + 8 + ink[2] - ink[0]
        clear((box[0], top + 6, temp_right + 4, top + 14 + ink[3] - ink[1]))
        draw.text((box[0] + 8 - ink[0], top + 10 - ink[1]), temp, fill=black, font=temp_font)
        text_x = temp_right + 10
        lines = (conditions["weather_desc"],
                 f"H {conditions['high_today']}°  L {conditions['low_today']}°")
        for i, line in enumerate(lines):
            for size in range(24, 11, -1):  # each line as large as fits beside the temperature
                font = get_font(size, bold=True, config=config)
                if draw.textlength(line, font=font) <= box[2] - 2 - text_x:
                    break
            while line and draw.textlength(line, font=font) > box[2] - 2 - text_x:
                line = line[:-1]
            y = top + 16 + i * 29
            bb = draw.textbbox((text_x, y), line, font=font)
            clear((bb[0] - 3, bb[1] - 3, bb[2] + 2, bb[3] + 3))
            draw.text((text_x, y), line, fill=black, font=font)
    if garages:
        clear((box[0], top + 76, box[2], box[3] - 1))
        _draw_parking_bars(canvas, config, box[0], _NATIONAL_CARD_W, top + 77, reserve_below=0,
                           rounded=True)


def _map_below_strip(size: Tuple[int, int], frame: dict, fronts: list, config: dict,
                     headers: dict) -> Image.Image:
    """The part of the national map that continues behind the bottom strip.

    `size` is the whole screen. Returns its bottom `_LEGEND_H` rows, lined up with
    the main map above: outlines and fronts, with radar over them when available.
    """
    width, height = size
    map_h = height - _LEGEND_H
    # Maps are centered on their own middle, so making this one two strips taller
    # than the main map puts the strip's rows at its very bottom.
    tall_h = map_h + 2 * _LEGEND_H
    tall = Image.new("RGB", (width, tall_h), (255, 255, 255))
    _draw_state_outlines(tall)
    _draw_national_fronts(tall, fronts)
    try:
        tx_min, ty_min, tx_max, ty_max, crop_x, crop_y = _rv_tile_geometry(
            _NATIONAL_LAT, _NATIONAL_LON, _NATIONAL_ZOOM, width, tall_h, _RV_TILE_SIZE)
        echoes = _fetch_rv_frame(
            frame["path"], tx_min, ty_min, tx_max, ty_max, _NATIONAL_ZOOM, _RV_TILE_SIZE,
            config.get("rainviewer_color_scheme", 4), headers, crop_x, crop_y,
            width, tall_h, strict=True)
        flat = Image.new("RGBA", echoes.size, (255, 255, 255, 255))
        flat.alpha_composite(echoes)
        colored = _remap_radar_seven_color(flat.convert("RGB"))
        wet = (np.array(colored) != 255).any(axis=2)
        tall.paste(colored, (0, 0), Image.fromarray(wet.astype(np.uint8) * 255))
    except _RVTileError as e:
        logger.warning("National radar: no echo behind the bottom strip: %s", e)
    return tall.crop((0, tall_h - _LEGEND_H, width, tall_h))


def _extend_map_down(canvas: Image.Image, below: Image.Image, taken: np.ndarray) -> None:
    """Show `below` through the bottom strip, keeping clear of its text and color scale.

    `taken` marks pixels, from the top of the screen, already used by a text block.
    """
    top = canvas.height - _LEGEND_H
    strip = canvas.crop((0, top, canvas.width, canvas.height))
    ink = Image.fromarray((np.array(strip) != 255).any(axis=2).astype(np.uint8) * 255)
    keep_out = np.array(ink.filter(ImageFilter.MaxFilter(7))) > 0  # a white halo
    scale_x = canvas.width - len(_SCALE_LABELS) * _SCALE_CELL_W - 6
    keep_out[:, scale_x - 4:] = True  # the color scale stays on solid white
    rows = taken.shape[0] - top
    if rows > 0:
        keep_out[:rows] |= taken[top:]
    pixels = np.array(strip)
    pixels[~keep_out] = np.array(below)[~keep_out]
    canvas.paste(Image.fromarray(pixels, "RGB"), (0, top))


def _render_national_radar(config: dict, headers: dict, output_path: str) -> bool:
    """Render the full-country radar to `output_path`. False if radar is unavailable."""
    width = config.get("width", 800)
    height = config.get("height", 480)
    radar_h = height - _LEGEND_H
    try:
        resp = requests.get("https://api.rainviewer.com/public/weather-maps.json",
                            headers=headers, timeout=10)
        resp.raise_for_status()
        past = resp.json().get("radar", {}).get("past", [])
    except Exception as e:
        logger.warning("National radar: RainViewer API failed: %s", e)
        return False
    geometry = _rv_tile_geometry(_NATIONAL_LAT, _NATIONAL_LON, _NATIONAL_ZOOM,
                                 width, radar_h, _RV_TILE_SIZE)
    tx_min, ty_min, tx_max, ty_max, crop_x, crop_y = geometry
    for frame in reversed(past[-_RV_FRAME_FALLBACKS:]):
        try:
            echoes = _fetch_rv_frame(
                frame["path"], tx_min, ty_min, tx_max, ty_max, _NATIONAL_ZOOM,
                _RV_TILE_SIZE, config.get("rainviewer_color_scheme", 4), headers,
                crop_x, crop_y, width, radar_h, strict=True)
        except _RVTileError:
            continue
        break
    else:
        logger.warning("National radar: no complete frame available")
        return False

    flat = Image.new("RGBA", echoes.size, (255, 255, 255, 255))
    flat.alpha_composite(echoes)
    colored = _remap_radar_seven_color(flat.convert("RGB"))
    # Borders go underneath so precipitation is never hidden by linework.
    base = Image.new("RGB", echoes.size, (255, 255, 255))
    _draw_state_outlines(base)
    fronts = fetch_fronts(headers) if config.get("national_fronts", True) else []
    _draw_national_fronts(base, fronts)  # under the radar, so they never hide it
    wet = (np.array(colored) != 255).any(axis=2)
    base.paste(colored, (0, 0), Image.fromarray(wet.astype(np.uint8) * 255))
    # The US view only runs when it's quiet near home, so its arrows are off by default.
    if config.get("national_radar_arrows", False):
        _draw_national_arrows(base, echoes, frame, past, geometry, config, headers)

    canvas = Image.new("RGB", (width, height), (255, 255, 255))
    canvas.paste(base, (0, 0))
    info = []
    if frame.get("time"):
        info.append(_dt.fromtimestamp(frame["time"]).strftime("Radar: %-I:%M %p"))
    loc = config.get("forecast_location", {})
    lat, lon = loc.get("latitude"), loc.get("longitude")
    conditions = (fetch_current_conditions(lat, lon, headers)
                  if lat is not None and lon is not None else None)
    # The bottom strip goes on first: the home block reaches a little way into it.
    # The card already shows the first two items (temperature, high and low).
    _draw_seven_color_legend(canvas, frame.get("time"), "US", config, divider=False,
                             text_drop=_NATIONAL_STRIP_TEXT_DROP,
                             info_lines=info + _weather_info_items(config, headers)[2:])
    # Text never hides radar: each block moves to a clear spot, or is left off.
    reach = radar_h + _NATIONAL_DIP - 3
    wet_below = np.zeros((reach, width), dtype=bool)
    wet_below[:radar_h] = wet
    taken_below = np.zeros((reach, width), dtype=bool)
    taken_below[radar_h:, _NATIONAL_CARD_W + 10:] = True  # the strip's keys
    card = _overlay_layer(canvas.size)
    _draw_national_card(card, conditions, config, radar_h)
    land_below = np.zeros_like(wet_below)
    land_below[:radar_h] = _us_land((width, radar_h))
    if not _place_overlay(canvas, card, wet_below, taken_below, protected=land_below):
        logger.info("National radar: no clear spot for the home conditions")
    taken = taken_below[:radar_h].copy()
    _draw_front_key(canvas, fronts, wet, config, taken)
    featured = _draw_state_fact(canvas, wet, config, time.time(), taken=taken)
    _draw_state_temps(canvas, wet, config, headers, featured=featured,
                      taken=taken)  # last, to avoid everything else
    _extend_map_down(canvas, _map_below_strip((width, height), frame, fronts, config, headers),
                     taken_below[:, :] & (np.arange(width) < _NATIONAL_CARD_W + 10))
    canvas.save(output_path, format="bmp")
    logger.info("Saved national radar to %s", output_path)
    return True


# SPC's outlook colors (risk 1 to 5) as the panel's inks, by the quantizer's rule.
_SPC_RISK_COLORS = [(124, 205, 124), (246, 246, 0), (230, 153, 0), (255, 0, 0), (255, 0, 255)]


def _nearest_ink(rgb: Tuple[int, int, int]) -> Tuple[int, int, int]:
    inks = [(255, 0, 0), (0, 255, 0), (0, 0, 255), (255, 255, 0), (255, 128, 0), (0, 0, 0)]
    return min(inks, key=lambda ink: sum((a - b) ** 2 for a, b in zip(ink, rgb)))


def _render_sitrep_map(config: dict, headers: dict, output_path: str) -> bool:
    """Render the NWS SitRep's severe-weather outlook map to `output_path`.

    Fills the screen: the map across the full width, aligned to the top so its own
    title and valid time show and its logo and key (at the bottom) are cropped off, over
    a bottom strip like the normal screen's with the risk key and current conditions.
    False when there is no fresh severe-weather page, so the caller falls back to the
    US view.
    """
    url = config.get("sitrep_url")
    if not url:
        return False
    sitrep = fetch_severe_map(url, headers, float(config.get("sitrep_max_age_hours", 36)))
    if sitrep is None:
        return False
    width, height = config.get("width", 800), config.get("height", 480)
    map_h = height - _LEGEND_H
    picture = sitrep["map"]
    scale = max(width / picture.width, map_h / picture.height)  # cover the whole area
    picture = picture.resize((round(picture.width * scale), round(picture.height * scale)), Image.LANCZOS)
    left_cut = (picture.width - width) // 2
    raw = Image.new("RGB", (width, height), (255, 255, 255))
    raw.paste(picture.crop((left_cut, 0, left_cut + width, map_h)), (0, 0))
    raw_path = os.path.splitext(output_path)[0] + "_sitrep_raw.bmp"
    raw.save(raw_path)
    quantize_to_seven_colors(raw_path, output_path, config.get("more_colors", False), threshold=75)
    os.remove(raw_path)

    # Text goes on after quantizing, in pure colors, so it stays crisp.
    canvas = Image.open(output_path).convert("RGB")
    draw = ImageDraw.Draw(canvas)
    BLACK, WHITE = (0, 0, 0), (255, 255, 255)

    # Bottom strip: the risk key (the picture's own key is cropped away), then conditions.
    y0 = height - _LEGEND_H
    draw.rectangle([(0, y0), (width - 1, height - 1)], fill=WHITE)
    draw.line([(0, y0), (width - 1, y0)], fill=BLACK, width=1)
    key_font = get_font(14, bold=True, config=config)
    key_label_w = draw.textlength("Risk", font=key_font)
    key_w = 8 + key_label_w + 8 + 28 * len(_SPC_RISK_COLORS)
    items = _weather_info_items(config, headers)
    left, gap = key_w + 14, 14
    while items:
        for size in range(15, 11, -1):
            font = get_font(size, bold=True, config=config)
            need = sum(draw.textlength(t, font=font) for t in items) + gap * (len(items) - 1)
            if need <= width - 8 - left:
                break
        else:
            items = items[:-1]  # drop the least important and try again
            continue
        break
    for text in items:
        draw.text((left, y0 + _LEGEND_H // 2), text, fill=BLACK, font=font, anchor="lm")
        left += draw.textlength(text, font=font) + gap
    draw.text((8, y0 + _LEGEND_H // 2), "Risk", fill=BLACK, font=key_font, anchor="lm")
    _snap_region_2color(canvas, (0, y0 + 1, width, height), WHITE, BLACK)
    # Swatches last: their inks must not be snapped to black and white.
    x = 8 + key_label_w + 8
    for level, spc in enumerate(_SPC_RISK_COLORS, start=1):
        ink = _nearest_ink(spc)
        draw.rectangle([(x, y0 + 7), (x + 22, y0 + _LEGEND_H - 8)], fill=ink, outline=BLACK, width=1)
        digit = WHITE if ink in ((0, 255, 0), (255, 0, 0), (0, 0, 255), (0, 0, 0)) else BLACK
        draw.text((x + 11, y0 + _LEGEND_H // 2), str(level), anchor="mm", font=key_font, fill=digit)
        _snap_region_2color(canvas, (int(x) + 1, y0 + 8, int(x) + 22, y0 + _LEGEND_H - 8), ink, digit)
        x += 28
    canvas.save(output_path, format="bmp")
    logger.info("Saved SitRep severe map to %s", output_path)
    return True


_VIEW_AGE_SLACK = 120  # s; so a push finishing after its cron tick doesn't slip a whole run
_US_TURN_S = 720       # the US view lasts one scheduled run (cron: every 12 minutes)


def _hour_is_up(shown: dict, now: float, hold_s: float) -> bool:
    return hold_s > 0 and now - shown.get("ts", 0) >= hold_s - _VIEW_AGE_SLACK


def view_change_reason(shown: dict, new: dict, max_age: float = 0) -> Optional[str]:
    """Why the panel needs redrawing, or None to leave it alone.

    Active weather redraws on every run. Quiet weather redraws to start and end the
    US view's turn, and otherwise once per `max_age`.
    `shown` describes what is on the panel now.
    """
    if not new.get("quiet"):
        return "active weather"
    if not shown.get("quiet"):
        return "weather cleared"
    if new.get("national"):
        return "US view's turn"
    if shown.get("national"):
        return "back to the local view"
    if _hour_is_up(shown, new.get("ts", 0), max_age):
        return "hourly refresh"
    return None


def _national_radar_due(config: dict, shown: Optional[dict], now: float, quiet: bool) -> bool:
    """True when quiet, and the local view has had its share of the hour.

    Each quiet hour is the local view, then one run of the US view. `shown` is
    what is on the panel.
    """
    if not config.get("national_radar_when_quiet", False) or not quiet:
        return False
    if not shown or not shown.get("quiet") or shown.get("national"):
        return False
    hold_s = float(config.get("unchanged_refresh_seconds", 3600))
    return _hour_is_up(shown, now, hold_s - _US_TURN_S)


def generate_weather_image(config, alert=None):
    radar_folder = "radar"
    os.makedirs(radar_folder, exist_ok=True)

    width = config.get("width", 800)
    height = config.get("height", 480)
    background_color = config.get("background_color_weather", "white")
    station = config.get("station", {}).get("name", "KTYX")
    location = config.get("station", {}).get("location", "Unknown Location")

    output_path = config.get("output_path") or os.path.join(radar_folder, f"eink_display_{station}.bmp")
    quantized_output_path = config.get("quantized_path") or os.path.join(radar_folder, f"eink_quantized_display_{station}.bmp")

    final_img = Image.new("RGB", (width, height), color=background_color)

    headers = _RADAR_HEADERS

    radar_mode = _resolve_radar_mode(config, headers)
    radar_source = config.get("radar_source", "rainviewer").lower()
    if radar_source not in ("ridge", "rainviewer"):
        radar_source = "rainviewer"  # includes the retired "alternate" setting
    if radar_mode == "seven_color":
        # The full-screen layout is built from RainViewer tiles (pre-sized to the
        # canvas, never stretched); the NWS GIF can't fill it without distortion.
        radar_source = "rainviewer"
    # The normal view's QR code (see panel_qr_radar): the station's radar, whichever
    # source the map itself is drawn from.
    if config.get("url_qr_loop", True):
        radar_url_qr = f"https://radar.weather.gov/ridge/standard/{station}_loop.gif"
    else:
        radar_url_qr = f"https://radar.weather.gov/station/{station.lower()}/standard"
    rv_frame_ts = None  # Unix timestamp of the radar frame (RainViewer only)

    # In panel mode with RainViewer, carve out room at the bottom of the radar side
    # for the compact color-key legend (mirrors how seven_color mode already does
    # this). The dBZ legend only makes sense for RainViewer's classified colors, not
    # the raw NWS ridge GIF, so it's gated on radar_source too.
    panel_legend = (
        config.get("panel_legend", True)
        and radar_mode == "panel"
        and radar_source == "rainviewer"
    )
    # seven_color always carries the legend strip; panel mode carries it optionally.
    radar_h = (height - _LEGEND_H) if (panel_legend or radar_mode == "seven_color") else height

    # With a bottom key on screen the radar captions go there, not over the map.
    has_legend = panel_legend or radar_mode == "seven_color"
    radar_info: List = []

    if radar_source == "rainviewer":
        forecast_loc = config.get("forecast_location", {})
        rv_lat = _first_set(config.get("rainviewer_lat"), forecast_loc.get("latitude"))
        rv_lon = _first_set(config.get("rainviewer_lon"), forecast_loc.get("longitude"))
        if rv_lat is None or rv_lon is None:
            logger.error("RainViewer requires lat/lon — set forecast_location or rainviewer_lat/lon")
            radar_img, rv_frame_ts = None, None
        else:
            rv_zoom = config.get("rainviewer_zoom", 7)
            rv_color = config.get("rainviewer_color_scheme", 4)
            # Pre-size to the exact radar canvas so mode scaling is a no-op
            rv_w = width - config.get("panel_width", 280) if radar_mode == "panel" else width
            radar_img, rv_frame_ts = _fetch_rainviewer_image(rv_lat, rv_lon, rv_zoom, rv_w, radar_h, rv_color, headers,
                                                             {**config, "_alert_active": bool(alert)},
                                                             caption_out=radar_info if has_legend else None)
        if radar_img is None:
            logger.error("RainViewer fetch failed — falling back to the NWS %s radar image.", station)
            radar_source = "ridge"
            if radar_mode == "seven_color":
                # The NWS GIF can't fill the screen without stretching; use the panel layout.
                radar_mode = "panel"
            panel_legend = False
            radar_h = height
    if radar_source == "rainviewer":
        # Snap to the exact 7-color e-ink palette here (HSV dBZ-tier classification) rather
        # than relying on quantize_to_seven_colors()'s naive per-pixel nearest-RGB pass below.
        # That naive pass scatters anti-aliased pixels (e.g. the radar caption text)
        # across mismatched palette colors, turning legible text into speckled noise.
        # This is also exactly what seven_color mode wants, so that branch reuses it
        # rather than fetching and remapping the whole composite a second time.
        radar_img = _remap_radar_seven_color(radar_img)
        if rv_frame_ts:
            _rv_state_path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "radar", "rv_frame_state.json")
            try:
                with open(_rv_state_path, "w") as _f:
                    import json as _json
                    _json.dump({"frame_ts": rv_frame_ts}, _f)
            except OSError:
                pass
    if radar_source == "ridge":
        radar_url = f"https://radar.weather.gov/ridge/standard/{station}_0.gif"

        response = _fetch_radar_image(radar_url, headers)
        if response is None:
            logger.error("Radar image could not be fetched — using last cached result.")
            return None, False, None

        content_type = response.headers.get("Content-Type", "")
        if "image" not in content_type:
            logger.error("Unexpected content type: %s", content_type)
            return None, False, None

        radar_img = _blacken_ridge_roads(Image.open(io.BytesIO(response.content)))
    primary_region = None
    # (x_off, y_off, w, h) of the radar area on final_img, for the geo overlays.
    # Every mode fetches RainViewer pre-sized to its radar area, so this region is
    # always an unscaled 1:1 copy of the tile projection.
    overlay_geom = None

    if radar_mode == "crop":
        scale = max(width / radar_img.width, height / radar_img.height)
        new_w = int(radar_img.width * scale)
        new_h = int(radar_img.height * scale)
        scaled_radar = radar_img.resize((new_w, new_h), Image.LANCZOS)
        left = (new_w - width) // 2
        top = (new_h - height) // 2
        processed_radar = scaled_radar.crop((left, top, left + width, top + height))
        overlay_geom = (0, 0, width, height)
    elif radar_mode == "fit":
        # Strip 24px NWS title bar (top) and color legend (bottom) — RIDGE GIF only.
        # A RainViewer composite has neither, so cropping it would discard 48px of
        # real radar (including the baked-in bottom-left caption stack) and
        # letterbox the result.
        if radar_source == "ridge":
            data_radar = radar_img.crop((0, 24, radar_img.width, radar_img.height - 24))
        else:
            data_radar = radar_img
        scale = min(width / data_radar.width, height / data_radar.height)
        new_w = int(data_radar.width * scale)
        new_h = int(data_radar.height * scale)
        processed_radar = data_radar.resize((new_w, new_h), Image.LANCZOS)
        x_offset = (width - new_w) // 2
        y_offset = (height - new_h) // 2
        primary_region = (x_offset, y_offset, x_offset + new_w, y_offset + new_h)
        overlay_geom = (x_offset, y_offset, new_w, new_h)
        final_img.paste(processed_radar, (x_offset, y_offset))
        processed_radar = None
    elif radar_mode == "panel":
        panel_w = config.get("panel_width", 280)
        radar_w = width - panel_w

        header_h = 21

        # Radar fills the radar area (full height, or height minus the legend strip) —
        # max scale fills the canvas, clipping ~1px from sides.
        if radar_source == "ridge":
            # Drop the GIF's 24px title bar and legend; the legend swatches would
            # otherwise be quantized as if they were echo.
            radar_img = radar_img.crop((0, 24, radar_img.width, radar_img.height - 24))
        scale = max(radar_w / radar_img.width, radar_h / radar_img.height)
        rw = int(radar_img.width * scale)
        rh = int(radar_img.height * scale)
        scaled_radar = radar_img.resize((rw, rh), Image.LANCZOS)
        x_off = (radar_w - rw) // 2   # negative = PIL auto-crops the sides
        y_off = (radar_h - rh) // 2
        final_img.paste(scaled_radar, (x_off, y_off))

        if panel_legend:
            _draw_seven_color_legend(final_img, rv_frame_ts, station, config,
                                      x0=0, x1=radar_w, show_station_time=False,
                                      info_lines=radar_info, alert=alert)

        # White panel background (full height on right side)
        draw_tmp = ImageDraw.Draw(final_img)
        draw_tmp.rectangle([(radar_w, 0), (width - 1, height - 1)], fill="white")

        # Fetch & render conditions (content starts below header_h)
        forecast_loc = config.get("forecast_location", {})
        lat = forecast_loc.get("latitude")
        lon = forecast_loc.get("longitude")
        conditions = (fetch_current_conditions(lat, lon, headers)
                      if lat is not None and lon is not None else None)
        if alert:
            panel_qr = _alert_url(config)
        elif config.get('panel_qr_radar', False):
            panel_qr = radar_url_qr
        else:
            panel_qr = None
        keep_boxes = []  # regions the alert recolor must leave alone
        qr_boxes: list = []
        moon_boxes: list = []
        river_boxes: list = []
        river = _river_for_panel(config)
        hourly_start_y = draw_conditions_panel(final_img, conditions, config, radar_w, panel_w, header_h=header_h, qr_url=panel_qr, qr_box_out=qr_boxes,
                                                 moon_out=moon_boxes, qr_plain=not alert,
                                                 river=river, gauge_out=river_boxes)
        keep_boxes.extend(qr_boxes)
        keep_boxes.extend(river_boxes)

        # Snap only the content area (below header) to pure B/W before drawing header text
        panel_bw = final_img.crop((radar_w, header_h, width, height)).convert("L").point(
            lambda px: 255 if px > 128 else 0
        ).convert("RGB")
        final_img.paste(panel_bw, (radar_w, header_h))

        for box in river_boxes:  # colored, so after the snap; kept from the alert recolor
            _draw_river_gauge(final_img, river, box, config)

        # Draw colored hourly UV boxes (and any river/AQI status badge) AFTER
        # snap so their colors survive quantize
        if conditions and hourly_start_y is not None:
            badge_y = _draw_status_badges(final_img, config, radar_w, panel_w, hourly_start_y)
            boxes_y = badge_y
            if config.get("parking_inset", True):
                boxes_y = _draw_parking_bars(final_img, config, radar_w, panel_w, badge_y,
                                             gauge_boxes=keep_boxes, alert=bool(alert))
            _draw_hourly_uv_boxes(final_img, conditions, config, radar_w, panel_w, boxes_y)
            if badge_y > hourly_start_y:  # a badge was drawn; remember where
                keep_boxes.append((radar_w + 8, hourly_start_y, width - 7, badge_y - 2))

        # Alert: turn the panel's white field the alert level's color — red warning,
        # orange watch, green advisory.
        # Runs in normal mode too (no recolor) to clean up the boxes' grey text.
        style = ALERT_LEVELS[alert["level"]] if alert else None
        _snap_panel_bw(final_img, (radar_w + 1, header_h, width, height),
                       alert_bg=style["color"] if style else None, keep_boxes=keep_boxes,
                       alert_fg=style["text"] if style else (255, 255, 255))
        if style:
            for box in qr_boxes:
                _tint_qr(final_img, box, style["color"])
            # The color swap inverts the moon, so redraw its phase for this field.
            for moon in moon_boxes:
                _draw_panel_moon(ImageDraw.Draw(final_img), *moon, shadow=style["color"],
                                 rim=(255, 255, 255))

        # Header bar on the RIGHT panel only — drawn last so snap doesn't erode text
        # Always black, so it stands apart from every alert color on the panel below
        draw_tmp = ImageDraw.Draw(final_img)
        header_color = (0, 0, 0)
        draw_tmp.rectangle([(radar_w, 0), (width - 1, header_h - 1)], fill=header_color)

        # Location + weekday text in the header
        current_station = config['station']['name']
        station_loc = (config['station'].get('location') or
                       config.get("panel_header") or forecast_loc.get("name", ""))
        loc_name = f"{current_station}  {station_loc}" if station_loc else current_station
        weekday = _date.today().strftime("%a")
        hdr_str = f"{loc_name}  {weekday}" if loc_name else weekday
        hdr_font = None
        for path in [
            config.get("bold_font_path", ""),
            "/System/Library/Fonts/Supplemental/DIN Alternate Bold.ttf",
            "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
            config.get("font_path", ""),
        ]:
            if not path:
                continue
            for size in range(20, 9, -1):
                try:
                    f = ImageFont.truetype(path, size)
                    bb = draw_tmp.textbbox((0, 0), hdr_str, font=f)
                    if (bb[2] - bb[0]) <= panel_w - 16 and (bb[3] - bb[1]) <= header_h - 6:
                        hdr_font = f
                        break
                except Exception:
                    break
            if hdr_font:
                break
        if hdr_font is None:
            hdr_font = ImageFont.load_default()
        text_y = _centered_text_y(draw_tmp, hdr_font, header_h)
        draw_tmp.text((radar_w + 8, text_y), hdr_str, fill=(255, 255, 255), font=hdr_font)
        # The header is drawn after the panel B/W snap (so the snap can't erode the
        # text), which leaves its anti-aliased white-on-header-color edges to reach
        # quantize_to_seven_colors() raw — they land on whichever ink is nearest in
        # RGB space, fringing the text orange. Resolve them to the two colors
        # actually in play.
        _snap_region_2color(final_img, (radar_w, 0, width, header_h),
                            header_color, (255, 255, 255))

        # Thin vertical separator (full height). Pure black, not grey: grey is far
        # enough from white to miss the quantizer's white threshold, and white is
        # not a palette entry, so a grey line lands on the nearest ink — orange.
        draw_tmp.line([(radar_w, 0), (radar_w, height - 1)], fill=(0, 0, 0), width=1)

        # Note: the radar frame timestamp is in the bottom key (or, without one,
        # the caption box on the radar) — no separate label needed here.

        primary_region = (0, 0, radar_w, radar_h)
        overlay_geom = (0, 0, radar_w, radar_h)
        processed_radar = None
    elif radar_mode == "seven_color":
        # Full-screen 7-color radar: uses all Waveshare e-ink ink channels.
        # Pixels are classified by precipitation intensity via HSV hue, then
        # remapped to the 7 display colors. A legend strip at the bottom labels
        # each color with its approximate dBZ tier.
        # radar_img was already fetched at width×radar_h and remapped above.
        final_img.paste(radar_img, (0, 0))
        _draw_seven_color_legend(final_img, rv_frame_ts, station, config,
                                  info_lines=radar_info + _weather_info_items(config, headers),
                                  alert=alert)
        primary_region = (0, 0, width, radar_h)
        overlay_geom = (0, 0, width, radar_h)
        processed_radar = None
    else:
        raise ValueError(f"Invalid radar_mode '{radar_mode}'. Use 'crop', 'fit', 'panel', 'full', 'dynamic', or 'seven_color'.")

    if processed_radar is not None:
        final_img.paste(processed_radar, (0, 0))

    # --- Geographic overlays -------------------------------------------------
    # Applied here rather than per-mode so crop/fit get them too, and always after
    # the radar has been pasted and remapped, so the pure red/black/white fills
    # survive to the final quantize. RainViewer only — the tile projection these
    # coordinates assume is not known for the NWS RIDGE GIF.
    if overlay_geom is not None and radar_source == "ridge":
        ox, oy, ow, oh = overlay_geom
        _snap_ridge_greys(final_img, (ox, oy, ox + ow, oy + oh))
    if overlay_geom is not None and radar_source == "rainviewer":
        ox, oy, ow, oh = overlay_geom
        # Optional extras: a bad API payload must not cost the whole radar render.
        try:
            if config.get("radar_alerts_overlay", False):
                _overlay_severe_alerts(final_img, rv_lat, rv_lon, rv_zoom, ow, oh,
                                       headers, x_off=ox, y_off=oy, config=config)
            if config.get("lightning_overlay", False):
                strikes = _fetch_lightning_strikes(
                    rv_lat, rv_lon, headers,
                    config.get("xweather_client_id", ""), config.get("xweather_client_secret", ""),
                )
                _draw_lightning_overlay(final_img, strikes, rv_lat, rv_lon, rv_zoom,
                                        ow, oh, x_off=ox, y_off=oy)
        except Exception as e:
            logger.warning("Radar overlay failed: %s", e)

    old_quant = None
    if os.path.exists(quantized_output_path):
        old_quant = Image.open(quantized_output_path).convert("RGB")

    # In panel mode the conditions panel has its own QR; top-right QR is for crop/fit only.
    if alert and radar_mode != "panel":
        try:
            qr_topright = _crisp_qr(_alert_url(config), 138)
            _banner_h = config.get("alert_banner_height", 21)
            qr_x, qr_y = final_img.width - qr_topright.width - 2, _banner_h + 2
            final_img.paste(qr_topright, (qr_x, qr_y))
            _tint_qr(final_img, (qr_x, qr_y, qr_x + qr_topright.width, qr_y + qr_topright.height),
                     ALERT_LEVELS[alert["level"]]["color"])
        except Exception as e:
            logger.error("Error adding special weather QR code: %s", e)

    draw = ImageDraw.Draw(final_img)

    # --- Alert Banner ---
    if alert:
        alert_banner_height = config.get("alert_banner_height", 21)
        style = ALERT_LEVELS[alert["level"]]
        headline = alert_headline(alert)
        # In panel mode restrict the banner to the radar side so it doesn't overwrite the
        # conditions panel QR code (the panel itself already takes the alert color).
        _banner_right = (width - config.get("panel_width", 280) - 1) if radar_mode == "panel" else (width - 1)
        draw.rectangle([(0, 0), (_banner_right, alert_banner_height - 1)], fill=style["color"])
        for size in range(min(22, alert_banner_height * 3 // 4), 10, -1):
            banner_font = get_font(size, bold=True, config=config)
            if draw.textlength(headline, font=banner_font) <= _banner_right - 16:
                break
        text_y = _centered_text_y(draw, banner_font, alert_banner_height)
        draw.text((8, text_y), headline, fill=style["text"], font=banner_font)
        _snap_region_2color(final_img, (0, 0, _banner_right + 1, alert_banner_height),
                            style["color"], style["text"])
    # --- End Alert Banner ---

    final_img.save(output_path)
    logger.info("Saved final weather image to %s", output_path)

    more_colors = config.get('more_colors', False)
    quantize_to_seven_colors(output_path, quantized_output_path, more_colors, threshold=75)
    new_quant = Image.open(quantized_output_path).convert("RGB")
    if old_quant is not None and images_are_equal(old_quant, new_quant):
        logger.info("Station %s: Quantized image unchanged.", station)
        # Return the (current) path with updated=False: (None, False) is reserved for
        # a failed fetch, which is what triggers the stale banner in generate().
        return quantized_output_path, False, primary_region
    return quantized_output_path, True, primary_region


def calculate_non_bw_percentage(image_path, region=None):
    image = Image.open(image_path).convert("RGB")
    if region:
        image = image.crop(region)
    pixels = list(image.getdata())
    if not pixels:
        return 0.0
    non_bw_count = sum(1 for pixel in pixels if pixel not in [(0, 0, 0), (255, 255, 255)])
    return (non_bw_count / len(pixels)) * 100


def full_station_scan(config, skip_station=None):
    if config.get("radar_source", "rainviewer").lower() != "ridge":
        # RainViewer is a CONUS composite — per-station scanning doesn't apply
        return {}

    # Force "fit" mode during scans — no panel/API calls per station
    saved_mode = config.get("radar_mode")
    config["radar_mode"] = "fit"
    percentages = {}
    alert = get_local_alert(config, _RADAR_HEADERS)
    for station_data in config.get("stations", []):
        station = station_data.get("name")
        if not station or station == skip_station:
            continue
        config["station"] = station_data
        config["output_path"] = os.path.join("radar", f"eink_display_{station}.bmp")
        config["quantized_path"] = os.path.join("radar", f"eink_quantized_display_{station}.bmp")
        path, updated, _ = generate_weather_image(config, alert=alert)
        if path is None and not updated:
            continue
        perc = calculate_non_bw_percentage(config["quantized_path"])
        percentages[station] = perc
        logger.info("Full scan: Station %s -> %.2f%%", station, perc)
    config["radar_mode"] = saved_mode
    return percentages


def update_top5(percentages):
    sorted_stations = sorted(percentages.items(), key=lambda x: x[1], reverse=True)
    top5 = sorted_stations[:5]
    logger.info("Top 5 stations from full scan: %s", top5)
    return top5


def generate(config):
    """Module interface: run the weather radar pipeline and return final display image path."""
    radar_folder = "radar"
    os.makedirs(radar_folder, exist_ok=True)

    alert = get_local_alert(config, _RADAR_HEADERS)
    state = load_state(STATE_FILE) or {}
    now = time.time()
    full_scan_interval = config.get('full_scan_interval', 3600)

    top5_data = state.get("top5", [])
    if top5_data:
        top5_list = [(item["station"], item["percentage"]) for item in top5_data]
        config["top5"] = top5_list
    else:
        top5_list = []

    default_station = config.get("station", {}).get("name", "KTYX")
    config["output_path"] = os.path.join(radar_folder, f"eink_display_{default_station}.bmp")
    config["quantized_path"] = os.path.join(radar_folder, f"eink_quantized_display_{default_station}.bmp")
    # Written over the normal render's path on purpose: the next local render then
    # differs from what's there (and from main.py's last-pushed hash), so it
    # always replaces the national view on the panel.
    config.pop("_view_state", None)
    config.pop("_rain_percent", None)
    default_image_path, default_updated, default_region = generate_weather_image(config, alert=alert)
    if default_image_path is not None:
        # No figure (e.g. the RIDGE fallback) means "couldn't tell", which isn't quiet.
        rain = config.get("_rain_percent")
        quiet = (not alert and rain is not None
                 and rain <= float(config.get("quiet_rain_percent", 3)))
        if rain is not None:
            logger.info("Rain covers %.2f%% of the radar map (%s).", rain,
                        "quiet" if quiet else "active")
        # Decided after the local render, which is what measures the rain.
        # The US view's turn: tomorrow's severe-weather outlook from the NWS SitRep if
        # there is one, otherwise the US radar.
        if (_national_radar_due(config, config.get("_shown_view"), now, quiet)
                and (_render_sitrep_map(config, _RADAR_HEADERS, config["quantized_path"])
                     or _render_national_radar(config, _RADAR_HEADERS, config["quantized_path"]))):
            config["_view_state"] = {"ts": now, "quiet": True, "national": True}
            save_state(STATE_FILE, state)
            return config["quantized_path"]
        config["_view_state"] = {"ts": now, "quiet": quiet, "national": False}
    if default_image_path is None and not default_updated:
        # Fetch failed or produced an unchanged image: fall back to the previous
        # render if there is one. On a cold start (or after `radar/` is cleaned)
        # there is not, and there is nothing to display or measure.
        if not os.path.exists(config["quantized_path"]):
            logger.error("Radar generation failed and no cached image exists — skipping cycle.")
            return None
        # A total fetch failure with a cached render available degrades gracefully:
        # re-push that render (banner-stamped, so it reads as stale rather than
        # current) instead of silently leaving whatever module the cycler had up.
        # Staleness is measured off the cached file's mtime, not a baked-in radar
        # frame time, so it also covers RIDGE (which has no frame_ts) and keeps
        # growing correctly across consecutive failed cycles.
        age_min = (now - os.path.getmtime(config["quantized_path"])) / 60.0
        stale_path = os.path.join(radar_folder, f"eink_stale_display_{default_station}.bmp")
        cached_img = Image.open(config["quantized_path"]).convert("RGB")
        _draw_stale_banner(cached_img, age_min, config).save(stale_path, format="bmp")
        logger.warning(
            "Radar fetch failed — re-pushing cached render with a stale banner (%.0f min old).",
            age_min,
        )
        default_image_path = stale_path
        default_updated = True
    default_percentage = calculate_non_bw_percentage(config["quantized_path"], region=default_region)
    logger.info("Default station (%s) has %.2f%% interesting pixels.", default_station, default_percentage)
    should_update = default_updated
    final_display_image = default_image_path

    save_state(STATE_FILE, state)

    if config.get('show_forecast_fallback', False) and default_percentage < config.get('interesting_threshold', 15):
        logger.info("No interesting radar found (%.2f%%). Falling back to forecast.", default_percentage)
        forecast_config = config.get('forecast_location', {})
        lat = forecast_config.get('latitude')
        lon = forecast_config.get('longitude')
        if lat is not None and lon is not None:
            forecast_data = get_detailed_forecast(lat, lon)
            if forecast_data:
                forecast_output = os.path.join(radar_folder, "forecast_display.bmp")
                forecast_path = generate_forecast_image(config, forecast_data, forecast_output)
                if forecast_path:
                    final_display_image = forecast_path
                    should_update = True

    current_station = default_station
    last_ten = state.get("last_ten", [])
    last_ten.append(current_station)
    if len(last_ten) > 10:
        last_ten = last_ten[-10:]
    state["last_ten"] = last_ten
    config["last_ten"] = last_ten
    save_state(STATE_FILE, state)

    return final_display_image if should_update else None


def main():
    config = load_config('config.yml')
    output = generate(config)
    if output and platform.system() == "Linux":
        display_color_image(output)
    elif output:
        logger.info("Generated: %s (display skipped on macOS)", output)
    else:
        logger.info("No image changes detected.")


if __name__ == '__main__':
    main()
