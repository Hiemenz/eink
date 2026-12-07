"""
Unit tests for pure-logic helpers in modules/weather.py (radar module).

Focuses on functions that don't require network access: compass/label
formatting, state persistence, image comparison/quantization, and the
patch cross-correlation storm-motion estimator.
"""

import sys
import os
import time

import numpy as np
import pytest
from PIL import Image, ImageDraw

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from unittest.mock import patch, MagicMock

import io
import math

import modules.weather as W_MOD
from modules.weather import (
    _deg_to_compass,
    _wmo_description,
    _parse_time,
    distance,
    images_are_equal,
    quantize_to_seven_colors,
    load_state,
    save_state,
    update_top5,
    calculate_non_bw_percentage,
    _compute_storm_motion,
    _do_fetch_conditions,
    fetch_current_conditions,
    _fetch_lightning_strikes,
    _draw_lightning_overlay,
    _draw_status_badges,
    _patch_motion_vectors,
    _cluster_motion_vectors,
    _bearing_from_vector,
    _storm_speed_kmh,
    _precip_arrival_minutes,
    _nowcast_arrival_minutes,
    _draw_nowcast_outline,
    _draw_corner_labels,
    _remap_radar_seven_color,
    _overlay_severe_alerts,
    _fetch_nws_alerts,
    _redact,
    _first_set,
    _view_bounds,
    _STALE_RADAR_MIN,
    _STALE_COLOR,
    _draw_seven_color_legend,
    _LEGEND_H,
    _draw_stale_banner,
    _STALE_BANNER_H,
    _ALERT_SEVERITY_STYLE,
    _ALERT_DEFAULT_STYLE,
    _draw_range_rings,
    _RANGE_RING_KM,
    _pick_adaptive_zoom,
    _ADAPTIVE_ZOOM_MIN,
    _ADAPTIVE_ZOOM_MAX,
    _ADAPTIVE_ZOOM_NEAR_KM,
    _classify_trend,
    _draw_dashed_polyline,
    _fetch_admin_boundaries,
    _draw_storm_motion_overlay,
)


class TestDegToCompass:
    def test_cardinal_points(self):
        assert _deg_to_compass(0) == "N"
        assert _deg_to_compass(90) == "E"
        assert _deg_to_compass(180) == "S"
        assert _deg_to_compass(270) == "W"

    def test_wraps_at_360(self):
        assert _deg_to_compass(360) == "N"

    def test_intermediate_point(self):
        assert _deg_to_compass(45) == "NE"
        assert _deg_to_compass(135) == "SE"


class TestWmoDescription:
    def test_known_codes(self):
        assert _wmo_description(0) == "Clear"
        assert _wmo_description(61) == "Light Rain"
        assert _wmo_description(95) == "Thunderstorm"

    def test_unknown_code_falls_back(self):
        assert _wmo_description(12345) == "Code 12345"


class TestParseTime:
    def test_valid_iso_string(self):
        result = _parse_time("2026-07-22T06:42:00")
        assert result == "6:42 AM"

    def test_invalid_string_returned_as_is(self):
        assert _parse_time("not-a-timestamp") == "not-a-timestamp"


class TestDistance:
    def test_zero_distance(self):
        assert distance((10, 20, 30), (10, 20, 30)) == 0

    def test_known_distance(self):
        # 3-4-5-ish triangle in RGB space: (0,0,0) -> (0,3,4) = 5
        assert distance((0, 0, 0), (0, 3, 4)) == pytest.approx(5.0)


class TestImagesAreEqual:
    def test_identical_images(self):
        img1 = Image.new("RGB", (10, 10), (255, 0, 0))
        img2 = Image.new("RGB", (10, 10), (255, 0, 0))
        assert images_are_equal(img1, img2) is True

    def test_different_size(self):
        img1 = Image.new("RGB", (10, 10), (255, 0, 0))
        img2 = Image.new("RGB", (20, 20), (255, 0, 0))
        assert images_are_equal(img1, img2) is False

    def test_different_mode(self):
        img1 = Image.new("RGB", (10, 10), (255, 0, 0))
        img2 = Image.new("RGBA", (10, 10), (255, 0, 0, 255))
        assert images_are_equal(img1, img2) is False

    def test_different_pixels(self):
        img1 = Image.new("RGB", (10, 10), (255, 0, 0))
        img2 = Image.new("RGB", (10, 10), (0, 255, 0))
        assert images_are_equal(img1, img2) is False


class TestQuantizeToSevenColors:
    def test_near_white_snaps_to_white(self, tmp_path):
        input_path = tmp_path / "in.png"
        output_path = tmp_path / "out.bmp"
        Image.new("RGB", (4, 4), (250, 250, 250)).save(input_path)

        quantize_to_seven_colors(str(input_path), str(output_path), more_colors=False, threshold=10)

        out = Image.open(output_path).convert("RGB")
        assert out.getpixel((0, 0)) == (255, 255, 255)

    def test_pure_red_maps_to_red(self, tmp_path):
        input_path = tmp_path / "in.png"
        output_path = tmp_path / "out.bmp"
        Image.new("RGB", (4, 4), (255, 0, 0)).save(input_path)

        quantize_to_seven_colors(str(input_path), str(output_path), more_colors=False, threshold=0)

        out = Image.open(output_path).convert("RGB")
        assert out.getpixel((0, 0)) == (255, 0, 0)

    def test_arbitrary_color_maps_to_nearest_palette_entry(self, tmp_path):
        input_path = tmp_path / "in.png"
        output_path = tmp_path / "out.bmp"
        # Closer to orange (255,128,0) than any other 6-color-palette entry.
        Image.new("RGB", (4, 4), (240, 140, 10)).save(input_path)

        quantize_to_seven_colors(str(input_path), str(output_path), more_colors=False, threshold=0)

        out = Image.open(output_path).convert("RGB")
        assert out.getpixel((0, 0)) == (255, 128, 0)


class TestStateRoundTrip:
    def test_missing_file_returns_none(self, tmp_path):
        assert load_state(str(tmp_path / "does_not_exist.json")) is None

    def test_save_then_load_round_trip(self, tmp_path):
        state_file = str(tmp_path / "state.json")
        state = {"frame_ts": 1784740800, "station": "KOHX"}
        save_state(state_file, state)
        assert load_state(state_file) == state


class TestUpdateTop5:
    def test_returns_top_five_sorted_descending(self):
        percentages = {
            "AAA": 10.0, "BBB": 50.0, "CCC": 30.0,
            "DDD": 5.0, "EEE": 40.0, "FFF": 20.0,
        }
        top5 = update_top5(percentages)
        assert len(top5) == 5
        assert [name for name, _ in top5] == ["BBB", "EEE", "CCC", "FFF", "AAA"]

    def test_fewer_than_five_returns_all(self):
        percentages = {"AAA": 1.0, "BBB": 2.0}
        top5 = update_top5(percentages)
        assert len(top5) == 2


class TestCalculateNonBwPercentage:
    def test_all_black_and_white_is_zero_percent(self, tmp_path):
        path = tmp_path / "bw.png"
        img = Image.new("RGB", (2, 2), (0, 0, 0))
        img.putpixel((0, 0), (255, 255, 255))
        img.save(path)
        assert calculate_non_bw_percentage(str(path)) == 0.0

    def test_all_colored_is_hundred_percent(self, tmp_path):
        path = tmp_path / "color.png"
        Image.new("RGB", (2, 2), (0, 255, 0)).save(path)
        assert calculate_non_bw_percentage(str(path)) == pytest.approx(100.0)

    def test_mixed_pixels_partial_percentage(self, tmp_path):
        path = tmp_path / "mixed.png"
        img = Image.new("RGB", (2, 2), (0, 0, 0))
        img.putpixel((0, 0), (0, 255, 0))
        img.save(path)
        assert calculate_non_bw_percentage(str(path)) == pytest.approx(25.0)


def _rgba_with_blob(size, blob_top, blob_left, blob_size, seed=0):
    """Build an RGBA image with a textured (non-uniform) blob, rest transparent.

    A flat/uniform-alpha square is a degenerate case for phase cross-correlation
    (autocorrelation of a constant patch is ambiguous and blows up the FFT
    normalization), so the blob gets reproducible noise texture instead —
    closer to real radar reflectivity data.
    """
    h, w = size
    alpha = np.zeros((h, w), dtype=np.uint8)
    by, bx = blob_top, blob_left
    bs = blob_size
    rng = np.random.RandomState(seed)
    alpha[by:by + bs, bx:bx + bs] = rng.randint(100, 256, size=(bs, bs), dtype=np.uint8)
    rgb = np.zeros((h, w, 3), dtype=np.uint8)
    rgba = np.dstack([rgb, alpha])
    return Image.fromarray(rgba, mode="RGBA")


class TestComputeStormMotion:
    def test_returns_none_for_empty_images(self):
        prev = Image.new("RGBA", (200, 200), (0, 0, 0, 0))
        curr = Image.new("RGBA", (200, 200), (0, 0, 0, 0))
        assert _compute_storm_motion(prev, curr) is None

    def test_returns_none_for_stationary_blob(self):
        prev = _rgba_with_blob((200, 200), 70, 70, 60)
        curr = _rgba_with_blob((200, 200), 70, 70, 60)
        # Zero displacement -> magnitude < 1.0 threshold -> None.
        assert _compute_storm_motion(prev, curr) is None

    def test_recovers_shift_direction_and_magnitude_not_negated(self):
        # Storm moves 10px east (+x) and 6px north (-y, since image y grows downward).
        dx, dy = 10, -6
        prev = _rgba_with_blob((200, 200), 70, 70, 60)
        curr = _rgba_with_blob((200, 200), 70 + dy, 70 + dx, 60)

        result = _compute_storm_motion(prev, curr)

        assert result is not None
        vx, vy = result
        # Must match the forward (prev -> curr) displacement directly, per the
        # documented convention: negating this would point arrows backwards.
        assert vx == pytest.approx(dx, abs=3)
        assert vy == pytest.approx(dy, abs=3)


def _open_meteo_response(weather_code: int, freezing_level_m: float, elevation_m: float = 180.0) -> dict:
    """Minimal Open-Meteo response fixture shaped for _do_fetch_conditions()."""
    return {
        "timezone": "America/Chicago",
        "elevation": elevation_m,
        "current": {
            "time": "2026-01-15T12:00",
            "temperature_2m": 28.0,
            "apparent_temperature": 19.0,
            "relative_humidity_2m": 88,
            "weather_code": weather_code,
            "surface_pressure": 1013.0,
            "wind_speed_10m": 12.0,
            "wind_direction_10m": 300,
            "wind_gusts_10m": 20.0,
            "uv_index": 0,
            "is_day": 1,
        },
        "hourly": {
            "time": ["2026-01-15T12:00"],
            "visibility": [8000],
            "surface_pressure": [1013.0],
            "relative_humidity_2m": [88],
            "temperature_2m": [28.0],
            "weather_code": [weather_code],
            "precipitation_probability": [80],
            "uv_index": [0],
            "freezing_level_height": [freezing_level_m],
        },
        "daily": {
            "sunrise": ["2026-01-15T07:10"],
            "sunset": ["2026-01-15T17:40"],
            "precipitation_sum": [0.4],
            "temperature_2m_max": [30.0],
            "temperature_2m_min": [22.0],
        },
    }


class TestPrecipTypeClassification:
    """_do_fetch_conditions() estimates rain/snow/mix from freezing-level height
    above ground during active precip — radar reflectivity alone can't tell these
    apart, so this fills the gap. See docstring in modules/weather.py."""

    @patch("modules.weather.requests.get")
    def test_low_freezing_level_during_snow_code_classifies_snow(self, mock_get):
        # Snow code (71) + freezing level 100m above a 180m-elevation site -> AGL well under 300m.
        resp = MagicMock()
        resp.raise_for_status.return_value = None
        resp.json.return_value = _open_meteo_response(weather_code=71, freezing_level_m=280.0, elevation_m=180.0)
        mock_get.return_value = resp

        result = _do_fetch_conditions("http://fake", 35.9, -86.8, {})
        assert result["precip_type"] == "Snow"

    @patch("modules.weather.requests.get")
    def test_mid_freezing_level_classifies_wintry_mix(self, mock_get):
        # AGL = 900 - 180 = 720m -> between 300 and 1000 -> Wintry Mix.
        resp = MagicMock()
        resp.raise_for_status.return_value = None
        resp.json.return_value = _open_meteo_response(weather_code=61, freezing_level_m=900.0, elevation_m=180.0)
        mock_get.return_value = resp

        result = _do_fetch_conditions("http://fake", 35.9, -86.8, {})
        assert result["precip_type"] == "Wintry Mix"

    @patch("modules.weather.requests.get")
    def test_high_freezing_level_during_rain_has_no_precip_type(self, mock_get):
        # AGL well over 1000m during active rain -> plain rain, no badge needed.
        resp = MagicMock()
        resp.raise_for_status.return_value = None
        resp.json.return_value = _open_meteo_response(weather_code=61, freezing_level_m=2000.0, elevation_m=180.0)
        mock_get.return_value = resp

        result = _do_fetch_conditions("http://fake", 35.9, -86.8, {})
        assert result["precip_type"] is None

    @patch("modules.weather.requests.get")
    def test_low_freezing_level_without_active_precip_has_no_precip_type(self, mock_get):
        # Clear-sky code (0) with a low freezing level -> not raining/snowing, no badge.
        resp = MagicMock()
        resp.raise_for_status.return_value = None
        resp.json.return_value = _open_meteo_response(weather_code=0, freezing_level_m=100.0, elevation_m=180.0)
        mock_get.return_value = resp

        result = _do_fetch_conditions("http://fake", 35.9, -86.8, {})
        assert result["precip_type"] is None


class TestFetchCurrentConditionsDiskFallback:
    """Each 5-min refresh cycle is a fresh process, so the in-memory
    _last_good_conditions dict is always empty on startup. A transient API
    failure must fall back to the on-disk mirror instead of returning None
    (which the panel renders as "No data")."""

    @pytest.fixture(autouse=True)
    def _reset_module_state(self, tmp_path, monkeypatch):
        # Isolate the on-disk cache path per test and simulate a fresh process
        # by clearing the in-memory caches too.
        monkeypatch.chdir(tmp_path)
        W_MOD._conditions_cache = {"data": None, "ts": 0}
        W_MOD._last_good_conditions = {"data": None, "ts": 0}
        yield
        W_MOD._conditions_cache = {"data": None, "ts": 0}
        W_MOD._last_good_conditions = {"data": None, "ts": 0}

    @patch("modules.weather.requests.get")
    def test_successful_fetch_persists_to_disk(self, mock_get):
        resp = MagicMock()
        resp.raise_for_status.return_value = None
        resp.json.return_value = _open_meteo_response(weather_code=0, freezing_level_m=2000.0)
        mock_get.return_value = resp

        result = fetch_current_conditions(35.9, -86.8, {})
        assert result is not None
        assert os.path.exists(W_MOD._CONDITIONS_DISK_CACHE)

        on_disk, ts = W_MOD._load_last_good_conditions_from_disk()
        assert on_disk["temp"] == result["temp"]
        assert ts > 0

    @patch("modules.weather.requests.get")
    def test_fetch_failure_falls_back_to_disk_cache_from_a_prior_process(self, mock_get):
        # Simulate a prior successful process: nothing in memory, but a
        # last-good result already saved to disk.
        good = _open_meteo_response(weather_code=0, freezing_level_m=2000.0)
        resp = MagicMock()
        resp.raise_for_status.return_value = None
        resp.json.return_value = good
        mock_get.return_value = resp
        parsed = _do_fetch_conditions("http://fake", 35.9, -86.8, {})
        W_MOD._save_last_good_conditions_to_disk(parsed, time.time() - 600)

        # This process's in-memory caches are empty (fresh process), and the
        # live fetch fails both attempts.
        mock_get.side_effect = ConnectionError("network down")
        result = fetch_current_conditions(35.9, -86.8, {})

        assert result is not None
        assert result["temp"] == parsed["temp"]
        assert "stale_as_of" in result

    @patch("modules.weather.requests.get")
    def test_fetch_failure_with_no_disk_cache_returns_none(self, mock_get):
        mock_get.side_effect = ConnectionError("network down")
        assert fetch_current_conditions(35.9, -86.8, {}) is None


class TestFetchLightningStrikes:
    def test_missing_credentials_returns_empty_without_network_call(self):
        with patch("modules.weather.requests.get") as mock_get:
            result = _fetch_lightning_strikes(35.9, -86.8, {}, "", "")
        assert result == []
        mock_get.assert_not_called()

    @patch("modules.weather.requests.get")
    def test_parses_strikes_from_response_envelope(self, mock_get):
        resp = MagicMock()
        resp.raise_for_status.return_value = None
        resp.json.return_value = {
            "response": [
                {"loc": {"lat": 36.0, "long": -86.9}},
                {"loc": {"lat": 35.8, "long": -86.7}},
            ]
        }
        mock_get.return_value = resp

        result = _fetch_lightning_strikes(35.9, -86.8, {}, "id", "secret")
        assert result == [{"lat": 36.0, "lon": -86.9}, {"lat": 35.8, "lon": -86.7}]

    @patch("modules.weather.requests.get")
    def test_request_exception_returns_empty(self, mock_get):
        import requests
        mock_get.side_effect = requests.exceptions.RequestException("boom")
        assert _fetch_lightning_strikes(35.9, -86.8, {}, "id", "secret") == []

    @patch("modules.weather.requests.get")
    def test_strike_missing_loc_fields_is_skipped(self, mock_get):
        resp = MagicMock()
        resp.raise_for_status.return_value = None
        resp.json.return_value = {"response": [{"loc": {}}, {"loc": {"lat": 36.0, "long": -86.9}}]}
        mock_get.return_value = resp

        result = _fetch_lightning_strikes(35.9, -86.8, {}, "id", "secret")
        assert result == [{"lat": 36.0, "lon": -86.9}]


class TestDrawLightningOverlay:
    def test_no_strikes_leaves_canvas_unchanged(self):
        canvas = Image.new("RGB", (100, 100), (255, 255, 255))
        _draw_lightning_overlay(canvas, [], 35.9, -86.8, 7, 100, 100)
        assert list(canvas.getdata()) == [(255, 255, 255)] * (100 * 100)

    def test_strike_near_center_draws_black_core(self):
        canvas = Image.new("RGB", (200, 200), (255, 255, 255))
        strikes = [{"lat": 35.9, "lon": -86.8}]
        _draw_lightning_overlay(canvas, strikes, 35.9, -86.8, 7, 200, 200)
        # Center pixel should now be part of the black core marker.
        assert canvas.getpixel((100, 100)) == (0, 0, 0)

    def test_strike_outside_region_is_not_drawn(self):
        canvas = Image.new("RGB", (100, 100), (255, 255, 255))
        # Far outside the visible region at zoom 7 -> projects well off-canvas.
        strikes = [{"lat": 45.0, "lon": -70.0}]
        _draw_lightning_overlay(canvas, strikes, 35.9, -86.8, 7, 100, 100)
        assert list(canvas.getdata()) == [(255, 255, 255)] * (100 * 100)


_BASE_BADGE_CONFIG = {
    "river_height": {"site_number": "03432350", "cache_dir": "data/"},
    "air_quality": {"zip_code": "37064", "api_key": "", "cache_dir": "data/"},
}


class TestDrawStatusBadges:
    def test_no_site_number_and_no_api_key_draws_nothing(self):
        canvas = Image.new("RGB", (280, 200), (255, 255, 255))
        config = {"river_height": {"site_number": ""}, "air_quality": {"api_key": ""}}
        y = _draw_status_badges(canvas, config, 0, 280, 20)
        assert y == 20
        assert list(canvas.getdata()) == [(255, 255, 255)] * (280 * 200)

    @patch("modules.weather._get_river_data")
    @patch("modules.weather._resolve_thresholds")
    def test_river_above_action_stage_draws_badge_in_stage_color(self, mock_thresholds, mock_river):
        mock_river.return_value = {"current_ft": 9.5, "history": [], "fetched_at": 0}
        mock_thresholds.return_value = {
            "action_stage": 8.0, "flood_stage": 10.0,
            "moderate_flood_stage": 12.0, "major_flood_stage": 15.0,
        }
        canvas = Image.new("RGB", (280, 200), (255, 255, 255))
        y = _draw_status_badges(canvas, _BASE_BADGE_CONFIG, 0, 280, 20)
        assert y == 20 + 20 + 3  # start_y + _BADGE_H + gap
        # Action Stage color (255, 220, 0) should now appear in the drawn strip.
        assert (255, 220, 0) in set(canvas.crop((0, 20, 280, 40)).getdata())

    @patch("modules.weather._get_river_data")
    def test_river_at_normal_stage_draws_nothing(self, mock_river):
        mock_river.return_value = {"current_ft": 2.0, "history": [], "fetched_at": 0}
        # Real config.yml thresholds are all 0.0 (unconfigured) -> always "Normal".
        canvas = Image.new("RGB", (280, 200), (255, 255, 255))
        y = _draw_status_badges(canvas, _BASE_BADGE_CONFIG, 0, 280, 20)
        assert y == 20
        assert list(canvas.getdata()) == [(255, 255, 255)] * (280 * 200)

    @patch("modules.weather._get_aqi_data")
    def test_aqi_at_or_below_moderate_threshold_draws_nothing(self, mock_aqi):
        mock_aqi.return_value = {"aqi": 50, "category": "Moderate", "fetched_at": 0}
        config = {**_BASE_BADGE_CONFIG,
                  "air_quality": {**_BASE_BADGE_CONFIG["air_quality"], "api_key": "fake"}}
        canvas = Image.new("RGB", (280, 200), (255, 255, 255))
        y = _draw_status_badges(canvas, config, 0, 280, 20)
        assert y == 20

    @patch("modules.weather._get_river_data")
    @patch("modules.weather._resolve_thresholds")
    @patch("modules.weather._get_aqi_data")
    def test_river_and_aqi_both_trigger_merge_into_one_badge(self, mock_aqi, mock_thresholds, mock_river):
        mock_river.return_value = {"current_ft": 12.3, "history": [], "fetched_at": 0}
        mock_thresholds.return_value = {
            "action_stage": 8.0, "flood_stage": 10.0,
            "moderate_flood_stage": 12.0, "major_flood_stage": 15.0,
        }
        mock_aqi.return_value = {"aqi": 168, "category": "Unhealthy", "fetched_at": 0}
        config = {**_BASE_BADGE_CONFIG,
                  "air_quality": {**_BASE_BADGE_CONFIG["air_quality"], "api_key": "fake"}}
        canvas = Image.new("RGB", (280, 200), (255, 255, 255))
        y = _draw_status_badges(canvas, config, 0, 280, 20)
        # Exactly one badge row, not two stacked -- merged onto a single line.
        assert y == 20 + 20 + 3

    def test_insufficient_headroom_skips_badge_entirely(self):
        # start_y within 110px of the bottom -> guard returns start_y unchanged,
        # protecting the always-present hourly forecast strip beneath it.
        canvas = Image.new("RGB", (280, 480), (255, 255, 255))
        with patch("modules.weather._get_river_data") as mock_river, \
             patch("modules.weather._resolve_thresholds") as mock_thresholds:
            mock_river.return_value = {"current_ft": 9.5, "history": [], "fetched_at": 0}
            mock_thresholds.return_value = {"action_stage": 8.0, "flood_stage": 10.0,
                                             "moderate_flood_stage": 12.0, "major_flood_stage": 15.0}
            y = _draw_status_badges(canvas, _BASE_BADGE_CONFIG, 0, 280, 400)
        assert y == 400
        mock_river.assert_not_called()  # guard short-circuits before any data fetch


# ---------------------------------------------------------------------------
# Radar audit fixes (bugs) and new features
# ---------------------------------------------------------------------------

class TestQuantizePalette:
    """quantize_to_seven_colors must be exact-palette-out."""

    def test_mid_grey_never_survives_as_grey(self, tmp_path):
        # The panel separator used to be drawn in (180,180,180): too far from
        # white to hit the threshold, and white is not a palette entry, so it
        # landed on the nearest ink -- orange -- putting a coloured line down
        # the middle of the display.
        src = tmp_path / "grey.bmp"
        Image.new("RGB", (4, 4), (180, 180, 180)).save(src)
        out = tmp_path / "grey_q.bmp"
        quantize_to_seven_colors(str(src), str(out), more_colors=False, threshold=75)
        colors = {px for px in Image.open(out).convert("RGB").getdata()}
        assert colors == {(255, 128, 0)}, "grey lands on orange -- draw UI in pure B/W"

    def test_pure_black_and_white_are_stable(self, tmp_path):
        src = tmp_path / "bw.bmp"
        img = Image.new("RGB", (2, 1), (0, 0, 0))
        img.putpixel((1, 0), (255, 255, 255))
        img.save(src)
        out = tmp_path / "bw_q.bmp"
        quantize_to_seven_colors(str(src), str(out), more_colors=False, threshold=75)
        result = Image.open(out).convert("RGB")
        assert result.getpixel((0, 0)) == (0, 0, 0)
        assert result.getpixel((1, 0)) == (255, 255, 255)


class TestRemapSevenColorBoundaries:
    """Hue band edges must classify the boundary colour into the band it names."""

    @staticmethod
    def _classify(rgb):
        img = Image.new("RGB", (1, 1), rgb)
        return _remap_radar_seven_color(img).getpixel((0, 0))

    def test_pure_yellow_is_yellow_not_orange(self):
        # Hue of (255,255,0) is exactly 60deg = 0.16666..., which is below a
        # rounded 0.167 literal -- it used to fall through into the orange
        # (heavy rain) tier, over-reading moderate rain by a full dBZ tier.
        assert self._classify((255, 255, 0)) == (255, 255, 0)

    def test_band_centres_land_in_their_own_tier(self):
        assert self._classify((255, 0, 0)) == (255, 0, 0)        # red     0deg
        assert self._classify((255, 128, 0)) == (255, 128, 0)    # orange 30deg
        assert self._classify((0, 255, 0)) == (0, 255, 0)        # green 120deg
        assert self._classify((0, 0, 255)) == (0, 0, 255)        # blue  240deg

    def test_white_background_stays_white(self):
        assert self._classify((255, 255, 255)) == (255, 255, 255)


class TestPatchMotionPeakGate:
    """The weak-peak gate must actually reject uncorrelated patches."""

    def test_noise_pairs_yield_no_confident_vectors(self):
        # Two independently random frames share no real structure. The old gate
        # (peak < mean*3) passed 100% of such pairs because a phase-correlation
        # surface has a mean of essentially zero, feeding junk into the median.
        rng = np.random.RandomState(7)
        def noise():
            a = (rng.rand(200, 200) < 0.05).astype(np.uint8) * 255
            rgb = np.zeros((200, 200, 3), dtype=np.uint8)
            return Image.fromarray(np.dstack([rgb, a]), mode="RGBA")
        assert _compute_storm_motion(noise(), noise()) is None

    def test_real_shift_still_recovered(self):
        prev = _rgba_with_blob((200, 200), 70, 70, 60)
        curr = _rgba_with_blob((200, 200), 64, 80, 60)
        vectors = _patch_motion_vectors(prev, curr)
        assert vectors, "a genuine translation must still produce vectors"
        for cx, cy, dx, dy in vectors:
            assert 0 <= cx <= 200 and 0 <= cy <= 200


class TestClusterMotionVectors:
    """Per-cell arrows: cells that move differently must not merge."""

    def test_adjacent_cells_with_opposite_motion_stay_separate(self):
        # Two touching groups -- close enough to chain on distance alone, but
        # travelling in opposite directions. This is the splitting-supercell
        # case that a single averaged arrow gets wrong for both limbs.
        east = [(100 + i * 20, 100, 10.0, 0.0) for i in range(4)]
        west = [(180 + i * 20, 100, -10.0, 0.0) for i in range(4)]
        clusters = _cluster_motion_vectors(east + west)
        assert len(clusters) == 2
        headings = sorted(round(dx) for _, _, dx, _ in clusters)
        assert headings == [-10, 10]

    def test_coherent_group_collapses_to_one_arrow(self):
        vectors = [(100 + i * 20, 100, 8.0, -3.0) for i in range(5)]
        clusters = _cluster_motion_vectors(vectors)
        assert len(clusters) == 1
        cx, cy, dx, dy = clusters[0]
        assert dx == pytest.approx(8.0)
        assert dy == pytest.approx(-3.0)

    def test_stationary_and_undersized_clusters_dropped(self):
        assert _cluster_motion_vectors([]) == []
        # below min_members
        assert _cluster_motion_vectors([(10, 10, 5.0, 5.0)]) == []
        # coherent but not actually moving
        assert _cluster_motion_vectors([(10 + i * 20, 10, 0.0, 0.0) for i in range(4)]) == []


class TestBearingAndSpeed:
    def test_bearing_uses_screen_coordinates(self):
        # Screen y grows downward, so north is -y.
        assert _bearing_from_vector(0, -1) == pytest.approx(0)     # N
        assert _bearing_from_vector(1, 0) == pytest.approx(90)     # E
        assert _bearing_from_vector(0, 1) == pytest.approx(180)    # S
        assert _bearing_from_vector(-1, 0) == pytest.approx(270)   # W

    def test_bearing_round_trips_through_compass(self):
        assert _deg_to_compass(_bearing_from_vector(1, -1)) == "NE"

    def test_speed_conversion(self):
        # 10 px at 0.5 km/px in 10 minutes = 5 km in 1/6 h = 30 km/h
        assert _storm_speed_kmh(10, 0.5, 10) == pytest.approx(30.0)

    def test_speed_guards_bad_inputs(self):
        assert _storm_speed_kmh(10, 0.5, 0) == 0.0
        assert _storm_speed_kmh(10, 0, 10) == 0.0


class TestPrecipArrival:
    @staticmethod
    def _mask(size, box):
        h, w = size
        alpha = np.zeros((h, w), dtype=np.uint8)
        y0, x0, y1, x1 = box
        alpha[y0:y1, x0:x1] = 255
        return Image.fromarray(np.dstack([np.zeros((h, w, 3), np.uint8), alpha]), "RGBA")

    def test_upwind_precip_gives_positive_eta(self):
        # Precip 100px west of home, moving east at 0.5 km/px, 60 km/h.
        mask = self._mask((200, 200), (90, 0, 110, 20))
        eta = _precip_arrival_minutes(mask, 1.0, 0.0, 60.0, 0.5, (100.0, 100.0))
        # nearest upwind pixel is at x=19 -> 81 px -> 40.5 km -> ~40.5 min
        assert eta == pytest.approx(40.5, abs=1.0)

    def test_precip_over_home_reports_now(self):
        mask = self._mask((200, 200), (95, 95, 105, 105))
        assert _precip_arrival_minutes(mask, 1.0, 0.0, 60.0, 0.5, (100.0, 100.0)) == 0.0

    def test_downwind_precip_never_arrives(self):
        # Precip is east of home and moving further east -- it has already passed.
        mask = self._mask((200, 200), (90, 180, 110, 200))
        assert _precip_arrival_minutes(mask, 1.0, 0.0, 60.0, 0.5, (100.0, 100.0)) is None

    def test_off_corridor_precip_ignored(self):
        # Upwind but far off the motion axis -- it will miss home entirely.
        mask = self._mask((200, 200), (0, 0, 10, 20))
        assert _precip_arrival_minutes(mask, 1.0, 0.0, 60.0, 0.5, (100.0, 100.0)) is None

    def test_empty_mask_and_zero_speed(self):
        mask = self._mask((200, 200), (0, 0, 0, 0))
        assert _precip_arrival_minutes(mask, 1.0, 0.0, 60.0, 0.5, (100.0, 100.0)) is None
        busy = self._mask((200, 200), (90, 0, 110, 20))
        assert _precip_arrival_minutes(busy, 1.0, 0.0, 0.0, 0.5, (100.0, 100.0)) is None


class TestNowcastOutline:
    def test_outline_is_drawn_as_dashes_not_fill(self):
        alpha = np.zeros((80, 80), dtype=np.uint8)
        alpha[20:60, 20:60] = 255
        nowcast = Image.fromarray(
            np.dstack([np.zeros((80, 80, 3), np.uint8), alpha]), "RGBA")
        img = Image.new("RGB", (80, 80), (255, 255, 255))
        assert _draw_nowcast_outline(img, nowcast) is True

        arr = np.array(img)
        black = np.all(arr == 0, axis=-1)
        # Edge is marked...
        assert black[20:60, 20:22].any()
        # ...the interior is left alone (an outline, not a filled blob)...
        assert not black[35:45, 35:45].any()
        # ...and it is dashed, so well under half the perimeter band is inked.
        assert black.sum() < 40 * 4 * 2

    def test_empty_nowcast_draws_nothing(self):
        nowcast = Image.new("RGBA", (40, 40), (0, 0, 0, 0))
        img = Image.new("RGB", (40, 40), (255, 255, 255))
        assert _draw_nowcast_outline(img, nowcast) is False
        assert np.all(np.array(img) == 255)


class TestDrawCornerLabels:
    def test_plain_string_line_drawn_black(self):
        img = Image.new("RGB", (200, 100), (255, 255, 255))
        _draw_corner_labels(img, ["Radar: 3:14 PM"], {})
        colors = set(img.getdata())
        assert (0, 0, 0) in colors
        assert _STALE_COLOR not in colors

    def test_colored_tuple_line_survives_the_box_snap(self):
        img = Image.new("RGB", (200, 100), (255, 255, 255))
        _draw_corner_labels(img, [("Radar: 43 min old", _STALE_COLOR)], {})
        # The red text must still be red after the white/black luminance snap —
        # not flattened to black (its luminance is under 128) or lost entirely.
        # (The box border is legitimately black, so check for red presence only.)
        assert _STALE_COLOR in set(img.getdata())

    def test_mixed_black_and_red_lines_both_survive(self):
        img = Image.new("RGB", (200, 100), (255, 255, 255))
        _draw_corner_labels(
            img,
            ["Cells ENE 32 mph", ("Radar: 43 min old", _STALE_COLOR)],
            {},
        )
        colors = set(img.getdata())
        assert (0, 0, 0) in colors
        assert _STALE_COLOR in colors

    def test_no_lines_draws_nothing(self):
        img = Image.new("RGB", (200, 100), (255, 255, 255))
        _draw_corner_labels(img, [], {})
        assert set(img.getdata()) == {(255, 255, 255)}


class TestRadarStaleness:
    """The legend's 7 color swatches legitimately include red, so these tests
    must scope color checks to the right-side station/time label region rather
    than the whole canvas."""

    def _render_right_label(self, frame_ts, now):
        # Wide enough that the right-aligned color scale (which legitimately
        # includes red/orange) is nowhere near the left-aligned label.
        canvas = Image.new("RGB", (1200, 100), (255, 255, 255))
        with patch("modules.weather.time.time", return_value=now):
            _draw_seven_color_legend(canvas, frame_ts, "KOHX", {})
        y0 = canvas.height - _LEGEND_H
        return canvas.crop((0, y0, 200, canvas.height))

    def test_fresh_frame_shows_black_clock_time_not_red(self):
        now = 1_700_000_000
        region = self._render_right_label(now - 5 * 60, now)  # 5 min old
        colors = set(region.getdata())
        assert (0, 0, 0) in colors
        assert _STALE_COLOR not in colors

    def test_stale_frame_shows_red_age(self):
        now = 1_700_000_000
        region = self._render_right_label(now - 43 * 60, now)  # matches audit's example age
        # (The legend strip's top border is always a black line across the full
        # width, so black presence isn't a useful negative signal here — only
        # red presence, which only the stale path draws.)
        assert _STALE_COLOR in set(region.getdata())

    def test_boundary_at_threshold_is_not_stale(self):
        now = 1_700_000_000
        region = self._render_right_label(now - _STALE_RADAR_MIN * 60, now)  # exactly at threshold
        assert _STALE_COLOR not in set(region.getdata())


class TestDrawStaleBanner:
    def test_source_image_is_not_mutated(self):
        img = Image.new("RGB", (300, 100), (255, 255, 255))
        _draw_stale_banner(img, 43.0, {})
        assert set(img.getdata()) == {(255, 255, 255)}

    def test_banner_band_is_pure_red_and_white_only(self):
        img = Image.new("RGB", (300, 100), (255, 255, 255))
        banner = _draw_stale_banner(img, 43.0, {})
        band = banner.crop((0, 0, banner.width, _STALE_BANNER_H))
        colors = set(band.getdata())
        # Must be exact-palette in/out: text drawn on an already-quantized bmp
        # has to be snapped to {red, white}, or a later requantize pass would
        # scatter its anti-aliased edges onto unrelated palette colors.
        assert colors <= {_STALE_COLOR, (255, 255, 255)}
        assert _STALE_COLOR in colors

    def test_body_below_banner_is_untouched(self):
        img = Image.new("RGB", (300, 100), (0, 0, 0))
        banner = _draw_stale_banner(img, 5.0, {})
        below = banner.crop((0, _STALE_BANNER_H, banner.width, banner.height))
        assert set(below.getdata()) == {(0, 0, 0)}


class TestGenerateStaleFallback:
    def test_total_fetch_failure_pushes_cached_render_with_banner(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        (tmp_path / "radar").mkdir()
        cached = tmp_path / "radar" / "eink_quantized_display_KOHX.bmp"
        Image.new("RGB", (300, 100), (255, 255, 255)).save(cached, format="bmp")
        old = time.time() - 3600
        os.utime(cached, (old, old))

        with patch("modules.weather.generate_weather_image", return_value=(None, False, None)), \
             patch("modules.weather.get_local_alert", return_value=None):
            result = W_MOD.generate({"station": {"name": "KOHX"}})

        assert result is not None
        assert os.path.basename(result) == "eink_stale_display_KOHX.bmp"
        out = Image.open(result).convert("RGB")
        assert _STALE_COLOR in set(out.crop((0, 0, out.width, _STALE_BANNER_H)).getdata())
        # The cached original that fed the banner is left untouched on disk.
        assert set(Image.open(cached).convert("RGB").getdata()) == {(255, 255, 255)}

    def test_cold_start_with_no_cache_returns_none(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        with patch("modules.weather.generate_weather_image", return_value=(None, False, None)), \
             patch("modules.weather.get_local_alert", return_value=None):
            assert W_MOD.generate({"station": {"name": "KOHX"}}) is None


class TestNowcastArrival:
    @staticmethod
    def _frames(now):
        return [{"time": int(now + 600), "path": "/n1"},
                {"time": int(now + 1200), "path": "/n2"}]

    def test_first_wet_frame_sets_eta(self):
        now = 1_700_000_000
        def fake_frame(path, *a, **kw):
            probe = 32
            alpha = np.zeros((probe, probe), dtype=np.uint8)
            if path == "/n2":
                alpha[:] = 255
            return Image.fromarray(
                np.dstack([np.zeros((probe, probe, 3), np.uint8), alpha]), "RGBA")
        with patch("modules.weather._fetch_rv_frame", side_effect=fake_frame):
            eta = _nowcast_arrival_minutes(self._frames(now), 36.0, -86.8, 7, 512, 4, {}, now)
        assert eta == pytest.approx(20.0)

    def test_dry_nowcast_returns_none(self):
        now = 1_700_000_000
        dry = Image.new("RGBA", (32, 32), (0, 0, 0, 0))
        with patch("modules.weather._fetch_rv_frame", return_value=dry):
            assert _nowcast_arrival_minutes(self._frames(now), 36.0, -86.8, 7, 512, 4, {}, now) is None

    def test_no_frames_returns_none(self):
        assert _nowcast_arrival_minutes([], 36.0, -86.8, 7, 512, 4, {}, 0) is None


class TestOverlayClipping:
    """Overlays must never paint outside the radar region."""

    def test_alert_polygon_clipped_to_region(self):
        # A polygon spanning well past the region's right edge; the area to the
        # right of the region stands in for the conditions panel.
        canvas = Image.new("RGB", (400, 200), (255, 255, 255))
        # Starts inside the region and runs several degrees past its right edge.
        big = [(-86.85, 36.05), (-80.0, 36.05), (-80.0, 35.95), (-86.85, 35.95)]
        alerts = [{"event": "Tornado Warning", "severity": "Extreme", "polygon": big}]
        with patch("modules.weather._fetch_nws_alerts", return_value=alerts):
            _overlay_severe_alerts(canvas, 36.0, -86.8, 7, 200, 200, {}, config={})
        right = np.array(canvas)[:, 200:]
        assert np.all(right == 255), "alert overlay bled outside the radar region"
        assert not np.all(np.array(canvas)[:, :200] == 255), "nothing drawn in-region"

    def test_alert_label_is_two_colour_after_snap(self):
        canvas = Image.new("RGB", (300, 200), (255, 255, 255))
        poly = [(-86.9, 36.1), (-86.7, 36.1), (-86.7, 35.9), (-86.9, 35.9)]
        alerts = [{"event": "Tornado Warning", "severity": "Extreme", "polygon": poly}]
        with patch("modules.weather._fetch_nws_alerts", return_value=alerts):
            _overlay_severe_alerts(canvas, 36.0, -86.8, 7, 300, 200, {}, config={})
        colors = {tuple(c) for c in np.unique(np.array(canvas).reshape(-1, 3), axis=0)}
        # Anti-aliased white-on-red glyph edges must have been resolved: nothing
        # but white, red and the untouched background may survive.
        assert colors <= {(255, 255, 255), (255, 0, 0)}, f"unsnapped AA pixels: {colors}"

    def test_lightning_halo_clipped_to_region(self):
        canvas = Image.new("RGB", (400, 200), (255, 255, 255))
        # A strike right on the region's right edge -- its 12px halo would
        # otherwise spill onto the panel beside it.
        _, _, _, lon_max = _view_bounds(36.0, -86.8, 7, 200, 200)
        strikes = [{"lat": 36.0, "lon": lon_max - 0.001}]
        _draw_lightning_overlay(canvas, strikes, 36.0, -86.8, 7, 200, 200)
        assert np.all(np.array(canvas)[:, 200:] == 255)


class TestAlertSeverityStyle:
    """A Tornado Warning (Extreme) must not render identically to a Flood
    Advisory (Minor/Unknown) — severity should drive outline/label color."""

    _POLY = [(-86.9, 36.1), (-86.7, 36.1), (-86.7, 35.9), (-86.9, 35.9)]

    def _render(self, alerts):
        canvas = Image.new("RGB", (300, 200), (255, 255, 255))
        with patch("modules.weather._fetch_nws_alerts", return_value=alerts):
            _overlay_severe_alerts(canvas, 36.0, -86.8, 7, 300, 200, {}, config={})
        return canvas

    def test_extreme_uses_its_styled_color(self):
        canvas = self._render(
            [{"event": "Tornado Warning", "severity": "Extreme", "polygon": self._POLY}]
        )
        assert _ALERT_SEVERITY_STYLE["Extreme"]["color"] in set(canvas.getdata())

    def test_severe_uses_a_different_color_than_extreme(self):
        canvas = self._render(
            [{"event": "Severe Thunderstorm Warning", "severity": "Severe", "polygon": self._POLY}]
        )
        colors = set(canvas.getdata())
        assert _ALERT_SEVERITY_STYLE["Severe"]["color"] in colors
        assert _ALERT_SEVERITY_STYLE["Extreme"]["color"] not in colors

    def test_moderate_uses_its_styled_color(self):
        canvas = self._render(
            [{"event": "Flood Warning", "severity": "Moderate", "polygon": self._POLY}]
        )
        assert _ALERT_SEVERITY_STYLE["Moderate"]["color"] in set(canvas.getdata())

    def test_minor_severity_falls_back_to_default_not_extreme_styling(self):
        canvas = self._render(
            [{"event": "Flood Advisory", "severity": "Minor", "polygon": self._POLY}]
        )
        colors = set(canvas.getdata())
        assert _ALERT_DEFAULT_STYLE["color"] in colors
        assert _ALERT_SEVERITY_STYLE["Extreme"]["color"] not in colors

    def test_missing_severity_falls_back_to_default(self):
        canvas = self._render([{"event": "Special Weather Statement", "polygon": self._POLY}])
        assert _ALERT_DEFAULT_STYLE["color"] in set(canvas.getdata())

    def test_more_severe_alert_wins_zorder_regardless_of_input_order(self):
        minor = {"event": "Flood Watch", "severity": "Minor", "polygon": self._POLY}
        extreme = {"event": "Tornado Warning", "severity": "Extreme", "polygon": self._POLY}
        for alerts in ([minor, extreme], [extreme, minor]):
            # Identical polygon for both alerts, so their outline/label pixels
            # coincide — draw order (least-severe first, by design) decides
            # which color survives, regardless of the order alerts arrived in.
            canvas = self._render(alerts)
            assert _ALERT_SEVERITY_STYLE["Extreme"]["color"] in set(canvas.getdata())


class TestAlertAreaQuery:
    def test_area_query_used_when_view_geometry_known(self):
        captured = {}
        def fake_get(url, **kw):
            captured["url"] = url
            resp = MagicMock()
            resp.status_code = 200
            resp.json.return_value = {"features": []}
            return resp
        with patch("modules.weather._view_state_codes", return_value=["TN", "KY"]), \
             patch("modules.weather.requests.get", side_effect=fake_get):
            _fetch_nws_alerts(36.0, -86.8, {}, zoom=7, width=520, height=444)
        assert "area=TN,KY" in captured["url"]
        assert "point=" not in captured["url"]

    def test_falls_back_to_point_query_without_geometry(self):
        captured = {}
        def fake_get(url, **kw):
            captured["url"] = url
            resp = MagicMock()
            resp.status_code = 200
            resp.json.return_value = {"features": []}
            return resp
        with patch("modules.weather.requests.get", side_effect=fake_get):
            _fetch_nws_alerts(36.0, -86.8, {})
        assert "point=36.0000,-86.8000" in captured["url"]


class TestSecretRedaction:
    def test_client_secret_never_reaches_the_log(self, caplog):
        boom = RuntimeError("failed for url: https://x/?client_secret=SUPERSECRET&p=1")
        with patch("modules.weather.requests.get", side_effect=boom):
            with caplog.at_level("WARNING"):
                result = _fetch_lightning_strikes(36.0, -86.8, {}, "id", "SUPERSECRET")
        assert result == []
        assert "SUPERSECRET" not in caplog.text
        assert "***" in caplog.text

    def test_redact_handles_blank_secrets(self):
        assert _redact("nothing to hide", "", None or "") == "nothing to hide"


class TestFirstSet:
    def test_zero_is_a_valid_coordinate(self):
        # lat/lon of exactly 0.0 is the equator / prime meridian, not "missing".
        assert _first_set(None, 0.0) == 0.0
        assert _first_set(0.0, 12.0) == 0.0

    def test_falls_through_to_later_values(self):
        assert _first_set(None, None, 5) == 5
        assert _first_set(None, None) is None


class TestViewBounds:
    def test_bounds_bracket_the_centre(self):
        lat_min, lon_min, lat_max, lon_max = _view_bounds(36.0, -86.8, 7, 520, 444)
        assert lat_min < 36.0 < lat_max
        assert lon_min < -86.8 < lon_max

    def test_zoom_7_view_spans_roughly_a_hundred_km(self):
        # Sanity check on the projection: at zoom 7 with 512px tiles the scale is
        # ~0.5 km/px, so a 520px wide view spans a bit over 250 km of longitude.
        _, lon_min, _, lon_max = _view_bounds(36.0, -86.8, 7, 520, 444)
        km = (lon_max - lon_min) * 111.32 * math.cos(math.radians(36.0))
        assert 200 < km < 300


class TestTileCache:
    def test_second_fetch_serves_from_disk(self, tmp_path, monkeypatch):
        monkeypatch.setattr(W_MOD, "_TILE_CACHE_DIR", str(tmp_path / "tiles"))
        buf = io.BytesIO()
        Image.new("RGBA", (8, 8), (1, 2, 3, 255)).save(buf, format="PNG")
        payload = buf.getvalue()

        calls = []
        def fake_get(url, **kw):
            calls.append(url)
            resp = MagicMock()
            resp.status_code = 200
            resp.content = payload
            return resp

        args = ("/v2/radar/past_0", 0, 0, 0, 0, 7, 8, 4, {}, 0, 0, 8, 8)
        with patch("modules.weather.requests.get", side_effect=fake_get):
            first = W_MOD._fetch_rv_frame(*args)
            second = W_MOD._fetch_rv_frame(*args)
        assert len(calls) == 1, "second fetch should have hit the disk cache"
        assert list(first.getdata()) == list(second.getdata())

    def test_strict_raises_on_failed_tile(self, tmp_path, monkeypatch):
        monkeypatch.setattr(W_MOD, "_TILE_CACHE_DIR", str(tmp_path / "tiles"))
        resp = MagicMock()
        resp.status_code = 404
        args = ("/v2/radar/past_9", 0, 0, 0, 0, 7, 8, 4, {}, 0, 0, 8, 8)
        monkeypatch.setattr(W_MOD, "_RV_TILE_RETRY_DELAY", 0)
        with patch("modules.weather.requests.get", return_value=resp):
            W_MOD._fetch_rv_frame(*args)  # lenient: transparent canvas, no raise
            with pytest.raises(W_MOD._RVTileError):
                W_MOD._fetch_rv_frame(*args, strict=True)

    def test_strict_retries_transient_failure(self, tmp_path, monkeypatch):
        monkeypatch.setattr(W_MOD, "_TILE_CACHE_DIR", str(tmp_path / "tiles"))
        monkeypatch.setattr(W_MOD, "_RV_TILE_RETRY_DELAY", 0)
        buf = io.BytesIO()
        Image.new("RGBA", (8, 8), (255, 0, 0, 255)).save(buf, "PNG")
        bad = MagicMock(status_code=503)
        good = MagicMock(status_code=200, content=buf.getvalue())
        args = ("/v2/radar/past_8", 0, 0, 0, 0, 7, 8, 4, {}, 0, 0, 8, 8)
        with patch("modules.weather.requests.get", side_effect=[bad, good]) as get:
            img = W_MOD._fetch_rv_frame(*args, strict=True)
        assert get.call_count == 2
        assert img.getpixel((0, 0)) == (255, 0, 0, 255)

    def test_prune_keeps_newest(self, tmp_path, monkeypatch):
        cache = tmp_path / "tiles"
        cache.mkdir()
        monkeypatch.setattr(W_MOD, "_TILE_CACHE_DIR", str(cache))
        for i in range(10):
            p = cache / f"{i}.png"
            p.write_bytes(b"x")
            os.utime(p, (i, i))
        W_MOD._prune_tile_cache(max_files=4)
        assert sorted(int(p.stem) for p in cache.iterdir()) == [6, 7, 8, 9]


class TestDrawRangeRings:
    def test_disabled_via_config_draws_nothing(self):
        img = Image.new("RGB", (300, 300), (255, 255, 255))
        _draw_range_rings(img, km_per_px=0.5, config={"rainviewer_range_rings": False})
        assert set(img.getdata()) == {(255, 255, 255)}

    def test_draws_black_and_white_ring_and_crosshair(self):
        # km_per_px chosen so all 3 rings fit comfortably inside a 300x300 canvas.
        img = Image.new("RGB", (300, 300), (255, 255, 255))
        _draw_range_rings(img, km_per_px=1.0, config={})
        colors = set(img.getdata())
        assert (0, 0, 0) in colors
        assert (255, 255, 255) in colors

    def test_rings_larger_than_canvas_are_skipped(self):
        # At 0.01 km/px even the smallest (25 km) ring has radius 2500px on a
        # 20x20 canvas -- nowhere near fitting inside min(W,H)/2 -- so nothing
        # should be drawn.
        img = Image.new("RGB", (20, 20), (255, 255, 255))
        _draw_range_rings(img, km_per_px=0.01, config={})
        assert set(img.getdata()) == {(255, 255, 255)}

    def test_default_is_enabled(self):
        img = Image.new("RGB", (300, 300), (255, 255, 255))
        _draw_range_rings(img, km_per_px=1.0, config={})  # no explicit flag
        assert (0, 0, 0) in set(img.getdata())


class TestPickAdaptiveZoom:
    def _rgba(self, size, blob=None):
        alpha = np.zeros(size, dtype=np.uint8)
        if blob is not None:
            (y0, y1, x0, x1) = blob
            alpha[y0:y1, x0:x1] = 255
        rgb = np.zeros((*size, 3), dtype=np.uint8)
        return Image.fromarray(np.dstack([rgb, alpha]), "RGBA")

    def test_disabled_via_config_returns_none(self):
        img = self._rgba((40, 40))  # empty frame, would otherwise zoom out
        assert _pick_adaptive_zoom(img, 7, 0.5, {"rainviewer_adaptive_zoom": False}) is None

    def test_empty_frame_zooms_out(self):
        img = self._rgba((40, 40))
        assert _pick_adaptive_zoom(img, 7, 0.5, {}) == 6

    def test_empty_frame_at_min_zoom_stays_put(self):
        img = self._rgba((40, 40))
        assert _pick_adaptive_zoom(img, _ADAPTIVE_ZOOM_MIN, 0.5, {}) is None

    def test_nearby_cell_zooms_in(self):
        # A blob right at the centre of a 40x40 frame at 1 km/px is ~0 km away.
        # Base zoom must be below _ADAPTIVE_ZOOM_MAX (RainViewer's free-tier
        # cap of 7) for there to be any headroom to zoom in.
        img = self._rgba((40, 40), blob=(18, 22, 18, 22))
        assert _pick_adaptive_zoom(img, _ADAPTIVE_ZOOM_MAX - 1, 1.0, {}) == _ADAPTIVE_ZOOM_MAX

    def test_nearby_cell_at_max_zoom_stays_put(self):
        img = self._rgba((40, 40), blob=(18, 22, 18, 22))
        assert _pick_adaptive_zoom(img, _ADAPTIVE_ZOOM_MAX, 1.0, {}) is None

    def test_distant_cell_no_change(self):
        # A blob in the far corner of a 200x200 frame at 1 km/px is well past
        # _ADAPTIVE_ZOOM_NEAR_KM from centre.
        img = self._rgba((200, 200), blob=(2, 6, 2, 6))
        assert (
            math.hypot(4 - 100, 4 - 100) * 1.0 > _ADAPTIVE_ZOOM_NEAR_KM
        )  # sanity-check the fixture
        assert _pick_adaptive_zoom(img, 7, 1.0, {}) is None


class TestClassifyTrend:
    def test_increasing_mass_is_intensifying(self):
        assert _classify_trend([100.0, 130.0, 200.0]) == "Intensifying"

    def test_decreasing_mass_is_weakening(self):
        assert _classify_trend([200.0, 130.0, 100.0]) == "Weakening"

    def test_flat_mass_is_steady(self):
        assert _classify_trend([100.0, 101.0, 102.0]) == "Steady"

    def test_small_noise_stays_steady(self):
        # ~5% change, well under the 15% threshold.
        assert _classify_trend([100.0, 100.0, 105.0]) == "Steady"

    def test_wrong_length_returns_none(self):
        assert _classify_trend([100.0, 200.0]) is None
        assert _classify_trend([]) is None


class TestDrawDashedPolyline:
    def test_produces_gaps_not_a_solid_line(self):
        img = Image.new("RGBA", (100, 20), (0, 0, 0, 0))
        draw = ImageDraw.Draw(img)
        _draw_dashed_polyline(draw, [(0, 10), (99, 10)], (0, 0, 0, 255), 1, dash=6, gap=4)
        row = [img.getpixel((x, 10))[3] for x in range(100)]
        assert any(a == 0 for a in row), "expected gaps in the dash pattern"
        assert any(a > 0 for a in row), "expected some ink from the dash pattern"

    def test_degenerate_single_point_does_not_crash(self):
        img = Image.new("RGBA", (10, 10), (0, 0, 0, 0))
        draw = ImageDraw.Draw(img)
        _draw_dashed_polyline(draw, [(5, 5)], (0, 0, 0, 255), 1)  # no crash

    def test_zero_length_segment_does_not_crash(self):
        img = Image.new("RGBA", (10, 10), (0, 0, 0, 0))
        draw = ImageDraw.Draw(img)
        _draw_dashed_polyline(draw, [(5, 5), (5, 5), (9, 5)], (0, 0, 0, 255), 1)


class TestFetchAdminBoundaries:
    def test_network_failure_returns_transparent_layer(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        with patch("modules.weather.requests.get", side_effect=Exception("boom")):
            img = _fetch_admin_boundaries(36.0, -86.8, 7, 512, 100, 100)
        assert img.size == (100, 100)
        # Fully transparent: every pixel's alpha channel is 0. (A tuple like
        # (0, 0, 0, 0) is itself truthy, so check the alpha band explicitly
        # rather than `any(img.getdata())`.)
        assert all(px[3] == 0 for px in img.getdata())

    def test_second_call_serves_from_disk_cache(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        calls = []

        def fake_get(url, **kw):
            calls.append(url)
            resp = MagicMock()
            resp.raise_for_status = lambda: None
            resp.json = lambda: {"elements": []}
            return resp

        with patch("modules.weather.requests.get", side_effect=fake_get):
            _fetch_admin_boundaries(36.0, -86.8, 7, 512, 100, 100)
            _fetch_admin_boundaries(36.0, -86.8, 7, 512, 100, 100)
        assert len(calls) == 1, "second call should have hit the 24h disk cache"


class TestDrawStormMotionOverlay:
    """_draw_storm_motion_overlay ties together clustering, arrow drawing, and
    the caption line — none of which had an integration-level test before,
    despite this being the exact function two prior bugs shipped in (arrow
    direction negation, invisible thin arrows). Sub-helpers (clustering,
    bearing, speed) are covered separately above; these tests exercise the
    function that actually calls them and paints the canvas."""

    @staticmethod
    def _empty_mask(size=(200, 200)):
        return Image.new("RGBA", size, (0, 0, 0, 0))

    @staticmethod
    def _mask_block(size, box):
        h, w = size
        alpha = np.zeros((h, w), dtype=np.uint8)
        y0, x0, y1, x1 = box
        alpha[y0:y1, x0:x1] = 255
        return Image.fromarray(np.dstack([np.zeros((h, w, 3), np.uint8), alpha]), "RGBA")

    def test_weak_motion_returns_none_and_leaves_canvas_untouched(self):
        img = Image.new("RGB", (200, 200), (255, 255, 255))
        result = _draw_storm_motion_overlay(
            img, (0.5, 0.2), self._empty_mask(), {}, km_per_px=0.5, frame_interval_min=10,
        )
        assert result is None
        assert set(img.getdata()) == {(255, 255, 255)}

    def test_zero_frame_interval_returns_none_despite_real_motion(self):
        # _storm_speed_kmh guards div-by-zero -> 0 km/h -> overlay bails out,
        # even though the displacement itself is well above the weak-signal gate.
        img = Image.new("RGB", (200, 200), (255, 255, 255))
        vectors = [(100 + i * 20, 100, 10.0, 0.0) for i in range(5)]
        result = _draw_storm_motion_overlay(
            img, (10.0, 0.0), self._empty_mask(), {}, km_per_px=0.5, frame_interval_min=0,
            vectors=vectors,
        )
        assert result is None

    def test_single_cluster_draws_arrow_with_white_halo_and_black_core(self):
        img = Image.new("RGB", (200, 200), (255, 255, 255))
        vectors = [(100 + i * 20, 100, 10.0, 0.0) for i in range(5)]
        lines = _draw_storm_motion_overlay(
            img, (10.0, 0.0), self._empty_mask(), {}, km_per_px=0.5, frame_interval_min=10,
            vectors=vectors,
        )
        assert lines is not None
        assert lines[0].startswith("Storm ")  # singular label, one cluster
        colors = set(img.getdata())
        assert (0, 0, 0) in colors, "arrow core must be drawn"
        assert (255, 255, 255) in colors, "white halo must still leave background visible"

    def test_direction_is_not_negated_in_fallback_path(self):
        # No vectors supplied -> falls back to the raw motion vector directly,
        # exercising the same (dx, dy) convention the fallback path uses rather
        # than a cluster-derived heading. Motion is east + north (dy<0).
        img = Image.new("RGB", (200, 200), (255, 255, 255))
        mask = self._mask_block((200, 200), (80, 80, 120, 120))  # ample interior blob
        lines = _draw_storm_motion_overlay(
            img, (10.0, -6.0), mask, {}, km_per_px=0.5, frame_interval_min=10, vectors=[],
        )
        assert lines is not None
        assert "NE" in lines[0], f"expected a north-easterly heading, got: {lines[0]!r}"

    def test_multiple_diverging_clusters_get_separate_arrows_and_plural_label(self):
        img = Image.new("RGB", (300, 200), (255, 255, 255))
        east = [(80 + i * 15, 100, 10.0, 0.0) for i in range(5)]
        west = [(220 - i * 15, 100, -10.0, 0.0) for i in range(5)]
        lines = _draw_storm_motion_overlay(
            img, (10.0, 0.0), self._empty_mask((200, 300)), {}, km_per_px=0.5,
            frame_interval_min=10, vectors=east + west,
        )
        assert lines is not None
        assert lines[0].startswith("Storms "), "two live clusters should pluralize the label"

    def test_caption_describes_dominant_cluster_not_an_average(self):
        # Dominant (6-member) cluster heads due east; a smaller (3-member)
        # cluster heads due north. Averaging would report something like NE —
        # the caption must instead describe the largest cluster only.
        img = Image.new("RGB", (300, 300), (255, 255, 255))
        east = [(80 + i * 15, 150, 10.0, 0.0) for i in range(6)]
        north = [(220, 80 + i * 15, 0.0, -10.0) for i in range(3)]
        lines = _draw_storm_motion_overlay(
            img, (10.0, 0.0), self._empty_mask((300, 300)), {}, km_per_px=0.5,
            frame_interval_min=10, vectors=east + north,
        )
        assert lines is not None
        assert " E " in f" {lines[0]} ", f"expected the dominant (east) cluster's heading, got: {lines[0]!r}"

    def test_arrival_line_present_when_precip_reaches_home(self):
        img = Image.new("RGB", (200, 200), (255, 255, 255))
        vectors = [(100 + i * 20, 100, 10.0, 0.0) for i in range(5)]
        # Precip sits just upwind of the canvas centre (100, 100).
        mask = self._mask_block((200, 200), (90, 70, 110, 90))
        lines = _draw_storm_motion_overlay(
            img, (10.0, 0.0), mask, {}, km_per_px=0.5, frame_interval_min=10, vectors=vectors,
        )
        assert lines is not None
        assert any("Rain here" in line for line in lines)

    def test_arrival_line_omitted_when_no_precip_in_mask(self):
        img = Image.new("RGB", (200, 200), (255, 255, 255))
        vectors = [(100 + i * 20, 100, 10.0, 0.0) for i in range(5)]
        lines = _draw_storm_motion_overlay(
            img, (10.0, 0.0), self._empty_mask(), {}, km_per_px=0.5, frame_interval_min=10,
            vectors=vectors,
        )
        assert lines is not None
        assert not any("Rain here" in line for line in lines)

    def test_metric_units_reported_when_configured(self):
        img = Image.new("RGB", (200, 200), (255, 255, 255))
        vectors = [(100 + i * 20, 100, 10.0, 0.0) for i in range(5)]
        lines = _draw_storm_motion_overlay(
            img, (10.0, 0.0), self._empty_mask(), {"radar_speed_units": "kmh"},
            km_per_px=0.5, frame_interval_min=10, vectors=vectors,
        )
        assert lines is not None
        assert "km/h" in lines[0]
        assert "mph" not in lines[0]


class TestAlertPanelInversionAndParkingInset:
    def test_snap_panel_bw_alert_makes_field_red_text_white_keeps_color_and_keep_boxes(self):
        from PIL import Image
        from modules.weather import _snap_panel_bw
        img = Image.new("RGB", (20, 10), (255, 255, 255))
        img.putpixel((1, 1), (0, 0, 0))
        img.putpixel((2, 1), (90, 90, 90))      # anti-aliased dark grey -> text
        img.putpixel((3, 1), (255, 128, 0))     # saturated stripe -> untouched
        _snap_panel_bw(img, (0, 0, 20, 10), alert_bg=(255, 0, 0), keep_boxes=[(10, 0, 20, 10)])
        assert img.getpixel((0, 0)) == (255, 0, 0)       # white field -> red
        assert img.getpixel((1, 1)) == (255, 255, 255)   # black text -> white
        assert img.getpixel((2, 1)) == (255, 255, 255)
        assert img.getpixel((3, 1)) == (255, 128, 0)
        assert img.getpixel((15, 5)) == (255, 255, 255)  # keep box (QR) untouched

    def test_snap_panel_bw_no_invert_only_cleans_grey(self):
        from PIL import Image
        from modules.weather import _snap_panel_bw
        img = Image.new("RGB", (4, 4), (255, 255, 255))
        img.putpixel((0, 0), (60, 60, 60))
        _snap_panel_bw(img, (0, 0, 4, 4))
        assert img.getpixel((0, 0)) == (0, 0, 0)
        assert img.getpixel((3, 3)) == (255, 255, 255)

    def test_parking_bars_draw_in_palette_and_survive_no_data(self, monkeypatch):
        from PIL import Image
        from modules import weather
        img = Image.new("RGB", (800, 480), (255, 255, 255))
        garages = [{"name": "Second Avenue", "occupied": 200, "total": 257},
                   {"name": "Fourth Avenue", "occupied": 40, "total": 333}]
        monkeypatch.setattr(weather, "_get_parking_garages", lambda c: garages)
        y = weather._draw_parking_bars(img, {}, 520, 280, 300)
        assert y > 300
        colors = {c for _, c in img.getcolors(1 << 20)}
        assert (255, 0, 0) in colors and (0, 255, 0) in colors   # 78% red, 12% green
        assert colors <= {(255, 255, 255), (0, 0, 0), (255, 0, 0), (0, 255, 0), (255, 128, 0)}
        blank = Image.new("RGB", (800, 480), (255, 255, 255))
        monkeypatch.setattr(weather, "_get_parking_garages", lambda c: [])
        assert weather._draw_parking_bars(blank, {}, 520, 280, 300) == 300
        assert blank.getcolors() == [(800 * 480, (255, 255, 255))]

    def test_parking_name_clears_a_three_digit_open_count(self, monkeypatch):
        from modules import weather
        monkeypatch.setattr(weather, "_get_parking_garages", lambda c: [
            {"name": n, "total": 888, "occupied": 0} for n in ("Second Avenue", "Fourth Avenue")])
        img = Image.new("RGB", (800, 480), (255, 255, 255))
        gauges = []
        weather._draw_parking_bars(img, {}, 520, 280, 300, gauge_boxes=gauges)
        for x0, y0, x1, _ in gauges:
            inked = [x for x in range(x0 - 2, x1 + 2)
                     if any(img.getpixel((x, y)) == (0, 0, 0) for y in range(300, y0 - 2))]
            gaps = [b - a - 1 for a, b in zip(inked, inked[1:])]
            assert max(gaps) >= 6  # clear space between the name and the count

    def test_parking_bar_ticks_mark_where_it_turns_orange_and_red(self, monkeypatch):
        from modules import weather
        monkeypatch.setattr(weather, "_get_parking_garages",
                            lambda c: [{"name": "Second Avenue", "total": 100, "occupied": 60}])
        img = Image.new("RGB", (800, 480), (255, 255, 255))
        gauges = []
        weather._draw_parking_bars(img, {}, 520, 280, 300, gauge_boxes=gauges)
        [(x0, y0, x1, y1)] = gauges
        inner = (x1 - 1) - x0 + 1 - 4
        mid = (y0 + y1) // 2
        assert img.getpixel((x0 + 2 + int(inner * 0.5), mid)) == (255, 255, 255)   # over the fill
        assert img.getpixel((x0 + 2 + int(inner * 0.5) - 1, mid)) == (255, 128, 0)  # 60%: orange
        assert img.getpixel((x0 + 2 + int(inner * 0.75), mid)) == (0, 0, 0)         # past it

    @pytest.mark.parametrize("field", [(255, 0, 0), (255, 128, 0), (0, 255, 0)])
    @pytest.mark.parametrize("occupied", [40, 60, 90])
    def test_alert_parking_fill_is_framed_in_white_on_every_field(self, monkeypatch, field, occupied):
        from PIL import Image
        from modules import weather
        monkeypatch.setattr(weather, "_get_parking_garages",
                            lambda c: [{"name": "Second Avenue", "total": 100, "occupied": occupied}])
        img = Image.new("RGB", (800, 480), (255, 255, 255))
        gauges = []
        end = weather._draw_parking_bars(img, {}, 520, 280, 300, gauge_boxes=gauges, alert=True)
        weather._snap_panel_bw(img, (521, 21, 800, 480), alert_bg=field, keep_boxes=gauges)
        [(x0, y0, x1, y1)] = gauges
        assert {c for _, c in img.crop(gauges[0]).getcolors()} == {(0, 0, 0), (255, 255, 255)}
        ring = img.crop(gauges[0])
        w, h = ring.size
        assert all(ring.getpixel((x, y)) == (255, 255, 255)          # black never touches the field
                   for x in range(w) for y in range(h)
                   if min(x, y, w - 1 - x, h - 1 - y) < 4)
        assert img.getpixel((x0 + 4, y0 + 9)) == (0, 0, 0)           # fill
        assert img.getpixel((x1 - 4, y0 + 9)) == (255, 255, 255)     # empty part
        labels = {c for _, c in img.crop((528, 300, 792, y0)).getcolors()}
        assert labels == {field, (255, 255, 255)}
        assert img.getpixel((x0 + 4, end - 1)) == field


# The box width limits the size, so longer readings come out shorter.
@pytest.mark.parametrize("temp, min_height", [(57, 18), (101, 14), (-12, 15)])
def test_hourly_temperature_is_large_and_clear_of_its_box(temp, min_height):
    from modules import weather
    img = Image.new("RGB", (800, 480), (255, 255, 255))
    hourly = [{"time": "12 PM", "temp": temp, "desc": "Overcast", "precip": 0, "uv": 0}] * 5
    weather._draw_hourly_uv_boxes(img, {"hourly_forecast": hourly}, {}, 520, 280, 415)
    # First box spans x 528..578; look only at the band between time and description.
    ink = (np.array(img.crop((529, 434, 578, 462)).convert("L")) < 128)
    rows, cols = np.where(ink)
    assert rows.max() - rows.min() + 1 >= min_height  # digit height in pixels
    assert cols.min() >= 2 and cols.max() <= ink.shape[1] - 3


class TestStaleConditionsAgeCap:
    @pytest.fixture(autouse=True)
    def _fresh(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        W_MOD._conditions_cache = {"data": None, "ts": 0}
        W_MOD._last_good_conditions = {"data": None, "ts": 0}
        yield
        W_MOD._conditions_cache = {"data": None, "ts": 0}
        W_MOD._last_good_conditions = {"data": None, "ts": 0}

    def _seed(self, age_s):
        W_MOD._save_last_good_conditions_to_disk({"temp": 70, "weather_desc": "Clear"}, time.time() - age_s)

    @patch("modules.weather.requests.get", side_effect=Exception("down"))
    def test_recent_cache_is_used_and_labelled(self, _get):
        self._seed(600)
        r = fetch_current_conditions(35.9, -86.8, {})
        assert r["temp"] == 70 and r["stale_as_of"]

    @patch("modules.weather.requests.get", side_effect=Exception("down"))
    def test_cache_older_than_cap_gives_no_data(self, _get):
        self._seed(W_MOD._CONDITIONS_MAX_STALE + 60)
        assert fetch_current_conditions(35.9, -86.8, {}) is None

    @patch("modules.weather.requests.get", side_effect=Exception("down"))
    def test_label_includes_weekday_when_not_from_today(self, _get):
        self._seed(30 * 3600)  # always a different calendar day
        with patch.object(W_MOD, "_CONDITIONS_MAX_STALE", 48 * 3600):
            r = fetch_current_conditions(35.9, -86.8, {})
        assert r["stale_as_of"].split()[0] in {"Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"}


class TestUniversalBlueRemap:
    """RainViewer serves one 'Universal Blue' palette; intensity must survive the remap."""

    @staticmethod
    def _classify(rgb):
        return _remap_radar_seven_color(Image.new("RGB", (1, 1), rgb)).getpixel((0, 0))

    def test_light_rain_is_blue(self):
        assert self._classify((136, 221, 238)) == (0, 0, 255)

    def test_moderate_rain_is_green(self):
        assert self._classify((0, 154, 213)) == (0, 255, 0)

    def test_heavy_core_is_not_light_blue(self):
        # Darkest blue of the ramp: used to collapse onto the lightest tier.
        assert self._classify((0, 71, 104)) == (255, 255, 0)

    def test_ramp_intensity_never_decreases_as_blue_darkens(self):
        order = [(0, 0, 255), (0, 255, 0), (255, 255, 0)]
        ramp = [(136, 221, 238), (0, 163, 224), (0, 119, 170), (0, 98, 149), (0, 71, 104)]
        ranks = [order.index(self._classify(c)) for c in ramp]
        assert ranks == sorted(ranks)

    def test_snow_ramp_is_kept_not_dropped_as_background(self):
        assert self._classify((222, 208, 151)) == (0, 0, 255)
        assert self._classify((108, 104, 93)) == (0, 255, 0)

    def test_severe_warm_colors_still_tier_up(self):
        assert self._classify((255, 238, 0)) == (255, 128, 0)
        assert self._classify((255, 68, 0)) == (255, 0, 0)


class TestRidgeCleanup:
    def test_road_red_becomes_black(self):
        img = Image.new("RGB", (4, 1), (255, 255, 255))
        img.putpixel((1, 0), (156, 15, 15))
        img.putpixel((2, 0), (182, 79, 79))      # anti-aliased edge, still dark
        img.putpixel((3, 0), (236, 207, 207))    # faint edge fades to white
        out = W_MOD._blacken_ridge_roads(img)
        assert [out.getpixel((x, 0)) for x in range(4)] == [
            (255, 255, 255), (0, 0, 0), (0, 0, 0), (255, 255, 255)]

    def test_reflectivity_colors_are_left_alone(self):
        for rgb in [(253, 0, 0), (252, 168, 0), (199, 21, 133), (255, 255, 0)]:
            img = Image.new("RGB", (1, 1), rgb)
            assert W_MOD._blacken_ridge_roads(img).getpixel((0, 0)) == rgb

    def test_anti_aliased_greys_snap_to_black_or_white_but_color_survives(self):
        img = Image.new("RGB", (4, 1), (255, 255, 255))
        img.putpixel((0, 0), (90, 90, 90))      # AA'd road/label edge
        img.putpixel((1, 0), (200, 200, 200))   # faint county line
        img.putpixel((2, 0), (0, 200, 0))       # a real echo
        W_MOD._snap_ridge_greys(img, (0, 0, 4, 1))
        assert [img.getpixel((x, 0)) for x in range(4)] == [
            (0, 0, 0), (255, 255, 255), (0, 200, 0), (255, 255, 255)]


class TestRadarModeResolution:
    def test_full_is_the_seven_color_layout(self):
        assert W_MOD._resolve_radar_mode({"radar_mode": "full"}, {}) == "seven_color"

    def test_explicit_modes_pass_through(self):
        for m in ("panel", "crop", "fit", "seven_color"):
            assert W_MOD._resolve_radar_mode({"radar_mode": m}, {}) == m

    def test_dynamic_goes_full_when_precip_nearby(self):
        with patch.object(W_MOD, "_precip_nearby", return_value=True):
            assert W_MOD._resolve_radar_mode({"radar_mode": "dynamic"}, {}) == "seven_color"

    def test_dynamic_keeps_panel_when_clear_or_unknown(self):
        for answer in (False, None):
            with patch.object(W_MOD, "_precip_nearby", return_value=answer):
                assert W_MOD._resolve_radar_mode({"radar_mode": "dynamic"}, {}) == "panel"


class TestEchoArea:
    @staticmethod
    def _frame(box):
        a = np.zeros((444, 800, 4), dtype=np.uint8)
        x0, y0, x1, y1 = box
        a[y0:y1, x0:x1] = (0, 0, 255, 255)
        return Image.fromarray(a, "RGBA")

    def test_empty_frame_has_no_area(self):
        assert W_MOD._echo_area_km2(self._frame((0, 0, 0, 0)), 36.0, 6, 100) == 0

    def test_echo_at_home_counts(self):
        assert W_MOD._echo_area_km2(self._frame((395, 217, 405, 227)), 36.0, 6, 100) > 50

    def test_echo_beyond_radius_is_ignored(self):
        # ~380 px (~370 km at zoom 6) east of centre.
        assert W_MOD._echo_area_km2(self._frame((770, 217, 790, 237)), 36.0, 6, 100) == 0


import modules.weather as weather


class TestRadarResilience:
    """Roads/radar must survive Overpass and RainViewer outages."""

    def test_stale_road_cache_used_when_overpass_down(self, tmp_path, monkeypatch):
        import json, time
        from unittest.mock import patch
        monkeypatch.chdir(tmp_path)
        (tmp_path / "data").mkdir()
        key = "35.0000,-86.0000,6,motorway,v2"
        ways = [{"m": 1, "p": [[35.0, -86.1], [35.0, -85.9]]}]
        (tmp_path / "data" / "osm_roads_cache.json").write_text(json.dumps(
            {"entries": {key: {"ts": time.time() - 10 * 86400, "ways": ways}}, "failed": {}}))
        with patch.object(weather.requests, "get", side_effect=OSError("down")):
            img = weather._fetch_osm_roads(35.0, -86.0, 6, 512, 520, 480)
        assert img.getchannel("A").getbbox() is not None  # roads were drawn

    def test_other_zoom_cache_used_as_fallback(self):
        cache = {"entries": {"35.0000,-86.0000,6,motorway,v2": {"ts": 1, "ways": [1]}}}
        assert weather._stale_road_ways(cache, None, 35.0, -86.0) == [1]
        assert weather._stale_road_ways(cache, None, 40.0, -86.0) is None

    def test_tighter_zoom_cache_not_used_as_fallback(self):
        # Zoom-6 roads cover only the middle of a zoom-5 view; drawing them there
        # put a box of roads in an empty map.
        cache = {"entries": {"35.0000,-86.0000,6,motorway,v2": {"ts": 1, "ways": [1]}}}
        assert weather._stale_road_ways(cache, None, 35.0, -86.0, 5) is None
        assert weather._stale_road_ways(cache, None, 35.0, -86.0, 6) == [1]
        wider = {"entries": {"35.0000,-86.0000,5,motorway,v2": {"ts": 1, "ways": [2]}}}
        assert weather._stale_road_ways(wider, None, 35.0, -86.0, 6) == [2]

    def test_wide_view_is_fetched_in_small_pieces(self, tmp_path, monkeypatch):
        from unittest.mock import patch, MagicMock
        monkeypatch.chdir(tmp_path)
        resp = MagicMock()
        resp.json.return_value = {"elements": [
            {"type": "way", "tags": {"highway": "motorway"},
             "geometry": [{"lat": 35.0, "lon": -86.1}, {"lat": 35.0, "lon": -85.9}]}]}
        with patch.object(weather.requests, "get", return_value=resp) as get:
            img = weather._fetch_osm_roads(35.0, -86.0, 5, 512, 520, 480)
            assert get.call_count == 9  # 3x3 pieces, each well under a zoom-6 query
            weather._fetch_osm_roads(35.0, -86.0, 5, 512, 520, 480)
            assert get.call_count == 9  # second call served from cache
        assert img.getchannel("A").getbbox() is not None

    def test_failed_fetch_resumes_from_saved_pieces(self, tmp_path, monkeypatch):
        import json
        from unittest.mock import patch, MagicMock
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(weather, "_ROAD_RETRY_S", 0)
        resp = MagicMock()
        resp.json.return_value = {"elements": [
            {"type": "way", "tags": {"highway": "motorway"},
             "geometry": [{"lat": 35.0, "lon": -86.1}, {"lat": 35.0, "lon": -85.9}]}]}
        # Pieces 1-4 succeed, then Overpass dies on every mirror (2 per piece).
        results = [resp] * 4 + [OSError("502")] * 2
        with patch.object(weather.requests, "get", side_effect=results):
            weather._fetch_osm_roads(35.0, -86.0, 5, 512, 520, 480)
        # Retry: only the 5 missing pieces are requested, not all 9.
        with patch.object(weather.requests, "get", return_value=resp) as get:
            img = weather._fetch_osm_roads(35.0, -86.0, 5, 512, 520, 480)
        assert get.call_count == 5
        assert img.getchannel("A").getbbox() is not None
        saved = json.load(open("data/osm_roads_cache.json"))
        assert saved["pieces"] == {}  # folded into the full entry once complete
        assert any(k.startswith("35.0000,-86.0000,5,") for k in saved["entries"])

    def test_roads_ready_needs_equal_or_wider_cache(self, tmp_path, monkeypatch):
        import json, time
        monkeypatch.chdir(tmp_path)
        (tmp_path / "data").mkdir()
        assert weather._roads_ready(35.0, -86.0, 5) is False  # no cache file
        ways = [{"m": 1, "p": [[35.0, -86.1], [35.0, -85.9]]}]
        entries = {"35.0000,-86.0000,6,motorway,v2": {"ts": time.time(), "ways": ways}}
        (tmp_path / "data" / "osm_roads_cache.json").write_text(
            json.dumps({"entries": entries, "failed": {}}))
        assert weather._roads_ready(35.0, -86.0, 6) is True
        assert weather._roads_ready(35.0, -86.0, 5) is False  # zoom-6 roads don't cover zoom 5
        entries["35.0000,-86.0000,5,motorway,v2"] = {"ts": time.time(), "ways": ways}
        (tmp_path / "data" / "osm_roads_cache.json").write_text(
            json.dumps({"entries": entries, "failed": {}}))
        assert weather._roads_ready(35.0, -86.0, 5) is True

    def test_strict_frame_raises_on_missing_tile(self, tmp_path, monkeypatch):
        from unittest.mock import patch, MagicMock
        monkeypatch.setattr(weather, "_TILE_CACHE_DIR", str(tmp_path))
        monkeypatch.setattr(weather.time, "sleep", lambda s: None)
        resp = MagicMock(status_code=404)
        with patch.object(weather.requests, "get", return_value=resp):
            with pytest.raises(weather._RVTileError):
                weather._fetch_rv_frame("/v2/radar/x", 0, 0, 0, 0, 6, 512, 4, {},
                                        0, 0, 100, 100, strict=True)


class TestRainViewerFallsBackToRidge:
    def _cfg(self, mode):
        return {"station": {"name": "KOHX", "location": "Nashville"}, "radar_source": "rainviewer",
                "radar_mode": mode, "forecast_location": {"latitude": 36.0, "longitude": -86.0}}

    def test_ridge_fetched_when_rainviewer_fails(self, tmp_path, monkeypatch):
        gif = io.BytesIO()
        Image.new("RGB", (600, 550), (255, 255, 255)).save(gif, "GIF")
        resp = MagicMock(content=gif.getvalue(), headers={"Content-Type": "image/gif"})
        for mode in ("panel", "full"):
            (tmp_path / mode).mkdir()  # fresh output dir: an identical image reads as "unchanged"
            monkeypatch.chdir(tmp_path / mode)
            with patch.object(W_MOD, "_fetch_rainviewer_image", return_value=(None, None)), \
                 patch.object(W_MOD, "_fetch_radar_image", return_value=resp) as ridge, \
                 patch.object(W_MOD, "get_local_alert", return_value=None):
                path, updated, _ = W_MOD.generate_weather_image(self._cfg(mode))
            assert ridge.called, mode
            assert path is not None, mode

    def test_both_sources_failing_returns_none(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        with patch.object(W_MOD, "_fetch_rainviewer_image", return_value=(None, None)), \
             patch.object(W_MOD, "_fetch_radar_image", return_value=None):
            assert W_MOD.generate_weather_image(self._cfg("panel")) == (None, False, None)


class TestAuditRegressions:
    def test_unchanged_image_is_not_reported_as_failure(self, tmp_path, monkeypatch):
        """(None, False) means "fetch failed" and triggers the stale banner."""
        monkeypatch.chdir(tmp_path)
        gif = io.BytesIO()
        Image.new("RGB", (600, 550), (255, 255, 255)).save(gif, "GIF")
        resp = MagicMock(content=gif.getvalue(), headers={"Content-Type": "image/gif"})
        cfg = {"station": {"name": "KOHX", "location": "Nashville"}, "radar_source": "ridge",
               "radar_mode": "fit"}
        with patch.object(W_MOD, "_fetch_radar_image", return_value=resp), \
             patch.object(W_MOD, "get_local_alert", return_value=None):
            first = W_MOD.generate_weather_image(cfg)
            second = W_MOD.generate_weather_image(cfg)
        assert first[0] is not None and first[1] is True
        assert second[0] is not None and second[1] is False

    def test_nowcast_outline_ignores_frame_edge(self):
        img = Image.new("RGB", (40, 40), (255, 255, 255))
        ghost = Image.new("RGBA", (40, 40), (0, 0, 0, 0))
        ghost.paste((0, 0, 255, 255), (0, 0, 40, 20))  # rain fills the whole top half
        W_MOD._draw_nowcast_outline(img, ghost)
        # the left/right/top frame edges must stay undrawn; only the y=20 front is a boundary
        assert img.getpixel((0, 5)) == (255, 255, 255)
        assert img.getpixel((20, 0)) == (255, 255, 255)

    def test_lightning_error_shape_returns_empty(self):
        resp = MagicMock()
        resp.json.return_value = {"response": {"error": "x"}}
        with patch.object(W_MOD.requests, "get", return_value=resp):
            assert W_MOD._fetch_lightning_strikes(36, -86, {}, "id", "secret") == []


class TestNationalRadar:
    ON = {"national_radar_when_quiet": True}

    TURN = {"ts": 100_000 - 2880, "quiet": True, "national": False}  # local up 48 min

    def _due(self, shown, config=None, quiet=True):
        config = self.ON if config is None else config
        return W_MOD._national_radar_due(config, shown, 100_000, quiet)

    def test_due_when_local_has_had_48_minutes(self):
        assert self._due(self.TURN)

    def test_not_due_earlier_or_right_after_the_us_view(self):
        assert not self._due({**self.TURN, "ts": 100_000 - 2160})
        assert not self._due({**self.TURN, "national": True})

    def test_not_due_when_active_just_cleared_unknown_or_disabled(self):
        assert not self._due(self.TURN, quiet=False)
        assert not self._due({**self.TURN, "quiet": False})
        assert not self._due(None)
        assert not self._due(self.TURN, config={})

    def test_faint_echo_that_shows_white_is_not_rain(self):
        faint = Image.new("RGBA", (400, 400), (0, 200, 0, 24))
        assert W_MOD._echo_area_km2(W_MOD._visible_echo(faint), 36.0, 7, 100) == 0
        solid = Image.new("RGBA", (400, 400), (0, 200, 0, 255))
        assert W_MOD._echo_area_km2(W_MOD._visible_echo(solid), 36.0, 7, 100) > 1000

    def test_albers_inverse_matches_lower_48_extent(self):
        pts = [W_MOD._albers_to_latlon(x, y)
               for postal, rings in W_MOD._load_shapes().items() if postal not in ("AK", "HI")
               for ring in rings for x, y in ring]
        lats, lons = zip(*pts)
        assert (min(lats), max(lats)) == pytest.approx((24.52, 49.38), abs=0.1)
        assert (min(lons), max(lons)) == pytest.approx((-124.73, -66.95), abs=0.1)

    def test_generate_gives_the_us_view_one_run_each_quiet_hour(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)

        def fake_national(config, headers, path):
            return True

        def fake_local(config, alert=None):
            config["_rain_percent"] = 0.5
            return config["quantized_path"], True, None

        shown, drawn, clock = None, [], 100_000
        with patch.object(W_MOD, "_render_national_radar", side_effect=fake_national), \
             patch.object(W_MOD, "generate_weather_image", side_effect=fake_local), \
             patch.object(W_MOD, "calculate_non_bw_percentage", return_value=0.0), \
             patch.object(W_MOD, "get_local_alert", return_value=None), \
             patch.object(W_MOD.time, "time", side_effect=lambda: clock):
            for run in range(21):  # four hours of 12-minute runs
                clock = 100_000 + run * 720
                cfg = {**self.ON, "station": {"name": "KOHX"}, "_shown_view": shown}
                W_MOD.generate(cfg)
                view = cfg["_view_state"]
                if shown is None or W_MOD.view_change_reason(shown, view, 3600):
                    shown = view
                    drawn.append((run, "us" if view["national"] else "local"))
        assert drawn == [(0, "local"), (4, "us"), (5, "local"), (9, "us"), (10, "local"),
                         (14, "us"), (15, "local"), (19, "us"), (20, "local")]

    @pytest.mark.parametrize("rain, alert, quiet", [
        (0.0, None, True), (3.0, None, True), (3.1, None, False),
        (0.0, {"level": "warning"}, False), (None, None, False),
    ])
    def test_quiet_is_rain_at_or_under_three_percent(self, tmp_path, monkeypatch, rain, alert, quiet):
        monkeypatch.chdir(tmp_path)

        def fake_local(config, alert=None):
            if rain is not None:
                config["_rain_percent"] = rain
            return config["quantized_path"], True, None

        with patch.object(W_MOD, "generate_weather_image", side_effect=fake_local), \
             patch.object(W_MOD, "calculate_non_bw_percentage", return_value=0.0), \
             patch.object(W_MOD, "get_local_alert", return_value=alert):
            cfg = {"station": {"name": "KOHX"}}
            W_MOD.generate(cfg)
        assert cfg["_view_state"]["quiet"] is quiet

    def test_failed_national_render_falls_back_to_local(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)

        def fake_local(config, alert=None):
            config["_rain_percent"] = 0.0
            return config["quantized_path"], True, None

        shown = {"ts": 0, "quiet": True, "national": False}
        with patch.object(W_MOD, "_render_national_radar", return_value=False) as national, \
             patch.object(W_MOD, "generate_weather_image", side_effect=fake_local), \
             patch.object(W_MOD, "calculate_non_bw_percentage", return_value=0.0), \
             patch.object(W_MOD, "get_local_alert", return_value=None):
            cfg = {**self.ON, "station": {"name": "KOHX"}, "_shown_view": shown}
            assert W_MOD.generate(cfg)
        assert national.called and cfg["_view_state"]["national"] is False

    def test_sitrep_map_takes_the_us_view_turn(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)

        def fake_local(config, alert=None):
            config["_rain_percent"] = 0.0
            return config["quantized_path"], True, None

        shown = {"ts": 0, "quiet": True, "national": False}
        with patch.object(W_MOD, "_render_sitrep_map", return_value=True) as sitrep, \
             patch.object(W_MOD, "_render_national_radar") as national, \
             patch.object(W_MOD, "generate_weather_image", side_effect=fake_local), \
             patch.object(W_MOD, "calculate_non_bw_percentage", return_value=0.0), \
             patch.object(W_MOD, "get_local_alert", return_value=None):
            cfg = {**self.ON, "station": {"name": "KOHX"}, "_shown_view": shown}
            assert W_MOD.generate(cfg)
        assert sitrep.called and not national.called
        assert cfg["_view_state"]["national"] is True  # still the hourly "other view" turn


class TestBottomStripInfo:
    @staticmethod
    def _frame(box=None):
        a = np.zeros((408, 800, 4), dtype=np.uint8)
        if box:
            x0, y0, x1, y1 = box
            a[y0:y1, x0:x1] = (0, 0, 255, 255)
        return Image.fromarray(a, "RGBA")

    def test_nearest_rain_distance_and_direction(self):
        label = W_MOD._nearest_rain_label(self._frame((500, 188, 540, 220)), 1.0, {})
        assert label.startswith("Nearest rain 6") and label.endswith(" mi E")

    def test_nearest_rain_ignores_specks_and_reports_clear(self):
        assert W_MOD._nearest_rain_label(self._frame((400, 100, 401, 101)), 1.0, {}) == "No rain on radar"

    def test_rain_at_home_is_overhead(self):
        assert W_MOD._nearest_rain_label(self._frame((390, 194, 412, 214)), 1.0, {}) == "Rain overhead"

    def test_overflowing_info_stays_inside_the_strip(self):
        canvas = Image.new("RGB", (800, 480), (255, 255, 255))
        _draw_seven_color_legend(canvas, None, "KOHX", {}, x1=520,
                                 info_lines=["A fairly long radar detail"] * 20)
        assert set(canvas.crop((0, 0, 800, 480 - _LEGEND_H)).getdata()) == {(255, 255, 255)}
        assert set(canvas.crop((520, 0, 800, 480)).getdata()) == {(255, 255, 255)}


class TestRoadsOverRadar:
    def test_road_stays_visible_under_heavy_echo(self):
        api = MagicMock()
        api.json.return_value = {"radar": {"past": [{"path": "/a", "time": 0}]}}
        echo = Image.new("RGBA", (200, 100), (255, 255, 0, 255))
        roads = Image.new("RGBA", (200, 100), (0, 0, 0, 0))
        ImageDraw.Draw(roads).line([(0, 50), (199, 50)], fill=(0, 0, 0, 255), width=3)
        cfg = {"rainviewer_adaptive_zoom": False, "rainviewer_storm_motion": False,
               "rainviewer_trend_badge": False, "rainviewer_nowcast": False,
               "rainviewer_range_rings": False}
        with patch.object(W_MOD.requests, "get", return_value=api), \
                patch.object(W_MOD, "_fetch_rv_frame", return_value=echo), \
                patch.object(W_MOD, "_fetch_osm_roads", return_value=roads):
            img, _ = W_MOD._fetch_rainviewer_image(35.0, -86.0, 6, 200, 100, 4, {},
                                                   cfg, caption_out=[])
        assert img.getpixel((20, 50)) == (0, 0, 0)
        assert img.getpixel((20, 20)) == (255, 255, 0)

    def test_state_borders_and_city_names_are_drawn_in_pure_colors(self):
        img = Image.new("RGBA", (520, 444), (255, 255, 0, 255))
        W_MOD._draw_state_borders(img, 36.16, -86.78, 7)
        W_MOD._draw_city_labels(img, 36.16, -86.78, 7, [["Nashville", 36.163, -86.781]])
        assert {c for _, c in img.getcolors()} == {
            (255, 255, 0, 255), (0, 0, 0, 255), (255, 255, 255, 255)}

    def test_overlapping_and_offscreen_city_labels_are_skipped(self):
        def draw(cities):
            img = Image.new("RGBA", (520, 444), (255, 255, 0, 255))
            W_MOD._draw_city_labels(img, 36.16, -86.78, 7, cities)
            return img.tobytes()

        first = ["Nashville", 36.163, -86.781]
        assert draw([first, ["Overlapping", 36.17, -86.79], ["Far", 47.0, -122.0]]) == draw([first])

    def test_only_interstates_are_drawn_one_pixel_wide(self, tmp_path, monkeypatch):
        import json
        monkeypatch.chdir(tmp_path)
        (tmp_path / "data").mkdir()
        ways = [{"m": 1, "p": [[35.0, -86.5], [35.0, -85.5]]},
                {"m": 0, "p": [[35.3, -86.5], [35.3, -85.5]]}]
        (tmp_path / "data" / "osm_roads_cache.json").write_text(json.dumps(
            {"entries": {"35.0000,-86.0000,7,motorway|trunk,v2": {"ts": time.time(), "ways": ways}}}))
        alpha = np.array(W_MOD._fetch_osm_roads(35.0, -86.0, 7, 512, 520, 480))[:, :, 3]
        assert (alpha[:, 260] > 0).sum() == 1

    def test_roads_are_wider_only_where_there_is_no_echo(self):
        under = Image.new("RGBA", (20, 11), (255, 255, 255, 255))
        ImageDraw.Draw(under).rectangle([10, 0, 19, 10], fill=(255, 255, 0, 255))
        roads = Image.new("RGBA", (20, 11), (0, 0, 0, 0))
        ImageDraw.Draw(roads).line([(0, 5), (19, 5)], fill=(0, 0, 0, 255), width=1)
        alpha = np.array(W_MOD._widen_roads_where_clear(roads, under))[:, :, 3]
        assert (alpha[:, 4] > 0).sum() == 2    # blank map
        assert (alpha[:, 15] > 0).sum() == 1   # over rain

    def test_lines_turn_white_over_blue_and_stay_black_elsewhere(self):
        under = Image.new("RGBA", (30, 10), (255, 255, 0, 255))
        ImageDraw.Draw(under).rectangle([10, 0, 19, 9], fill=(0, 0, 255, 255))
        ImageDraw.Draw(under).rectangle([20, 0, 29, 9], fill=(255, 255, 255, 255))
        lines = Image.new("RGBA", (30, 10), (0, 0, 0, 0))
        ImageDraw.Draw(lines).line([(0, 5), (29, 5)], fill=(0, 0, 0, 255), width=1)
        out = W_MOD._contrast_lines(lines, under)
        assert out.getpixel((5, 5)) == (0, 0, 0, 255)       # yellow rain
        assert out.getpixel((15, 5)) == (255, 255, 255, 255)  # blue rain
        assert out.getpixel((25, 5)) == (0, 0, 0, 255)      # no rain
        assert out.getpixel((15, 2))[3] == 0                # off the line


class TestPanelQr:
    URL = "https://forecast.weather.gov/MapClick.php?lat=35.9251&lon=-86.8689"

    def test_modules_are_whole_pixels_and_pure_black_and_white(self):
        img = W_MOD._crisp_qr(self.URL, 87)
        assert img.width <= 87
        assert {c for _, c in img.getcolors()} == {(0, 0, 0), (255, 255, 255)}
        assert img.getpixel((0, 0)) == (0, 0, 0)            # inverted: black border
        assert img.getpixel((img.width // 2, 0)) == (0, 0, 0)
        assert W_MOD._alert_url({"forecast_location": {"latitude": 35.9251,
                                                       "longitude": -86.8689}}) == self.URL

    def test_tint_swaps_only_the_black_field(self):
        canvas = Image.new("RGB", (120, 120), (0, 0, 0))
        qr = W_MOD._crisp_qr(self.URL, 87)
        canvas.paste(qr, (10, 10))
        box = (10, 10, 10 + qr.width, 10 + qr.height)
        W_MOD._tint_qr(canvas, box, (0, 255, 0))
        assert {c for _, c in canvas.crop(box).getcolors()} == {(0, 255, 0), (255, 255, 255)}
        assert canvas.getpixel((0, 0)) == (0, 0, 0)  # outside the code is untouched

    @pytest.mark.parametrize("fraction, face", [(0.0, (0, 0, 0)), (0.5, (255, 255, 255))])
    def test_new_moon_is_black_and_full_moon_is_white(self, fraction, face):
        disc = Image.new("RGB", (40, 40), (255, 255, 255))
        W_MOD._draw_panel_moon(ImageDraw.Draw(disc), 20, 20, 15, fraction)
        assert {disc.getpixel((x, 20)) for x in (7, 20, 33)} == {face}

    @pytest.mark.parametrize("fraction, lit_left, lit_middle, lit_right", [
        (0.0, False, False, False),   # new
        (0.15, False, False, True),   # waxing crescent
        (0.35, False, True, True),    # waxing gibbous: shadow sliver on the left
        (0.50, True, True, True),     # full
        (0.65, True, True, False),    # waning gibbous: shadow sliver on the right
        (0.85, True, False, False),   # waning crescent
    ])
    def test_alert_moon_keeps_its_phase(self, fraction, lit_left, lit_middle, lit_right):
        green, white = (0, 255, 0), (255, 255, 255)
        disc = Image.new("RGB", (40, 40), green)
        W_MOD._draw_panel_moon(ImageDraw.Draw(disc), 20, 20, 15, fraction,
                               shadow=green, rim=white)
        assert disc.getpixel((7, 20)) == (white if lit_left else green)
        assert disc.getpixel((20, 20)) == (white if lit_middle else green)
        assert disc.getpixel((33, 20)) == (white if lit_right else green)
        assert disc.getpixel((5, 20)) == disc.getpixel((35, 20)) == white  # rim
        assert {c for _, c in disc.getcolors()} <= {green, white}


@pytest.mark.parametrize("level", ["Warning", "Watch", "Advisory"])
def test_alert_bottom_strip_takes_alert_color_white_grid_key(level):
    from PIL import Image
    from modules import weather
    from modules.special_weather import ALERT_LEVELS
    white, field = (255, 255, 255), ALERT_LEVELS[level]["color"]
    img = Image.new("RGB", (800, 480), white)
    weather._draw_seven_color_legend(img, None, "KOHX", {}, x1=520, alert={"level": level},
                                     info_lines=["Radar: 4:50 PM", ("20 min old", (255, 0, 0))])
    y0 = 480 - weather._LEGEND_H
    cell = weather._SCALE_CELL_W
    scale_x = 520 - len(weather._SCALE_LABELS) * cell - 6
    # Info text is white on the alert color, including entries with their own color.
    assert {c for _, c in img.crop((0, y0 + 1, scale_x - 6, 480)).getcolors()} == {field, white}
    # No white box behind the key: the strip color shows around it.
    assert img.getpixel((scale_x - 3, y0 + 10)) == field
    assert img.getpixel((scale_x + 5, y0 + 2)) == field
    # The first swatch is white (no rain), and every alert level gets the white grid.
    assert img.getpixel((scale_x + cell // 2, y0 + 11)) == white
    for i, (swatch, _, _) in enumerate(weather._SEVEN_COLOR_LEGEND):
        cx = scale_x + i * cell
        assert img.getpixel((cx + cell // 2, y0 + 4)) == white
        assert img.getpixel((cx + cell // 2, y0 + 11)) == swatch
    # The white cell's black edge is the same size as the other color boxes.
    top, bottom = y0 + 6, y0 + 16  # first and last rows inside the 2px grid
    for xy in [(scale_x + 2, y0 + 11), (scale_x + cell - 2, y0 + 11),
               (scale_x + cell // 2, top), (scale_x + cell // 2, bottom)]:
        assert img.getpixel(xy) == (0, 0, 0)
    blue_x = scale_x + cell
    for xy in [(blue_x + 2, top), (blue_x + cell - 2, bottom)]:
        assert img.getpixel(xy) == weather._SEVEN_COLOR_LEGEND[1][0]


@pytest.mark.parametrize("shift", [(8, 0), (-8, 0), (0, 8), (0, -8), (6, -6)])
def test_national_motion_points_the_way_the_echo_moved(shift):
    import numpy as np
    from modules.weather import _national_motion
    dx, dy = shift
    before = np.zeros((260, 260), dtype=bool)
    before[40:70, 40:60] = before[60:85, 55:90] = True  # an irregular storm
    now = np.roll(before, (dy, dx), axis=(0, 1))
    [(x, y, (ux, uy))] = _national_motion(before, now)
    length = (dx ** 2 + dy ** 2) ** 0.5
    assert (ux, uy) == pytest.approx((dx / length, dy / length), abs=0.05)
    assert now[y - 15:y + 16, x - 15:x + 16].any()  # the arrow sits on the storm


def test_national_motion_draws_nothing_for_empty_or_still_maps():
    import numpy as np
    from modules.weather import _national_motion
    still = np.zeros((260, 260), dtype=bool)
    assert _national_motion(still, still) == []
    still[40:80, 40:90] = True
    assert [d for _, _, d in _national_motion(still, still)] == [None]


class TestSteeringWinds:
    EAST = (1.0, 0.0, 50.0)

    def test_agreeing_radar_and_wind_are_averaged(self):
        from modules.weather import _steer
        (x, y), overruled = _steer((0.7071, -0.7071), self.EAST)
        assert not overruled and x > 0.9 and -0.5 < y < -0.3

    @pytest.mark.parametrize("radar", [(-1.0, 0.0), (0.0, 1.0), None])
    def test_wind_wins_when_radar_disagrees_or_tracked_nothing(self, radar):
        from modules.weather import _steer
        assert _steer(radar, self.EAST) == ((1.0, 0.0), True)

    @pytest.mark.parametrize("wind", [None, (1.0, 0.0, 5.0)])
    def test_radar_stands_without_a_usable_wind(self, wind):
        from modules.weather import _steer
        assert _steer((-1.0, 0.0), wind) == ((-1.0, 0.0), False)
        assert _steer(None, wind) == (None, False)

    def test_wind_from_the_west_blows_east_on_screen(self):
        from unittest.mock import MagicMock, patch
        from modules.weather import _fetch_steering_winds
        resp = MagicMock()
        resp.json.return_value = {"current": {"wind_direction_700hPa": 270, "wind_speed_700hPa": 40}}
        with patch("modules.weather.requests.get", return_value=resp):
            [(x, y, speed)] = _fetch_steering_winds([(36.0, -87.0)], {})
        assert (x, y, speed) == (pytest.approx(1), pytest.approx(0), 40)

    def test_failed_wind_fetch_returns_unknowns(self):
        from unittest.mock import patch
        from modules.weather import _fetch_steering_winds
        with patch("modules.weather.requests.get", side_effect=OSError("down")):
            assert _fetch_steering_winds([(36.0, -87.0), (40.0, -80.0)], {}) == [None, None]

    def test_local_caption_follows_the_wind_when_it_overrules_radar(self):
        from PIL import Image
        from modules.weather import _draw_storm_motion_overlay
        img = Image.new("RGB", (520, 444), (255, 255, 255))
        mask = Image.new("RGBA", img.size, (0, 0, 0, 0))
        mask.paste((0, 0, 255, 255), (100, 100, 200, 200))
        lines = _draw_storm_motion_overlay(
            img, (-5.0, 0.0), mask, {"radar_speed_units": "kmh"}, 1.0, 10.0,
            wind_lookup=lambda pts: [self.EAST] * len(pts))
        assert lines[0] == "Storm E 50 km/h"


def test_national_card_shows_temperature_and_garages_in_palette(monkeypatch):
    from PIL import Image
    from modules import weather
    monkeypatch.setattr(weather, "_get_parking_garages", lambda c: [
        {"name": n, "total": 300, "occupied": 270} for n in ("Second Avenue", "Fourth Avenue")])
    img = Image.new("RGB", (800, 480), (255, 255, 255))
    weather._draw_national_card(
        img, {"temp": 101, "weather_desc": "Thunderstorm with heavy hail",
              "high_today": 104, "low_today": 78, "feels_like": 112}, {}, 444)
    left, top = 3, 444 - weather._NATIONAL_CARD_H - 3 + weather._NATIONAL_DIP
    colors = {c for _, c in img.getcolors(1 << 20)}
    assert colors == {(255, 255, 255), (0, 0, 0), (255, 0, 0)}  # red: garages 90% full
    # Everything stays inside the card, above the bottom strip.
    outside = img.copy()
    outside.paste((255, 255, 255), (left, top - 20, left + weather._NATIONAL_CARD_W + 1, 442 + weather._NATIONAL_DIP))
    assert (0, 0, 0) in {c for _, c in img.crop((left, top - 20, 80, top)).getcolors()}  # the place label
    assert outside.getcolors() == [(800 * 480, (255, 255, 255))]


def test_national_card_is_skipped_with_nothing_to_show():
    from PIL import Image
    from modules.weather import _draw_national_card
    img = Image.new("RGB", (800, 480), (255, 255, 255))
    _draw_national_card(img, None, {"parking_inset": False}, 444)
    assert img.getcolors() == [(800 * 480, (255, 255, 255))]


def test_plain_qr_is_bigger_black_on_white_with_whole_pixel_modules():
    from modules.weather import _PLAIN_QR_SIDE, _crisp_qr
    url = "https://radar.weather.gov/ridge/standard/KOHX_loop.gif"
    plain = _crisp_qr(url, _PLAIN_QR_SIDE, plain=True)
    assert 90 <= plain.width <= _PLAIN_QR_SIDE and plain.width % 3 == 0
    # No margin: the finder pattern's black corner is at the very edge, white inside it.
    assert plain.getpixel((0, 0)) == (0, 0, 0)
    assert plain.getpixel((4, 4)) == (255, 255, 255)
    assert _crisp_qr(url, 74).getpixel((0, 0)) == (0, 0, 0)  # alert style keeps its black field
    assert _crisp_qr(url, 74).getpixel((4, 4)) == (255, 255, 255)


@pytest.mark.parametrize("qr_plain", [True, False])
def test_panel_leaves_room_for_the_parking_row_with_either_qr(qr_plain):
    from PIL import Image
    from modules import weather
    conditions = {
        "temp": 101, "feels_like": 110, "weather_desc": "Overcast", "humidity": 84,
        "pressure": 29.22, "visibility": 34.0, "uv_index": 0.0, "wind_dir": "NW",
        "wind_speed": 16, "wind_gust": 33, "rain_today": 0.57, "rain_7day": 1.72,
        "sunrise": "6:37 AM", "sunset": "4:33 PM", "moon_name": "Waning Gibbous",
        "moon_illum": 69, "high_today": 104, "low_today": 78, "hourly_forecast": [],
    }
    end = weather.draw_conditions_panel(
        Image.new("RGB", (800, 480), (255, 255, 255)), conditions, {}, 520, 280, header_h=21,
        qr_url="https://radar.weather.gov/ridge/standard/KOHX_loop.gif", qr_plain=qr_plain)
    assert end <= 480 - 110  # _draw_parking_bars skips the row below this


def test_every_lower_48_state_has_a_fact():
    from modules.election_common import _load_shapes
    from modules.state_facts import STATE_FACTS
    assert set(STATE_FACTS) == set(_load_shapes()) - {"AK", "HI", "DC"}


def test_only_states_without_echo_count_as_quiet():
    import numpy as np
    from modules.weather import _quiet_states
    wet = np.zeros((444, 800), dtype=bool)
    assert len(_quiet_states(wet)) == 48
    wet[:, 400:] = True  # rain over the whole eastern half
    quiet = _quiet_states(wet)
    assert "CA" in quiet and "NY" not in quiet and "FL" not in quiet
    wet[:] = True
    assert _quiet_states(wet) == []


@pytest.mark.parametrize("postal", sorted(__import__("modules.state_facts").state_facts.STATE_FACTS))
def test_every_state_fact_fits_its_card(monkeypatch, postal):
    import numpy as np
    from PIL import Image
    from modules import weather
    monkeypatch.setattr(weather, "_quiet_states", lambda wet: [postal])
    img = Image.new("RGB", (800, 480), (255, 255, 255))
    weather._draw_state_fact(img, np.zeros((444, 800), dtype=bool), {}, 0)
    left, top = 800 - weather._FACT_BOX_W - 2, 444 - weather._FACT_BOX_H - 3
    assert {c for _, c in img.getcolors(1 << 20)} == {(255, 255, 255), (0, 0, 0)}
    # Text stays clear of the card's right and bottom edges.
    for edge in ((798, top, 800, 444), (left, 440, 800, 444)):
        assert img.crop(edge).getcolors()[0][1] == (255, 255, 255) and len(img.crop(edge).getcolors()) == 1


class TestStateTemperatures:
    @staticmethod
    def _draw(wet, response=None, error=None):
        import numpy as np
        from unittest.mock import MagicMock, patch
        from PIL import Image
        from modules import weather
        img = Image.new("RGB", (800, 480), (255, 255, 255))
        resp = MagicMock()

        def get(url, params, **kwargs):
            resp.json.return_value = response or [
                {"current": {"temperature_2m": 41.6}} for _ in params["latitude"].split(",")]
            return resp
        with patch("modules.weather.requests.get", side_effect=error or get) as mock:
            taken = np.zeros(wet.shape, dtype=bool)
            taken[316:, :284] = taken[271:, 644:] = True  # where text blocks sit
            weather._draw_state_temps(img, wet, {}, {}, taken=taken)
        return img, mock

    def test_labels_dry_states_and_leaves_the_text_blocks_alone(self):
        import numpy as np
        img, mock = self._draw(np.zeros((444, 800), dtype=bool))
        assert len(mock.call_args.kwargs["params"]["latitude"].split(",")) > 20
        assert len(img.getcolors()) == 2  # black on white only
        for blank in ((0, 316, 284, 480), (644, 271, 800, 480)):
            assert len(img.crop(blank).getcolors()) == 1

    def test_states_with_rain_get_no_temperature(self):
        import numpy as np
        img, mock = self._draw(np.ones((444, 800), dtype=bool))
        mock.assert_not_called()
        assert len(img.getcolors()) == 1

    def test_failed_fetch_leaves_the_map_as_it_was(self):
        import numpy as np
        img, _ = self._draw(np.zeros((444, 800), dtype=bool), error=OSError("down"))
        assert len(img.getcolors()) == 1


def test_national_place_label_keeps_its_comma_tail(monkeypatch):
    from PIL import Image, ImageDraw
    from modules import weather
    from utils import get_font
    config = {"forecast_location": {"name": "Franklin, TN"}, "parking_inset": False}
    img = Image.new("RGB", (800, 480), (255, 255, 255))
    weather._draw_national_card(img, {"temp": 46, "weather_desc": "Overcast", "high_today": 59,
                                      "low_today": 46}, config, 444)
    # The label drawn alone must survive intact on the finished card.
    alone = Image.new("RGB", (800, 480), (255, 255, 255))
    draw = ImageDraw.Draw(alone)
    draw.fontmode = "1"
    at = (11, 444 - weather._NATIONAL_CARD_H - 3 + weather._NATIONAL_DIP + 1)
    draw.text(at, "Franklin, TN", fill=(0, 0, 0), font=get_font(21, bold=True, config=config),
              anchor="ls")
    ink = [(x, y) for x in range(0, 200) for y in range(at[1] - 30, at[1] + 10)
           if alone.getpixel((x, y)) == (0, 0, 0)]
    assert max(y for _, y in ink) > at[1]  # the comma really does drop below the baseline
    assert all(img.getpixel(xy) == (0, 0, 0) for xy in ink)


class TestArrowsOnlyWhenNeeded:
    @staticmethod
    def _echo(size):
        from PIL import Image
        img = Image.new("RGBA", (520, 444), (0, 0, 0, 0))
        if size:
            img.paste((0, 0, 255, 255), (260 - size, 222 - size, 260 + size, 222 + size))
        return img

    def test_hidden_when_nothing_is_near_home(self):
        from modules.weather import _arrows_needed
        assert not _arrows_needed({}, self._echo(0), 35.9, 6)

    def test_shown_for_rain_near_home_an_alert_or_when_switched_off(self):
        from modules.weather import _arrows_needed
        assert _arrows_needed({}, self._echo(20), 35.9, 6)
        assert _arrows_needed({"_alert_active": True}, self._echo(0), 35.9, 6)
        assert _arrows_needed({"radar_arrows_only_when_needed": False}, self._echo(0), 35.9, 6)

    def test_caption_stays_when_arrows_are_hidden(self):
        from PIL import Image
        from modules.weather import _draw_storm_motion_overlay
        img = Image.new("RGB", (520, 444), (255, 255, 255))
        lines = _draw_storm_motion_overlay(img, (5.0, 0.0), self._echo(60), {}, 1.0, 10.0,
                                           show_arrows=False)
        assert lines[0].startswith("Storm E")
        assert len(img.getcolors()) == 1


def test_bottom_bar_info_stays_on_one_line():
    from PIL import Image
    from modules import weather
    img = Image.new("RGB", (800, 480), (255, 255, 255))
    weather._draw_seven_color_legend(img, None, "KOHX", {}, x1=520, info_lines=[
        "Radar: 11:00 PM", "Nearest rain 19 mi NNW", "Storms ENE 30 mph", "Rain here in ~47 min",
        "Trend: Intensifying"])
    y0 = 480 - weather._LEGEND_H
    scale_x = 520 - len(weather._SCALE_LABELS) * weather._SCALE_CELL_W - 6
    rows = [y for y in range(y0 + 1, 480)
            if any(img.getpixel((x, y)) == (0, 0, 0) for x in range(0, scale_x - 6))]
    assert rows and rows[-1] - rows[0] < 20  # one line of text, not two


class TestNationalFronts:
    BULLETIN = """<pre>CODED SURFACE FRONTAL POSITIONS
VALID 113003Z
HIGHS 1028 3791069 1017 5440974
COLD 3580837 3330846 3070864
2690898
WARM 5720743 5610710
TROF 5880810 6110812
STNRY 3430808
$$</pre>"""

    @staticmethod
    def _now(hour=5):
        from datetime import datetime, timezone
        return datetime(2026, 11, 30, hour, tzinfo=timezone.utc)

    def test_parses_fronts_across_wrapped_lines_and_skips_the_rest(self):
        from modules.fronts import parse_bulletin
        fronts = parse_bulletin(self.BULLETIN, self._now())
        assert [k for k, _ in fronts] == ["COLD", "WARM"]  # one-point front dropped
        assert fronts[0][1][0] == (35.8, -83.7) and len(fronts[0][1]) == 4

    def test_old_or_unreadable_analysis_gives_nothing(self):
        from modules.fronts import parse_bulletin
        assert parse_bulletin(self.BULLETIN, self._now(13)) == []
        assert parse_bulletin("no bulletin here", self._now()) == []

    def test_new_year_does_not_make_a_december_analysis_future(self):
        from datetime import datetime, timezone
        from modules.fronts import parse_bulletin
        text = self.BULLETIN.replace("113003Z", "123121Z")
        assert parse_bulletin(text, datetime(2027, 1, 1, 1, tzinfo=timezone.utc))

    def test_failed_fetch_returns_no_fronts(self):
        from unittest.mock import patch
        from modules.fronts import fetch_fronts
        with patch("modules.fronts.requests.get", side_effect=OSError("down")):
            assert fetch_fronts({}) == []

    @pytest.mark.parametrize("kind", ["COLD", "WARM"])
    def test_symbols_sit_on_the_left_of_travel(self, kind):
        from PIL import Image, ImageDraw
        from modules.fronts import draw_front
        img = Image.new("RGB", (100, 200), (255, 255, 255))
        draw_front(ImageDraw.Draw(img), kind, [(50, 10), (50, 190)])  # heading south
        right = img.crop((53, 0, 100, 200)).getcolors()
        assert len(right) > 1  # left of southbound travel is east
        assert len(img.crop((0, 0, 47, 200)).getcolors()) == 1

    def test_key_sits_in_the_atlantic_off_the_us(self):
        import numpy as np
        from PIL import Image
        from modules import weather
        img = Image.new("RGB", (800, 480), (255, 255, 255))
        wet, taken = np.zeros((444, 800), dtype=bool), np.zeros((444, 800), dtype=bool)
        fronts = [(k, [(0, 0), (1, 1)]) for k in ("COLD", "WARM", "STNRY", "OCFNT")]
        weather._draw_front_key(img, fronts, wet, {}, taken)
        ys, xs = np.nonzero(taken)
        assert xs.min() >= 690 and 140 <= ys.min() and ys.max() <= 270
        assert not (taken & weather._us_land((800, 444))).any()
        assert {(0, 0, 255), (255, 0, 0)} <= {c for _, c in img.getcolors(1 << 16)}


def test_featured_state_is_filled_without_covering_what_is_on_it():
    import numpy as np
    from PIL import Image
    from modules import weather
    img = Image.new("RGB", (800, 480), (255, 255, 255))
    wet = np.zeros((444, 800), dtype=bool)
    postal, spot = weather._draw_state_fact(img, wet, {}, 0)
    assert spot and img.getpixel(spot) == (0, 0, 0)
    # Ink already on the state survives the fill.
    marked = Image.new("RGB", (800, 480), (255, 255, 255))
    rings = weather._national_state_rings((800, 444))["KS"]
    cx, cy = (int(sum(v) / len(v)) for v in zip(*rings[0]))
    marked.putpixel((cx, cy), (0, 0, 255))
    weather._fill_state(marked, rings, 444)
    assert marked.getpixel((cx, cy)) == (0, 0, 255) and marked.getpixel((cx + 3, cy)) == (0, 0, 0)


def test_national_view_shows_all_of_cuba_and_the_northern_border():
    from PIL import Image
    from modules import weather
    height = 480 - weather._LEGEND_H
    ring = weather._cuba_ring((800, height))
    assert all(0 <= x < 800 and 0 <= y < height - 3 for x, y in ring)
    states = weather._national_state_rings((800, height))
    assert min(y for rings in states.values() for r in rings for _, y in r) >= 10
    img = Image.new("RGB", (800, height), (255, 255, 255))
    weather._draw_state_outlines(img)
    xs, ys = zip(*ring)
    assert img.crop((int(min(xs)), int(min(ys)), int(max(xs)) + 1, int(max(ys)) + 1)).getcolors()[0]
    assert img.getpixel((int(ring[0][0]), int(ring[0][1]))) == (0, 0, 0)


def test_national_view_includes_canada_and_the_islands_off_florida():
    from modules import weather
    size = (800, 480 - weather._LEGEND_H)
    rings = weather._neighbor_rings(size)
    for name in ("canada", "mexico", "bahamas", "florida_keys"):
        visible = [r for r in rings[name]
                   if any(0 <= x < size[0] and 0 <= y < size[1] for x, y in r)]
        assert visible, name


class TestTextNeverHidesRadar:
    @staticmethod
    def _block(at=(500, 340), size=(150, 90)):
        from PIL import ImageDraw
        from modules.weather import _overlay_layer
        layer = _overlay_layer((800, 480))
        ImageDraw.Draw(layer).rectangle(
            [at, (at[0] + size[0] - 1, at[1] + size[1] - 1)], fill=(0, 0, 0))
        return layer

    @staticmethod
    def _place(layer, wet, taken=None):
        import numpy as np
        from PIL import Image
        from modules.weather import _place_overlay
        taken = np.zeros(wet.shape, dtype=bool) if taken is None else taken
        canvas = Image.new("RGB", (800, 480), (255, 255, 255))
        return _place_overlay(canvas, layer, wet, taken), canvas, taken

    def test_stays_put_over_clear_map(self):
        import numpy as np
        placed, canvas, taken = self._place(self._block(), np.zeros((444, 800), dtype=bool))
        assert placed and canvas.getpixel((500, 340)) == (0, 0, 0) and taken.sum() == 150 * 90

    def test_moves_off_radar(self):
        import numpy as np
        wet = np.zeros((444, 800), dtype=bool)
        wet[300:, 450:700] = True  # rain where the block wants to be
        placed, _, taken = self._place(self._block(), wet)
        assert placed and taken.any() and not (taken & wet).any()

    def test_avoids_other_blocks(self):
        import numpy as np
        other = np.zeros((444, 800), dtype=bool)
        other[340:430, 500:650] = True
        taken = other.copy()
        placed, _, taken = self._place(self._block(), np.zeros((444, 800), dtype=bool), taken)
        assert placed and (taken & ~other).sum() == 150 * 90

    def test_hidden_when_radar_is_everywhere(self):
        import numpy as np
        placed, canvas, taken = self._place(self._block(), np.ones((444, 800), dtype=bool))
        assert not placed and not taken.any() and len(canvas.getcolors()) == 1

    def test_no_fact_or_filled_state_without_a_clear_spot(self, monkeypatch):
        import numpy as np
        from PIL import Image
        from modules import weather
        monkeypatch.setattr(weather, "_quiet_states", lambda wet: ["KS"])
        img = Image.new("RGB", (800, 480), (255, 255, 255))
        assert weather._draw_state_fact(img, np.ones((444, 800), dtype=bool), {}, 0) is None
        assert len(img.getcolors()) == 1


def test_text_blocks_never_sit_on_the_us():
    import numpy as np
    from PIL import Image, ImageDraw
    from modules import weather
    land = weather._us_land((800, 444))
    layer = weather._overlay_layer((800, 480))
    ImageDraw.Draw(layer).rectangle([300, 150, 449, 239], fill=(0, 0, 0))  # over the Plains
    canvas = Image.new("RGB", (800, 480), (255, 255, 255))
    taken = np.zeros((444, 800), dtype=bool)
    assert weather._place_overlay(canvas, layer, np.zeros((444, 800), dtype=bool), taken,
                                  protected=land)
    assert (taken & land).sum() <= weather._OVERLAY_MAX_LAND
    # With nowhere off the country to go, it is left off.
    assert not weather._place_overlay(canvas, layer, np.zeros((444, 800), dtype=bool),
                                      np.zeros((444, 800), dtype=bool),
                                      protected=np.ones((444, 800), dtype=bool))


class TestMapBehindBottomStrip:
    def test_lines_up_with_the_main_map(self):
        from PIL import Image
        from modules import weather
        size = (800, 444)
        main = weather._national_pixels([[-100.0, 20.0]], size)[0]
        tall = weather._national_pixels([[-100.0, 20.0]], (800, 444 + 2 * weather._LEGEND_H))[0]
        # Row 444 of the screen is the first row of the strip cut from the taller map.
        assert tall[1] - (444 + weather._LEGEND_H) == pytest.approx(main[1] - 444)
        assert tall[0] == pytest.approx(main[0])

    def test_text_and_color_scale_stay_on_white(self):
        import numpy as np
        from PIL import Image
        from modules import weather
        top = 480 - weather._LEGEND_H
        canvas = Image.new("RGB", (800, 480), (255, 255, 255))
        canvas.putpixel((100, top + 20), (0, 0, 0))  # stands in for text
        below = Image.new("RGB", (800, weather._LEGEND_H), (0, 0, 255))
        taken = np.zeros((453, 800), dtype=bool)
        taken[444:453, 20:40] = True
        weather._extend_map_down(canvas, below, taken)
        assert canvas.getpixel((300, top + 20)) == (0, 0, 255)      # map shows through
        assert canvas.getpixel((102, top + 20)) == (255, 255, 255)  # halo around text
        assert canvas.getpixel((100, top + 20)) == (0, 0, 0)
        assert canvas.getpixel((30, top + 4)) == (255, 255, 255)    # under a text block
        assert canvas.getpixel((700, top + 30)) == (255, 255, 255)  # color scale


def test_alert_qr_is_the_same_size_as_the_normal_one():
    from PIL import Image
    from modules import weather
    conditions = {
        "temp": 101, "feels_like": 110, "weather_desc": "Overcast", "humidity": 84,
        "pressure": 29.22, "visibility": 34.0, "uv_index": 0.0, "wind_dir": "NW",
        "wind_speed": 16, "wind_gust": 33, "rain_today": 0.57, "rain_7day": 1.72,
        "sunrise": "6:37 AM", "sunset": "4:33 PM", "moon_name": "Waning Gibbous",
        "moon_illum": 69, "high_today": 104, "low_today": 78, "hourly_forecast": [],
    }
    boxes = {}
    for plain, url in [(True, "https://radar.weather.gov/ridge/standard/KOHX_loop.gif"),
                       (False, "https://forecast.weather.gov/MapClick.php?lat=35.9251&lon=-86.8689")]:
        boxes[plain] = []
        weather.draw_conditions_panel(Image.new("RGB", (800, 480), (255, 255, 255)), conditions, {},
                                      520, 280, header_h=21, qr_url=url, qr_box_out=boxes[plain],
                                      qr_plain=plain)
    assert boxes[True] == boxes[False]


def _river_panel(river):
    from PIL import Image
    from modules import weather
    conditions = {
        "temp": 71, "feels_like": 72, "weather_desc": "Partly Cloudy", "humidity": 88,
        "pressure": 28.95, "visibility": 30.8, "uv_index": 0.9, "wind_dir": "SW",
        "wind_speed": 14, "wind_gust": 34, "rain_today": 1.73, "rain_7day": 3.08,
        "sunrise": "6:44 AM", "sunset": "4:32 PM", "moon_name": "Waning Crescent",
        "moon_illum": 12, "high_today": 72, "low_today": 55, "hourly_forecast": []}
    img = Image.new("RGB", (800, 480), (255, 255, 255))
    boxes = []
    end = weather.draw_conditions_panel(
        img, conditions, {}, 520, 280, header_h=24, qr_plain=True,
        qr_url="https://radar.weather.gov/ridge/standard/KOHX_loop.gif", river=river, gauge_out=boxes)
    return img, boxes, end


RIVER = {"current": 14.3, "normal": 4.3, "normal_low": 3.8, "normal_high": 5.1,
         "flood": 30.0, "action": 22.0, "major": 38.0, "history": [(5.0, 14.0), (0.0, 14.3)]}


def test_river_ruler_marks_now_the_flood_zones_and_the_normal_range_and_the_panel_fits():
    from modules import weather
    img, [box], end = _river_panel(RIVER)
    assert end <= 368  # as high as before the river: the garage row and the full hourly boxes fit below
    weather._draw_river_gauge(img, RIVER, box)
    x0, y0, x1, y1 = box
    position, broken = weather._river_scale(RIVER)
    assert not broken  # 14.3 ft is close enough to action stage for a true scale
    at = lambda ft: x0 + 1 + round((x1 - x0 - 3) * position(ft))
    bar_mid = y0 + 6 + weather._RIVER_BAR_H // 2
    assert img.getpixel((at(10), bar_mid)) == (0, 0, 255)       # blue below the current level
    assert img.getpixel((at(20), bar_mid)) == (0, 0, 255)   # the bar is blue above it too
    assert img.getpixel((at(25), bar_mid)) == (255, 128, 0)     # action stage
    assert img.getpixel((at(33), bar_mid)) == (255, 0, 0)       # flood
    assert img.getpixel((at(14.3), y0 + 1)) == (0, 0, 0)        # the current-level triangle's rim, pointing down
    assert img.getpixel((at(14.3), y0 + 8)) == (255, 255, 255)  # ...is white inside
    band_y = y0 + 6 + weather._RIVER_BAR_H + 3
    assert img.getpixel((at(4.3), y0 + 1)) == (0, 0, 0)         # the normal-level triangle's tip, pointing up
    assert img.getpixel((at(30), band_y - 1)) == (0, 0, 0)       # a long ruler tick at 30 ft
    label = img.crop((x0, y0 + 6 + weather._RIVER_BAR_H + 7, x1, y1))
    assert (0, 0, 0) in {c for _, c in label.getcolors()}


def test_river_scale_stretches_the_low_end_for_a_low_river_but_not_near_flood():
    from modules import weather
    low = dict(RIVER, current=6.0)
    position, broken = weather._river_scale(low)
    assert broken
    assert position(6.0) > 0.3 > 6.0 / 38                       # far wider than a true scale
    assert position(0) == 0 and position(99) == 1
    assert position(10) < position(22) < position(30) < position(38)
    assert weather._river_scale(dict(RIVER, current=20.0))[1] is False


def test_river_trend_words():
    from modules import weather
    assert weather._river_trend(RIVER) == "rising"
    assert weather._river_trend({"history": [(5.0, 10.0), (0.0, 10.05)]}) == "steady"
    assert weather._river_trend({"history": [(5.0, 10.0), (0.0, 9.0)]}) == "falling"
    assert weather._river_trend({}) == ""


def test_hourly_boxes_keep_their_height_when_there_is_room_to_spare():
    from PIL import Image
    from modules import weather
    hourly = [{"time": "1 PM", "temp": 64, "desc": "Overcast", "precip": 10, "uv": 0}] * 5

    def top_of_boxes(start_y):
        img = Image.new("RGB", (800, 480), (255, 255, 255))
        weather._draw_hourly_uv_boxes(img, {"hourly_forecast": hourly}, {}, 520, 280, start_y)
        ys = [y for y in range(480) if img.getpixel((529, y)) == (0, 0, 0)]
        return min(ys[1:]), max(ys)

    assert top_of_boxes(350) == top_of_boxes(380)             # spare room does not stretch them
    top, bottom = top_of_boxes(380)
    assert bottom - top >= 66
