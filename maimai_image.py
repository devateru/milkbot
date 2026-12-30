"""Pillow rendering, called in a worker thread by both chart views."""

from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache
from io import BytesIO
import json
import os
from pathlib import Path
import re
import threading
import time
from math import ceil

import requests
from PIL import Image, ImageDraw, ImageFont, ImageOps

from thumbnail_board import _load_font
from note_scoring import calculate_note_scores, RANKS
from distribution import chart_label, ratio_label
from mai_calculator import rating
from maimai_theme import BG, PANEL, WHITE, MUTED, ACCENT, LINE, BAR, TRACK, MEAN, canvas

COVER = "https://dp4p6x0xfi5o9.cloudfront.net/maimai/img/cover/"
COLORS = {
    "basic": "#66de9b",
    "advanced": "#ffba72",
    "expert": "#ff7888",
    "master": "#c29aff",
    "remaster": "#f0c2ff",
}
# Absolute TAP timing errors in frames; MISS is open-ended, shown as a terminal cell.
FRAMES = (0, 1, 2, 3, 4, 5, 6, 9)
MISS_WIDTH = 399  # Display width only. MISS has no upper frame bound.
EDGES = [210 + 143 * i for i in FRAMES]
EDGES.append(EDGES[-1] + MISS_WIDTH)
render_lock = threading.Lock()
pool = ThreadPoolExecutor(max_workers=4)


@lru_cache(48)
def font(size, bold):
    root = Path(os.getenv("MAIMAI_FONTS", "/usr/share/fonts/opentype/noto"))
    path = root / ("NotoSansCJK-Bold.ttc" if bold else "NotoSansCJK-Regular.ttc")
    return (
        ImageFont.truetype(str(path), size, index=1, layout_engine=ImageFont.Layout.BASIC)
        if path.exists()
        else _load_font(size, bold)
    )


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
    return r - left


def png(image):
    buf = BytesIO()
    image.save(buf, "PNG", compress_level=4)
    return buf.getvalue()


_downloads = threading.BoundedSemaphore(3)
_cover_locks = [threading.Lock() for _ in range(32)]


def cover_url(name):
    if isinstance(name, str) and re.fullmatch("[a-f0-9]{64}[.]png", name):
        return COVER + name


def cover(name):
    allowed = os.getenv("MAIMAI_ALLOWED_COVERS", "").strip()
    if not cover_url(name) or (allowed != "*" and name not in allowed.split(",")):
        return None
    with _cover_locks[hash(name) % len(_cover_locks)]:
        return _download(name, int(time.monotonic() // 1800))


@lru_cache(128)
def _download(name, bucket):
    try:
        with _downloads, requests.get(cover_url(name), timeout=(3, 5), stream=True, allow_redirects=False) as r:
            if r.status_code != 200:
                return None
            data = r.raw.read(4_000_001, decode_content=True)
        if len(data) <= 4_000_000:
            with Image.open(BytesIO(data)) as image:
                if image.width * image.height <= 4_000_000:
                    return ImageOps.fit(image.convert("RGB"), (164, 164), method=Image.Resampling.LANCZOS)
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError,
            requests.RequestException, requests.packages.urllib3.exceptions.HTTPError):
        return None


def jacket(image, art, x, y, n):
    if art:
        image.paste(art.resize((n, n)), (x, y))
    else:
        d = ImageDraw.Draw(image)
        d.rounded_rectangle((x, y, x + n, y + n), 10, fill=TRACK)
        for i, color in [(7, BG), (14, LINE), (16, BG), (22, LINE), (24, BG), (32, BAR), (44, ACCENT)]:
            gap = n * i // 100
            d.ellipse((x + gap, y + gap, x + n - gap, y + n - gap), fill=color)


def note_image(song, sheet):
    # The base and bonus scores always come from Arcade-Songs note counts.
    # Keep the international value and credit if the sources differ.
    mapped = bool(sheet.get("chartId")) and sheet.get("arcadeLevel") != sheet["internalLevelValue"]
    with render_lock:
        return _note(
            song["title"],
            song["artist"],
            song.get("imageName"),
            chart_label(sheet),
            round(sheet["internalLevelValue"] * 10) if sheet["type"] != "utage" else None,
            sheet["difficulty"],
            mapped, int(time.monotonic() // 1800),
            json.dumps(sheet.get("noteCounts"), sort_keys=True),
        )


def loss_cell(draw, left, right, y, loss, tap):
    primary = f"−{float(loss):.4f}%"
    secondary = f"({float(loss / tap):.2f} TAP)"
    width = right - left
    main, sub = font(36, True), font(17, False)
    if width >= MISS_WIDTH:
        # Anchor the decimal in each column, independently of the TAP label.
        decimal = (left + right) // 2 - 68
        x = round(decimal - main.getlength(primary.split(".")[0]))
        draw.text((x, y + 53), primary, font=main, fill=WHITE, anchor="ls")
        tail = x + main.getbbox(primary, anchor="ls")[2] + 10
        draw.text((tail, y + 60), secondary, font=sub, fill=MUTED, anchor="ls")
    else:
        text(draw, (left + right) / 2, y + 32, primary, 26, WHITE, width - 10, "center", True)
        text(draw, right - 10, y + 68, secondary, 17, MUTED, width - 18, "right")


@lru_cache(24)
def _note(title, artist, filename, label, level, diff, mapped, bucket, raw):
    scores = calculate_note_scores(json.loads(raw))
    tap = scores["per_note"]["tap"]
    accent = COLORS.get(diff, ACCENT)
    edge = EDGES[-1]
    image = canvas(edge + 30, 1096)
    d = ImageDraw.Draw(image, "RGBA")
    d.rounded_rectangle((30, 25, edge, 225), 24, PANEL)
    jacket(image, cover(filename), 50, 43, 164)
    text(d, 244, 76, title.strip() or "　(공백)", 48, WHITE, 1060, bold=True)
    text(d, 244, 134, artist, 30, MUTED, 1050)
    text(d, 244, 184, f"TOTAL  {scores['total']:,} NOTES", 26, ACCENT, bold=True)
    tag, constant = label.rsplit(" ", 1)
    text(d, edge - 38, 85, tag, 34, accent, 300, "right", True)
    text(d, edge - 38, 160, constant, 76, accent, 300, "right", True)
    text(d, 36, 264, "판정별 감점", 32, WHITE, bold=True)

    def center(x, y, v, n, c=WHITE, w=160):
        text(d, x, y, v, n, c, w, "center", True)

    table = image.copy()
    d = ImageDraw.Draw(table, "RGBA")
    bounds_table = (30, 303, edge, 866)
    d.rectangle(bounds_table, PANEL)
    center(120, 343, "오차", 25, MUTED)
    center(120, 387, "1F ≈ 16.7ms", 19, MUTED)
    for i, f in enumerate(FRAMES):
        center(EDGES[i], 328, f"{f}F", 24, ACCENT)
        d.line((EDGES[i], 347, EDGES[i], 358), ACCENT, 3)
    center((EDGES[7] + edge) // 2, 328, "> 9F", 23, MUTED)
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
            center(
                (x + x2) / 2,
                392 if start else 378 + i * 27,
                part,
                31 if start == 7 else 27 if start else 21,
                BG,
                x2 - x - 10,
            )
    for r, (kind, count) in enumerate(scores["counts"].items()):
        y = 426 + 88 * r
        if r % 2 == 0:
            d.rectangle((30, y, edge, y + 87), (255, 231, 218, 13))
        center(120, y + 28, kind.upper(), 27, ACCENT if r == 4 else WHITE)
        center(120, y + 62, f"{count}개", 23, MUTED)
        bounds = EDGES if r == 4 else [EDGES[i] for i in (0, 1, 3, 6, 7, 8)]
        if not count:
            for x, right in zip(bounds, bounds[1:]):
                d.line((x + 3, y + 86, right - 2, y + 2), "#91858d", 3)
        else:
            losses = (
                list(scores["break_losses"].values()) if r == 4 else [0, *scores["losses"][kind].values()]
            )
            for left, right, loss in zip(bounds, bounds[1:], losses):
                if loss:
                    loss_cell(d, left, right, y, loss, tap)
        for x in bounds:
            d.line((x, y, x, y + 88), LINE, 2)
        d.line((30, y, edge, y), LINE, 2)
    for i in (2, 4, 5):
        x = EDGES[i]
        for start, end in ((359, 370), (413, 424)):
            d.line((x, start, x, end), "#865575" if i > 2 else "#aa8147", 2)
    mask = Image.new("L", image.size)
    ImageDraw.Draw(mask).rounded_rectangle(bounds_table, 16, fill=255)
    image.paste(table, mask=mask)
    d = ImageDraw.Draw(image, "RGBA")
    text(d, 36, 908, "랭크별 허용 감점", 31, bold=True)
    for i, (rank, threshold) in enumerate(RANKS.items()):
        x = 30 + round(i * (edge - 30 + 16) / 6)
        right = 30 + round((i + 1) * (edge - 30 + 16) / 6) - 16
        budget = scores["maximum"] - threshold
        d.rounded_rectangle((x, 940, right, 1038), 15, PANEL)
        allowed = f"{float(budget / tap):.2f} TAP" if budget >= 0 else "달성 불가"
        center((x + right) // 2, 968, f"{rank} → {allowed}", 24, MEAN if i < 2 else ACCENT, 236)
        value = rating(level, int(threshold * 10000)) if level and budget >= 0 else "—"
        center((x + right) // 2, 1010, f"Rating {value}", 21, MUTED, 236)
    source = "maishift / arcade-songs" if mapped else "arcade-songs"
    text(d, 36, 1066, source, 20, MUTED)
    text(d, edge - 5, 1066, "Generated by @밀크봇", 22, MUTED, 400, "right")
    return png(image)


def row_limit(header):
    # Allow 64 MiB for a single Pillow RGB canvas (4 bytes/pixel), less under pressure.
    budget = 64 << 20
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            if line.startswith("MemAvailable:"):
                budget = min(budget, int(line.split()[1]) * 1024 // 5)
                break
    except OSError:
        pass
    rows = (min(16384, budget // (1640 * 4)) - 230 - 38 * len(header.splitlines())) // 126
    if rows < 1:
        raise ValueError("이미지를 생성할 메모리가 부족합니다.")
    return rows


def list_page(result, offset, limit=8 * 1024 * 1024, *, top15=False, size=None):

    with render_lock:
        end = min(15, len(result.rows)) if top15 else len(result.rows)
        size = min(size or end, row_limit(result.header))
        n = min(size, end - offset)
        mean = result.average
        left, right = 768, 1432
        lines = result.header.splitlines()
        top = 170 + 38 * len(lines)
        while n > 0:
            rows = result.rows[offset : offset + n]
            bottom = top + 126 * n
            h = bottom + 60
            image = canvas(1640, h)
            d = ImageDraw.Draw(image, "RGBA")
            text(d, 40, 56, "달성률 분포 · 상위 15개" if top15 else "달성률 분포", 44, WHITE, bold=True)
            if end > size:
                text(d, 932, 54, f"{offset // size + 1} / {ceil(end/size)}", 28, MUTED, 225, "center")
            if result.handle:
                text(d, 1596, 54, "@" + result.handle, 31, ACCENT, 530, "right", True)
            for i, line in enumerate(lines):
                text(d, 42, 119 + i * 38, line, 29, MUTED, 1550)
            text(d, 44, top - 31, "채보 정보", 23, ACCENT, bold=True)
            text(d, 671, top - 31, "상수", 23, ACCENT, 105, "center", True)
            text(d, left, top - 31, "0%", 21, MUTED)
            text(
                d,
                (left + right) // 2,
                top - 31,
                "전체 평균 졸업률  " + ratio_label(mean),
                25,
                MEAN,
                446,
                "center",
                True,
            )
            text(d, right, top - 31, "100%", 21, MUTED, 80, "right")
            text(d, 1599, top - 31, "졸업률", 23, ACCENT, 142, "right", True)
            arts = pool.map(cover, [row[0].get("imageName") for row in rows])
            for i, ((song, s, value, checked, sample, _), art) in enumerate(zip(rows, arts)):
                y = top + 126 * i
                color = COLORS.get(s["difficulty"], ACCENT)
                d.rounded_rectangle((24, y, 1616, y + 118), 16, PANEL)
                jacket(image, art, 40, y + 11, 96)
                w = text(d, 158, y + 26, song["title"], 30, WHITE, 406 if checked else 442, bold=True)
                if checked:
                    x = 171 + w
                    d.line([(x, y + 27), (x + 9, y + 37), (x + 26, y + 16)], ACCENT, 5)
                label, constant = chart_label(s).rsplit(" ", 1)
                text(d, 158, y + 64, label, 21, color, 438, bold=True)
                text(d, 158, y + 95, f"{s['version']}  ·  {song['category']}", 20, MUTED, 438)
                text(d, 671, y + 59, constant, 39, color, 127, "center", True)
                if value is not None:
                    d.rounded_rectangle((left, y + 41, right, y + 77), 9, TRACK)
                    width = round((right - left) * value / 100)
                    if width:
                        d.rounded_rectangle((left, y + 41, left + width, y + 77), min(9, width // 2), BAR)
                text(
                    d,
                    1599,
                    y + 43,
                    ratio_label(value),
                    30,
                    WHITE if value is not None else MUTED,
                    150,
                    "right",
                    True,
                )
                if sample is not None:
                    text(d, 1599, y + 82, f"(n={sample:,})", 21, MUTED, 148, "right")
            if mean is not None:
                x = left + round((right - left) * mean / 100)
                d.line((x, top, x, bottom - 8), MEAN, 3)
            text(d, 40, h - 33, result.source, 22, ACCENT, 1230)
            text(d, 1598, h - 33, "Generated by @밀크봇", 22, MUTED, 345, "right")
            raw = png(image)
            if len(raw) <= limit:
                return raw, n
            del image, d, raw
            n //= 2
            size = n
        raise ValueError("이미지를 전송할 수 있는 파일 크기를 초과했습니다.")
