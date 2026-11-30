"""Surface fronts for the US radar view, from the NWS Weather Prediction Center.

WPC publishes its surface analysis as a coded text bulletin: a front type, then
its points as 7 digits each (3 for latitude, 4 for west longitude, in tenths).
Points are listed so that a moving front's symbols belong on the left.
"""

import math
import re
from datetime import datetime, timedelta, timezone
from typing import List, Optional, Tuple

import requests

from utils import get_logger

logger = get_logger("fronts")

BULLETIN_URL = "https://www.wpc.ncep.noaa.gov/discussions/codsus_hr"
MAX_AGE = timedelta(hours=9)  # analyses come every 3 hours; older than this misleads

BLUE, RED, BLACK = (0, 0, 255), (255, 0, 0), (0, 0, 0)
# kind -> (name in the key, color). Stationary alternates blue and red.
FRONT_STYLES = {
    "COLD": ("Cold", BLUE),
    "WARM": ("Warm", RED),
    "STNRY": ("Stationary", BLUE),
    "OCFNT": ("Occluded", BLACK),
}
_SECTIONS = set(FRONT_STYLES) | {"TROF", "HIGHS", "LOWS"}

Front = Tuple[str, List[Tuple[float, float]]]


def parse_bulletin(text: str, now: Optional[datetime] = None) -> List[Front]:
    """(kind, [(lat, lon), ...]) for each front. [] if the analysis is missing or old."""
    text = re.sub(r"<[^>]*>", "", text)
    valid = re.search(r"VALID\s+(\d{2})(\d{2})(\d{2})Z", text)
    if not valid:
        return []
    now = now or datetime.now(timezone.utc)
    month, day, hour = map(int, valid.groups())
    try:
        when = datetime(now.year, month, day, hour, tzinfo=timezone.utc)
    except ValueError:
        return []
    if when - now > timedelta(days=1):  # a December analysis read in January
        when = when.replace(year=now.year - 1)
    if now - when > MAX_AGE:
        logger.warning("Front analysis is too old (valid %s)", when.isoformat())
        return []
    fronts: List[Front] = []
    current = None
    for token in text[valid.end():].split():
        if token.startswith("$$"):
            break
        if token in _SECTIONS:
            current = None
            if token in FRONT_STYLES:
                current = (token, [])
                fronts.append(current)
        elif current and re.fullmatch(r"\d{7}", token):
            current[1].append((int(token[:3]) / 10, -int(token[3:]) / 10))
    return [front for front in fronts if len(front[1]) >= 2]


def fetch_fronts(headers: dict) -> List[Front]:
    """The latest analyzed fronts. Never raises."""
    try:
        resp = requests.get(BULLETIN_URL, headers=headers, timeout=15)
        resp.raise_for_status()
        return parse_bulletin(resp.text)
    except Exception as e:
        logger.warning("Front analysis unavailable: %s", e)
        return []


def draw_pip(draw, shape: str, point, along, color, side: int = 1, size: int = 5) -> None:
    """A triangle or half circle on one side of a line heading `along` (unit vector).

    side=1 is the left of travel on screen; -1 is the right.
    """
    (x, y), (ux, uy) = point, along
    nx, ny = uy * side, -ux * side
    if shape == "triangle":
        draw.polygon([(x - ux * size, y - uy * size), (x + ux * size, y + uy * size),
                      (x + nx * size * 1.5, y + ny * size * 1.5)], fill=color)
    else:
        angle = math.degrees(math.atan2(ny, nx))
        draw.pieslice([x - size, y - size, x + size, y + size], angle - 90, angle + 90, fill=color)


def _spaced(points, step: float, start: float):
    """(point, unit direction) every `step` pixels along a polyline."""
    walked, due = 0.0, start
    for (ax, ay), (bx, by) in zip(points, points[1:]):
        length = math.hypot(bx - ax, by - ay)
        while length and walked + length >= due:
            f = (due - walked) / length
            yield ((ax + (bx - ax) * f, ay + (by - ay) * f),
                   ((bx - ax) / length, (by - ay) / length))
            due += step
        walked += length


def _symbol(kind: str, index: int):
    """(shape, color, side) of a front's nth symbol."""
    if kind == "COLD":
        return "triangle", BLUE, 1
    if kind == "WARM":
        return "circle", RED, 1
    even = index % 2 == 0
    if kind == "OCFNT":
        return ("triangle" if even else "circle"), BLACK, 1
    return ("triangle", BLUE, 1) if even else ("circle", RED, -1)


def draw_front(draw, kind: str, points) -> None:
    """Draw one front through pixel `points`."""
    draw.line(points, fill=FRONT_STYLES[kind][1], width=2, joint="curve")
    for index, (point, along) in enumerate(_spaced(points, 34, 12)):
        shape, color, side = _symbol(kind, index)
        draw_pip(draw, shape, point, along, color, side)


KEY_ROW_H, KEY_TITLE_H = 21, 24
_KEY_LINE_W, _KEY_GAP = 30, 8  # sample line length, and the space before its name


def draw_key(draw, kinds, x: int, y: int, font, title_font,
             background=(255, 255, 255)) -> None:
    """A titled key for `kinds`, one per row, with its top left corner at (x, y).

    The title is centered over the rows, whose samples and names line up in two
    columns. `background` is painted behind the words and samples only.
    """
    text_x = x + _KEY_LINE_W + _KEY_GAP
    widest = max(int(draw.textlength(FRONT_STYLES[k][0], font=font)) for k in kinds)
    middle_x = (x + text_x + widest) // 2
    box = draw.textbbox((middle_x, y + KEY_TITLE_H // 2), "Fronts", font=title_font, anchor="mm")
    draw.rectangle([box[0] - 3, y, box[2] + 3, y + KEY_TITLE_H - 1], fill=background)
    draw.text((middle_x, y + KEY_TITLE_H // 2), "Fronts", fill=BLACK, font=title_font, anchor="mm")
    for row, kind in enumerate(kinds):
        top = y + KEY_TITLE_H + row * KEY_ROW_H
        middle = top + KEY_ROW_H // 2
        name = FRONT_STYLES[kind][0]
        draw.rectangle([x - 2, top, text_x + int(draw.textlength(name, font=font)) + 2,
                        top + KEY_ROW_H - 1], fill=background)
        line_y = middle + 3  # below center, so the symbols above it look centered
        draw.line([(x, line_y), (x + _KEY_LINE_W, line_y)], fill=FRONT_STYLES[kind][1], width=2)
        if kind == "STNRY":
            draw.line([(x + _KEY_LINE_W // 2, line_y), (x + _KEY_LINE_W, line_y)],
                      fill=RED, width=2)
        for index, offset in enumerate((8, 22)):
            shape, color, side = _symbol(kind, index)
            draw_pip(draw, shape, (x + offset, line_y), (1.0, 0.0), color, side)
        draw.text((text_x, middle), name, fill=BLACK, font=font, anchor="lm")
