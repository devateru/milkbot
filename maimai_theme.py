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
    with Image.open(Path(__file__).with_name("bgtemp.png")) as source:
        return ImageOps.fit(
            source.convert("RGB"), (width, height), Image.Resampling.LANCZOS, centering=(0.5, 0.5)
        )
