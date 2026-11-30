"""Recolor a rendered image to look more like the seven-color e-ink panel.

A plain PNG shows the pure palette colors, which are far brighter than the
panel's inks. The values below are estimates judged by eye, not measurements.

Usage: uv run python tools/eink_preview.py input.png output.png
"""

import sys

import numpy as np
from PIL import Image

# pure palette color -> approximate color on the panel
PANEL_INKS = {
    (0, 0, 0): (30, 25, 35),
    (255, 255, 255): (205, 205, 200),
    (255, 0, 0): (140, 35, 35),
    (0, 255, 0): (45, 90, 60),
    (0, 0, 255): (50, 50, 100),
    (255, 255, 0): (195, 180, 80),
    (255, 128, 0): (180, 95, 40),
}


def to_panel_colors(image: Image.Image) -> Image.Image:
    """A copy of image with each exact palette color swapped for its panel ink."""
    source = np.array(image.convert("RGB"))
    out = source.copy()
    for pure, ink in PANEL_INKS.items():
        out[(source == pure).all(axis=-1)] = ink
    return Image.fromarray(out)


if __name__ == "__main__":
    if len(sys.argv) != 3:
        sys.exit(__doc__)
    to_panel_colors(Image.open(sys.argv[1])).save(sys.argv[2])
