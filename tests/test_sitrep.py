from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from PIL import Image

from modules import sitrep, weather

NOW = datetime(2026, 12, 5, 20, 0, tzinfo=timezone.utc)


class FakePage:
    def __init__(self, text, sizes):
        self._text = text
        self.images = [SimpleNamespace(name=f"i{n}", image=Image.new("RGB", size, (255, 128, 0)))
                       for n, size in enumerate(sizes)]

    def extract_text(self):
        return self._text


def fake_reader(monkeypatch, pages, issued):
    reader = SimpleNamespace(pages=pages, metadata=SimpleNamespace(creation_date=issued))
    monkeypatch.setattr(sitrep, "PdfReader", lambda _f: reader)


SEVERE = FakePage("Situation Report\nSevere Thunderstorms Sunday\nSPC Outlooks",
                  [(816, 1056), (1100, 825), (900, 900)])
FLOOD = FakePage("Situation Report\nFlooding Threat Sunday\nThunderstorms will bring rain",
                 [(816, 1056), (2048, 1536)])


def test_takes_the_severe_page_and_its_landscape_map(monkeypatch):
    fake_reader(monkeypatch, [FLOOD, SEVERE], NOW - timedelta(hours=3))
    got = sitrep.parse_sitrep(b"", now=NOW)
    assert got["heading"] == "Severe Thunderstorms Sunday"
    assert got["map"].size == (1100, 825)  # not the page background or the square logo


def test_a_report_without_a_severe_page_gives_nothing(monkeypatch):
    fake_reader(monkeypatch, [FLOOD], NOW - timedelta(hours=3))
    assert sitrep.parse_sitrep(b"", now=NOW) is None


def test_an_old_report_is_ignored(monkeypatch):
    fake_reader(monkeypatch, [SEVERE], NOW - timedelta(hours=40))
    assert sitrep.parse_sitrep(b"", now=NOW) is None
    assert sitrep.parse_sitrep(b"", now=NOW, max_age_hours=48) is not None


def test_tornado_heading_counts(monkeypatch):
    page = FakePage("Tornado Threat Monday", [(1000, 700)])
    fake_reader(monkeypatch, [page], NOW)
    assert sitrep.parse_sitrep(b"", now=NOW)["heading"] == "Tornado Threat Monday"


def test_fetch_never_raises(monkeypatch):
    def boom(*a, **k):
        raise OSError("down")
    monkeypatch.setattr(sitrep.requests, "get", boom)
    assert sitrep.fetch_severe_map("http://x", {}) is None


def test_render_needs_a_configured_url_and_a_fresh_map(monkeypatch, tmp_path):
    out = str(tmp_path / "out.bmp")
    assert weather._render_sitrep_map({}, {}, out) is False          # no url: off
    monkeypatch.setattr(weather, "fetch_severe_map", lambda *a: None)
    assert weather._render_sitrep_map({"sitrep_url": "http://x"}, {}, out) is False


def test_render_fills_the_screen_with_the_map_and_a_strip(monkeypatch, tmp_path):
    out = str(tmp_path / "out.bmp")
    monkeypatch.setattr(weather, "fetch_severe_map", lambda *a: {
        "heading": "Severe Thunderstorms Sunday", "issued": NOW,
        "map": Image.new("RGB", (1100, 825), (255, 128, 0))})
    monkeypatch.setattr(weather, "_weather_info_items", lambda *a: ["Now 61\u00b0 Overcast"])
    assert weather._render_sitrep_map({"sitrep_url": "http://x"}, {}, out) is True
    img = Image.open(out).convert("RGB")
    assert img.size == (800, 480)
    y0 = 480 - weather._LEGEND_H
    # Map edge to edge: no sidebar, no white margin, down to the strip.
    for xy in [(0, 0), (799, 0), (799, y0 - 1), (0, y0 - 1), (400, 200)]:
        assert img.getpixel(xy) == (255, 128, 0)
    strip = {c for _, c in img.crop((0, y0 + 1, 800, 480)).getcolors()}
    assert {(255, 255, 255), (0, 0, 0), (255, 128, 0)} <= strip      # text and the orange key swatch
    assert strip <= {(255, 255, 255), (0, 0, 0), (255, 0, 0), (0, 255, 0), (255, 255, 0), (255, 128, 0)}
