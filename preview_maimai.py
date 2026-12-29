"""Offline Discord object previews. Run after python maimai_db.py."""

import asyncio
from pathlib import Path
import os
import re
from unittest.mock import patch
from PIL import Image, ImageDraw

os.environ.setdefault("DISCORD_TOKEN", "preview")
os.environ.setdefault("BOT_DEVELOPER_ID", "1")
import bot
import distribution as stats
import maimai_db
from maimai_image import text, jacket, cover, note_image, list_page
from maimai_ui import DistributionModal, Pages
from song_filter import SongFilterView

OUT = Path("previews")
BG = "#292b30"
CARD = "#222429"
FG = "#f4f5f8"
DIM = "#bbbec6"


def clean(s):
    for raw, label in [(bot.DX_ICON, "DX"), (bot.STD_ICON, "ST")]:
        s = s.replace(raw, label)
    return (
        re.sub(r"<@\d+>", "@테스트 유저", s)
        .replace("**", "")
        .replace("`", "")
        .replace("\u200b", "")
        .replace("\\", "")
    )


def preview(filename, view, embed=None, message="", song=None):
    w = 952
    im = Image.new("RGB", (w, 2400), BG)
    d = ImageDraw.Draw(im)
    d.ellipse((32, 28, 82, 78), fill="#93d7ff")
    text(d, 57, 52, "M", 28, BG, align="center", bold=True)
    text(d, 100, 52, "밀크봇", 28, bold=True)
    d.rounded_rectangle((192, 37, 248, 68), 6, "#5865f2")
    text(d, 220, 52, "앱", 19, align="center", bold=True)
    text(d, 914, 53, "Discord UI 미리보기", 20, DIM, align="right")
    y = 102
    if embed:
        data = embed.to_dict()
        footer = data.get("footer", {}).get("text", "").splitlines()
        h = (
            92
            + len(data.get("description", "").splitlines()) * 39
            + len(data["fields"]) * 90
            + len(footer) * 36
        )
        d.rounded_rectangle((32, y, 920, y + h), 14, CARD)
        d.rectangle((32, y, 39, y + h), fill="#%06x" % data["color"])
        if song:
            jacket(im, cover(song["imageName"]), 746, y + 24, 148)
        text(d, 66, y + 49, clean(data["title"]), 33, "#78baff" if "url" in data else FG, 660, bold=True)
        y += 88
        for line in data.get("description", "").splitlines():
            text(d, 66, y + 10, clean(line), 25, DIM, 655 if song else 820)
            y += 39
        for field in data["fields"]:
            label = clean(field["name"])
            if label.startswith("☑ "):
                d.rounded_rectangle((66, y + 9, 90, y + 33), 4, fill="#44b689")
                d.line([(71, y + 21), (77, y + 27), (86, y + 15)], FG, 3)
                text(d, 101, y + 21, label[2:], 26, FG, 786, bold=True)
            else:
                text(d, 66, y + 21, label, 26, FG, 650 if song else 825, bold=True)
            value = clean(field["value"])
            if "█" in value:
                bar, pct = value.split()
                for i, t in enumerate(bar):
                    x = 67 + i * 21
                    d.rectangle((x, y + 48, x + 18, y + 68), FG if t == "█" else "#565963")
                text(d, 345, y + 58, pct, 25, FG, bold=True)
            else:
                text(d, 66, y + 59, value, 25, DIM, 825)
            y += 90
        for line in footer:
            text(d, 66, y + 8, clean(line), 21, DIM, 815, bold=True)
            y += 36
        y += 24
    if message:
        for line in message.splitlines():
            text(d, 36, y + 15, clean(line), 27, FG)
            y += 44
        y += 8
    if isinstance(view, DistributionModal):
        text(d, 35, y + 17, view.title, 34, bold=True)
        y += 85
        for child in view.children:
            text(d, 35, y, child.text, 26, bold=True)
            if child.description:
                text(d, 909, y, child.description, 20, DIM, 460, "right")
            y += 30
            c = child.component
            select = hasattr(c, "options")
            value = next(o.label for o in c.options if o.default) if select else c.placeholder
            d.rounded_rectangle((34, y, 914, y + 66), 9, "#191a1d")
            text(d, 58, y + 33, value, 27, FG if select else DIM)
            if select:
                d.line([(855, y + 29), (867, y + 41), (879, y + 29)], DIM, 3)
            y += 114
        d.rounded_rectangle((742, y, 915, y + 64), 10, "#5865f2")
        text(d, 828, y + 32, "제출", 26, align="center", bold=True)
        y += 65
    else:
        for row in view.to_components():
            x = 34
            for b in row["components"]:
                label = b["label"] + (" ↗" if b.get("url") else "")
                width = 54 + sum(26 if ord(c) > 255 else 16 for c in label)
                if x + width > 923:
                    x = 34
                    y += 78
                color = {1: "#5865f2", 2: "#454850", 3: "#207d52", 4: "#b63440", 5: "#454850"}[b["style"]]
                d.rounded_rectangle(
                    (x, y, x + width, y + 63), 10, color if not b.get("disabled") else "#393b42"
                )
                text(
                    d,
                    x + width / 2,
                    y + 31,
                    label,
                    25,
                    FG if not b.get("disabled") else "#9296a1",
                    width - 15,
                    "center",
                    True,
                )
                x += width + 14
            y += 78
    im.crop((0, 0, w, y + 24)).save(OUT / filename)


async def main():
    OUT.mkdir(exist_ok=True)
    index = maimai_db.index()
    for n, title in enumerate(["OV3RCLOCK", "Glorious Crown"]):
        song, s, _ = index.select(index.resolve_selection(title))
        args = dict(user_id=1, current_chart=song, current_p1_sheet=s)
        view = (
            bot.RandomSongResultView(results=[song], current_p2_sheet=None, **args)
            if n
            else bot.SongResultView(**args)
        )
        preview(
            "03-random.png" if n else "01-search.png", view, bot.make_song_embed(song, s, None), song=song
        )
        (OUT / ("09-zero.png" if n else "08-notes.png")).write_bytes(note_image(song, s))
    view = SongFilterView(1)
    preview("02-filter.png", view, message=view.page_text())
    preview("04-alias.png", bot.AliasAdmin(1), bot.alias_embed("OV3RCLOCK", "오버클럭", 1, 1798531200))
    preview("05-options.png", DistributionModal(index))
    # Real international charts, deterministic synthetic score buckets and personal records.
    songs = [song for song in index.songs if any(s["internalLevelValue"] >= 14.9 for s in song["sheets"])]
    ids = []
    for song in songs:
        for s in song["sheets"]:
            if s["internalLevelValue"] >= 14.9 and s["type"] != "utage":
                s["chartId"] = len(ids) + 1
                ids.append(s["chartId"])

    def fixture(path, *args):
        a, b = map(int, path.split("rating=")[1].split("-"))
        return dict(
            band={"from": a, "to": b},
            charts=[
                dict(
                    chartId=k,
                    suppressed=False,
                    players=137 if a == 15500 else 371,
                    counts=dict.fromkeys(stats.LOWER, 0)
                    | {"SSS": (k * 17 % 120 if a == 15500 else k * 47 % 310 + 32)},
                )
                for k in ids
            ],
        )

    data = dict(records=[dict(chartId=k, achievement=1005100) for k in ids[1::3]])
    with patch("maishift.public", fixture):
        result = stats.query(songs, data, stats.filters(data, "14.9~15.0", "15740", "15990"))
    view = Pages(result, 1)
    preview("06-distribution.png", view, view.embed())
    raw, n = list_page(result, 0)
    assert n == len(result.rows)
    (OUT / "07-list.png").write_bytes(raw)


if __name__ == "__main__":
    asyncio.run(main())
