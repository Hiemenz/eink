"""NWS situation report (SitRep): the severe-weather outlook map for tomorrow.

A forecast office's briefing PDF, rewritten by hand at the same URL whenever the
outlook changes. Page 1 is a headline ("Severe Thunderstorms Sunday") over a map of the
SPC outlook risk for the office's area. When a fresh report has such a page, the weather
module shows its map in place of the US view.
"""
import io
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional

import requests
from PIL import Image
from pypdf import PdfReader

from utils import get_logger

logger = get_logger("sitrep")

# A page counts as severe weather when its text names storms or tornadoes. Flood
# pages talk about "thunderstorms" in passing, so a bare "thunderstorm" is not enough.
_SEVERE = re.compile(r"severe (?:thunderstorm|weather|storm)|tornado", re.IGNORECASE)
_MAX_AGE_HOURS = 36


def _heading(text: str) -> str:
    """The page's headline: its first line that names the severe weather."""
    for line in text.splitlines():
        if _SEVERE.search(line) and len(line.strip()) < 60:
            return line.strip()
    return ""


def _main_map(page) -> Optional[Image.Image]:
    """The page's largest landscape picture: the map (the page background and the logos
    are portrait or square)."""
    best = None
    for item in page.images:
        try:
            img = item.image
        except Exception as e:  # an undecodable picture is not the map
            logger.debug("SitRep: skipping %s: %s", item.name, e)
            continue
        if img.width > img.height and (best is None or img.width * img.height > best.width * best.height):
            best = img
    return best.convert("RGB") if best else None


def parse_sitrep(pdf: bytes, now: Optional[datetime] = None,
                 max_age_hours: float = _MAX_AGE_HOURS) -> Optional[Dict[str, Any]]:
    """The severe-weather page of a SitRep PDF as {heading, map, issued}, or None.

    None when the report is older than max_age_hours (it is rewritten, not removed,
    so an old one describes a day that has passed) or has no severe-weather page.
    """
    reader = PdfReader(io.BytesIO(pdf))
    issued = reader.metadata.creation_date if reader.metadata else None
    now = now or datetime.now(timezone.utc)
    if issued is None or now - issued > timedelta(hours=max_age_hours):
        logger.info("SitRep: no issue time or older than %s h; ignoring", max_age_hours)
        return None
    for page in reader.pages:
        heading = _heading(page.extract_text() or "")
        if not heading:
            continue
        picture = _main_map(page)
        if picture is not None:
            return {"heading": heading, "map": picture, "issued": issued}
    return None


def fetch_severe_map(url: str, headers: dict, max_age_hours: float = _MAX_AGE_HOURS
                     ) -> Optional[Dict[str, Any]]:
    """Download the SitRep and return its severe-weather page, or None. Never raises."""
    try:
        resp = requests.get(url, headers=headers, timeout=20)
        resp.raise_for_status()
        return parse_sitrep(resp.content, max_age_hours=max_age_hours)
    except Exception as e:
        logger.warning("SitRep unavailable: %s", e)
        return None
