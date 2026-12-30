"""Shared canvas for maimai PNGs. Always crop from the original, including tall lists."""

from pathlib import Path
from PIL import Image, ImageOps

BG = "#17131b"
PANEL = (43, 37, 46, 178)
WHITE = "#fff8f1"
MUTED = "#d0c4c8"
ACCENT = "#ffc292"
LINE = "#655963"
BAR = "#fa957e"
TRACK = "#463c46"
MEAN = "#ffdf82"


def canvas(width, height):
    """Crop a centered source box to the destination ratio before one uniform resize."""
    path = Path(__file__).with_name("bgtemp.webp")
    if not path.is_file():
        path = path.with_suffix(".png")
    with Image.open(path) as source:
        return ImageOps.fit(
            source.convert("RGB"),
            (width, height),
            method=Image.Resampling.LANCZOS,
            bleed=0.0,
            centering=(0.5, 0.5),
        )
