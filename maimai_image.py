"""Pillow rendering, called in a worker thread by both chart views."""

from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache
from io import BytesIO
import json
import os
from pathlib import Path
import re
import threading

import requests
from PIL import Image, ImageDraw, ImageFont, ImageOps

from thumbnail_board import _load_font
from note_scoring import calculate_note_scores, RANKS
from distribution import chart_label, ratio_label
from maishift import NOTICE

COVER = "https://dp4p6x0xfi5o9.cloudfront.net/maimai/img/cover/"
BG = "#0c1425"
PANEL = "#18263e"
WHITE = "#f4f7ff"
MUTED = "#b0c0dc"
MINT = "#64eed6"
LINE = "#455877"
COLORS = {
    "basic": "#66de9b",
    "advanced": "#ffba72",
    "expert": "#ff7888",
    "master": "#c29aff",
    "remaster": "#f0c2ff",
}
# Absolute TAP timing errors in frames; MISS is open-ended, shown as a terminal cell.
FRAMES = (0, 1, 2, 3, 4, 5, 6, 9)
EDGES = [210 + 143 * i for i in FRAMES] + [1660]
render_lock = threading.Lock()
pool = ThreadPoolExecutor(max_workers=4)


@lru_cache(48)
def font(size, bold):
    root = Path(os.getenv("MAIMAI_FONTS", "/usr/share/fonts/opentype/noto"))
    path = root / ("NotoSansCJK-Bold.ttc" if bold else "NotoSansCJK-Regular.ttc")
    return ImageFont.truetype(str(path), size, index=1) if path.exists() else _load_font(size, bold)


def text(draw, x, y, value, size, color=WHITE, width=None, align="left", bold=False):
    value = str(value).replace("\n", " ")
    f = font(size, bold)
    if width:
        while size > 16 and f.getlength(value) > width:
            size -= 2
            f = font(size, bold)
        if f.getlength(value) > width:
            low, high = 0, len(value)
            while low < high:
                mid = (low + high + 1) // 2
                if f.getlength(value[:mid] + "…") <= width:
                    low = mid
                else:
                    high = mid - 1
            value = value[:low] + "…"
    left, t, r, b = draw.textbbox((0, 0), value, font=f)
    dx = {"left": left, "center": (left + r) / 2, "right": r}[align]
    draw.text((round(x - dx), round(y - (t + b) / 2)), value, font=f, fill=color)


def png(image):
    buf = BytesIO()
    image.save(buf, "PNG", compress_level=4)
    return buf.getvalue()


@lru_cache(192)
def cover(name):
    if not re.fullmatch("[a-f0-9]{64}[.]png", name):
        return None
    try:
        with requests.get(COVER + name, timeout=(3, 5), stream=True) as r:
            r.raise_for_status()
            data = r.raw.read(4_000_001, decode_content=True)
        if len(data) <= 4_000_000:
            with Image.open(BytesIO(data)) as image:
                if image.width * image.height <= 4_000_000:
                    return ImageOps.fit(image.convert("RGB"), (164, 164))
    except (
        OSError,
        ValueError,
        Image.DecompressionBombError,
        requests.packages.urllib3.exceptions.HTTPError,
    ):
        pass


def jacket(image, art, x, y, n):
    if art:
        image.paste(art.resize((n, n)), (x, y))
    else:
        d = ImageDraw.Draw(image)
        d.rounded_rectangle((x, y, x + n, y + n), 10, fill=LINE)
        text(d, x + n / 2, y + n / 2, "♪", n // 2, MUTED, align="center")


def note_image(song, sheet):
    with render_lock:
        return _note(
            song["title"],
            song["artist"],
            song["imageName"],
            chart_label(sheet),
            sheet["difficulty"],
            json.dumps(sheet.get("noteCounts"), sort_keys=True),
        )


@lru_cache(24)
def _note(title, artist, filename, label, diff, raw):
    scores = calculate_note_scores(json.loads(raw))
    tap = scores["per_note"]["tap"]
    accent = COLORS.get(diff, MINT)
    image = Image.new("RGB", (1690, 1130), BG)
    d = ImageDraw.Draw(image)
    d.rounded_rectangle((30, 25, 1660, 225), 24, PANEL)
    jacket(image, cover(filename), 50, 43, 164)
    text(d, 244, 76, title.strip() or "　(공백)", 48, WHITE, 1060, bold=True)
    text(d, 244, 134, artist, 30, MUTED, 1050)
    text(d, 244, 184, f"TOTAL  {scores['total']:,} NOTES", 26, MINT, bold=True)
    tag, constant = label.rsplit(" ", 1)
    text(d, 1622, 85, tag, 34, accent, 300, "right", True)
    text(d, 1622, 160, constant, 76, accent, 300, "right", True)
    text(d, 36, 264, "판정별 감점", 32, WHITE, bold=True)
    text(
        d,
        1650,
        264,
        "TAP · BREAK TAP 절대 오차 (60 fps)   /   HOLD · SLIDE · TOUCH는 판정별 감점만 참조",
        25,
        MUTED,
        1370,
        "right",
    )

    def center(x, y, v, n, c=WHITE, w=160):
        text(d, x, y, v, n, c, w, "center", True)

    d.rounded_rectangle((30, 303, 1660, 866), 16, PANEL)
    center(120, 343, "오차", 25, MUTED)
    for i, f in enumerate(FRAMES):
        center(EDGES[i], 328, f"{f}F", 24, MINT)
        d.line((EDGES[i], 347, EDGES[i], 358), MINT, 3)
    center(1578, 328, "> 9F", 23, MUTED)
    groups = [
        (0, 1, "CRITICAL\nPERFECT", "#ffdb83"),
        (1, 3, "PERFECT", "#ffd589"),
        (3, 6, "GREAT", "#ffa1c6"),
        (6, 7, "GOOD", "#8ce6ad"),
        (7, 8, "MISS", "#b2c3df"),
    ]
    for start, end, name, c in groups:
        x, x2 = EDGES[start], EDGES[end]
        d.rectangle((x, 359, x2, 425), fill=c)
        for i, part in enumerate(name.splitlines()):
            center((x + x2) / 2, 392 if start else 378 + i * 27, part, 27 if start else 21, BG, x2 - x - 10)
    for r, (kind, count) in enumerate(scores["counts"].items()):
        y = 426 + 88 * r
        if r % 2 == 0:
            d.rectangle((30, y, 1660, y + 87), "#1d2e48")
        center(120, y + 28, kind.upper(), 27, MINT if r == 4 else WHITE)
        center(120, y + 62, f"{count}개", 23, MUTED)
        bounds = EDGES if r == 4 else [EDGES[i] for i in (0, 1, 3, 6, 7, 8)]
        if not count:
            d.rectangle((210, y, 1659, y + 87), "#303b4d")
            for x in range(210, 1747, 15):
                d.line(
                    (max(210, x - 87), y + min(87, x - 210), min(x, 1659), y + max(0, x - 1659)),
                    "#526073",
                    3,
                )
        else:
            losses = (
                list(scores["break_losses"].values()) if r == 4 else [0, *scores["losses"][kind].values()]
            )
            for left, right, loss in zip(bounds, bounds[1:], losses):
                middle = (left + right) / 2
                center(
                    middle,
                    y + 28,
                    f"−{float(loss):.4f}%" if loss else "0.0000%",
                    26,
                    WHITE if loss else MINT,
                    right - left - 10,
                )
                center(middle, y + 63, f"({float(loss / tap):.2f} TAP)", 21, MUTED, right - left - 10)
        for x in bounds:
            d.line((x, y, x, y + 88), LINE, 2)
        d.line((30, y, 1660, y), LINE, 2)
    for i in (2, 4, 5):
        x = EDGES[i]
        for start, end in ((359, 370), (413, 424)):
            d.line((x, start, x, end), "#865575" if i > 2 else "#aa8147", 2)
    text(d, 36, 908, "랭크별 허용 감점", 31, bold=True)
    text(d, 1650, 908, f"이론치 {scores['maximum']}% 기준    /    TAP MISS 환산", 24, MUTED, 800, "right")
    for i, (rank, threshold) in enumerate(RANKS.items()):
        x = 30 + i * 274
        budget = scores["maximum"] - threshold
        d.rounded_rectangle((x, 947, x + 258, 1067), 16, PANEL)
        center(x + 129, 981, rank, 29, "#ffdb83" if i < 2 else WHITE)
        center(
            x + 129,
            1030,
            f"{float(budget):g}%   ·   {float(budget / tap):.2f} TAP" if budget >= 0 else "달성 불가",
            24,
            MINT,
            237,
        )
    text(d, 1655, 1097, "Generated by @밀크봇", 22, MUTED, 400, "right")
    return png(image)


def list_page(result, offset, limit=8 * 1024 * 1024):
    with render_lock:
        n = min(18, len(result.rows) - offset)
        while n:
            rows = result.rows[offset : offset + n]
            h = 334 + 128 * n
            image = Image.new("RGB", (1200, h), BG)
            d = ImageDraw.Draw(image)
            text(d, 40, 52, "달성률 분포", 40, WHITE, bold=True)
            text(
                d,
                1160,
                53,
                f"{offset + 1}–{offset + n}   /   {len(result.rows)}",
                26,
                MINT,
                300,
                "right",
                True,
            )
            for i, line in enumerate(result.header.splitlines()):
                text(d, 42, 116 + 35 * i, line, 30, MUTED, 1120)
            arts = pool.map(cover, [s["imageName"] for s, _, _, _ in rows])
            for i, ((song, s, value, checked), art) in enumerate(zip(rows, arts)):
                y = 201 + 128 * i
                color = COLORS.get(s["difficulty"], MINT)
                d.rounded_rectangle((26, y, 1174, y + 116), 15, PANEL)
                jacket(image, art, 40, y + 11, 94)
                text(d, 155, y + 32, song["title"], 30, WHITE, 522, bold=True)
                text(d, 155, y + 81, chart_label(s), 23, color, 260, bold=True)
                text(d, 431, y + 81, f"{s['version']}  ·  {song['category']}", 21, MUTED, 264)
                if checked:
                    d.line([(693, y + 31), (702, y + 41), (721, y + 20)], MINT, 5)
                d.rounded_rectangle((735, y + 49, 980, y + 67), 8, LINE)
                if value:
                    width = max(1, round(245 * value / 100))
                    d.rounded_rectangle((735, y + 49, 735 + width, y + 67), min(8, width // 2), MINT)
                text(
                    d,
                    1152,
                    y + 57,
                    ratio_label(value),
                    35,
                    WHITE if value is not None else MUTED,
                    157,
                    "right",
                    True,
                )
            text(d, 40, h - 86, result.note, 24, MUTED, 1120)
            text(d, 40, h - 36, NOTICE, 20, MUTED)
            text(d, 1160, h - 36, "generated by @밀크봇", 22, MUTED, 400, "right")
            raw = png(image)
            if len(raw) <= limit:
                return raw, n
            n //= 2
        raise ValueError("이미지를 전송할 수 있는 파일 크기를 초과했습니다.")
